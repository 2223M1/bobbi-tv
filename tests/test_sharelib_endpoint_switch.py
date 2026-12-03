"""Switch a real source-library configuration through its manage entry point."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from bobbi_core import library_directory, share_catalog, source_library
from bobbi_core import sharelib_api as api, sharelib_catalog as catalogue
from bobbi_platform import source_library_ui

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.catalog/lib'))


A = 'https://first-source.invalid'
B = 'https://second-source.invalid'
PUBLIC = ('GET', '/shared-libraries/public')
SEARCH = ('GET', '/videos/search')
SPEC = dict(tmdb_id=123, mode='movies', year=2024, aliases=['Test Movie', 'Second Name'])
OK = (200, b'{"success":true,"data":{"items":[]}}')
DENIED = (403, b'')


@contextmanager
def loopback(replies):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            status, data = replies[min(len(calls), len(replies) - 1)]
            calls.append((self.command, urlsplit(self.path).path))
            self.send_response(status)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        worker.start()
        wire = build_opener(ProxyHandler({}), api.NoRedirect())
        class Opener:
            def open(self, request, timeout):
                target = urlsplit(request.full_url)
                return wire.open(Request('http://127.0.0.1:%s%s?%s' % (
                    server.server_port, target.path, target.query),
                    data=request.data, headers=dict(request.header_items()),
                    method=request.get_method()), timeout=timeout)
        try:
            yield Opener(), calls
        finally:
            server.shutdown()
            worker.join(timeout=1)


@pytest.fixture(autouse=True)
def cold_process_cache():
    catalogue.clear_global_sharelib_cache()
    yield
    catalogue.clear_global_sharelib_cache()


@contextmanager
def profile_servers(tmp_path, monkeypatch, replies_a, replies_b):
    config = source_library.Store(tmp_path / 'profile')
    initial = config.save(A)
    for index, endpoint in enumerate((A, B)):
        root = config.cache_path(endpoint)
        root.mkdir(parents=True)
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        api.atomic_json(root / 'session.json', dict(deviceId='fixture-' + str(index),
            accessToken='fixture-access', refreshToken='fixture-refresh',
            accessExpiresAt=expires, refreshExpiresAt=expires))
    monkeypatch.setattr(api.Client, '_key', lambda self: object())
    monkeypatch.setattr(api, 'sign_payload', lambda key, payload: b'fixture-only')
    with loopback(replies_a) as (opener_a, calls_a), loopback(replies_b) as (opener_b, calls_b):
        routes = {urlsplit(A).hostname: opener_a, urlsplit(B).hostname: opener_b}
        monkeypatch.setattr(api, 'build_opener',
            lambda *handlers: routes[next(h.expected_host for h in handlers if isinstance(h, api.EdgeHTTPSHandler))])
        monkeypatch.setattr(source_library_ui, 'operation',
            lambda action: action(time.monotonic() + 3, lambda: False))
        yield config, initial, calls_a, calls_b


def change_url(config, value):
    before = config.current()
    noted = []
    dialog = SimpleNamespace(select=lambda title, options: 1,
        input=lambda *args, **kwargs: value, ok=lambda title, text: noted.append(title))
    assert source_library_ui.manage(dialog, None, before), noted
    after = config.current()
    assert after.profile == before.profile and after.settings == before.settings
    assert after.root != before.root and after.generation != before.generation
    assert after.endpoint == value
    return after


def search(source, adapter=None):
    check = source_library.cancellation(source)
    return catalogue.search(SPEC, time.monotonic() + 3, check,
        state=source.root, client=adapter or source.client(check))


@pytest.mark.parametrize('keep_hot_memory', [True, False], ids=['warm', 'cold'])
def test_same_profile_only_changes_url_then_reads_correct_search_cache(tmp_path, monkeypatch, keep_hot_memory):
    with profile_servers(tmp_path, monkeypatch, [OK], [OK, DENIED]) as (config, a, calls_a, calls_b):
        client_a = a.client()
        before = search(a, client_a)
        assert before.completion.succeeded == 2 and calls_a == [SEARCH, SEARCH]
        db_a = (a.root / 'catalog.sqlite3').read_bytes()
        auth_a = (a.root / 'session.json').read_bytes()

        b = change_url(config, B)
        assert calls_b == [PUBLIC]
        assert client_a.cancelled() and not (b.root / 'catalog.sqlite3').exists()
        if not keep_hot_memory:
            catalogue.clear_global_sharelib_cache()
        after = search(b)
        assert (calls_b, after.completion.succeeded, after.completion.failed) == ([PUBLIC, SEARCH, SEARCH], 0, 2)
        assert not after
        with catalogue._cache(b.root, readonly=True) as cache:
            assert cache.db.execute('SELECT COUNT(*) FROM raw_cache').fetchone()[0] == 0
        assert (a.root / 'catalog.sqlite3').read_bytes() == db_a
        assert (a.root / 'session.json').read_bytes() == auth_a

        back = change_url(config, A)
        assert back.root == a.root and client_a.cancelled()
        catalogue.clear_global_sharelib_cache()
        assert search(back).completion.succeeded == 2
        assert calls_a == [SEARCH, SEARCH, PUBLIC]  # A's own SQLite results survived.


def seed_index(source, label):
    code = 'fixture-index'  # Intentional same public library code at both servers.
    item = dict(shareCode=code, name=label + ' Library', version=1, isPublic=True)
    movie = dict(tmdbId=SPEC['tmdb_id'], typeId=1, year=SPEC['year'], title=SPEC['aliases'][0])
    link = dict(url='https://115.com/s/sfixture', fileId='12',
                fileName='Test.Movie.2024.' + label + '.mkv', fileSize=12)
    row = catalogue._row(movie, link, 'shared:' + code)
    with catalogue._cache(source.root) as cache:
        cache.replace_library(code, 1, [row])
        with cache.db:
            cache.db.execute("INSERT INTO maintenance VALUES('directory', ?)", (json.dumps(dict(items=[item])),))
    return row


def selection(row):
    fields = catalogue.fields(row)
    return dict(locator=fields['url'], guid=fields['guid'], title=fields['title'],
                size=fields['size'], media=catalogue.media_key(SPEC['tmdb_id'], 'movies'))


def test_same_profile_url_switch_scopes_index_browser_and_file_selections(tmp_path, monkeypatch):
    with profile_servers(tmp_path, monkeypatch, [DENIED, DENIED, OK], [OK, DENIED]) as (config, a, calls_a, calls_b):
        row_a = seed_index(a, 'First')
        [library_a] = library_directory.catalog_rows(a)
        assert library_a['name'] == 'First Library'
        assert library_directory.library_titles(a, library_a['key']) == ([
            dict(id=SPEC['tmdb_id'], kind='movie', title=SPEC['aliases'][0], files=1)], False)
        assert [row['key'] for row in search(a)] == [row_a['key']]
        assert share_catalog.selected(selection(row_a), source=a)['key'] == row_a['key']

        b = change_url(config, B)
        assert library_directory.catalog_rows(b) == library_directory.catalog_rows(a) == []
        assert library_directory.library_titles(a, library_a['key']) is None
        row_b = seed_index(b, 'Second')
        [library_b] = library_directory.catalog_rows(b)
        assert library_b['name'] == 'Second Library' and library_b['key'] != library_a['key']
        assert library_directory.library_titles(b, library_a['key']) is None
        assert [row['key'] for row in search(b)] == [row_b['key']]
        assert share_catalog.selected(selection(row_b), source=b)['key'] == row_b['key']
        with pytest.raises(ValueError, match='SHARE_CATALOG_UNAVAILABLE'):
            share_catalog.selected(selection(row_a), source=a)
        with pytest.raises(ValueError):
            share_catalog.selected(selection(row_a), source=b)
        assert calls_a == [SEARCH, SEARCH] and calls_b == [PUBLIC, SEARCH, SEARCH]

        back = change_url(config, A)
        assert library_directory.catalog_rows(back) == [library_a]
        assert library_directory.catalog_rows(b) == []
        assert share_catalog.selected(selection(row_a), source=back)['key'] == row_a['key']
