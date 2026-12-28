"""Asynchronous Kodi artwork listener, with a bounded disk cache for public TMDb art only.

No API key, cloud credential, arbitrary URL relay, or GUI-thread download.
The read-only image server is separate from authenticated player control.
"""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
from socketserver import ThreadingMixIn
import stat
import tempfile
from threading import BoundedSemaphore, Event, Lock, Thread
import time
from weakref import WeakSet

from bobbi_core.artwork import ART, _configuration, image_path, image_url
from bobbi_core.metadata_transport import fetch, MetadataError, MAX_BYTES

CACHE_NAME = re.compile(r'[a-f0-9]{64}\.(?:jpg|jpeg|png|webp)')
MAX_CACHE = 128 * 1024 * 1024
MAX_FILES = 2048
_services = WeakSet()
_services_lock = Lock()
_registration_lock = Lock()


def visible_images_busy():
    """Same-host idle work yields to visible texture misses, without disk IPC."""
    with _services_lock:
        services = list(_services)
    return any(service.started and not service.closed and service.cache.busy() for service in services)


def media_type(raw):
    if raw.startswith(b'\xff\xd8\xff') and raw.endswith(b'\xff\xd9'):
        return 'image/jpeg'
    if raw.startswith(b'\x89PNG\r\n\x1a\n') and raw.endswith(b'IEND\xaeB`\x82'):
        return 'image/png'
    if (len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'
            and int.from_bytes(raw[4:8], 'little') + 8 == len(raw)):
        return 'image/webp'
    raise MetadataError('IMAGE_FORMAT')


class _Flight:
    """One transient result for existing subscribers, not another image cache."""
    def __init__(self):
        self.done, self.result = Event(), None


class ImageCache:
    def __init__(self, root, stopped=None, transport=fetch, report=lambda code: None,
                 max_bytes=MAX_CACHE, max_files=MAX_FILES):
        self.root, self.stopped = Path(root), stopped or Event()
        self.transport, self.report = transport, report
        self.max_bytes, self.max_files = max_bytes, max_files
        if any(p.is_symlink() for p in (self.root, *self.root.parents)):
            raise ValueError('IMAGE_CACHE_PATH')
        self.root.mkdir(parents=True, exist_ok=True)
        self._root_info = self.root.stat()
        self.lock, self.inflight, self.failures = Lock(), {}, {}
        self._last_report = {}
        # The Kodi owner calls busy(). Never hold its state lock across file IO.
        self.storage_lock = Lock()
        self.downloads = BoundedSemaphore(6)
        self.last_activity = 0

    def busy(self):
        with self.lock:
            return bool(self.inflight) or time.monotonic() - self.last_activity < 1

    def _file(self, path):
        return self.root / (hashlib.sha256(path.encode()).hexdigest() + '.' + path.rsplit('.', 1)[1])

    def cached_file(self, path):
        """Optional public art for a local view. Eviction may still win before Kodi opens it."""
        if self.stopped.is_set() or not isinstance(path, str) or not ART.fullmatch(path):
            return None
        try:
            if not os.path.samestat(self._root_info, self.root.lstat()):
                return None
            target = self._file(path)
            info = target.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and 0 < info.st_size <= min(self.max_bytes, MAX_BYTES)
                    and target.resolve(strict=True) == target.absolute() and not self.stopped.is_set()):
                return target
        except (OSError, RuntimeError):
            pass  # Missing, replaced or inaccessible files leave the text intact.
        return None

    def _cached(self, target):
        try:
            if target.is_symlink() or not 0 < target.stat().st_size <= MAX_BYTES:
                return None
            raw = target.read_bytes()
            kind = media_type(raw)
        except (OSError, MetadataError):
            return None
        try:
            target.touch()
        except OSError:
            pass  # Valid bytes remain readable even on a read-only cache.
        return raw, kind

    def _guard(self, deadline):
        if self.stopped.is_set():
            raise MetadataError('CANCELLED')
        if time.monotonic() >= deadline:
            raise MetadataError('TIMEOUT')

    def report_failure(self, code):
        """One fixed reason per interval. Never record paths, tokens or exception text."""
        now = time.monotonic()
        with self.lock:
            if self._last_report.get(code, 0) > now:
                return
            self._last_report[code] = now + 30
        try:
            self.report(code)
        except (OSError, ValueError, RuntimeError):
            pass  # Diagnostics must not interrupt a local response.

    def get(self, path, deadline):
        if not ART.fullmatch(path):
            raise MetadataError('ORIGIN')
        self._guard(deadline)
        target = self._file(path)
        cached = self._cached(target)
        self._guard(deadline)
        if cached:
            return cached
        with self.lock:
            if self.failures.get(path, 0) > time.monotonic():
                raise MetadataError('IMAGE_COOLDOWN')
            wait = self.inflight.get(path)
            owner = wait is None
            if owner:
                wait = self.inflight[path] = _Flight()
                self.last_activity = time.monotonic()
        if not owner:
            while not wait.done.wait(.05):
                self._guard(deadline)
            self._guard(deadline)
            if wait.result is not None:
                return wait.result
            cached = self._cached(target)
            self._guard(deadline)
            if cached:
                return cached
            raise MetadataError('IMAGE_UNAVAILABLE')
        downloading = False
        phase = 'QUEUE'
        try:
            while not self.downloads.acquire(timeout=.05):
                self._guard(deadline)
            downloading = True
            self._guard(deadline)
            phase = 'FETCH'
            result = self.transport('https://image.tmdb.org' + path, deadline, self.stopped.is_set)
            self._guard(deadline)
            if result['status'] != 200:
                raise MetadataError('HTTP_' + str(result['status']))
            raw = result['body']
            if not isinstance(raw, bytes) or not 0 < len(raw) <= min(MAX_BYTES, self.max_bytes):
                raise MetadataError('LIMIT')
            kind = media_type(raw)
            phase = 'STORE'
            try:
                self._store(target, raw, deadline)
            except OSError:
                # Persistence is optional; do not turn a valid network image
                # into a 503 or poison its network failure cooldown.
                self.report('IMAGE_CACHE_IO')
            self._guard(deadline)
            with self.lock:
                self.failures.pop(path, None)
                wait.result = (raw, kind)
            return wait.result
        except (OSError, ValueError, RuntimeError) as error:
            stage = error.stage if isinstance(error, MetadataError) else 'IO'
            # A local queue or disk deadline says nothing about the origin.
            if phase == 'FETCH' and stage != 'CANCELLED':
                with self.lock:
                    if len(self.failures) >= 512:
                        self.failures.pop(next(iter(self.failures)))
                    self.failures[path] = time.monotonic() + 30
            if phase != 'FETCH' and stage == 'TIMEOUT':
                stage = phase + '_TIMEOUT'
            self.report_failure('IMAGE_' + stage)
            raise
        finally:
            if downloading:
                self.downloads.release()
            with self.lock:
                self.inflight.pop(path, None)
                self.last_activity = time.monotonic()
                wait.done.set()

    def _store(self, target, raw, deadline):
        temporary, acquired = None, False
        try:
            fd, temporary = tempfile.mkstemp(dir=str(self.root), prefix='.image-')
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            while not self.storage_lock.acquire(timeout=.05):
                self._guard(deadline)
            acquired = True
            self._guard(deadline)
            # Make room before publication: a failed eviction must not admit
            # another persistent file above quota. Only rebuildable art moves.
            self._prune(target, deadline, len(raw))
            self._guard(deadline)
            os.replace(temporary, target)
            temporary = None
        finally:
            if acquired:
                self.storage_lock.release()
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass  # Never delete unknown paths to compensate for IO failure.

    def _prune(self, preserve, deadline, incoming_bytes):
        files = []
        with os.scandir(self.root) as entries:
            for entry in entries:
                self._guard(deadline)
                item = Path(entry.path)
                if (item != preserve and CACHE_NAME.fullmatch(entry.name)
                        and entry.is_file(follow_symlinks=False)):
                    info = entry.stat(follow_symlinks=False)
                    files.append((info.st_mtime, item, info.st_size))
        total, count = incoming_bytes+sum(row[2] for row in files), len(files)+1
        for _, item, size in sorted(files):
            if total <= self.max_bytes and count <= self.max_files:
                break
            self._guard(deadline)
            item.unlink(missing_ok=True)
            total, count = total-size, count-1


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = os.name != 'nt'
    request_queue_size = 32

    def __init__(self, address, handler):
        self.slots = BoundedSemaphore(32)
        self._clients, self._clients_lock = set(), Lock()
        super().__init__(address, handler)

    def server_bind(self):
        if os.name == 'nt' and hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
    def process_request(self, request, address):
        if not self.slots.acquire(False):
            # Closing with unread request bytes can reset the socket before
            # Kodi sees the 503. Drain one small batch within the existing
            # 100 ms admission budget, never wait for a complete request.
            try:
                request.settimeout(.025)
                try:
                    request.recv(8192)
                except socket.timeout:
                    pass
                request.settimeout(.075)
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nRetry-After: 1\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n')
                request.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            finally:
                request.close()
            self.cache.report_failure('IMAGE_LISTENER_BUSY')
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def finish_request(self, request, address):
        # The worker owns a slot before this point. A delayed start after
        # shutdown must not enter the handler's blocking header read.
        with self._clients_lock:
            if self.cache.stopped.is_set():
                return
            self._clients.add(request)
        try:
            super().finish_request(request, address)
        finally:
            with self._clients_lock:
                self._clients.discard(request)

    def interrupt_clients(self):
        # Remove each socket before socketserver closes it. Holding the same
        # lock here prevents descriptor reuse during shutdown.
        with self._clients_lock:
            for client in self._clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The peer may have already disconnected.

    def handle_error(self, *args):
        pass


class _WindowsClient(io.RawIOBase):
    """WinSock may leave reads and writes asleep after local shutdown."""
    def __init__(self, client, stopped, timeout):
        self.client, self.stopped, self.timeout = client, stopped, timeout

    def readable(self):
        return True

    def writable(self):
        return True

    def _transfer(self, operation, buffer, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout()
            self.client.settimeout(min(.5, remaining))
            try:
                return operation(buffer)
            except socket.timeout:
                if self.stopped.is_set():
                    raise ConnectionAbortedError() from None

    def readinto(self, buffer):
        return self._transfer(self.client.recv_into, buffer, time.monotonic() + self.timeout)

    def write(self, data):
        # sendall cannot tell us how far it got on timeout. Resume from only
        # the bytes actually accepted, preserving one deadline for the write.
        pending = memoryview(data)
        deadline = time.monotonic() + self.timeout
        while pending:
            sent = self._transfer(self.client.send, pending, deadline)
            if not sent:
                raise ConnectionAbortedError()
            pending = pending[sent:]
        return len(data)


class _Handler(BaseHTTPRequestHandler):
    timeout = 12

    def log_message(self, *args):
        pass
    def setup(self):
        if os.name != 'nt':
            return super().setup()
        self.connection = self.request
        self.wfile = _WindowsClient(self.connection, self.server.cache.stopped, self.timeout)
        self.rfile = io.BufferedReader(self.wfile)
    def do_GET(self):
        self._respond(False)
    def do_HEAD(self):
        self._respond(True)
    def _respond(self, head):
        prefix = '/art/' + self.server.token + '/'
        if (self.headers.get('Host') != '127.0.0.1:' + str(self.server.server_port)
                or len(self.path) > 512 or not self.path.isascii()):
            self.send_error(403)
            return
        private = self.path.startswith('/emby-art/')
        if not private and not hmac.compare_digest(self.path[:len(prefix)], prefix):
            self.send_error(403)
            return
        try:
            if private:
                if self.server.private_art is None:
                    self.send_error(404)
                    return
                if not self.server.cache.downloads.acquire(False):
                    self.server.cache.report_failure('IMAGE_PRIVATE_BUSY')
                    return self._unavailable()
                try:
                    deadline = time.monotonic() + 8
                    self.server.cache._guard(deadline)
                    raw, kind = self.server.private_art(self.path, deadline)
                    self.server.cache._guard(deadline)
                finally:
                    self.server.cache.downloads.release()
            else:
                path = '/t/p/' + self.path[len(prefix):]
                raw, kind = self.server.cache.get(path, time.monotonic()+10)
        except (OSError, ValueError, RuntimeError) as error:
            if isinstance(error, MetadataError) and error.stage == 'CANCELLED':
                self.server.cache.report_failure('IMAGE_CANCELLED')
            elif private:
                self.server.cache.report_failure('IMAGE_PRIVATE_UNAVAILABLE')
            elif isinstance(error, MetadataError) and error.stage in ('IMAGE_COOLDOWN', 'IMAGE_UNAVAILABLE'):
                self.server.cache.report_failure(error.stage)
            return self._unavailable()
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'private, no-store' if private else 'private, max-age=86400')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        self.end_headers()
        if not head:
            self.wfile.write(raw)

    def _unavailable(self):
        self.send_response(503)
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Retry-After', '1')
        self.end_headers()


class ImageService:
    def __init__(self, root, report=lambda code:None, transport=fetch, *, private_art=None):
        self.root, self.stop = Path(root), Event()
        self.path = self.root / 'image-runtime.json'
        self.endpoint = self.root / 'image-endpoint.json'
        self.cache = ImageCache(self.root / 'images', self.stop, transport, report)
        if self.endpoint.is_symlink():
            raise ValueError('IMAGE_ENDPOINT_PATH')
        config = _configuration(self.endpoint) or _configuration(self.path)
        # Public read-only artwork keeps a stable endpoint across ordinary host
        # restarts; account/control capabilities still have separate lifetimes.
        try:
            self.server = _Server(('127.0.0.1', config['port'] if config else 0), _Handler)
        except OSError:
            self.server = _Server(('127.0.0.1', 0), _Handler)
            report('IMAGE_ENDPOINT_RELOCATED')
        self.server.token = config['token'] if config else secrets.token_hex(32)
        self.server.cache = self.cache
        self.server.private_art = private_art
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval':.5}, daemon=True)
        self.started = self.closed = self._published = False
        self._close_lock = Lock()
        with _services_lock:
            _services.add(self)
    def start(self):
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(dir=str(self.root), prefix='.image-runtime-')
            with os.fdopen(fd, 'w') as stream:
                json.dump(dict(port=self.server.server_port, token=self.server.token), stream)
                stream.flush()
                os.fsync(stream.fileno())
            self.thread.start()
            self.started = True
            with _registration_lock:
                os.replace(temporary, self.path)
                self._published = True
            fd, temporary = tempfile.mkstemp(dir=str(self.root), prefix='.image-endpoint-')
            with os.fdopen(fd, 'wb') as stream:
                stream.write(self.path.read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.endpoint)
        except BaseException:
            self.close()
            raise
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
    def close(self):
        with self._close_lock:
            if not self.closed:
                self._drain()

    def _drain(self):
        self.stop.set()
        self.server.interrupt_clients()
        if self.started:
            self.server.shutdown()
        # Withdraw while we still own the port. A restart can reuse both port
        # and token during a slow reader close, including a failed close retry.
        if self._published:
            with _registration_lock:
                if _configuration(self.path) == dict(port=self.server.server_port, token=self.server.token):
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                self._published = False
        self.server.server_close()
        if self.started:
            self.thread.join()
        close_reader = getattr(self.server.private_art, 'close', None)
        if close_reader:
            close_reader()
        self.closed = True
        with _services_lock:
            _services.discard(self)
