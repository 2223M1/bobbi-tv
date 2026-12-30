"""Run the actual foreground route against a temporary profile and Kodi callbacks."""
from contextlib import closing, nullcontext
from datetime import date
from threading import Barrier, Event, current_thread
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


@pytest.fixture(params=['metadata', 'seasons', 'anime', 'anime_search'])
def queued_refresh(request, home, monkeypatch):
    """Capture the real RunPlugin URL and replay it as a fresh invocation."""
    import sys
    from lib import router
    monkeypatch.setattr(catalog, '_plugin_base_url', lambda: 'plugin://plugin.video.bobbi/')
    monkeypatch.setattr(cached.cache, 'get', lambda _: None)
    home.writes = []
    monkeypatch.setattr(cached.cache, 'set', lambda key, *_: home.writes.append(key))
    home.lane = request.param
    if home.lane == 'metadata':
        monkeypatch.setattr(frontend_metadata, '_pending', {})
        monkeypatch.setattr(frontend_metadata, '_pending_queue', None)
        for i in range(1, 4):
            frontend_metadata._request(f'tv:{i}', True)
        frontend_metadata.flush()
    elif home.lane == 'seasons':
        url = 'plugin://plugin.video.bobbi/?action=am6b_open_streaming_item&mode=tv&id='
        assert season_cards.enqueue_directory([(url + str(i), None, True) for i in range(1, 4)])
    elif home.lane == 'anime':
        assert catalog._schedule_missing_catalog_locales('Anime_Current_Quarter', 'tv', 1, {'zh-CN': {}})
    else:
        assert catalog._schedule_missing_search_locales('fixture', 'tv', 1, {'zh-CN': {}})
    command, = home.calls
    home.calls.clear()
    assert str(home.root) not in command
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?' + command.partition('?')[2][:-1]])
    return router.addon_router


@pytest.mark.parametrize('event', ['abort', 'closed', 'profile', 'complete'])
def test_metadata_runplugin_rechecks_owner_inside_each_transport(home, queued_refresh, event, monkeypatch):
    from bobbi_core import metadata_transport
    from lib.api.tmdbv3api.tmdb import TMDb
    import json
    stopped, monitors, calls, observations = Event(), [], [], []
    def monitor():
        monitors.append(current_thread())
        return SimpleNamespace(abortRequested=stopped.is_set)
    monkeypatch.setattr(xbmc, 'Monitor', monitor)
    monkeypatch.setattr(TMDb, '_config', {'api_key': 'offline', 'cache': False})
    def during_read():
        if event == 'abort':
            stopped.set()
        elif event == 'closed':
            home.props[Rail.PUBLIC_VISIT] = ''
        elif event == 'profile':
            home.root = home.root.parent / 'B'
        else:
            home.props[Rail.PUBLIC_VISIT] = 'sibling-snapshot'
    workers = 1 if home.lane == 'metadata' else 2
    barrier = Barrier(workers, action=during_read, timeout=3)
    def fetch(url, _, *, cancelled, **kwargs):
        calls.append(current_thread())
        if len(calls) <= workers:
            barrier.wait()
        observations.append(cancelled())
        if event == 'abort':
            raise metadata_transport.MetadataError('CANCELLED')
        # A completed read can arrive after the profile or service has gone.
        data = {'results': []}
        if home.lane in ('metadata', 'seasons'):
            data = dict(id=int(url.partition('?')[0].rsplit('/', 1)[1]), number_of_seasons=2,
                        seasons=[dict(season_number=2, air_date='2020-01-01')])
        return dict(status=200, body=json.dumps(data).encode(), headers={}, route='fixture')
    monkeypatch.setattr(metadata_transport, 'fetch', fetch)
    queued_refresh()
    assert monitors == [current_thread()]
    assert not any(t.is_alive() for t in calls if t is not current_thread())
    assert not home.calls and metadata_transport.request_remaining(1) == 1
    if event == 'complete':
        expected = 3 if home.lane in ('metadata', 'seasons') else 2
        assert observations == [False] * expected and len(home.writes) == expected
    else:
        assert observations == [True] * workers and not home.writes
        assert home.props[Rail.PUBLIC_VISIT] == ('' if event == 'closed' else 'first')


@pytest.mark.parametrize('event', ['closed', 'new_profile', 'unloaded'])
def test_dispatched_before_shutdown_but_entered_after_abort(home, queued_refresh, event, monkeypatch):
    from bobbi_core import metadata_transport
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    # A newly registered Kodi monitor cannot observe the earlier abort.
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(MetadataQueue, 'lock', lambda *_: pytest.fail('late worker opened a queue'))
    monkeypatch.setattr(metadata_transport, 'fetch', lambda *_a, **_kw: pytest.fail('late request'))
    if event == 'closed':
        home.props[Rail.PUBLIC_VISIT] = ''
    elif event == 'unloaded':
        def released(_):
            raise RuntimeError('window unavailable')
        monkeypatch.setattr(xbmcgui, 'Window', released)
    else:
        home.root = home.root.parent / 'B'
    before = home.props.copy()
    with cached.cache_profile(None):
        queued_refresh()
    assert not home.calls and not home.writes and home.props == before


@pytest.mark.parametrize('module,name', [(frontend_metadata, 'frontend-metadata'), (season_cards, 'season-cards')])
def test_abort_after_last_result_cannot_dispatch_a_successor(home, monkeypatch, module, name):
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    stopped = Event()
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=stopped.is_set))
    queue = MetadataQueue(name)
    selected = 'tv:1' if module is frontend_metadata else 1
    assert module._queue(queue, [selected])
    take = module._queue
    def on_release(queue, **kwargs):
        if not kwargs.get('take'):
            stopped.set()
            return dict(pending=[selected])
        return take(queue, **kwargs)
    monkeypatch.setattr(module, '_queue', on_release)
    monkeypatch.setattr(module, '_fetch', lambda *_: {'id': 1})
    module.hydrate()
    assert stopped.is_set() and not home.calls


def test_cold_streaming_shelf_propagates_abort_to_transport_and_ends_once(home, monkeypatch):
    from bobbi_core import metadata_transport
    from lib.api.tmdbv3api.tmdb import TMDb
    stopped, reads, ended = Event(), [], []
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=stopped.is_set))
    monkeypatch.setattr(TMDb, '_config', {'api_key': 'offline'})
    monkeypatch.setattr(xbmcplugin, 'endOfDirectory', lambda _, **kw: ended.append(kw['succeeded']))
    def fetch(*args, cancelled, **kwargs):
        stopped.set()
        reads.append(cancelled())
        raise metadata_transport.MetadataError('CANCELLED')
    monkeypatch.setattr(metadata_transport, 'fetch', fetch)
    assert catalog.handle_am6b_streaming_catalog(dict(section='tv', rail='popular_tv'))
    assert reads == [True] and ended == [False] and not home.calls


@pytest.mark.parametrize('legacy', [True, False])
def test_season_cover_retires_the_old_snapshot_without_refreshing_home(home, monkeypatch, legacy):
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    monkeypatch.setattr(season_cards, '_prepare_fetch', lambda: None)
    monkeypatch.setattr(season_cards, '_fetch', lambda identifier, _: dict(
        tmdb_id=identifier, season=2, poster_path='/season.jpg'))
    url = 'plugin://plugin.video.bobbi/?action=am6b_open_streaming_item&mode=tv&id=123'
    assert season_cards.enqueue_directory([(url, None, True)])
    assert len(home.calls) == 1 and 'am6b_refresh_season_cards' in home.calls.pop()
    if legacy:
        queue = MetadataQueue('season-cards')
        assert queue.replace(dict(ids=[123], origins=['home']))
    assert season_cards.hydrate()
    assert home.props[Rail.PUBLIC_VISIT] != 'first' and not home.calls
    assert season_cards.season_cover(123)['poster'] == '/season.jpg'
    assert not season_cards.enqueue_directory([(url, None, True)])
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
    monitor = SimpleNamespace(abortRequested=lambda: False)
    worker = preloader.StartupPreloader(monitor)
    monkeypatch.setattr(worker.navigation, 'tick', lambda *_: None)
    assert worker._wait_until_safe(monitor, SimpleNamespace(isPlaying=lambda: False))
    assert pending not in home.props and home.calls == ['RunPlugin(' + command + ')']


@pytest.fixture
def preload(home, monkeypatch):
    from bobbi_platform.stop_monitor import StopMonitor
    from lib.services import navigation_warmer, preloader
    stopped = Event()
    player = SimpleNamespace(isPlaying=lambda: home.playing, isPlayingVideo=lambda: home.playing)
    monitor = StopMonitor(stopped, SimpleNamespace(abortRequested=lambda: False), player)
    loader = preloader.StartupPreloader(monitor)
    monkeypatch.setattr(preloader, 'AM6B_PRELOAD_STARTUP_GRACE_SECONDS', 0)
    monkeypatch.setattr(preloader, 'AM6B_CATALOG_REFRESH_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(navigation_warmer, 'resources_available', lambda: True)
    monkeypatch.setattr(xbmc, 'getGlobalIdleTime', lambda: 60)
    monkeypatch.setattr(xbmc, 'Player', lambda: home.calls.append('new player') or player)
    monkeypatch.setattr(loader.navigation, 'tick', lambda *_: None)
    monkeypatch.setattr(catalog, 'cache', SimpleNamespace(get=lambda _: None,
                        set=lambda *args: home.calls.append('write')))
    for name in ('_fetch_catalog', '_fetch_streaming_page'):
        monkeypatch.setattr(catalog, name, lambda *_: home.calls.append('fetch') or {})
    return loader, stopped


@pytest.mark.parametrize('stage', ['startup', 'refresh', 'read', 'clear', 'replaced'])
def test_preloader_stop_preserves_pending_hydration_and_does_not_launch_more_work(
        home, preload, stage, monkeypatch):
    loader, stopped = preload
    key = catalog.AM6B_HYDRATION_PENDING_PREFIX + '0'
    pending = 'plugin://plugin.video.bobbi/?action=am6b_refresh_anime_catalog'
    replacement = 'plugin://plugin.video.bobbi/?action=am6b_refresh_anime_search'
    if stage == 'refresh':
        # First pass has nothing missing. Only the periodic pass would fetch.
        monkeypatch.setattr(catalog.cache, 'get', lambda _: {})
    window = xbmcgui.Window(10000)
    if stage in ('read', 'clear', 'replaced'):
        name = 'getProperty' if stage == 'read' else 'clearProperty'
        original = getattr(window, name)
        def stop_on_property(key):
            stopped.set()
            result = original(key)
            if stage == 'replaced':
                home.props[key] = replacement
            return result
        monkeypatch.setattr(window, name, stop_on_property)
    ticks = 0
    def tick(*_):
        nonlocal ticks
        ticks += 1
        assert ticks <= 2
        if stage == 'refresh' and ticks == 1:
            return
        home.props[key] = pending
        if stage in ('startup', 'refresh'):
            stopped.set()
    monkeypatch.setattr(loader.navigation, 'tick', tick)
    loader._preload()
    assert stopped.is_set() and not home.calls
    assert home.props[key] == (replacement if stage == 'replaced' else pending)


@pytest.mark.parametrize('cancel', [False, True])
def test_preloader_reuses_resident_player_and_rechecks_stop_in_each_pool_job(
        home, preload, cancel, monkeypatch):
    from bobbi_core.metadata_transport import request_remaining
    loader, stopped = preload
    entered, release = Event(), Event()
    requests, writes, budgets = [], [], []
    def fetch(category, *_):
        requests.append(category)
        if len(requests) == 2:
            entered.set()
        assert release.wait(3)
        budgets.append(request_remaining(1))
        return {}
    def save(key, *_):
        writes.append(key)
        if len(writes) == 4:
            stopped.set()
    monkeypatch.setattr(catalog, '_fetch_catalog', fetch)
    monkeypatch.setattr(catalog, '_fetch_streaming_page', fetch)
    monkeypatch.setattr(catalog.cache, 'set', save)
    worker = loader.run()
    try:
        assert entered.wait(2)
        if cancel:
            stopped.set()
        release.set()
        worker.join(2)
        assert not worker.is_alive()
    finally:
        stopped.set()
        release.set()
        worker.join(3)
    assert not home.calls
    assert len(requests) == (2 if cancel else 4)
    assert len(writes) == (0 if cancel else 4)
    assert budgets == ([0, 0] if cancel else [1] * 4)
