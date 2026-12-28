import importlib.util
from contextlib import contextmanager
from pathlib import Path
import socket
import time
from types import SimpleNamespace
from threading import BoundedSemaphore, Event, Thread
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('portable_http_test',
    ROOT / 'addons/plugin.video.bobbi/lib/clients/portable_http.py')
http = importlib.util.module_from_spec(spec)
spec.loader.exec_module(http)


@pytest.fixture(autouse=True)
def bounded_test_slots(monkeypatch):
    slots = BoundedSemaphore(4)
    monkeypatch.setattr(http, '_slot', lambda key=None: SimpleNamespace(release=slots.release)
                        if slots.acquire(blocking=False) else None)


class Response:
    status_code = 200
    headers = {}
    def __init__(self, parts):
        self.parts = parts
        self.closed = False
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.closed = True
    def iter_content(self, size):
        yield from self.parts


def run(response, cancel=lambda: False, limit=1024):
    session = SimpleNamespace(get=lambda *a, **k: response)
    return list(http.iter_events(session, ['https://example.invalid'], time.monotonic() + 2,
        cancel, 'json', limit, slot_factory=http._slot))


def test_completed_json_is_owned_and_response_closed():
    response = Response([b'{"ok":', b'true}'])
    events = run(response)
    assert [e[1] for e in events] == ['started', 'succeeded']
    assert events[-1][3]._content == b'{"ok":true}' and response.closed


def test_cancel_never_emits_success():
    state = [False]
    class Slow(Response):
        def iter_content(self, size):
            yield b'{}'
            state[0] = True
    response = Slow([])
    assert not any(row[1] == 'succeeded' for row in run(response, lambda: state[0]))
    assert response.closed


def test_oversize_and_invalid_json_not_complete():
    for parts in ([b'x' * 2048], [b'{broken']):
        response = Response(parts)
        assert run(response)[-1][1] == 'failed'
        assert response.closed


def test_error_status_is_not_a_search_result():
    response = Response([b'{}'])
    response.status_code = 429
    assert run(response)[-1][1] == 'failed'
    assert response.closed


def test_next_query_uses_released_slot_while_caller_processes_previous_response():
    release, next_started = Event(), Event()
    def get(url, **options):
        ordinal = int(url.rsplit('/', 1)[1])
        if ordinal == 4:
            next_started.set()
        if ordinal != 0:
            assert release.wait(2)
        return Response([b'{}'])
    events = http.iter_events(SimpleNamespace(get=get),
        ['https://example.invalid/'+str(n) for n in range(5)],
        time.monotonic()+3, lambda: False, 'json', 1024, slot_factory=http._slot)
    try:
        first = next(row for row in events if row[1] == 'succeeded')
        assert first[0] == 0
        # The consumer is busy transforming the first result: it does not
        # request another iterator event. IO should already reuse its slot.
        assert next_started.wait(.3)
    finally:
        release.set()
        events.close()


@pytest.mark.parametrize('failure_stage', ['constructor', 'start'])
def test_replacement_start_failure_does_not_hide_completed_response(monkeypatch, failure_stage):
    release = Event()
    original = http.Thread
    admission = http._slot
    counts = {'acquired': 0, 'released': 0}
    def slot(key=None):
        lease = admission()
        if lease is None:
            return None
        counts['acquired'] += 1
        def relinquish():
            counts['released'] += 1
            lease.release()
        return SimpleNamespace(release=relinquish)
    monkeypatch.setattr(http, '_slot', slot)
    class Thread(original):
        def __init__(self, **kwargs):
            if failure_stage == 'constructor' and kwargs['args'][0] == 4:
                raise RuntimeError('replacement unavailable')
            super().__init__(**kwargs)
        def start(self):
            if failure_stage == 'start' and self._args[0] == 4:
                raise RuntimeError('replacement unavailable')
            return super().start()
    monkeypatch.setattr(http, 'Thread', Thread)
    def get(url, **options):
        if not url.endswith('/0'):
            assert release.wait(2)
        return Response([b'{}'])
    events = http.iter_events(SimpleNamespace(get=get),
        ['https://example.invalid/'+str(n) for n in range(5)],
        time.monotonic()+3, lambda: False, 'json', 1024, slot_factory=http._slot)
    try:
        first = next(row for row in events if row[1] == 'succeeded')
        assert first[0] == 0 and first[3]._content == b'{}'
        release.set()
        with pytest.raises(RuntimeError, match='replacement unavailable'):
            next(events)
    finally:
        release.set()
        events.close()
    assert counts['acquired'] == counts['released'] == 5


@pytest.mark.parametrize('expiry', [False, True])
def test_stop_during_refill_does_not_publish_older_success(monkeypatch, expiry):
    release, cancelled = Event(), Event()
    counts = {'acquired': 0, 'released': 0, 'attempted': 0}
    now = [0.0]
    monkeypatch.setattr(http, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    def relinquish():
        counts['released'] += 1
    def slot(key=None):
        counts['attempted'] += 1
        if counts['attempted'] == 5:
            now[0] = 10.0 if expiry else 0.0
            if not expiry:
                cancelled.set()
            release.set()
            return None
        counts['acquired'] += 1
        return SimpleNamespace(release=relinquish)
    monkeypatch.setattr(http, '_slot', slot)
    def get(url, **options):
        if not url.endswith('/0'):
            assert release.wait(2)
        return Response([b'{}'])
    rows = list(http.iter_events(SimpleNamespace(get=get),
        ['https://example.invalid/'+str(n) for n in range(5)],
        10.0, cancelled.is_set, 'json', 1024, slot_factory=http._slot))
    assert not any(row[1] == 'succeeded' for row in rows)
    assert counts['acquired'] == counts['released'] == 4


def test_thread_constructor_failure_releases_admission(monkeypatch):
    released = []
    monkeypatch.setattr(http, '_slot', lambda key=None: SimpleNamespace(release=lambda: released.append(True)))
    def fail(**options):
        raise RuntimeError('constructor unavailable')
    monkeypatch.setattr(http, 'Thread', fail)
    with pytest.raises(RuntimeError, match='constructor unavailable'):
        run(Response([b'{}']))
    assert released == [True]


@contextmanager
def blocked_peer(phase):
    """Local peer with no DNS, external traffic, TLS keys or upstream responses."""
    entered, disconnected, release = Event(), Event(), Event()
    with socket.socket() as listener:
        if phase == 'write':
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(3)

        def serve():
            try:
                with listener.accept()[0] as conn:
                    conn.settimeout(3)
                    data = conn.recv(4096)
                    if phase not in ('write', 'tls'):
                        while data and b'\r\n\r\n' not in data:
                            more = conn.recv(4096)
                            if not more:
                                return
                            data += more
                    if phase in ('body', 'drip'):
                        conn.sendall(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 1024\r\n\r\n{')
                    entered.set()
                    if phase == 'drip':
                        while not release.wait(.02):
                            conn.sendall(b' ')
                    elif phase == 'write':
                        release.wait(3)
                    else:
                        while conn.recv(4096):
                            pass
                    disconnected.set()
            except ConnectionError:
                disconnected.set()

        server = Thread(target=serve, daemon=True)
        server.start()
        scheme = 'https' if phase == 'tls' else 'http'
        try:
            yield f'{scheme}://127.0.0.1:{listener.getsockname()[1]}/', entered, disconnected
        finally:
            release.set()
            server.join(4)
            assert not server.is_alive()


@pytest.mark.parametrize('phase', ['headers', 'body', 'write', 'queued', 'tls', 'proxy'])
def test_cancel_interrupts_real_io_before_releasing_worker(phase, monkeypatch):
    cancel, released, queued = Event(), Event(), Event()
    with blocked_peer('write' if phase == 'queued' else phase) as (url, entered, disconnected), requests.Session() as template:
        template.trust_env = False
        if phase == 'proxy':
            template.proxies['http'] = url
            url = 'http://127.0.0.1:1/fixture'
        if phase == 'write':
            template.headers['X-Padding'] = 'x' * (4 * 1024 * 1024)
        if phase == 'queued':
            # Force the send to fit in the local buffer while the peer is
            # still blocked. Cancellation must also cover this transition.
            from urllib3.connectionpool import HTTPConnectionPool
            cls = http._interruptible_pool(HTTPConnectionPool).ConnectionCls
            connect, read = cls._new_conn, cls.getresponse

            def buffered(conn):
                sock = connect(conn)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
                return sock

            def getresponse(conn):
                queued.set()
                return read(conn)

            monkeypatch.setattr(cls, '_new_conn', buffered)
            monkeypatch.setattr(cls, 'getresponse', getresponse)
            template.headers['X-Padding'] = 'x' * (128 * 1024)
        events = http.iter_events(template, [url], time.monotonic() + 6, cancel.is_set,
            'json', 2048, request_timeout=2, slot_factory=lambda key: SimpleNamespace(release=released.set))
        try:
            assert next(events)[1] == 'started' and entered.wait(2)
            if phase == 'queued':
                assert queued.wait(1)
            cancel.set()
            assert list(events) == []
            assert released.wait(.35)  # A short join alone cannot satisfy this assertion.
            if phase not in ('write', 'queued'):
                assert disconnected.wait(.35)
        finally:
            events.close()


def test_drip_cannot_keep_reading_past_request_deadline():
    with blocked_peer('drip') as (url, entered, disconnected), requests.Session() as template:
        template.trust_env = False
        start = time.monotonic()
        rows = list(http.iter_events(template, [url], start + 2, lambda: False, 'json', 2048,
            request_timeout=.15, slot_factory=http._slot))
        assert entered.is_set() and time.monotonic() - start < .9
        assert rows[-1][1:3] == ('timed_out', 'request_timeout')
        assert disconnected.wait(.35)


@pytest.mark.parametrize('secure', [False, True])
def test_old_signal_cannot_interrupt_a_reused_connection(tmp_path, monkeypatch, secure):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import ssl

    ports, attempts, payloads = [], [], []
    second, finish = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            ports.append(self.client_address[1])
            payloads.append(self.headers.get('X-Fixture'))
            if len(ports) == 2:
                second.set()
                finish.wait(2)
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

    class Attempt(http._RequestIO):
        def __init__(self, deadline):
            super().__init__(deadline)
            attempts.append(self)

    monkeypatch.setattr(http, '_RequestIO', Attempt)
    monkeypatch.setattr(http, 'WORKERS', 1)
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as origin, requests.Session() as template:
        template.trust_env = False
        if secure:
            from test_bounded_http_deadlines import _make_cert
            key, cert = _make_cert()
            (tmp_path / 'server.pem').write_bytes(key + cert)
            (tmp_path / 'ca.pem').write_bytes(cert)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(tmp_path / 'server.pem'))
            origin.socket = ctx.wrap_socket(origin.socket, server_side=True)
            template.verify = str(tmp_path / 'ca.pem')
        thread = Thread(target=origin.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        base = ('https' if secure else 'http') + f'://127.0.0.1:{origin.server_port}/'
        template.headers['X-Fixture'] = 'x' * 32768
        events = http.iter_events(template, [base + '1', base + '2'],
            time.monotonic() + 4, lambda: False, 'json', 1024, slot_factory=http._slot)
        try:
            if secure:
                with requests.Session() as untrusted:
                    untrusted.trust_env = False
                    denied = list(http.iter_events(untrusted, [base], time.monotonic() + 2,
                        lambda: False, 'json', 1024, slot_factory=http._slot))
                    assert denied[-1][1] == 'failed' and not ports
                    attempts.clear()
            assert next(events)[1] == 'started'
            assert next(events)[1] == 'succeeded' and second.wait(1)
            assert attempts[0]._sock is None and attempts[1]._sock is not None
            attempts[0].interrupt()
            finish.set()
            assert [row[1] for row in events] == ['started', 'succeeded']
            assert len(ports) == 2 and ports[0] == ports[1]
            assert payloads == [template.headers['X-Fixture']] * 2
        finally:
            finish.set()
            events.close()
            origin.shutdown()
            thread.join(2)
