"""Run the actual foreground route against a temporary profile and Kodi callbacks."""
from contextlib import closing, nullcontext
from datetime import date
from types import SimpleNamespace

import pytest
import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

from bobbi_core.rail_properties import RailProperties as Rail
from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata, season_cards
from lib.db import cached


@pytest.mark.parametrize('route', ['search', 'catalog', 'rail'])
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
            assert catalog.handle_am6b_streaming_catalog(dict(section='tv', rail='popular_tv' if route == 'rail' else ''))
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
        assert ('Bobbi.FirstCard' in focus) == (route != 'rail' and completed)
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


@pytest.mark.parametrize('lane', ['frontend-metadata', 'season-cards'])
def test_metadata_hydration_switch_during_fetch_cannot_write_or_refresh_new_profile(
        tmp_path, monkeypatch, lane):
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    from lib.db import cached
    from lib.utils import tmdb_init
    profile = [tmp_path / 'A']
    def translate(path):
        return str(profile[0] / path.split('/')[-1])
    monkeypatch.setattr(xbmcvfs, 'translatePath', translate)
    monkeypatch.setattr(tmdb_init, 'ensure_tmdb_init', lambda: None)
    monkeypatch.setattr(xbmc, 'Player', lambda: SimpleNamespace(isPlayingVideo=lambda: False))
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda _: True)
    effects = []
    monkeypatch.setattr(xbmc, 'executebuiltin', effects.append)
    monkeypatch.setattr(cached.cache, 'set', lambda *a, **kw: effects.append('cache write'))
    monkeypatch.setattr(cached.cache, 'get', lambda *a: None)
    entered = []
    def change(*args):
        entered.append(True)
        profile[0] = tmp_path / 'B'
        return {'title': 'Fixture'}

    queue = MetadataQueue(lane)
    if lane == 'frontend-metadata':
        module = frontend_metadata
        module._queue(queue, ['tv:123'])
    else:
        module = season_cards
        monkeypatch.setattr(module, '_prepare_fetch', lambda: None)
        module._queue(queue, [123])
    monkeypatch.setattr(module, '_fetch', change)
    module.hydrate()
    assert entered == [True]
    assert not effects
    assert not profile[0].exists()


def test_pending_description_is_dropped_on_switch_before_flush(tmp_path, monkeypatch):
    profile = [tmp_path / 'A']
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda path: str(profile[0] / path.split('/')[-1]))
    monkeypatch.setattr(frontend_metadata, '_pending', {})
    monkeypatch.setattr(frontend_metadata, '_pending_queue', None)
    monkeypatch.setattr(frontend_metadata, '_wake', lambda: pytest.fail('old request woke a new profile'))
    frontend_metadata._request('tv:123', True)
    assert frontend_metadata._pending
    profile[0] = tmp_path / 'B'
    frontend_metadata.flush()
    assert not frontend_metadata._pending
    assert not profile[0].exists()


@pytest.fixture
def home(tmp_path, monkeypatch):
    from lib.utils import tmdb_init
    state = SimpleNamespace(root=tmp_path / 'A', props={Rail.PUBLIC_VISIT: 'first'}, calls=[], playing=False)
    window = SimpleNamespace(getProperty=lambda key: state.props.get(key, ''), setProperty=state.props.__setitem__,
                             clearProperty=lambda key: state.props.pop(key, None))
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda path: str(state.root / path.split('/')[-1]))
    monkeypatch.setattr(xbmcgui, 'Window', lambda _: window)
    monkeypatch.setattr(xbmc, 'Player', lambda: SimpleNamespace(isPlayingVideo=lambda: state.playing))
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda cond: cond in ('Window.IsActive(home)', 'System.HasNetwork'))
    monkeypatch.setattr(xbmc, 'executebuiltin', state.calls.append)
    monkeypatch.setattr(tmdb_init, 'ensure_tmdb_init', lambda: None)
    monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
    monkeypatch.setattr(catalog, '_am6b_tokyo_today', lambda: date(2026, 12, 30))
    with closing(cached.ProfileBoundCacheProxy()) as cache, cached.cache_profile(cached.request_profile()):
        monkeypatch.setattr(catalog, 'cache', cache)
        monkeypatch.setattr(cached, 'cache', cache)
        yield state


@pytest.mark.parametrize('legacy', [True, False])
def test_season_cover_retires_the_old_snapshot_without_refreshing_home(home, monkeypatch, legacy):
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    monkeypatch.setattr(season_cards, '_prepare_fetch', lambda: None)
    monkeypatch.setattr(season_cards, '_fetch', lambda identifier, _: dict(
        tmdb_id=identifier, season=2, poster_path='/season.jpg'))
    url = 'plugin://plugin.video.bobbi/?action=am6b_open_streaming_item&mode=tv&id=123'
    assert season_cards.enqueue_directory([(url, None, True)], home=True)
    assert len(home.calls) == 1 and 'am6b_refresh_season_cards' in home.calls.pop()
    if legacy:
        queue = MetadataQueue('season-cards')
        assert queue.replace(dict(ids=[123], origins=['home']))
    assert season_cards.hydrate()
    assert home.props[Rail.PUBLIC_VISIT] != 'first' and not home.calls
    assert season_cards.season_cover(123)['poster'] == '/season.jpg'
    assert not season_cards.enqueue_directory([(url, None, True)], home=True)
    assert not home.calls


@pytest.mark.parametrize('kind,page', [('catalog', 1), ('catalog', 2), ('search', 1)])
def test_anime_localization_is_cached_without_immediate_or_deferred_refresh(home, monkeypatch, kind, page):
    params = dict(category='Anime_Current_Quarter', query='show', page=page, languages='en-US')
    english = dict(results=[dict(id=123, name='English')])
    if kind == 'catalog':
        monkeypatch.setattr(catalog, '_fetch_catalog', lambda *_: english)
        assert catalog.hydrate_am6b_anime_catalog(params)
        pages = catalog._cached_anime_catalogs(params['category'], 'tv', page)
    else:
        monkeypatch.setattr(catalog, '_fetch_anime_search', lambda *_: english)
        assert catalog.hydrate_am6b_anime_search(params)
        pages = catalog._cached_anime_searches('show', 'tv', page)
    assert pages['en-US'] == english
    assert not home.calls and 'AM6B.FastPath.RefreshPending' not in home.props
    assert (home.props[Rail.PUBLIC_VISIT] != 'first') is (kind == 'catalog' and page == 1)


def test_anime_localization_does_not_publish_into_a_replacement_profile(home, monkeypatch):
    def switch(*_):
        home.root = home.root.parent / 'B'
        return dict(results=[dict(id=123, name='English')])
    monkeypatch.setattr(catalog, '_fetch_catalog', switch)
    assert catalog.hydrate_am6b_anime_catalog(dict(category='Anime_Current_Quarter', languages='en-US'))
    assert home.root.name == 'B' and not home.root.exists()
    assert home.props == {Rail.PUBLIC_VISIT: 'first'} and not home.calls


def test_preloader_resumes_a_deferred_query_without_reloading_home(home, monkeypatch):
    from lib.services import navigation_warmer, preloader
    home.playing = True
    monkeypatch.setattr(catalog, '_plugin_base_url', lambda: 'plugin://plugin.video.bobbi/')
    monkeypatch.setattr(catalog, '_fetch_catalog', lambda *_: pytest.fail('metadata during playback'))
    monkeypatch.setattr(navigation_warmer, 'resources_available', lambda: True)
    monkeypatch.setattr(xbmc, 'getGlobalIdleTime', lambda: 60)
    assert catalog.hydrate_am6b_anime_catalog(dict(category='Anime_Current_Quarter', languages='en-US'))
    assert not home.calls
    pending = catalog.AM6B_HYDRATION_PENDING_PREFIX + '0'
    command = home.props[pending]
    assert 'action=am6b_refresh_anime_catalog' in command
    home.playing = False
    home.props['AM6B.FastPath.RefreshPending'] = 'true'  # Left by an older invocation.
    worker = preloader.StartupPreloader()
    monkeypatch.setattr(worker.navigation, 'tick', lambda *_: None)
    assert worker._wait_until_safe(SimpleNamespace(abortRequested=lambda: False),
                                   SimpleNamespace(isPlaying=lambda: False))
    assert pending not in home.props and home.calls == ['RunPlugin(' + command + ')']
