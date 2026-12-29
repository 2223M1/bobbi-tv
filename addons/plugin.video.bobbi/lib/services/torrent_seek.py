"""Hold a cold seek before Kodi starts its timed demux read. Never relay the movie."""
from http.client import HTTPException, parse_headers
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import re
from select import select
import socket
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic

from bobbi_platform.kodi import seek_url, torrent_input


# An arbitrary byte position can be at the last byte of a torrent piece.
# Check the bytes after it as well. Overall swarm speed cannot prove continuity.
SEEK_BYTES = 2 * 1024 * 1024
# A cold backend can return 206 before it has ANY data. After the first
# body bytes, protect the remaining gap (e.g. a missing second piece) before
# starting VideoPlayer's timed demux read. Both limits run from request start.
FIRST_BYTE_WAIT = 16
MAX_WAIT = 45
MAX_HEADERS = 65536


def _matching_range(head, start, end, size):
    status, _, fields = head.partition(b'\r\n')
    match = re.fullmatch(rb'HTTP/1\.[01] ([0-9]{3})(?: .*)?', status)
    if not match:
        raise HTTPException('Invalid upstream status')
    code = int(match[1])
    if code in (408, 429, 500, 502, 503, 504):
        return False  # Transient upstream failure. Do not follow a Location.
    headers = parse_headers(BytesIO(fields))
    if (code != 206 or headers.defects or 'Transfer-Encoding' in headers
            or headers.get('Content-Encoding', 'identity').lower() != 'identity'
            or headers.get_all('Content-Length') != [str(end - start + 1)]
            or headers.get_all('Content-Range') != [f'bytes {start}-{end}/{size}']):
        raise HTTPException('Invalid seek range')
    return True


class _Redirect(BaseHTTPRequestHandler):
    timeout = .5

    def log_message(self, *args):
        pass  # The path contains the torrent identity.

    def do_HEAD(self):
        self.serve(metadata=True)

    def do_GET(self):
        self.serve(metadata=False)

    def serve(self, metadata):
        gate = self.server
        if (self.path != gate.path or self.headers.get_all('Host') != [gate.host]
                or not gate.current()):
            self.send_error(404)
            return
        if metadata:
            self.send_response(200)
            self.send_header('Content-Length', str(gate.size))
            self.send_header('Accept-Ranges', 'bytes')
            self.end_headers()
            return
        ranges = self.headers.get_all('Range', [])
        # VideoPlayer closes its Range on Stop, then Kodi probes the URL again
        # without a Range. Never restart a full transfer during that cleanup.
        # FFmpeg seeks to the start with an explicit bytes=0-.
        if not ranges and gate.row['state'] == 'playing':
            self.send_response(204)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return
        if len(ranges) > 1:
            self.send_error(416)
            return
        requested = ranges[0] if ranges else 'bytes=0-'
        match = re.fullmatch(r'bytes=([0-9]{1,16})-([0-9]{0,16})', requested)
        if not match or int(match[1]) >= gate.size:
            self.send_error(416)
            return
        start = int(match[1])
        end = min(gate.size - 1, int(match[2]) if match[2] else gate.size - 1)
        if end < start:
            self.send_error(416)
            return
        # Leave opening, container probes and the initial resume entirely to Kodi.
        # Reserve HTTP capacity for Stop probes and seeks to zero. When both
        # probes are busy, let Kodi try this exact origin once without queuing.
        if start and gate.row['state'] == 'playing' and gate.probes.acquire(False):
            try:
                if self.wait_for_range(start, min(end, start + SEEK_BYTES - 1)) == 'cancelled':
                    return
            except (HTTPException, OSError):
                if gate.current():
                    self.send_error(502)
                return
            finally:
                gate.probes.release()
        if gate.current():
            # Temporary redirects let FFmpeg return here for its next Range.
            self.send_response(307)
            self.send_header('Location', gate.origin)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()

    def wait_for_range(self, start, end):
        """Return ready for a complete range, native for a last attempt, or cancelled."""
        # A 206 alone doesn't prove the body is ready. Stop or another seek
        # closes the client socket even when the upstream has sent no headers.
        gate = self.server
        started = monotonic()
        deadline = started + min(FIRST_BYTE_WAIT, MAX_WAIT)
        request = (f'GET {gate.path} HTTP/1.1\r\nHost: {gate.backend}\r\n'
                   f'Range: bytes={start}-{end}\r\nConnection: close\r\n\r\n')
        head = bytearray()
        remaining = end - start + 1
        try:
            with socket.create_connection(('127.0.0.1', gate.port), timeout=1) as upstream:
                with gate.lock:
                    if not gate.current():
                        return 'cancelled'
                    gate.peers[self.connection] = upstream
                upstream.sendall(request.encode('ascii'))
                while gate.current():
                    left = deadline - monotonic()
                    if left <= 0:
                        return 'native'
                    ready, _, _ = select([self.connection, upstream], [], [], min(.2, left))
                    if self.connection in ready:
                        return 'cancelled'
                    if upstream not in ready:
                        continue
                    # Count body bytes even when the headers and first piece
                    # arrive together. A buffered HTTPResponse can hide them
                    # from select until the next piece arrives.
                    chunk = upstream.recv(min(65536, remaining) if head is None else 65536)
                    if not chunk:
                        if head == b'':
                            return 'native'  # Disconnected before any HTTP response.
                        raise HTTPException('Incomplete seek range')
                    if head is not None:
                        head.extend(chunk)
                        split = head.find(b'\r\n\r\n')
                        if split > MAX_HEADERS or (split < 0 and len(head) > MAX_HEADERS):
                            raise HTTPException('Oversized upstream headers')
                        if split < 0:
                            continue
                        if not _matching_range(head[:split], start, end, gate.size):
                            return 'native'
                        chunk, head = head[split + 4:], None
                    if chunk:
                        deadline = started + MAX_WAIT
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise HTTPException('Oversized seek range')
                        if not remaining:
                            return 'ready'
        except OSError:
            if head == b'':
                return 'native'  # No response yet. A reset during a body is a short read.
            raise
        return 'cancelled'


class SeekGate(ThreadingMixIn, HTTPServer):
    """One bounded, loopback-only redirector per registered selection."""
    allow_reuse_address = False
    daemon_threads = False
    block_on_close = True
    timeout = .2
    max_connections = 4

    def __init__(self, row, parts):
        self.row = row
        self.stopped = False
        self.lock = Lock()
        self.peers = {}
        self.probes = BoundedSemaphore(2)
        self.origin = parts.geturl()
        self.backend, self.port = parts.netloc, parts.port
        self.path = parts.path + '?' + parts.query
        self.size = row['data']['_torrent']['file']['length']
        super().__init__(('127.0.0.1', 0), _Redirect)
        self.host = f'127.0.0.1:{self.server_port}'
        self.worker = Thread(target=self.run, name='bobbi-bt-seek')

    def current(self):
        return (not self.stopped and not self.row['cancel'].is_set()
                and self.row['state'] in ('submitted', 'playing'))

    def process_request(self, request, client_address):
        with self.lock:
            if not self.current() or len(self.peers) >= self.max_connections:
                request.close()
                return
            self.peers[request] = None
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.lock:
                self.peers.pop(request, None)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.peers.pop(request, None)

    def stop(self):
        # Revoke the listener as well as accepted peers. Otherwise a late
        # HEAD can sit in the accept queue while Kodi drains the old player.
        # The worker still owns server_close and joins its request threads.
        with self.lock:
            self.stopped = True
            peers = [self.socket, *self.peers, *self.peers.values()]
        for peer in peers:
            if peer is not None:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def run(self):
        with self:
            try:
                while self.current():
                    self.handle_request()
            finally:
                self.stop()  # Interrupt all peers before server_close joins their threads.

    def handle_error(self, *args):
        pass  # Client cancellation is normal. Never print media URLs.

    @classmethod
    def attach(cls, row, receipt):
        data = row['data']
        if data.get('resolved_backend') != 'local_torrserver' or data.get('prepared_resource_id'):
            return None
        parts = torrent_input(data['url'], data.get('_torrent'))
        if not parts or parts.netloc != f'127.0.0.1:{parts.port}':
            return None
        try:
            gate = cls(row, parts)
        except OSError:
            return None
        try:
            url = seek_url(data['url'], gate.server_port)
            gate.worker.start()
        except (RuntimeError, ValueError):
            gate.server_close()
            return None
        row['torrent_origin'], data['url'] = data['url'], url
        receipt['seek_port'] = gate.server_port
        return gate
