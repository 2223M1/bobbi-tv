"""Bounded stock-Kodi HTTP fanout, without an external Python interpreter.

Four OS-locked slots are shared across Kodi interpreters. DNS cannot be killed
portably: a late worker keeps its slot until its session actually closes. The
caller stops publishing at cancellation/deadline and never waits indefinitely
for that worker, so repeated searches cannot create unlimited DNS threads.
"""
import atexit
import copy
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import queue
import select
import socket
import sys
from threading import Event, Lock, Thread, local
import time
from urllib.parse import parse_qs, urlsplit
import weakref
import xml.etree.ElementTree as ET
import requests

WORKERS = 4
MAX_BATCH_BYTES = 16 * 1024 * 1024
JOIN_SECONDS = .2
INDEXER_TIMEOUT_BREAKER = 2
TEXT_PROBE_COOLDOWN = .25
_DUPLICATE_IO = object()
_LIVE_POOLS = weakref.WeakSet()
_LIVE_POOLS_LOCK = Lock()
_worker = local()


def _indexer_key(url):
    if not isinstance(url, str):
        return None
    parts = urlsplit(url).path.split('/')
    for idx, part in enumerate(parts):
        if part == 'indexers' and idx + 1 < len(parts) and parts[idx + 1]:
            return parts[idx + 1]
    return None


def _query_shape(url):
    """Compare search kinds and plain text aliases only within this batch."""
    try:
        fields = parse_qs(urlsplit(url).query, max_num_fields=64)
    except ValueError:
        return 'text', ''
    if 'imdbid' in fields or 'tmdbid' in fields:
        return 'id', ''
    for key in ('ep', 'season', 'year'):
        if key in fields:
            return key, ''
    terms = fields.get('q', ())
    return 'text', ' '.join(terms[0].casefold().split()) if len(terms) == 1 else ''


class _RequestIO:
    """Cancellation follows a single checkout, never a reusable session."""

    def __init__(self, deadline):
        self.deadline = deadline
        self._lock = Lock()
        self._stopped = False
        self._connection = self._sock = None
        self._duplicate = False

    def bind(self, connection, sock, *, fresh=False):
        with self._lock:
            self.check()
            if self._connection is connection:
                return
            # TLS takes the descriptor from its TCP socket while handshaking.
            # Keep a private shutdown handle across this handoff and across a
            # Connection: close response detaching the socket before body IO.
            # On a reused HTTPS tunnel the inner TLS transport wraps a socket.
            self._sock = sock.dup() if fresh else getattr(sock, 'socket', sock)
            self._duplicate = fresh
            self._connection = connection

    def check(self):
        if self._stopped or time.monotonic() >= self.deadline:
            raise requests.Timeout()

    def detach(self, connection=None):
        with self._lock:
            if connection is not None and connection is not self._connection:
                return
            owned = self._sock if self._duplicate else None
            self._duplicate = False
            self._connection = self._sock = None
        if owned is not None:
            try:
                owned.close()
            except OSError:
                pass

    def interrupt(self):
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            if isinstance(self._sock, socket.socket):
                try:
                    # Leave TLS objects and close() to the owning worker.
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
                except OSError:
                    pass


@lru_cache(maxsize=8)
def _interruptible_pool(pool):
    """Preserve urllib3's selected direct/proxy pool and TLS implementation."""
    class Connection(pool.ConnectionCls):
        def _new_conn(self):
            sock = super()._new_conn()
            try:
                if getattr(_worker, 'io', None) is not None:
                    _worker.io.bind(self, sock, fresh=True)
                return sock
            except BaseException:
                sock.close()
                raise

        def request(self, *args, **kwargs):
            # A keep-alive checkout skips _new_conn altogether.
            self._large_write = False
            if self.sock is not None and getattr(_worker, 'io', None) is not None:
                _worker.io.bind(self, self.sock)
            return super().request(*args, **kwargs)

        def send(self, data):
            # Winsock shutdown can wait behind queued writes. For large
            # requests check between bounded writes and preserve partial sends.
            io = getattr(_worker, 'io', None)
            if io is None or not isinstance(data, bytes) or len(data) <= 16384:
                return super().send(data)
            self._large_write = True
            if self.sock is None:
                self.connect()
            timeout = self.sock.gettimeout()
            try:
                self.sock.settimeout(min(.05, timeout or .05))
                view = memoryview(data)
                while view:
                    io.check()
                    try:
                        sent = self.sock.send(view[:16384])
                    except socket.timeout:
                        continue
                    if not sent:
                        raise requests.ConnectionError()
                    view = view[sent:]
            finally:
                self.sock.settimeout(timeout)

        def getresponse(self):
            # Winsock may already have accepted all bytes locally while the
            # peer is still blocking the send queue. In that case shutdown
            # cannot wake a subsequent recv until the queue drains.
            if sys.platform == 'win32' and self._large_write and self.sock is not None:
                pending = getattr(self.sock, 'pending', None)
                while not (pending and pending()):
                    _worker.io.check()
                    if select.select([self.sock], [], [], .025)[0]:
                        break
            return super().getresponse()

    class Pool(pool):
        ConnectionCls = Connection

        def _put_conn(self, conn):
            if conn is not None and getattr(_worker, 'io', None) is not None:
                _worker.io.detach(conn)
            return super()._put_conn(conn)

    return Pool


class _WorkerAdapter(requests.adapters.HTTPAdapter):
    @staticmethod
    def _watch(manager):
        # Never mutate urllib3's global scheme map or the caller's adapters.
        manager.pool_classes_by_scheme = {
            scheme: _interruptible_pool(pool) for scheme, pool in manager.pool_classes_by_scheme.items()}

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._watch(self.poolmanager)

    def proxy_manager_for(self, proxy, **kwargs):
        fresh = proxy not in self.proxy_manager
        manager = super().proxy_manager_for(proxy, **kwargs)
        if fresh:
            self._watch(manager)
        return manager


class _BatchSessionPool:
    """Bounded per-batch HTTP Keep-Alive pool, closed cleanly on batch exit/shutdown."""
    def __init__(self, template, maxsize=WORKERS):
        self._template = template
        self._is_requests = isinstance(template, requests.Session)
        self._idle = queue.LifoQueue(maxsize=maxsize)
        self._closed = False
        self._lock = Lock()
        with _LIVE_POOLS_LOCK:
            _LIVE_POOLS.add(self)

    def acquire(self):
        try:
            cached = self._idle.get_nowait()
        except queue.Empty:
            return _session(self._template)
        if self._is_requests and isinstance(cached, requests.Session):
            cached.cookies = self._template.cookies.copy()
        return cached, True

    def release(self, session, *, reusable=True):
        if session is None:
            return
        close_now = not (reusable and self._is_requests and isinstance(session, requests.Session))
        if not close_now:
            with self._lock:
                if self._closed:
                    close_now = True
                else:
                    try:
                        self._idle.put_nowait(session)
                    except queue.Full:
                        close_now = True
        if close_now:
            try:
                session.close()
            except Exception:
                pass

    def close(self):
        with self._lock:
            self._closed = True
        while True:
            try:
                item = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                item.close()
            except Exception:
                pass


def _close_all_pools():
    with _LIVE_POOLS_LOCK:
        pools = tuple(_LIVE_POOLS)
    for pool in pools:
        try:
            pool.close()
        except Exception:
            pass


if not getattr(sys.modules.get('lib.boot_gate'), 'plugin_cleanup', False):
    atexit.register(_close_all_pools)


def _request_key(session, url):
    """Only a digest crosses interpreters; never persist URLs or credentials."""
    try:
        context = {name: getattr(session, name, None) for name in
                   ('headers', 'params', 'proxies', 'auth', 'verify', 'cert', 'trust_env')}
        context['headers'] = dict(context['headers'] or {})
        cookies = getattr(session, 'cookies', ()) or ()
        context['cookies'] = (cookies if isinstance(cookies, dict) else
            sorted((cookie.domain, cookie.path, cookie.name, cookie.value) for cookie in cookies))
        value = json.dumps([url, context], sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    except (ValueError, TypeError, AttributeError):
        # Custom authentication objects cannot be proved equivalent. Do not
        # coalesce them or serialize their repr/implementation details.
        return None
    return sha256(value.encode()).hexdigest()


def _slot(request_key=None, *, directory, current=lambda: True):
    from bobbi_core.search_admission import try_acquire
    if current() is not True:
        raise ValueError('PROFILE_CHANGED')
    base = Path(directory)
    dispatch = try_acquire(base / 'dispatch')
    if dispatch is None:
        return None
    available = []
    chosen = None
    try:
        duplicate = False
        for index in range(WORKERS):
            directory = base / str(index)
            lease = try_acquire(directory)
            if lease is not None:
                available.append((directory, lease))
            elif request_key:
                # A crashed worker releases its OS lock. A stale marker on a
                # free slot is ignored, so no TTL or cleanup daemon is needed.
                try:
                    duplicate |= (directory / 'request').read_text(encoding='ascii') == request_key
                except (OSError, UnicodeError):
                    pass  # Older workers still retain their ordinary IO slot.
        if duplicate:
            return _DUPLICATE_IO
        if not available:
            return None
        directory, chosen = available.pop(0)
        try:
            if current() is not True:
                raise ValueError('PROFILE_CHANGED')
            (directory / 'request').write_text(request_key or '', encoding='ascii')
        except BaseException:
            chosen.release()
            raise
        return chosen
    finally:
        for _, lease in available:
            lease.release()
        dispatch.release()


def _session(template):
    # requests.Session mutates its cookie jar. Never share or close the
    # provider's mutable session/adapters from worker threads.
    if not isinstance(template, requests.Session):
        return template, False  # Explicit injected transports used by tests.
    result = requests.Session()
    result.mount('http://', _WorkerAdapter())
    result.mount('https://', _WorkerAdapter())
    for name in ('headers', 'params', 'proxies', 'hooks'):
        setattr(result, name, copy.deepcopy(getattr(template, name)))
    result.cookies = template.cookies.copy()
    for name in ('auth', 'verify', 'cert', 'trust_env', 'max_redirects'):
        setattr(result, name, getattr(template, name))
    return result, True


def _parse(body, mode, response):
    if mode == 'json':
        json.loads(body)
        return
    if b'<!DOCTYPE' in body.upper() or b'<!ENTITY' in body.upper():
        raise ValueError('xml_declaration')
    root = ET.fromstring(body)
    if mode == 'inventory':
        if root.tag != 'indexers':
            raise ValueError('inventory_structure')
        return
    if (root.tag != 'rss' or len(root.findall('channel')) != 1
            or any(node.tag.rsplit('}', 1)[-1] == 'error' for node in root.iter())):
        raise ValueError('rss_structure')
    from lib.utils.parsers import xmltodict
    items = (xmltodict.parse(body)['rss']['channel'] or {}).get('item') or []
    items = items if isinstance(items, list) else [items]
    if len(items) > 2000 or len(items) != len(root.findall('channel/item')):
        raise ValueError('rss_items')
    response._am6b_items = items
    response._am6b_parse_failed = False


def _error_reason(response, stopped, request_end):
    """Static classifications only; never copy the upstream error text to logs."""
    if response.status_code in (401, 403):
        return 'http_access_denied'
    if response.status_code == 429:
        return 'http_rate_limited'
    declared = response.headers.get('Content-Length', '')
    if response.status_code != 400 or not declared.isdigit() or not 0 < int(declared) <= 8192:
        return 'http_error'
    try:
        body = bytearray()
        for chunk in response.iter_content(8192):
            if stopped() or time.monotonic() >= request_end or len(body) + len(chunk) > 8192:
                return 'http_error'
            body.extend(chunk)
        if len(body) != int(declared) or b'<!' in body:
            return 'http_error'
        node = ET.fromstring(body)
        if node.tag != 'error':
            return 'http_error'
        if node.get('code') in ('200', '201', '202', '203'):
            return 'indexer_parameters'
        text = node.get('description', '').casefold()
        if 'challenge detected' in text or 'captcha' in text:
            return 'indexer_challenge'
        if 'connection refused' in text or 'name or service not known' in text:
            return 'indexer_upstream_connect'
        if 'timed out' in text or 'timeout' in text:
            return 'indexer_upstream_timeout'
        return 'indexer_error'
    except (requests.RequestException, ValueError, ET.ParseError, TypeError):
        return 'http_error'


def _connection_refused(error):
    # requests wraps urllib3's socket exception. Never infer a refusal from
    # message text or from a proxy/TLS failure.
    if type(error) is not requests.ConnectionError:
        return False
    for _ in range(5):
        error = error.__cause__ or error.__context__
        if error is None:
            break
        if isinstance(error, ConnectionRefusedError):
            return True
    return False


def iter_events(session, urls, deadline, cancelled, mode, limit, request_timeout=2.0, *,
                slot_factory=None, local_jackett=False):
    if mode not in ('rss', 'json', 'inventory') or not 0 < limit <= 4 * 1024 * 1024 or len(urls) > 256:
        raise ValueError('Invalid bounded HTTP batch')
    if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ValueError('Invalid bounded HTTP deadline')
    if request_timeout is not None and (type(request_timeout) not in (int, float)
            or not math.isfinite(request_timeout) or not 0 < request_timeout <= 8):
        raise ValueError('Invalid bounded HTTP timeout')
    if urls and not callable(slot_factory):
        raise ValueError('HTTP_ADMISSION_REQUIRED')
    events, stop, byte_lock = queue.Queue(), Event(), Lock()
    used, active, threads = [0], {}, []
    pending = list(range(len(urls)))
    request_keys = [_request_key(session, url) for url in urls]
    indexers = [_indexer_key(url) for url in urls]
    round_size = len(set(indexers))
    timeouts, probes = {}, {}
    refused = 0
    pool = _BatchSessionPool(session, maxsize=WORKERS)

    def stopped():
        return stop.is_set() or cancelled() or time.monotonic() >= deadline

    def fetch(ordinal, url, lease, attempt):
        local, owned = None, False
        reusable = False
        request_end = attempt.deadline
        event = ordinal, 'failed', 'request_or_parse_failed', None
        try:
            if stopped():
                event = ordinal, 'skipped', 'caller_cancelled', None
                return
            events.put((ordinal, 'started', 'request_start', None))
            local, owned = pool.acquire()
            _worker.io = attempt
            attempt.check()
            timeout = max(.01, request_end - time.monotonic())
            with local.get(url, timeout=(min(timeout, 2), timeout), stream=True,
                           allow_redirects=False, headers={'Accept-Encoding': 'identity'}) as response:
                if response.status_code != 200:
                    event = ordinal, 'failed', _error_reason(response, stopped, request_end), response
                    attempt.check()
                    return
                declared = response.headers.get('Content-Length')
                if declared and (not declared.isdigit() or int(declared) > limit):
                    raise ValueError('oversize')
                body = bytearray()
                for chunk in response.iter_content(16384):
                    if stopped() or time.monotonic() >= request_end:
                        break
                    if len(body) + len(chunk) > limit:
                        raise ValueError('oversize')
                    with byte_lock:
                        if used[0] + len(chunk) > MAX_BATCH_BYTES:
                            raise ValueError('batch_size')
                        used[0] += len(chunk)
                    body.extend(chunk)
                if stopped():
                    return  # The batch owner records cancellation or its shared deadline.
                if time.monotonic() >= request_end:
                    event = ordinal, 'timed_out', 'request_timeout', None
                    return
                if declared and response.headers.get('Content-Encoding', 'identity') == 'identity' and len(body) != int(declared):
                    raise ValueError('short_read')
                reusable = True
                response._content = bytes(body)
                response._content_consumed = True
                _parse(body, mode, response)
                if not stopped():
                    event = ordinal, 'succeeded', 'http_ok', response
        except requests.RequestException as error:
            # requests wraps timeouts during iter_content as ConnectionError.
            if isinstance(error, requests.Timeout) or time.monotonic() >= request_end:
                event = ordinal, 'timed_out', 'request_timeout', None
            elif local_jackett and _connection_refused(error):
                event = ordinal, 'failed', 'local_connection_refused', None
        except (ValueError, ET.ParseError, KeyError, TypeError):
            pass
        except Exception as error:
            event = ordinal, 'failed', 'worker_' + type(error).__name__, None
        finally:
            try:
                attempt.detach()
                _worker.io = None
                if owned:
                    pool.release(local, reusable=reusable and not stop.is_set())
            except Exception:
                # Cleanup failure must not print an uncontrolled exception
                # from a daemon thread or prevent releasing its admission.
                pass
            finally:
                # A DNS/socket/close stall retains this cross-interpreter slot.
                lease.release()
                events.put(event)

    def recovery_probe(idx, failed):
        # Prefer a different query kind. Some RSS stations support only q:
        # allow one distinct planned alias after cooling off, without holding
        # an IO slot or adding work beyond the original deadline.
        kinds = {kind for kind, _ in failed}
        texts = {text for _, text in failed}
        allow_alias = mode == 'rss' and kinds == {'text'} and '' not in texts
        alias = None
        for i in pending:
            if indexers[i] != idx:
                continue
            kind, text = _query_shape(urls[i])
            if kind not in kinds:
                return i, 0
            if allow_alias and alias is None and text and text not in texts:
                alias = i
        if alias is not None:
            ready = time.monotonic() + min(TEXT_PROBE_COOLDOWN, (request_timeout or 4.0) / 4)
            if ready < deadline:
                return alias, ready
        return None, 0

    def completed(ordinal, state, reason, _response):
        # Only the dispatcher mutates station state. A finished worker still
        # counts as outstanding until we consume its terminal event.
        nonlocal refused
        if reason == 'local_connection_refused':
            refused += 1
        idx = indexers[ordinal]
        if idx is None:
            return
        if state == 'succeeded':
            timeouts.pop(idx, None)
            probes.pop(idx, None)
        elif idx in probes:
            probes[idx] = None, 0  # Recovery failed. No further probe this outage.
        elif state == 'timed_out' and reason == 'request_timeout':
            failed = timeouts.setdefault(idx, [])
            failed.append(_query_shape(urls[ordinal]))
            if len(failed) >= INDEXER_TIMEOUT_BREAKER:
                # Keep other queries pending until the probe has a verdict.
                # Never add a URL, reissue an attempt or extend the deadline.
                probes[idx] = recovery_probe(idx, failed)

    def refill():
        if not pending or len(active) >= WORKERS:
            return
        # A local Jackett refusal affects every station sharing this listener.
        # Let active siblings contradict it before skipping the queued requests.
        if refused and refused + len(active) == len(threads):
            if not active:
                for ordinal in pending:
                    events.put((ordinal, 'skipped', 'local_service_unavailable', None))
                pending.clear()
            return
        busy = Counter(indexers[i] for i in active)

        def priority(i):
            # With one available slot, defer a slow station by at most one
            # provider round. Healthy siblings and recovery both get a turn.
            idx = indexers[i]
            return busy[idx], i + (round_size if idx in timeouts else 0)

        for ordinal in sorted(pending, key=priority):
            idx = indexers[ordinal]
            if idx in probes:
                probe, ready = probes[idx]
                if probe is None:
                    pending.remove(ordinal)
                    events.put((ordinal, 'skipped', 'indexer_circuit_open', None))
                if ordinal != probe or time.monotonic() < ready:
                    continue
            elif idx is not None and busy[idx] + len(timeouts.get(idx, ())) >= INDEXER_TIMEOUT_BREAKER:
                continue  # Bound speculative work even before the first timeout.
            # A cancellation check can walk Kodi profile paths. Only poll
            # again for work that is actually eligible for admission.
            if len(active) >= WORKERS or stopped():
                break
            lease = slot_factory(request_keys[ordinal])
            if lease is _DUPLICATE_IO:
                # An abandoned duplicate must not hold up different queries.
                # It stays queued without occupying another worker/IO slot.
                continue
            if lease is None:
                break  # Global capacity/dispatch contention, not a URL gap.
            pending.remove(ordinal)
            try:
                if stopped():
                    lease.release()
                    break
                attempt = _RequestIO(min(deadline, time.monotonic() + (request_timeout or 4.0)))
                thread = Thread(target=fetch, args=(ordinal, urls[ordinal], lease, attempt),
                                name='BobbiHTTP', daemon=True)
                active[ordinal] = attempt
                busy[idx] += 1
                thread.start()
                threads.append(thread)
            except BaseException:
                active.pop(ordinal, None)
                lease.release()
                raise

    try:
        while not stopped():
            now = time.monotonic()
            for attempt in active.values():
                if now >= attempt.deadline:
                    attempt.interrupt()
            refill()
            if not active and events.empty():
                if not pending:
                    return
                stop.wait(min(.025, max(.001, deadline - time.monotonic())))
                continue
            try:
                event = events.get(timeout=min(.025, max(.001, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if stopped():
                return
            refill_error = None
            if event[1] != 'started':
                active.pop(event[0], None)
                completed(*event)
                try:
                    # Parsing/filtering happens while this generator is
                    # suspended. Reuse the freed IO slot before yielding,
                    # under the same global admission/deadline/cancel bounds.
                    refill()
                except Exception as error:
                    refill_error = error
            if stopped():
                return
            yield event
            if refill_error is not None:
                # A failed replacement cannot swallow the response we already
                # completed; the caller gets it before the transport failure.
                raise refill_error
    finally:
        stop.set()
        for attempt in active.values():
            attempt.interrupt()
        end = time.monotonic() + JOIN_SECONDS
        for thread in threads:
            thread.join(max(0, end - time.monotonic()))
        pool.close()
