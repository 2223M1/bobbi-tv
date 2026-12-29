"""Bound 115 share reads with injected transport and no sockets or Kodi windows."""
from contextlib import closing
import io
import json
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from test_accounts import credential, logged_in
from bobbi_catalog import api, catalog
from bobbi_platform import host


SHARE = dict(code='sprivate123', password='secretCode')
ITEM = dict(fid='123', n='Film.2024.mkv', s=1024, url='https://private.invalid/signed')


@pytest.fixture
def source(tmp_path, monkeypatch):
    state = SimpleNamespace(calls=[], alive=True, now=10., item=ITEM, before=lambda: None)
    monkeypatch.setattr(host, 'Runtime', lambda *args: SimpleNamespace())
    state.host = host.Host(tmp_path, profile_current=lambda: state.alive)
    state.manager, state.scope = logged_in(tmp_path)
    state.host.accounts = state.manager
    unsubscribe = state.manager.subscribe(state.host._account_changed)
    monkeypatch.setattr(api, 'time', SimpleNamespace(monotonic=lambda: state.now))

    def read(request, timeout):
        path = urlsplit(request.full_url).path
        state.calls.append(path)
        state.before()
        data = dict(count=1, list=[state.item], cookie='sensitive', download='https://private.invalid')
        if path.endswith('/downurl'):
            data = dict(fid=ITEM['fid'], fn=ITEM['n'], fs=ITEM['s'], url='https://fixture.115.com/original')
        return io.BytesIO(json.dumps(dict(state=True, data=data)).encode())

    monkeypatch.setattr(api.urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=read))
    state.client = lambda: state.host._share_reader(state.scope)
    state.page = lambda **opts: state.client().list_directory(SHARE, '0', 0, 12, state.now + 6, **opts)
    state.search = lambda: state.host.dispatch('share_search', dict(account=state.scope, share=SHARE, query='Film'))
    yield state
    unsubscribe()


def test_host_reuses_only_normalized_share_rows_and_always_resolves_fresh(source):
    p = source
    p.page()['rows'][0]['name'] = 'modified'
    assert p.page()['rows'][0]['name'] == ITEM['n']
    row = p.search()['rows'][0]
    assert p.search()['rows'] == [row]
    assert p.calls == ['/share/snap', '/share/search']
    p.now += api._SHARE_DIR_TTL
    p.page()
    p.search()
    assert p.calls[-1] == '/share/snap' and len(p.calls) == 3
    for _ in range(2):
        p.client().resolve(SHARE, row, p.now + 5)
    assert p.calls[-2:] == ['/os_linux/2.0/share/downurl'] * 2
    saved = repr(p.host.share_reads.pages)
    assert len(p.host.share_reads.pages) == 2
    assert all(value not in saved for value in ('https://', 'signed', 'sensitive', 'fixture-seid',
                                                p.scope['account_id'], SHARE['password'], SHARE['code']))
    p.item = dict(ITEM, n='renamed.mkv')
    assert p.page(fresh=True)['rows'][0]['name'] == p.page()['rows'][0]['name'] == 'renamed.mkv'
    assert len(p.calls) == 6


@pytest.mark.parametrize('when', ['before', 'after', 'hit'])
def test_account_epoch_checked_on_network_and_cache_delivery(source, monkeypatch, when):
    p = source
    old = p.client()
    def relogin():
        p.scope = p.manager.install(credential(), p.manager.logout(p.scope))
    if when != 'after':
        p.page()
    if when == 'before':
        relogin()
    elif when == 'after':
        p.before = relogin
    else:
        get = p.host.share_reads.get
        def switch(*args, **kwargs):
            result = get(*args, **kwargs)
            relogin()
            return result
        monkeypatch.setattr(p.host.share_reads, 'get', switch)
    with pytest.raises(api.ShareError, match='cancelled'):
        old.list_directory(SHARE, '0', 0, 12, p.now + 5)
    assert not p.host.share_reads.pages
    if when == 'hit':
        monkeypatch.setattr(p.host.share_reads, 'get', get)
    p.before = lambda: None
    p.page()
    assert p.calls == ['/share/snap'] * 2


def test_profile_revocation_and_cancellation_apply_to_warm_share_reads(source):
    p = source
    p.page()
    with pytest.raises(api.ShareError, match='cancelled'):
        p.page(cancelled=lambda: True)
    p.alive = False
    for _ in range(2):
        with pytest.raises(api.ShareError, match='cancelled'):
            p.page()
        p.alive = True
    assert p.calls == ['/share/snap']


def test_share_page_size_count_and_incomplete_response_limits(source, monkeypatch):
    p = source
    for bad in (None, {}, dict(ITEM, n='https://private.invalid/file.mkv'), dict(ITEM, n='token=secret')):
        p.item = bad
        p.page()
    assert not p.host.share_reads.pages
    p.item = ITEM
    monkeypatch.setattr(api, '_SHARE_PAGE_BYTES', 1)
    p.page()
    assert not p.host.share_reads.pages
    monkeypatch.setattr(api, '_SHARE_PAGE_BYTES', 4096)
    monkeypatch.setattr(api, '_SHARE_CACHE_MAX', 2)
    for i in range(3):
        p.client().list_directory(SHARE, str(i), 0, 12, p.now + 5)
    assert len(p.host.share_reads.pages) == 2
    p.page()
    assert len(p.calls) == 9


def test_qq_search_skips_failures_and_rechecks_epoch_across_cache_hits(tmp_path, monkeypatch):
    scope = dict(account_id='115:' + 'a' * 64, epoch=1, authenticated=True)
    reader = SimpleNamespace(account_scope=lambda timeout: dict(scope))
    calls = []
    def request(*args):
        calls.append(scope['epoch'])
        if len(calls) == 1:
            raise api.ShareError('share_unavailable')
        return [dict(fid=ITEM['fid'], name=ITEM['n'], size=ITEM['s'])]
    monkeypatch.setattr(catalog, 'routes', lambda *a, **kw: [
        dict(shares=[dict(SHARE, cell='A1')], group='g', origin='fixture')])
    monkeypatch.setattr(catalog, 'queries', lambda spec: ['Film'])
    monkeypatch.setattr(catalog, 'matches', lambda *a: True)
    path = tmp_path / 'cache.sqlite'
    def search():
        return catalog.search(dict(media_key='movies:1:0:0'), time.monotonic() + 5, None,
            catalogue=tmp_path / 'fixture', cache_path=path, share_reader=reader,
            client=SimpleNamespace(search=request))

    assert not search() and search() and search()
    scope['epoch'] += 1
    assert search() and search()
    assert calls == [1, 1, 2]
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute('SELECT key,payload FROM searches').fetchall()
        assert len(rows) == 2 and SHARE['password'] not in repr(rows)
    get = catalog.Cache.get
    def changed(*args):
        value = get(*args)
        scope['epoch'] += 1
        return value
    monkeypatch.setattr(catalog.Cache, 'get', changed)
    assert not search()
