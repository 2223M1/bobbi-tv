"""Exercise the real shared media port. All provider credentials and replies are fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import socket
from threading import Barrier, Event
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import pytest

from bobbi_core.share_stream import MediaGateway, ShareStream
from bobbi_platform import source_streams
from bobbi_platform.host import Host
from bobbi_platform.vod_hls import VodHls
from test_account_streams import body
from test_accounts import logged_in
from test_ce2096_pan_accounts import saved
from test_ce2096_pan_stream import FILE, Upstream, read
from test_vod_hls import INDEX


def request(url, method='HEAD', **headers):
    parts = urlsplit(url)
    with closing(HTTPConnection(parts.hostname, parts.port, timeout=3)) as conn:
        conn.request(method, parts.path, headers=headers)
        with conn.getresponse() as result:
            return result.status, result.read()


def test_same_host_issues_four_independent_tickets_on_one_lazy_port(tmp_path, monkeypatch):
    from inspect import signature
    from socketserver import BaseServer
    original = BaseServer.serve_forever
    polls = []
    def observe(server, *args, **kwargs):
        bound = signature(original).bind(server, *args, **kwargs)
        bound.apply_defaults()
        polls.append((server, bound.arguments['poll_interval']))
        return original(server, *args, **kwargs)
    monkeypatch.setattr(BaseServer, 'serve_forever', observe)
    calls = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        @contextmanager
        def get(self, url, *, headers, origin_policy, **opts):
            origin_policy(url)
            calls.append((url, headers))
            data = INDEX if url.endswith('.m3u8') else b'frame'
            yield SimpleNamespace(iter_content=lambda n: iter([data]), status_code=200, final_url=url,
                                  headers={'Content-Length': str(len(data))})

    def resolve(self, request):
        return 'https://origin.example/' + request['selection']['name'], {}, '', None, None

    monkeypatch.setattr(source_streams.SourceStreams, 'resolve', resolve)
    monkeypatch.setattr(source_streams.SourceStreams, '_make_origin_policy', lambda *_: lambda url: None)
    monkeypatch.setattr(source_streams.SourceStreams, 'source', lambda *_: object())
    monkeypatch.setattr(source_streams, 'probe_stream', lambda url, *a, **kw: dict(
        size=11, etag='"fixture"', mime='video/mp4', identity_mode='strong_etag', final_url=url))

    profile = [True]
    with closing(Host(tmp_path, profile_current=lambda: profile[0])) as host:
        host.accounts, share_scope = logged_in(tmp_path)
        pans = host._pans()
        assert host.media_gateway.server is None
        pan_scope = pans.accounts.install(saved(), pans.accounts.snapshot('quark'))
        pans.client_factory = lambda *a: SimpleNamespace(resolve_original=lambda selected: dict(
            original=True, url='https://download.quark.cn/original', size=selected['size'],
            headers={'User-Agent': 'test', 'Cookie': 'fixture=private-cookie'}))
        # The same request id in distinct registries must not select the wrong credentials.
        rid = 'a' * 32
        pan = pans.open_stream(pan_scope, FILE, rid)['url']
        private = []
        pans.streams.session_factory = lambda: Upstream(private)
        monkeypatch.setattr(host, '_selected_share', lambda _: None)
        share = host._shares().register(body(rid), account=share_scope)['url']

        def open_source(name):
            return host.dispatch('source_stream_open', dict(
                request_id=rid, source_id='b' * 32, generation='c' * 64,
                selection={'kind': 't4', 'name': name}))['url']

        video = open_source('film.mp4')
        host.source_streams.sessions = Session
        index = open_source('index.m3u8')
        server = host.media_gateway.server
        assert server.thread.is_alive() and server.server_address[0] == '127.0.0.1'
        assert {urlsplit(url).port for url in (pan, share, video, index)} == {server.server_port}
        assert server.server_port != host.runtime.server.server_port
        assert {s.server for s in (host.streams, pans.streams, host.source_streams.vod,
                                   host.source_streams.transport)} == {server}
        assert [request(url)[0] for url in (pan, share, video, index)] == [200] * 4
        assert [delay for active, delay in polls if active is server] == [.5]
        assert request(pan, Host='localhost')[0] == 404
        assert request(urljoin(pan, '/control'), 'POST')[0] == 501
        for bad in (urljoin(pan, 'video.m3u8'), urljoin(video, 'video.mkv'),
                    urljoin(share, 'part-0.ts'), urljoin(index, 'video.mp4'), urljoin(index, 'part-0.mp4')):
            assert request(bad, 'GET')[0] == 404
        assert not private and len(calls) == 1
        assert read(pan)[::2] == (206, b'cdef')
        assert private[0][1]['Cookie'] == 'fixture=private-cookie'
        assert request(urljoin(index, 'part-0.ts'), 'GET') == (200, b'frame')
        assert all('Cookie' not in headers for _, headers in calls)
        pans.accounts.logout(pan_scope)
        assert request(pan)[0] == 404
        assert host.source_streams.revoke(rid)
        assert request(video)[0] == 404
        assert request(share)[0] == request(index)[0] == 200
        assert len(private) == 1
        profile[0] = False
        assert request(share)[0] == 404
        profile[0] = True
        assert request(index)[0] == request(share)[0] == 404
    assert not server.thread.is_alive() and not server.clients and not server.routes
    assert server.fileno() == -1 and host.media_gateway.server is None


def test_full_range_owner_and_its_drain_do_not_block_another_owner():
    gateway = MediaGateway()
    blocked, release = Barrier(7), Event()

    def check(_):
        blocked.wait(5)
        release.wait(10)

    def stream(check=None):
        return ShareStream(lambda _: None, lambda *_: None, lambda _: True,
                           gateway=gateway, binding_check=check, observer=lambda _: None)

    with closing(stream(check)) as slow, closing(stream()) as other, ThreadPoolExecutor(7) as pool:
        first = slow.register(body())['url']
        second = other.register(body())['url']
        server = gateway.server
        requests = [pool.submit(request, first) for _ in range(6)]
        try:
            blocked.wait(5)
            assert request(first)[0] == 503
            assert request(second)[0] == 200
            drain = pool.submit(slow.close)
            assert slow.stopping.wait(2)
            for future in requests:
                with pytest.raises(OSError) as failure:
                    future.result(3)
                assert not isinstance(failure.value, TimeoutError)
            assert request(second)[0] == 200
            assert not drain.done()
        finally:
            release.set()
        drain.result(3)
        assert request(first)[0] == 404
        assert request(second)[0] == 200
        other.close()
        assert not server.thread.is_alive() and not server.clients


def test_simultaneous_first_use_is_per_host_and_closes_partial_headers(monkeypatch):
    start = Barrier(4)
    gateway = MediaGateway()

    def attach(index):
        start.wait(5)
        if index == 3:
            return VodHls(None, gateway=gateway)
        return ShareStream(lambda _: None, lambda *_: None, lambda _: True, gateway=gateway)

    with ThreadPoolExecutor(4) as pool:
        owners = list(pool.map(attach, range(4)))
    try:
        server = gateway.server
        assert {owner.server for owner in owners} == {server}
        url = owners[0].register(body())['url']
        with closing(ShareStream(lambda _: None, lambda *_: None, lambda _: True)) as other:
            isolated = other.register(body())['url']
            assert request(urljoin(isolated, urlsplit(url).path))[0] == 404
            assert request(urljoin(url, urlsplit(isolated).path))[0] == 404
        accepted = Event()
        finish = server.finish_request

        def signal(*args):
            accepted.set()
            finish(*args)

        monkeypatch.setattr(server, 'finish_request', signal)
        with socket.create_connection(server.server_address, timeout=3) as peer:
            peer.sendall(b'GET /stream/')
            assert accepted.wait(2)
            for owner in owners:
                owner.close()
            assert not server.clients and not server.thread.is_alive()
            assert server.fileno() == -1
    finally:
        for owner in owners:
            owner.close()
