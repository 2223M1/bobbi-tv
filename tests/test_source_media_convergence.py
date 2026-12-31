"""Real Registry, host control HTTP, stream listener and upstream HTTP; Kodi UI is simulated."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

from bobbi_core import media_pointer
from bobbi_core.library_contract import LibraryError
from bobbi_platform import source_media_http
from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry, vfs_source
from bobbi_platform.runtime import bind_call
from test_library_plugin import plugin


@pytest.fixture
def upstream(monkeypatch):
    state = SimpleNamespace(tag='"version-one"', mode='ok', calls=[], body=b'0123456789')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state.calls.append((self.path, self.headers['Range'], self.headers.get('If-Match')))
            start, end = map(int, re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers['Range']).groups())
            mode = state.mode
            data = state.body[start:end+1]
            if mode == 'short':
                data = b''
            if mode == 'long':
                data += b'x'
            self.send_response({'ignore': 200, 'invalid': 416, 'redirect': 302, 'auth': 401}.get(mode, 206))
            self.send_header('Content-Type', 'text/html' if mode == 'html' else 'video/mp4')
            self.send_header('Content-Range', 'bytes %d-%d/%s' % (
                start + (mode == 'wrong_start'), end, '*' if mode == 'unknown' else len(state.body)))
            if mode != 'long':
                self.send_header('Content-Length', str(len(data)))
            self.send_header('ETag', state.tag if mode != 'weak' else 'W/"v"')
            self.end_headers()
            self.wfile.write(data)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
    thread.start()
    # Model an explicitly selected household origin without exposing a test
    # listener to the LAN. All HTTP headers/framing/bytes are real.
    def endpoint(url, remaining):
        from urllib.parse import urlsplit
        assert urlsplit(url).hostname == 'media.lan'
        u = urlsplit(url)
        return HTTPConnection('127.0.0.1', server.server_port, timeout=remaining()), u.path + '?' + u.query
    monkeypatch.setattr(source_media_http, 'connection', endpoint)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('mode,code', [('ignore', 'MEDIA_RANGE_UNSUPPORTED'), ('invalid', 'MEDIA_RANGE_UNSUPPORTED'),
    ('wrong_start', 'MEDIA_RANGE_INVALID'), ('unknown', 'MEDIA_RANGE_INVALID'), ('short', 'MEDIA_RANGE_INVALID'),
    ('long', 'MEDIA_RANGE_INVALID'), ('html', 'MEDIA_TYPE_UNSUPPORTED'), ('weak', 'MEDIA_IDENTITY_UNVERIFIED'),
    ('redirect', 'MEDIA_REDIRECT'), ('auth', 'MEDIA_AUTH')])
def test_probe_rejects_unsupported_finite_media(upstream, mode, code):
    upstream.mode = mode
    with pytest.raises(LibraryError, match=code):
        source_media_http.probe('http://media.lan/original.mp4', {})
    assert len(upstream.calls) == 1


@pytest.mark.parametrize('doc', [b'#KODIPROP:foo=bar\nhttps://a/a.mp4', b'http://a/a.mp4\nhttp://a/b.mp4',
    b'plugin://a', b'http://a/a.strm', b'http://a/a.mpd', b'a'*16385, b'\xff', b'http://a/a|x=y'])
def test_pointer_not_interpreted_as_kodi_input(doc):
    with pytest.raises(LibraryError):
        media_pointer.parse(doc)


@pytest.mark.parametrize('change', ['pointer', 'etag', 'remove_readd', 'profile'])
def test_plugin_to_host_to_actual_range_then_revoke(plugin, tmp_path, monkeypatch, upstream, change):
    from bobbi_platform.source_streams import local_media_url
    media = tmp_path / 'media'
    media.mkdir()
    pointer = media / 'Sample.strm'
    pointer.write_bytes(b'\xef\xbb\xbfhttp://media.lan/film.mp4?private=test-only\r\n')
    src = vfs_source('Local', str(media))
    store = Registry(plugin.path)
    store.save(src)
    store.close()
    prompts = []
    monkeypatch.setattr(plugin.module.xbmcgui, 'Dialog', lambda: SimpleNamespace(
        yesno=lambda *a: prompts.append(a) or True))
    live = [True]
    host = Host(tmp_path, profile_current=lambda: live[0])
    host.start()
    try:
        plugin.module.execute(17, dict(action='play_pointer', source=src.id, relative='Sample.strm'))
        row = plugin.resolved[0][2]
        assert plugin.resolved[0][:2] == (17, True) and row.properties['StartOffset'] == '0'
        assert 'private' not in repr(prompts) and 'http://media.lan' in repr(prompts)
        local_media_url(dict(size=10, url=row.path))
        with urlopen(Request(row.path, headers={'Range': 'bytes=4-7'}), timeout=3) as reply:
            assert reply.status == 206 and reply.read() == b'4567'
        assert [call[1:] for call in upstream.calls] == [('bytes=0-0', None), ('bytes=4-7', '"version-one"')]
        if change == 'pointer':
            pointer.write_bytes(b'http://media.lan/different.mp4')
        elif change == 'etag':
            upstream.tag = '"version-two"'
        elif change == 'profile':
            live[0] = False
        else:
            store = Registry(plugin.path)
            store.remove(src.id)
            store.save(src)
            store.close()
        with pytest.raises((HTTPError, OSError)):
            urlopen(Request(row.path, headers={'Range': 'bytes=0-3'}), timeout=3).read()
        assert len(upstream.calls) == (3 if change == 'etag' else 2)
    finally:
        host.close()


@pytest.mark.parametrize('unknown', [True, False])
def test_no_range_origin_streams_without_exposing_source_url(tmp_path, monkeypatch, unknown):
    from bobbi_platform import source_streams
    calls = []
    class Session:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        @contextmanager
        def get(self, url, **kwargs):
            calls.append(kwargs['headers'])
            headers = {'Content-Type':'video/mp4'}
            if not unknown:
                headers['Content-Length'] = '10'
            yield SimpleNamespace(headers=headers,status_code=200,
                                  iter_content=lambda n:iter([b'0123',b'456',b'789']))
    owner = source_streams.SourceStreams(tmp_path, lambda: True, session_factory=Session)
    request = dict(request_id='a'*32, source_id='b'*32, generation='c'*64,selection={'kind':'strm'})
    monkeypatch.setattr(owner, 'resolve', lambda _: ('http://cdn.invalid/test.mp4?sig=secret', {}, '', None, ''))
    monkeypatch.setattr(owner, 'source', lambda _:None)
    try:
        result = owner.open(request)
        url = source_streams.local_media_url(result)
        assert url.startswith('http://127.0.0.1:') and 'secret' not in url
        with urlopen(Request(url, headers={'Range':'bytes=3-7'}),timeout=3) as reply:
            assert reply.status == (200 if unknown else 206)
            assert reply.read() == (b'0123456789' if unknown else b'34567')
        assert len(calls)==2 and calls[0]['Range']=='bytes=0-0' and 'Range' not in calls[1]
        assert owner.revoke('a'*32)
        with pytest.raises(HTTPError):
            urlopen(url,timeout=3)
    finally:
        owner.close()


def test_redirect_uses_allowlist_and_validates_dns_resolution(monkeypatch):
    headers = {h:'fixture' for h in ('Authorization','Cookie','Referer','X-Emby-Token','X-Plex-Token',
                                     'X-Plex-Client-Identifier','X-Private','User-Agent','Range')}
    clean = source_media_http._strip_redirect_headers(headers,'https://home.lan/a','http://cdn.invalid/file')
    assert clean == {'Range':'fixture','User-Agent':'fixture'}
    def fake_connect(url, attempt, *, validate_address, **kwargs):
        validate_address('192.168.1.7')
        pytest.fail('private address should have been rejected')
    monkeypatch.setattr(source_media_http,'open_connection', fake_connect)
    with pytest.raises(LibraryError, match='SOURCE_HTTP_URL'):
        source_media_http.connection('http://cdn.invalid/file',lambda:1,media=True,public_only=True)


def test_no_validator_download_compares_prefix_before_appending():
    import hashlib
    import io
    from pathlib import Path
    import runpy
    verify = runpy.run_path(str(Path(__file__).parents[1] / 'addons/plugin.video.bobbi/lib/download_file_io.py'))[
        'verify_download_prefix']
    stream = io.BytesIO(b'abcdef')
    expected = hashlib.sha256(b'abc').hexdigest()
    assert not verify(stream,3,expected,lambda:None)
    assert stream.read()==b'def'
    for changed in (b'ab', b'xyzdef'):
        with pytest.raises(ValueError):
            verify(io.BytesIO(changed),3,expected,lambda:None)
    assert verify(io.BytesIO(b'abc'),3,expected,lambda:'cancelled') == 'cancelled'


def test_canonical_emby_file_redirect_to_rotating_cdn_strips_credentials(tmp_path, monkeypatch):
    from bobbi_platform import source_streams, server_emby
    from urllib.parse import urlsplit
    data = b'abcdefghij'
    seen = []
    target = ['http://edge.invalid/m.mp4?signed=A%2BB']

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get('X-Emby-Token'), self.headers.get('Range')))
            if self.path.startswith('/Videos/'):
                self.send_response(302)
                self.send_header('Location', target[0])
                self.end_headers()
                return
            start, end = map(int, re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers['Range']).groups())
            self.send_response(206)
            self.send_header('Content-Type','video/mp4')
            self.send_header('Content-Length',str(end-start+1))
            self.send_header('Content-Range',f'bytes {start}-{end}/{len(data)}')
            self.end_headers()
            self.wfile.write(data[start:end+1])

    server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker = Thread(target=server.serve_forever,kwargs={'poll_interval':.03},daemon=True)
    worker.start()
    source = SimpleNamespace(kind='media_server', location='https://my.emby.invalid',
                            password='fixture-auth', metadata=dict(provider='emby', server_id='sid', user_id='uid'))
    request = dict(request_id='c'*32, source_id='d'*32, generation='e'*64,
                   selection=dict(kind='emby_file', item_id='movie', media_source_id='edition',
                                  server_id='sid',user_id='uid',open_session=True))
    owner = source_streams.SourceStreams(tmp_path,lambda:True)

    def connection(url, remaining):
        u = urlsplit(url)
        assert u.hostname in ('my.emby.invalid','edge.invalid','rotated.invalid')
        return HTTPConnection('127.0.0.1',server.server_port,timeout=remaining()), u.path+'?'+u.query

    monkeypatch.setattr(source_media_http, 'connection',connection)
    monkeypatch.setattr(owner,'source',lambda _:source)
    original = server_emby.static_original_url(source.location,'movie','edition')
    monkeypatch.setattr(owner,'resolve',lambda _: (original,{'X-Emby-Token':source.password},'',len(data),'ps'))
    try:
        result=owner.open(request)
        url=source_streams.local_media_url(result)
        assert 'signed=' not in str(result) and source.password not in str(result)
        assert seen[0][1] == source.password and seen[1] == ('/m.mp4?signed=A%2BB',None,'bytes=0-0')
        target[0]='https://rotated.invalid/next.mp4?sig=2'
        with urlopen(Request(url,headers={'Range':'bytes=2-5'}),timeout=3) as reply:
            assert reply.read() == data[2:6]
        assert seen[-2][1] == source.password and seen[-1] == ('/next.mp4?sig=2',None,'bytes=2-5')
        target[0]='https://edge.invalid/new.mp4?api_key=fixture-auth'
        with pytest.raises(HTTPError):
            urlopen(Request(url,headers={'Range':'bytes=3-6'}),timeout=3)
        assert all('fixture-auth' not in path for path,_,_ in seen)
    finally:
        owner.close()
        server.shutdown()
        worker.join(1)
        server.server_close()
