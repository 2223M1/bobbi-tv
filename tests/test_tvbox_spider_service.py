"""Real loopback HTTP with synthetic local Python providers and Bobbi's TVBox client."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPConnection
import importlib.util
import json
from pathlib import Path
import socket
import sys
from threading import Barrier, Event, Thread
import time
from types import ModuleType
from urllib.parse import urlencode

import pytest

from bobbi_core import t4
from bobbi_platform import source_media_http, t4_http


_TOOL = Path(__file__).resolve().parents[1] / 'tools/serve_tvbox_spiders.py'
_SPEC = importlib.util.spec_from_file_location('serve_tvbox_spiders', _TOOL)
service = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(service)
KEY = '示例 & 1'


class FakeSpider:
    def init(self, extend):
        self.calls = [('init', extend)]

    def homeContent(self, filter):
        self.calls.append(('home', filter))
        return {'class': [{'type_id': '1', 'type_name': 'Films'}]}

    def categoryContent(self, tid, pg, filter, extend):
        self.calls.append(('category', tid, pg, filter, extend))
        return json.dumps({'list': [{'vod_id': 7, 'vod_name': 'Demo'}], 'pagecount': 3})

    def searchContent(self, key, quick, pg):
        self.calls.append(('search', key, quick, pg))
        return {'list': [{'vod_id': 7, 'vod_name': 'Demo'}]}

    def detailContent(self, ids):
        self.calls.append(('detail', ids))
        return {'list': [{'vod_id': 7, 'vod_name': 'Demo', 'vod_play_from': 'Line',
                          'vod_play_url': 'First$opaque+1#Second$opaque&2'}]}

    def playerContent(self, flag, id, vipFlags):
        self.calls.append(('play', flag, id, vipFlags))
        if id == 'failure':
            raise RuntimeError('private diagnostic')
        if id == 'proxy':
            return {'parse': 1, 'url': 'https://example.invalid/parse'}
        return {'parse': 0, 'url': self.origin + '/movie.mp4'}


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    module = ModuleType('local_fixture_spiders')
    module.Spider = FakeSpider
    module.singleton = FakeSpider()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    config = tmp_path / 'registry.json'
    config.write_text(json.dumps({'sites': {
        KEY: {'adapter': 'local_fixture_spiders:Spider', 'ext': {'local': 1}},
        'backup': {'adapter': 'local_fixture_spiders:singleton'},
    }}), encoding='utf-8')
    spiders = service.load_spiders(config)
    assert spiders['backup'] is module.singleton
    with service.SpiderServer(('127.0.0.1', 0), spiders, '') as server:
        server.route = service.endpoint_file(config, *server.server_address)
        port = server.server_address[1]
        for spider in spiders.values():
            spider.origin = f'http://spider.lan:{port}'
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_bridge_discovery_import_and_five_live_http_operations(bridge, monkeypatch):
    # Production rejects device-local source addresses. Only route the test's
    # synthetic LAN hostname to the loopback socket, using a real HTTP connection.
    spider = bridge.spiders[KEY]
    endpoint = spider.origin + bridge.route

    def loopback(host, port, timeout):
        assert host == 'spider.lan' and port == bridge.server_address[1]
        return HTTPConnection('127.0.0.1', port, timeout=timeout)

    monkeypatch.setattr(source_media_http, 'HTTPConnection', loopback)

    def fetch(url):
        assert 'untrusted' not in url
        return t4_http.read(url, time.monotonic() + 3, lambda: False)

    keys = t4.bridge_keys(endpoint, fetch)
    assert set(keys) == {KEY, 'backup'}
    raw = json.dumps({'spider': './untrusted.jar', 'sites': [
        {'key': key, 'name': 'Site', 'type': 3, 'api': './untrusted.py', 'ext': 'untrusted',
         'header': {'User-Agent': 'untrusted'}} for key in (KEY, 'not-registered')
    ]}).encode()
    preview = t4.preview(raw, bridge_url=endpoint, bridge_keys=keys)
    assert preview.unsupported == 1
    site, = preview.sites
    assert site['key'] == KEY and site['protocol'] == 't3bridge' and 'untrusted' not in str(site)
    source = preview.source('')
    t4.validate_saved(source)
    client = t4.Client(site, fetch)
    assert client.home()['class'][0]['type_id'] == '1'
    assert client.category('1', 2, {'area': 'A & B', 'class': '剧情'})['pagecount'] == 3
    assert client.search('A+B', 1)['list'][0]['vod_id'] == 7
    (line, episodes), = client.detail('7')
    episode = episodes[1][1]
    assert client.play(line, episode) == (spider.origin + '/movie.mp4', {})
    assert spider.calls == [
        ('init', '{"local":1}'), ('home', True), ('category', '1', '2', True, {'area': 'A & B', 'class': '剧情'}),
        ('search', 'A+B', False, '1'), ('detail', ['7']), ('play', 'Line', 'opaque&2', []),
    ]
    choice = t4_http.selection(site, '7', line, episode)
    assert t4_http.resolve_selected(source, choice) == (spider.origin + '/movie.mp4', {}, 'Second')
    assert bridge.spiders['backup'].calls == [('init', '')]


def _request(bridge, query, route=None):
    conn = HTTPConnection(*bridge.server_address, timeout=3)
    try:
        conn.request('GET', (route or bridge.route) + '?' + query)
        reply = conn.getresponse()
        assert reply.getheader('Cache-Control') == 'no-store'
        return reply.status, json.loads(reply.read())
    finally:
        conn.close()


def test_slow_site_serializes_its_own_search_but_other_sites_still_respond(bridge, capsys):
    started, release = Event(), Event()
    calls = []

    def slow(term, quick, page):
        calls.append(term)
        started.set()
        if not release.wait(3):
            raise TimeoutError('private diagnostic')
        return {'list': [{'vod_name': term}]}

    bridge.spiders[KEY].searchContent = slow
    query = urlencode({'site': KEY, 'quick': 'false', 'pg': 1}) + '&wd='
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(_request, bridge, query + 'first')
        try:
            assert started.wait(1)
            # Exactly one additional same-instance call may wait. The other
            # must fail quickly, while a different site can finish normally.
            queued = [pool.submit(_request, bridge, query + term) for term in ('second', 'third')]
            done, pending = wait(queued, timeout=1, return_when=FIRST_COMPLETED)
            assert len(done) == len(pending) == 1
            assert done.pop().result() == (503, {})
            fast = pool.submit(_request, bridge, 'site=backup&wd=fast&quick=false&pg=1')
            assert fast.result(timeout=1)[0] == 200
            assert bridge.spiders['backup'].calls[-1] == ('search', 'fast', False, '1')
            assert not first.done() and calls == ['first']
        finally:
            release.set()
        assert first.result(timeout=1)[0] == 200
        assert pending.pop().result(timeout=1)[0] == 200
    assert len(calls) == 2 and calls[1] in ('second', 'third')
    assert capsys.readouterr() == ('', '')


def test_server_caps_handlers_before_dispatch_and_recovers(bridge, monkeypatch, capsys):
    entered = Barrier(service.MAX_REQUESTS + 1, timeout=3)
    release = Event()
    original = service._Handler.do_GET

    def hold(handler):
        if not release.is_set():
            entered.wait()
            release.wait(3)
        return original(handler)

    monkeypatch.setattr(service._Handler, 'do_GET', hold)
    with ThreadPoolExecutor(max_workers=service.MAX_REQUESTS) as pool:
        requests = [pool.submit(_request, bridge, 'bobbi=sites') for _ in range(service.MAX_REQUESTS)]
        try:
            entered.wait()
            assert _request(bridge, 'bobbi=sites') == (503, {})
        finally:
            release.set()
        assert all(req.result(timeout=2)[0] == 200 for req in requests)
    assert _request(bridge, 'bobbi=sites')[0] == 200
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('case', ['split', 'idle', 'trickle', 'oversize'])
def test_busy_response_drains_only_bounded_headers_before_half_close(case, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(service, 'monotonic', lambda: clock[0])
    events = []

    class Peer:
        def settimeout(self, budget):
            assert 0 < budget <= 0.02

        def recv(self, n):
            events.append('read')
            assert len(events) <= 4
            if case == 'idle':
                raise socket.timeout()
            if case == 'trickle':
                clock[0] += 0.011
                return b'x'
            if case == 'oversize':
                return b'x' * n
            return (b'GET / HTTP/1.1\r\nHost: example\r\n\r', b'\n')[len(events) - 1]

        def sendall(self, reply):
            assert reply.startswith(b'HTTP/1.0 503 ') and reply.endswith(b'\r\n\r\n{}')
            events.append('sent')

        def shutdown(self, direction):
            assert direction == socket.SHUT_WR
            events.append('write-end')

        def close(self):
            events.append('closed')

    service.SpiderServer.__new__(service.SpiderServer)._reject_busy(Peer())
    count = {'idle': 1, 'split': 2, 'trickle': 2, 'oversize': 4}[case]
    assert events == ['read'] * count + ['sent', 'write-end', 'closed']


def test_bridge_authentication_query_limits_and_error_redaction(bridge, capsys):
    assert _request(bridge, 'bobbi=sites', '/t3/wrong') == (404, {})
    assert _request(bridge, 'site=missing&filter=true') == (404, {})
    assert _request(bridge, 'bobbi=sites') == (200, {'sites': [KEY, 'backup']})
    for query in ('filter=true&site=other', 'filter=true&api=module:Class', 'filter=true&extend=x',
                  'method=init', 'ac=detail&t=x&pg=1&ext=****', 'ac=detail&t=x&pg=1&ext=W10=',
                  'wd=a&quick=false&pg=10001', 'ac=detail&ids=', 'play=1&flag=%0D'):
        assert _request(bridge, 'site=backup&' + query) == (400, {})
    assert bridge.spiders['backup'].calls == [('init', '')]
    for episode in ('failure', 'proxy'):
        query = urlencode({'site': KEY, 'flag': 'line', 'play': episode})
        assert _request(bridge, query) == (502, {})
    assert capsys.readouterr() == ('', '')


def test_bridge_supports_two_argument_legacy_search_without_repeating_page_one(bridge):
    spider = bridge.spiders['backup']
    spider.searchContent = lambda term, quick: {'list': [{'vod_name': term}]}
    query = 'site=backup&wd=demo&quick=false&pg='
    assert _request(bridge, query + '1') == (200, {'list': [{'vod_name': 'demo'}]})
    assert _request(bridge, query + '2') == (200, {'list': [], 'pagecount': 1})


def test_endpoint_is_random_persistent_and_private(tmp_path, capsys):
    config = tmp_path / 'registry.json'
    route = service.endpoint_file(config, '127.0.0.1', 8793)
    file = tmp_path / 'registry.json.url.txt'
    assert file.read_text().strip() == 'http://127.0.0.1:8793' + route
    assert service.endpoint_file(config, '127.0.0.1', 8793) == route
    assert route != service.endpoint_file(tmp_path / 'new.json', '127.0.0.1', 8793)
    with pytest.raises(ValueError):
        service.endpoint_file(config, '192.168.10.5', 8793)
    assert capsys.readouterr() == ('', '')


def test_cli_defaults_to_loopback_and_suppresses_provider_output(tmp_path, monkeypatch, capsys):
    class NoisySpider(FakeSpider):
        def init(self, extend):
            print(extend)
            print(extend, file=sys.stderr)

    module = ModuleType('installed_fixture')
    module.Spider = NoisySpider
    monkeypatch.setitem(sys.modules, module.__name__, module)
    private = tmp_path / 'config.json'
    private.write_text('{"sites":{"test":{"adapter":"installed_fixture:Spider","ext":"private-value"}}}')
    started = []

    def serve(server):
        started.append((server.server_address, server.route))
        print(server.route)

    monkeypatch.setattr(service.SpiderServer, 'serve_forever', serve)
    # Let the OS choose the port instead of competing with another test process.
    init = service.SpiderServer.__init__

    def bind_ephemeral(server, address, spiders, route):
        assert address == ('127.0.0.1', 8793)
        init(server, (address[0], 0), spiders, route)

    monkeypatch.setattr(service.SpiderServer, '__init__', bind_ephemeral)
    assert service.main(['--config', str(private)]) == 0
    ((host, port), route), = started
    assert (tmp_path / 'config.json.url.txt').read_text().strip() == f'http://{host}:{port}{route}'
    out, err = capsys.readouterr()
    assert 'Ready' in out and route not in out and 'private-value' not in out and not err


@pytest.mark.parametrize('address', ['0.0.0.0', '8.8.8.8', '169.254.0.1', '::', 'example.invalid'])
def test_no_public_or_wildcard_listener(address):
    with pytest.raises(ValueError):
        service.SpiderServer((address, 0), {}, '')


@pytest.mark.parametrize('config', [
    '{"sites":[{"key":"a","type":3,"api":"./untrusted.py"}]}',
    '{"sites":{"a":{"adapter":"https://example.invalid/untrusted.py"}}}',
    '{"sites":{"a":{"adapter":"./untrusted.py:Spider"}}}',
    '{"sites":{"a":{"adapter":"installed:Spider","jar":"bad"}}}',
    '{"sites":{"a":{},"a":{}}}',
])
def test_registry_rejects_subscriptions_urls_paths_and_duplicates_before_import(tmp_path, monkeypatch, config):
    path = tmp_path / 'registry.json'
    path.write_text(config, encoding='utf-8')
    monkeypatch.setattr(service.importlib, 'import_module', lambda _: pytest.fail('unexpected import'))
    with pytest.raises(ValueError):
        service.load_spiders(path)
