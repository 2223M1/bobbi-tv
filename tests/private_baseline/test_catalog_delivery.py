"""Run the actual foreground route against a temporary profile and Kodi callbacks."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
import xbmc
import xbmcplugin
import xbmcvfs

from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata, season_cards
from lib.db import cached


@pytest.mark.parametrize('route', ['search', 'catalog'])
@pytest.mark.parametrize('event', ['profile', 'back', 'rejected', 'end_rejected', 'lost_reply', 'ok'])
def test_directory_follows_original_profile_and_settles_once(monkeypatch, tmp_path, event, route):
    state = {'root': 'A', 'cancel': ''}
    ended, submitted, flushed, queued, built, focus = [], [], [], [], [], []
    monkeypatch.setattr(xbmcvfs.translatePath, 'side_effect', lambda _: str(tmp_path / state['root']))
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(catalog, '_window', lambda: SimpleNamespace(getProperty=lambda key: state['cancel']))
    monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 17)
    monkeypatch.setattr(catalog, 'image_batch', nullcontext)

    def fetch(*args, **kwargs):
        if event == 'profile':
            state['root'] = 'B'
        return dict(results=[dict(id=i, title='Test') for i in range(1, 21)], total_pages=1)

    def build(row, **kwargs):
        built.append(row['id'])
        if event == 'back':
            state['cancel'] = 'true'
        return ('plugin://fixture/', SimpleNamespace(setProperty=lambda *a: None), True)

    def add(handle, rows, *args):
        if rows:
            submitted.append(len(rows))
            return event != 'rejected'
        assert not submitted and not ended, 'never probe an already submitted handle'
        return True

    def end(handle, **kw):
        ended.append(kw.get('succeeded', True))
        if event == 'lost_reply':
            raise RuntimeError('lost reply')
        return event != 'end_rejected'

    for target, name, fn in (
        (catalog, '_fetch_streaming_page', fetch),
        (catalog, '_generic_item', build),
        (xbmcplugin, 'addDirectoryItems', add),
        (xbmcplugin, 'endOfDirectory', end),
        (xbmcplugin, 'setProperty', lambda h, key, value: focus.append(key)),
        (frontend_metadata, 'flush', lambda: flushed.append(True)),
        (season_cards, 'enqueue_directory', lambda rows: queued.append(len(rows))),
    ):
        monkeypatch.setattr(target, name, fn)

    proxy = cached.ProfileBoundCacheProxy()
    monkeypatch.setattr(catalog, 'cache', proxy)
    try:
        if route == 'search':
            assert catalog.handle_am6b_streaming_search(dict(section='multi', query='A-search'))
            key = catalog._am6b_streaming_cache_key('search', 'multi', 1, 'A-search')
        else:
            assert catalog.handle_am6b_streaming_catalog(dict(section='tv'))
            key = catalog._am6b_streaming_cache_key('catalog', 'tv', 1)
        if event == 'profile':
            assert proxy.get(key) is None and not built
        if event == 'back':
            assert len(built) == 1
        assert submitted == ([] if event in ('profile', 'back') else [20])
        completed = event in ('end_rejected', 'lost_reply', 'ok')
        assert ended == [completed]
        assert flushed == ([True] if event == 'ok' else [])
        assert queued == ([20] if event == 'ok' else [])
        assert ('Bobbi.FirstCard' in focus) == (route == 'search' and completed)
    finally:
        proxy.close()


def test_page_loads_display_records_once_without_reusing_an_old_page(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setattr(xbmcvfs.translatePath, 'side_effect', lambda _: str(tmp_path))
    cache = cached.ProfileBoundCacheProxy()
    monkeypatch.setattr(cached, 'cache', cache)
    statements = []
    try:
        cache.set('bobbi_frontend_v1:tv:1', {'data': {'title': 'before'}})
        cache.set('am6b_season_card_v1:1', {'schema': 1, 'tmdb_id': 1, 'season': 2})
        cache.set('bobbi_frontend_v1:tv:2', {'data': 'expired'}, timedelta(seconds=-1))
        cache.db._conn.set_trace_callback(statements.append)
        with frontend_metadata.catalog_page(('tv', i) for i in range(1, 21)):
            for i in range(1, 21):
                value = frontend_metadata._record('tv:' + str(i))
                assert value == ({'data': {'title': 'before'}} if i == 1 else {})
                assert not frontend_metadata.display_value('am6b_anime_titles_v1|tv|' + str(i))
                assert season_cards._record(i).get('season') == (2 if i == 1 else None)
            assert len([q for q in statements if q.startswith('SELECT')]) == 1
        cache.set('bobbi_frontend_v1:tv:1', {'data': {'title': 'after'}})
        with frontend_metadata.catalog_page([('tv', 1)]):
            assert frontend_metadata._record('tv:1')['data'] == {'title': 'after'}
    finally:
        cache.close()


def test_unavailable_profile_finishes_without_opening_the_keyboard(monkeypatch):
    ended = []
    monkeypatch.setattr(xbmcvfs.translatePath, 'side_effect', ValueError('PROFILE_CHANGED'))
    monkeypatch.setattr(xbmcplugin, 'endOfDirectory', lambda handle, **kw: ended.append(kw))
    monkeypatch.setattr(catalog, '_keyboard_query', lambda _: pytest.fail('invalid profile'))
    assert catalog.handle_am6b_streaming_search({'section': 'multi'})
    assert ended == [dict(succeeded=False, cacheToDisc=False)]
