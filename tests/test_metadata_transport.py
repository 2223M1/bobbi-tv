import importlib.util
from io import BytesIO
from pathlib import Path
import socket
import ssl
import struct
import sys
from types import ModuleType, SimpleNamespace
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('metadata_transport', ROOT / 'addons/script.module.bobbi.core/lib/bobbi_core/metadata_transport.py')
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


@pytest.fixture(autouse=True)
def reset_api_hint_order(monkeypatch):
    monkeypatch.setattr(transport, '_API_HINT_FIRST', {})


def test_request_budget_is_nested_cancelable_and_thread_local():
    from concurrent.futures import ThreadPoolExecutor
    cancelled = [False]
    assert not transport.request_silent()
    with transport.request_budget(time.monotonic() + 2, lambda: cancelled[0], quiet=True):
        assert 0 < transport.request_remaining(10) <= 2
        with transport.request_budget(time.monotonic() + 20):
            assert transport.request_remaining(10) <= 2 and transport.request_silent()
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(transport.request_remaining, 10).result() == 10
        cancelled[0] = True
        assert transport.request_remaining(10) == 0
    assert transport.request_remaining(10) == 10 and not transport.request_silent()


def test_verified_doh_route_reuse_avoids_repeated_system_connect_penalty(monkeypatch):
    calls=[]
    monkeypatch.setattr(transport,'_DNS_CACHE',{})
    monkeypatch.setattr(transport,'_SUCCESS_ROUTE',{})
    def connect(host,ip=None,timeout=5):
        calls.append(ip)
        if ip is None:raise OSError('system route unavailable')
        return Connection()
    # Connection construction itself is normally nonblocking; make failure
    # occur in request(), as the real HTTPS.connect does.
    class Failed(Connection):
        def request(self,*a,**k):raise OSError('system route unavailable')
    def create(host,ip=None,timeout=5):
        calls.append(ip)
        return Failed() if ip is None else Connection()
    def resolver(host,*a):
        transport._DNS_CACHE[host]=(time.monotonic()+60,('1.1.1.1',))
        return ['1.1.1.1']
    transport.fetch('https://image.tmdb.org/t/p/w342/test.jpg',time.monotonic()+2,connect=create,resolver=resolver)
    assert calls==[None,'1.1.1.1']
    calls.clear()
    transport.fetch('https://image.tmdb.org/t/p/w342/test.jpg',time.monotonic()+2,connect=create,resolver=resolver)
    assert calls==['1.1.1.1']


@pytest.mark.parametrize('failure', ['TLS', 'SHORT_READ'])
def test_failed_preferred_address_is_not_pinned_for_following_images(monkeypatch,failure):
    calls=[]
    monkeypatch.setattr(transport,'_SUCCESS_ROUTE',{'image.tmdb.org':('1.1.1.1',time.monotonic()+60)})
    class Broken(Connection):
        def request(self,*a,**k):
            if failure=='TLS':raise ssl.SSLError('invalid certificate')
            raise transport.MetadataError('SHORT_READ')
    def connect(host,ip=None,timeout=5):
        calls.append(ip)
        return Broken() if ip else Connection()
    with pytest.raises(transport.MetadataError,match=failure):
        transport.fetch('https://image.tmdb.org/t/p/w342/a.jpg',time.monotonic()+2,connect=connect)
    assert calls==['1.1.1.1']  # No TLS bypass inside the failing request.
    transport.fetch('https://image.tmdb.org/t/p/w342/b.jpg',time.monotonic()+2,connect=connect)
    assert calls==['1.1.1.1',None]


class Response:
    status = 200
    def __init__(self, raw=b'{}', declared='2'):
        self.raw, self.declared = raw, declared
    def getheader(self, name):
        return self.declared if name == 'Content-Length' else None
    def getheaders(self):
        return []
    def read1(self, amount):
        raw, self.raw = self.raw[:amount], self.raw[amount:]
        return raw


class Connection:
    sock = None
    def request(self, *args, **kwargs):
        pass
    def getresponse(self):
        return Response()
    def close(self):
        pass


def test_declared_short_valid_json_is_not_success():
    with pytest.raises(transport.MetadataError, match='SHORT_READ'):
        transport.receive(Response(b'{}', '3'), Connection(), time.monotonic()+1, lambda: False)


@pytest.mark.parametrize('length', [None, '2'])
def test_complete_known_and_unknown_length(length):
    assert transport.receive(Response(b'{}', length), Connection(), time.monotonic()+1, lambda: False) == b'{}'


def test_cancellation_and_limit():
    with pytest.raises(transport.MetadataError, match='CANCELLED'):
        transport.receive(Response(), Connection(), time.monotonic()+1, lambda: True)
    with pytest.raises(transport.MetadataError, match='LIMIT'):
        transport.receive(Response(b'123', None), Connection(), time.monotonic()+1, lambda: False, 2)


def test_dns_response_uses_question_identity_and_public_ips():
    question = transport.dns_query('api.themoviedb.org', 123)
    raw = struct.pack('!HHHHHH', 123, 0x8180, 1, 1, 0, 0) + question[12:]
    raw += b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 300, 4) + socket.inet_aton('8.8.8.8')
    assert transport.dns_answers(raw, question) == ['8.8.8.8']
    with pytest.raises(transport.MetadataError):
        transport.dns_answers(raw[:1]+b'\xff'+raw[2:], question)
    with pytest.raises(transport.MetadataError, match='DNS_EMPTY'):
        transport.dns_answers(raw[:-4]+socket.inet_aton('192.168.1.1'), question)


def test_dns_fallback_keeps_original_tls_hostname():
    seen = []
    def connect(host, ip=None, timeout=5):
        seen.append((host, ip))
        if ip is None:
            class Failure(Connection):
                def request(self, *a, **kw):
                    raise socket.gaierror('fixture')
            return Failure()
        return Connection()
    result = transport.fetch('https://api.themoviedb.org/3/movie/1', time.monotonic()+1,
        connect=connect, resolver=lambda *args: ['8.8.8.8'])
    assert result['route'] == 'doh-direct'
    assert seen == [('api.themoviedb.org', None), ('api.themoviedb.org', '8.8.8.8')]


@pytest.mark.parametrize('failure', [socket.timeout, ConnectionRefusedError])
def test_api_connect_failure_tries_official_hint_before_doh_and_keeps_original_request(monkeypatch, failure):
    monkeypatch.setattr(transport, '_SUCCESS_ROUTE', {})
    calls, hints, clock = [], [], [100.]
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    class Attempt(Connection):
        def __init__(self, host, ip=None, timeout=0):
            calls.append((host, ip, timeout))
            self.ip, self.timeout = ip, timeout
        def request(self, method, path, body, headers):
            assert method == 'GET' and path == '/3/movie/1?language=zh-CN' and body is None
            if not self.ip:
                clock[0] += self.timeout
                raise failure()
            clock[0] += .33
    def addresses(deadline, cancelled):
        hints.append(deadline)
        return ['8.8.8.8']
    result = transport.fetch('https://api.themoviedb.org/3/movie/1?language=zh-CN', 101.6,
        connect=Attempt, resolver=lambda *a: pytest.fail('DoH should not precede the official hint'),
        api_addresses=addresses)
    assert result['route'] == 'api-address-direct' and result['status'] == 200
    assert [call[:2] for call in calls] == [('api.themoviedb.org', None), ('api.themoviedb.org', '8.8.8.8')]
    assert calls[0][2] == pytest.approx(.8) and calls[1][2] == pytest.approx(.8)
    assert hints == [101.6] and not transport._SUCCESS_ROUTE


@pytest.mark.parametrize('budget,share,stage', [(12., 1.5, 'CONNECT'), (4., .75, 'TIMEOUT')])
def test_api_hints_share_budget_rotate_and_only_prefer_a_fresh_answer(monkeypatch, budget, share, stage):
    host = 'api.themoviedb.org'
    a, b, c, d = '8.8.8.8', '1.1.1.1', '9.9.9.9', '8.8.4.4'
    answer, good = [a, b, c, d, '1.0.0.1'], 'offline'
    now, dials, lookups = [0.], [], []
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(transport, '_SUCCESS_ROUTE', {})

    def lookup(name, port, **kw):
        lookups.append(name)
        return [(socket.AF_INET, 1, 6, '', (ip, port)) for ip in answer]

    monkeypatch.setattr(transport.socket, 'getaddrinfo', lookup)

    class Attempt(Connection):
        def __init__(self, name, ip=None, timeout=0):
            assert name == host
            self.ip, self.timeout = ip, timeout

        def request(self, *args, **kwargs):
            dials.append((self.ip, self.timeout))
            if self.ip != good:
                now[0] += self.timeout
                raise socket.timeout()

    def fetch():
        dials.clear()
        return transport.fetch('https://' + host + '/3/discover/tv', now[0] + budget, connect=Attempt,
                               resolver=lambda *a: pytest.fail('no second DNS wave'))

    with pytest.raises(transport.MetadataError, match=stage):
        fetch()
    assert dials == [(None, 1.), (a, share), (b, share), (c, share), (d, share)]
    assert now[0] == min(budget, 7.)

    good = d
    assert fetch()['route'] == 'api-address-direct'
    assert dials == [(None, 1.), (b, share), (c, share), (d, share)]
    # The previous success can move beyond the first four DNS rows.
    answer = [b, a, '1.0.0.1', c, d]
    assert fetch()['status'] == 200
    assert dials == [(None, 1.), (d, share)]
    answer, good = [c, a, b], c
    assert fetch()['status'] == 200
    assert [ip for ip, _ in dials] == [None, c]
    good = None  # Normal HTTPS recovered. Skip the alias lookup entirely.
    assert fetch()['route'] == 'system-direct'
    assert dials == [(None, 1.)]
    assert lookups == ['api.tmdb.org'] * 4 and not transport._SUCCESS_ROUTE


@pytest.mark.parametrize('stage', ['CANCELLED', 'TLS', 'REDIRECT'])
def test_api_hints_stop_on_cancel_certificate_or_redirect(stage):
    hints, dials = ['8.8.8.8', '1.1.1.1', '9.9.9.9', '8.8.4.4'], []

    class Attempt(Connection):
        def __init__(self, host, ip=None, timeout=0):
            self.ip = ip

        def request(self, *args, **kwargs):
            dials.append(self.ip)
            if len(dials) < 3 or stage == 'CANCELLED':
                raise socket.timeout()
            if stage == 'TLS':
                raise ssl.SSLCertVerificationError()

        def getresponse(self):
            response = Response()
            response.status = 302
            return response

    with pytest.raises(transport.MetadataError, match=stage):
        transport.fetch('https://api.themoviedb.org/3/movie/1', time.monotonic() + 12,
                        cancelled=lambda: stage == 'CANCELLED' and len(dials) == 3,
                        connect=Attempt, api_addresses=lambda *a: hints,
                        resolver=lambda *a: pytest.fail('terminal failure'))
    assert dials == [None, *hints[:2]]


@pytest.mark.parametrize('when', ['cancelled', 'expired', 'during_lookup'])
def test_cancel_or_exhaustion_stops_api_recovery(monkeypatch, when):
    clock, stopped, attempts = [10.], [False], []
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    class Broken(Connection):
        def request(self, *args, **kwargs):
            attempts.append(1)
            stopped[0] = when == 'cancelled'
            clock[0] = 14. if when == 'expired' else 10.5
            raise socket.timeout()
    def addresses(*args):
        assert when == 'during_lookup'
        stopped[0] = True
        return ['8.8.8.8']
    with pytest.raises(transport.MetadataError, match='TIMEOUT' if when == 'expired' else 'CANCELLED'):
        transport.fetch('https://api.themoviedb.org/3/discover/movie', 14., cancelled=lambda: stopped[0],
                        connect=lambda *a, **kw: Broken(), api_addresses=addresses,
                        resolver=lambda *a: pytest.fail('No networking after cancellation'))
    assert attempts == [1]


@pytest.mark.parametrize('mode', ['normal', 'timeout', 'fourth', 'bad_certificate', 'handshake_timeout',
                                  'first_handshake_timeout', 'offline'])
def test_api_multiple_system_ips_share_one_dial_and_tls_still_uses_the_original_host(monkeypatch, mode):
    host = 'api.themoviedb.org'
    now, dns, dials, sni, sent, limits = [0.], [], [], [], [], []
    hints = ('8.8.8.8', '1.1.1.1', '9.9.9.9', '8.8.4.4')
    monkeypatch.setattr(transport, '_SUCCESS_ROUTE', {})
    monkeypatch.setattr(transport, '_DNS_CACHE', {})
    monkeypatch.setattr(transport, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    def lookup(name, port, **kw):
        dns.append(name)
        assert name in (host, 'api.tmdb.org') and port == 443
        if name == host:
            return [(socket.AF_INET, 1, 6, '', (ip, 443)) for ip in ('192.0.2.1', '192.0.2.2', '192.0.2.3')]
        if mode == 'fourth':
            return [(socket.AF_INET, 1, 6, '', (ip, 443)) for ip in hints]
        return [(socket.AF_INET6, 1, 6, '', ('2606:4700:4700::1111', 443, 0, 0)),
                (socket.AF_INET, 1, 6, '', ('8.8.8.8', 443))]
    peer = SimpleNamespace(settimeout=limits.append, close=lambda: None, sendall=sent.append,
                           makefile=lambda *a: BytesIO(b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\n{}'))
    def dial(address, timeout):
        ip, port = address
        dials.append((ip, timeout))
        assert port == 443
        if mode not in ('normal', 'first_handshake_timeout') and ip == '192.0.2.1':
            now[0] += .35
            raise ConnectionRefusedError()
        if ip == '192.0.2.2' or mode == 'offline' or (mode == 'fourth' and ip in hints[:3]):
            now[0] += timeout
            raise socket.timeout()
        return peer
    context = ssl.create_default_context()
    def establish(raw, *, server_hostname):
        assert raw is peer and context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        sni.append(server_hostname)
        if mode == 'bad_certificate':
            raise ssl.SSLCertVerificationError()
        if mode in ('handshake_timeout', 'first_handshake_timeout'):
            raise socket.timeout()
        return peer
    monkeypatch.setattr(transport.socket, 'getaddrinfo', lookup)
    monkeypatch.setattr(transport.socket, 'create_connection', dial)
    monkeypatch.setattr(context, 'wrap_socket', establish)
    monkeypatch.setattr(transport.ssl, 'create_default_context', lambda: context)
    def request():
        return transport.fetch('https://' + host + '/3/discover/movie?page=2', 12. if mode == 'fourth' else 6.,
                               resolver=lambda *a: pytest.fail('no extra DNS wave'))
    if mode in ('bad_certificate', 'handshake_timeout', 'first_handshake_timeout', 'offline'):
        with pytest.raises(transport.MetadataError, match='TIMEOUT' if mode == 'offline' else 'TLS'):
            request()
        assert not sent
    else:
        result = request()
        assert result['status'] == 401
        assert result['route'] == ('system-direct' if mode == 'normal' else 'api-address-direct')
        assert len(sent) == 1 and sent[0].startswith(b'GET /3/discover/movie?page=2 HTTP/1.1\r\n')
        assert b'Host: api.themoviedb.org\r\n' in sent[0] and b'api.tmdb.org' not in sent[0]
        assert limits[:2] == [3, 3] and all(value <= 2 for value in limits[2:])
    if mode in ('normal', 'first_handshake_timeout'):
        assert dns == [host] and dials == [('192.0.2.1', 1.)]
    else:
        assert dns == [host, 'api.tmdb.org']
        assert dials[:2] == [('192.0.2.1', 1.), ('192.0.2.2', .65)]
        if mode == 'fourth':
            assert dials[2:] == [(ip, 1.5) for ip in hints]
        else:
            assert dials[2:] == [('8.8.8.8', 3.)] + ([('2606:4700:4700::1111', 2.)] if mode == 'offline' else [])
    assert sni == ([] if mode == 'offline' else [host])
    assert not transport._SUCCESS_ROUTE


@pytest.mark.parametrize('cancelled', [False, True])
def test_api_no_budget_or_already_cancelled_never_starts_io(cancelled):
    fail = lambda *a, **kw: pytest.fail('No IO when already cancelled or expired')
    with pytest.raises(transport.MetadataError, match='CANCELLED' if cancelled else 'TIMEOUT'):
        transport.fetch('https://api.themoviedb.org/3/discover/tv', time.monotonic() - 1,
                        cancelled=lambda: cancelled, connect=fail, api_addresses=fail, resolver=fail)


@pytest.mark.parametrize('host,method,body,phase', [
    ('image.tmdb.org', 'GET', None, 'request'),
    ('api.themoviedb.org', 'POST', b'data', 'request'),
    ('api.themoviedb.org', 'GET', b'data', 'request'),
    ('api.themoviedb.org', 'GET', None, 'headers'),
    ('api.themoviedb.org', 'GET', None, 'write'),
])
@pytest.mark.parametrize('failure', [socket.timeout, ConnectionRefusedError])
def test_address_hint_is_only_for_unsent_api_get(host, method, body, phase, failure):
    class Fail(Connection):
        def request(self, *args, **kwargs):
            if phase == 'write':
                self.sock = object()
            if phase != 'headers':
                raise failure()
        def getresponse(self):
            raise failure()
    with pytest.raises(transport.MetadataError, match='HEADERS' if phase == 'headers' else 'CONNECT'):
        transport.fetch('https://'+host+'/x', time.monotonic()+4, method=method, body=body,
                        connect=lambda *a, **kw: Fail(), resolver=lambda *a: [],
                        api_addresses=lambda *a: pytest.fail('wrong operation for API hints'))


def test_tls_failure_never_weakens_validation_or_falls_back():
    class Failure(Connection):
        def request(self, *a, **kw):
            raise ssl.SSLCertVerificationError('fixture')
    with pytest.raises(transport.MetadataError, match='TLS'):
        transport.fetch('https://image.tmdb.org/a.jpg', time.monotonic()+1,
            connect=lambda *args, **kw: Failure(), resolver=lambda *args: pytest.fail('No TLS bypass'))


def test_only_a_closed_pre_http_handshake_tries_public_api_addresses(monkeypatch):
    host = 'api.themoviedb.org'
    events = []
    monkeypatch.setattr(transport, '_SUCCESS_ROUTE', {})
    class Socket:
        def close(self): events.append('close')
    def wrap(raw, *, server_hostname):
        assert server_hostname == host
        raise ssl.SSLEOFError()
    monkeypatch.setattr(transport.socket, 'create_connection', lambda *a: Socket())
    conn = transport.HTTPS(host)
    monkeypatch.setattr(conn._context, 'wrap_socket', wrap)
    with pytest.raises(transport._HandshakeEOF):
        conn.connect()
    assert events == ['close']
    def connect(server, ip=None, timeout=0):
        assert server == host
        events.append(ip)
        return conn if ip is None else Connection()
    def lookup(server, port, **kw):
        assert (server,port) == ('api.tmdb.org',443)
        rows = ('127.0.0.2','::1','224.0.0.1','8.8.8.8','8.8.8.8','1.1.1.1','9.9.9.9','8.8.4.4')
        return [(0,0,0,'',(ip,port)) for ip in rows]
    monkeypatch.setattr(transport.socket, 'getaddrinfo', lookup)
    assert transport._api_address_candidates(time.monotonic()+2,lambda:False) == ['8.8.8.8','1.1.1.1','9.9.9.9','8.8.4.4']
    result = transport.fetch('https://'+host+'/3/movie/1',time.monotonic()+2,
        connect=connect, resolver=lambda *a: pytest.fail('one bounded recovery only'))
    assert result['status'] == 200 and result['route'] == 'api-address-direct'
    assert events == ['close',None,'close','8.8.8.8']
    assert not transport._SUCCESS_ROUTE  # An alias A/AAAA answer has no known TTL here.


@pytest.mark.parametrize('host,method,body,stage,error', [
    ('api.themoviedb.org','GET',None,'request',ssl.SSLCertVerificationError()),
    ('api.themoviedb.org','GET',None,'request',ssl.SSLError()),
    ('api.themoviedb.org','GET',None,'response',ssl.SSLEOFError()),
    ('api.themoviedb.org','POST',b'abc','request',transport._HandshakeEOF()),
    ('api.themoviedb.org','GET',b'abc','request',transport._HandshakeEOF()),
    ('image.tmdb.org','GET',None,'request',transport._HandshakeEOF()),
])
def test_address_recovery_cannot_replay_writes_or_mask_tls_errors(host,method,body,stage,error):
    class Broken(Connection):
        def request(self,*args,**kw):
            if stage == 'request': raise error
        def getresponse(self): raise error
    fail = lambda *a: pytest.fail('unexpected extra route')
    with pytest.raises(transport.MetadataError,match='TLS'):
        transport.fetch('https://'+host+'/x',time.monotonic()+2,method=method,body=body,
                        connect=lambda *a,**kw:Broken(),resolver=fail,api_addresses=fail)


def test_public_api_alternate_preserves_same_origin_and_certificate_failure_is_terminal():
    calls = []
    class Broken(Connection):
        def __init__(self,ip): self.ip=ip
        def request(self,*args,**kw):
            if not self.ip: raise transport._HandshakeEOF()
            raise ssl.SSLCertVerificationError()
    def connect(name, ip=None, timeout=0):
        calls.append((name,ip))
        return Broken(ip)
    with pytest.raises(transport.MetadataError,match='TLS'):
        transport.fetch('https://api.themoviedb.org/3/movie/1',time.monotonic()+2,
                        connect=connect,resolver=lambda *a:pytest.fail('unexpected query'),
                        api_addresses=lambda *a:['8.8.8.8','1.1.1.1'])
    assert calls == [('api.themoviedb.org',None),('api.themoviedb.org','8.8.8.8')]


@pytest.mark.parametrize('url', ['http://api.themoviedb.org/3', 'https://api.themoviedb.org.evil/3',
                               'https://user@api.themoviedb.org/3', 'https://gimg0.baidu.com/relay'])
def test_no_unknown_origin_or_image_relay(url):
    with pytest.raises(transport.MetadataError, match='ORIGIN'):
        transport.fetch(url, time.monotonic()+1)


def test_requests_wrapper_preserves_safe_failure_stage_without_key(monkeypatch):
    import requests
    monkeypatch.setattr(transport, 'fetch', lambda *a,**k:(_ for _ in ()).throw(transport.MetadataError('TLS')))
    with pytest.raises(requests.ConnectionError) as caught:
        transport.request('GET','https://api.themoviedb.org/3/movie/1?api_key=never-log-this')
    assert caught.value.metadata_stage == 'TLS'
    assert str(caught.value) == 'METADATA_TLS'
    assert 'never-log-this' not in str(caught.value)


def test_body_failure_is_not_misreported_as_dns_or_connect():
    class Broken(Response):
        def read1(self, amount):
            raise ConnectionResetError('fixture-private-url')
    class BodyFailure(Connection):
        def getresponse(self):
            return Broken()
    with pytest.raises(transport.MetadataError) as caught:
        transport.fetch('https://api.themoviedb.org/3/movie/1',time.monotonic()+1,
            connect=lambda *a,**k:BodyFailure(), resolver=lambda *a:['8.8.8.8'])
    assert caught.value.stage == 'BODY' and 'fixture' not in str(caught.value)


def test_unknown_error_stage_cannot_leak_server_or_url():
    assert str(transport.MetadataError('secret-url-and-key')) == 'METADATA_UNKNOWN'


@pytest.mark.parametrize('url',[None,{},'https://image.tmdb.org:invalid/t/p/a.jpg'])
def test_malformed_url_is_a_fixed_origin_error(url):
    with pytest.raises(transport.MetadataError,match='ORIGIN'):
        transport.fetch(url,time.monotonic()+1)


def test_doh_success_cache_obeys_bounded_dns_ttl_and_only_sends_hostname(monkeypatch):
    transport._DNS_CACHE.clear()
    calls=[]
    class Resolver(Connection):
        def request(self, method, path, body, headers):
            assert method=='POST' and path=='/dns-query'
            assert b'api_key' not in body and b'12345' not in body
            self.question=body
            calls.append(body)
        def getresponse(self):
            question=self.question
            raw=question[:2]+struct.pack('!HHHHH',0x8180,1,1,0,0)+question[12:]
            raw+=b'\xc0\x0c'+struct.pack('!HHIH',1,1,900,4)+socket.inet_aton('8.8.8.8')
            return Response(raw,str(len(raw)))
    before=time.monotonic()
    first=transport.resolve('image.tmdb.org',before+1,lambda:False,connect=lambda *a,**k:Resolver())
    second=transport.resolve('image.tmdb.org',before+1,lambda:False,connect=lambda *a,**k:pytest.fail('DNS cache hit'))
    assert first == second == ['8.8.8.8'] and len(calls)==1
    assert 0 < transport._DNS_CACHE['image.tmdb.org'][0]-before <= 301
    transport._DNS_CACHE.clear()


def test_safe_stage_survives_bundled_tmdb_boundary_without_duplicate_tls_retry(monkeypatch):
    import requests
    package=ModuleType('fixture_tmdb_transport')
    package.__path__=[str(ROOT/'addons/plugin.video.bobbi/lib/api/tmdbv3api')]
    monkeypatch.setitem(sys.modules,package.__name__,package)
    spec=importlib.util.spec_from_file_location(package.__name__+'.tmdb',Path(package.__path__[0])/'tmdb.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls=[]
    def requester(*a,**kw):
        calls.append(1)
        error=requests.ConnectionError('METADATA_TLS')
        error.metadata_stage='TLS'
        raise error
    with pytest.raises(module.TMDbException) as caught:
        module.TMDb._request_with_bounds(requester,'GET','https://api.themoviedb.org/3?api_key=secret',None,None,None)
    assert caught.value.metadata_stage=='TLS'
    assert 'METADATA_TLS' in str(caught.value) and 'secret' not in str(caught.value)
    assert calls == [1]
