"""Bug #2 concurrent stress test, search_planner 1-read/1-unpickle proofs, and streaming search Back cancel."""
import json
from threading import Event, Thread
import time
from types import SimpleNamespace

import pytest


def test_bug2_concurrent_setup_and_snapshot_ranking_zero_race(tmp_path, monkeypatch):
    """Hammer session.snapshot() + local worker publishes concurrently while setup()
    promotes SearchIdentityState atomically under session.lock.
    """
    from lib import search
    from lib.clients import bobbi_library, catalog_providers, mdsub_provider
    from lib.clients.tmdb import episode_order
    from lib.clients.tmdb.utils import utils as tmdb
    from lib.domain.torrent import TorrentStream
    from lib.utils.general import cinema_source_rank
    from bobbi_core import share_failure
    from bobbi_platform import paths

    monkeypatch.setattr(paths, '_translated_profile_root', lambda name: tmp_path / name)
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    monkeypatch.setattr(search.xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(search, 'get_setting', lambda k, default=None: {
        'jackett_enabled': False, 'indexers_total_results': 100,
        'torrent_enable': True, 'thread_number': 4, 'cache_enabled': False,
    }.get(k, default if default is not None else False))
    monkeypatch.setattr(search, 'capture_settings', lambda profile, current: search.get_setting)
    monkeypatch.setattr(search, 'reconcile_source_selection', lambda **kw: [])
    monkeypatch.setattr(search, '_build_search_cache_scope', lambda *a: 'stress-scope')
    monkeypatch.setattr(episode_order, 'release_pair', lambda *a: None)
    monkeypatch.setattr(catalog_providers, 'submit_catalogs', lambda *a, **kw: None)
    monkeypatch.setattr(catalog_providers, 'provider_for', lambda row: None)
    monkeypatch.setattr(bobbi_library, 'load_index', lambda **kw: {'titles': []})
    monkeypatch.setattr(bobbi_library, 'find_sources', lambda *a: [])

    def rich_metadata(ids, mode, **kw):
        return {f'k{i}': f'v{i}' for i in range(60)}

    def slow_details(tmdb_id, mode):
        time.sleep(0.002)
        return dict(
            id=int(tmdb_id),
            name='Stress Show',
            original_name='Stress Show',
            genres=[{'id': 16}],
            translations={'translations': [{'iso_639_1': 'en', 'data': {'name': 'Stress Show EN'}}]},
        )

    monkeypatch.setattr(search, 'build_media_metadata', rich_metadata)
    monkeypatch.setattr(tmdb, 'get_tmdb_media_details', slow_details)
    monkeypatch.setattr(mdsub_provider, 'find_sources', lambda *a, **kw: [
        TorrentStream(
            title=f'Stress Show S01E01 Cut {i} 1080p',
            type='Direct',
            indexer='漫迪 MDsub',
            guid=f'mdsub:stress-{i}',
            url=f'https://pan.mdsub.top/api/raw?path=/show/cut-{i}.mkv',
        )
        for i in range(8)
    ])

    errors = []

    def strict_rank(rows, context, *, movie_years=None, scores=None):
        try:
            items = list(context.items())
            for _ in range(5):
                for k, v in context.items():
                    assert k is not None
            assert len(items) == len(context)
        except Exception as exc:
            errors.append(exc)
            raise
        return rows

    monkeypatch.setattr(cinema_source_rank, 'rank_sources', strict_rank)

    for _ in range(12):
        session, pump = search._create_source_search(
            {}, 'Stress Show', {'tmdb_id': 777}, 'tv', 'tv',
            {'season': 1, 'episode': 1}, False, '', search.SearchVariant.DEFAULT,
            search.TITLE_LANGUAGE_LOCALIZED_FIRST, 2024, False, {}, [],
        )
        stop_readers = Event()

        def reader():
            while not stop_readers.is_set():
                try:
                    snap = session.snapshot()
                    assert isinstance(snap['metadata'], dict)
                    time.sleep(0.0005)
                except Exception as exc:
                    errors.append(exc)
                    return

        readers = [Thread(target=reader, daemon=True) for _ in range(3)]
        for t in readers:
            t.start()
        try:
            pump.start()
            pump.thread.join(5)
            assert not pump.thread.is_alive()
        finally:
            stop_readers.set()
            for t in readers:
                t.join(2)
            pump.cancel()

    assert errors == [], f'Concurrent mutation race detected: {errors!r}'


def test_source_manager_selection_read_once_across_full_search_and_retries(monkeypatch):
    from lib import search
    from lib import search_planner as planner
    from lib.utils.source_manager import reconcile_source_selection

    stremio_addons = [
        SimpleNamespace(
            key=lambda i=i: f'stremio-addon-{i}',
            url=lambda i=i: f'https://stremio-{i}.example.test',
            manifest=SimpleNamespace(name=f'Stremio {i}', id=f'stremio.{i}'),
        )
        for i in range(4)
    ]
    nuvio_addons = [
        SimpleNamespace(
            key=lambda i=i: f'nuvio-addon-{i}',
            url=lambda i=i: f'https://nuvio-{i}.example.test',
            manifest=SimpleNamespace(name=f'Nuvio {i}', id=f'nuvio.{i}'),
        )
        for i in range(2)
    ]
    selection_list = (
        ['Jackett', 'Prowlarr', 'Burst', 'Jackgram', 'Easynews', 'External Scraper']
        + [f'Stremio:stremio-addon-{i}' for i in range(4)]
        + [f'Nuvio:nuvio-addon-{i}' for i in range(2)]
    )
    store = {
        'source_manager_selection': json.dumps(selection_list),
        'source_manager_known_keys': json.dumps(selection_list),
        'stremio_addons': json.dumps([a.key() for a in stremio_addons]),
        'nuvio_addons': json.dumps([a.key() for a in nuvio_addons]),
        'stremio_addon_aliases': {'stremio-addon-0': 'My Stremio 0'},
    }
    reads = {}

    class CountingBackend:
        def get(self, key, *a, **kw):
            reads[key] = reads.get(key, 0) + 1
            return store.get(key)

        def set(self, key, value, *a, **kw):
            store[key] = value

    monkeypatch.setattr(planner, 'get_selected_stream_addons', lambda *a: list(stremio_addons))
    monkeypatch.setattr(planner, 'get_selected_stream_addon_records', lambda *a: [{'key': a.key()} for a in nuvio_addons])
    monkeypatch.setattr(planner, 'get_selected_nuvio_stream_addons', lambda *a: list(nuvio_addons))
    monkeypatch.setattr(planner, '_get_stremio_aliases', lambda key, backend=None: backend.get(key) or {})
    monkeypatch.setattr('lib.utils.user_sources.cache_scope_suffix', lambda *a, **kw: '')

    settings_map = {
        'jackett_enabled': True, 'prowlarr_enabled': True, 'jacktookburst_enabled': True,
        'jackgram_enabled': True, 'easynews_enabled': True, 'external_scraper_enabled': True,
        'stremio_enabled': True, 'nuvio_enabled': True, 'external_scraper_module_name': 'External Scraper',
    }
    setting = lambda k, default=None: settings_map.get(k, default)

    backend = CountingBackend()
    proxy, snapshot = planner.load_validated_search_config(
        backend, setting, reconcile_fn=reconcile_source_selection
    )
    scope = search._build_search_cache_scope('', proxy, setting)
    assert len(scope) == 64

    submitted = []
    manager = SimpleNamespace(
        submit_task=lambda name, key, fn, *a, **kw: submitted.append((name, key)),
        deadline=time.monotonic() + 30,
        cancelled=Event(),
    )
    for _ in range(3):
        search._submit_search_tasks_managed(
            manager, None, 'Fixture', 'tv', 'tv', 1, 1,
            {'tmdb_id': 123, 'imdb_id': 'tt1234567'}, '', 123, 'tt1234567',
            cache_backend=proxy, settings_getter=setting, selection_snapshot=snapshot,
        )

    assert len(submitted) == 12 * 3
    assert submitted[6][0] == 'My Stremio 0'
    assert reads['source_manager_selection'] == 1
    assert reads['stremio_addon_aliases'] == 1


def test_tmdb_details_derived_in_single_unpickle_for_movie_and_tv(monkeypatch):
    from lib import search_planner as planner
    from lib.clients.tmdb import movie_years, tv_ended_window
    from lib.api.tmdbv3api.tmdb import TMDb

    lang = TMDb().language
    movie_detail = {
        'id': 438631,
        'title': '沙丘',
        'original_title': 'Dune',
        'release_date': '2021-10-01',
        'imdb_id': 'tt1160419',
        'translations': {'translations': [{'iso_639_1': 'en', 'data': {'title': 'Dune'}}]},
        'alternative_titles': {'titles': [{'title': 'Dune: Part One'}]},
        'release_dates': {'results': [{'release_dates': [{'type': 3, 'release_date': '2021-10-22'}]}]},
    }
    tv_detail = {
        'id': 94605,
        'name': '双城之战',
        'original_name': 'Arcane',
        'first_air_date': '2021-11-06',
        'last_air_date': '2024-11-23',
        'status': 'Ended',
        'in_production': False,
        'number_of_seasons': 2,
        'seasons': [
            {'season_number': 1, 'air_date': '2021-11-06', 'episode_count': 9},
            {'season_number': 2, 'air_date': '2024-11-09', 'episode_count': 9},
        ],
        'translations': {'translations': [{'iso_639_1': 'en', 'data': {'name': 'Arcane'}}]},
        'alternative_titles': {'results': []},
    }
    store = {
        f'movie-years303|movie_details|438631|{lang}': movie_detail,
        'am6b_details283|' + json.dumps(['tv_details', {'id': 94605}, lang], sort_keys=True): {
            'fetched': time.time(),
            'data': tv_detail,
        },
    }
    gets = []

    def fake_get(key=None, *a, **kw):
        gets.append(key)
        return store.get(key)

    monkeypatch.setattr(planner.cache, 'get', fake_get)
    monkeypatch.setattr('lib.db.cached.cache.get', fake_get)

    raw_movie, complete_movie = planner.read_cached_tmdb_details({'tmdb_id': 438631}, 'movies')
    assert complete_movie is True and len(gets) == 1
    derived_movie = planner.movie_identity_from_details(raw_movie, 438631)
    assert len(gets) == 1
    assert derived_movie == movie_years.cached_movie_identity(438631)

    gets.clear()
    raw_tv, complete_tv = planner.read_cached_tmdb_details({'tmdb_id': 94605}, 'tv')
    assert complete_tv is True
    detail_reads = [k for k in gets if k.startswith('am6b_details283|')]
    derived_tv = planner.tv_completed_from_details(raw_tv, {'tmdb_id': 94605}, {'season': 1, 'episode': 1})
    assert [k for k in gets if k.startswith('am6b_details283|')] == detail_reads
    assert derived_tv == tv_ended_window.cached_window({'tmdb_id': 94605}, {'season': 1, 'episode': 1})


def test_streaming_search_request_budget_back_cancel_and_error_guard(monkeypatch):
    from bobbi_core import metadata_transport
    from lib.clients.tmdb import anime_fast_catalog as catalog

    ended = []
    aborted = [False]
    props = {}
    observed_scope = []

    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 23)
    monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
    monkeypatch.setattr(catalog, 'kodilog', lambda *a, **kw: None)
    monkeypatch.setattr(catalog, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: aborted[0]),
        getSkinDir=lambda: 'skin.bobbi.cinema',
        getCondVisibility=lambda *_: False,
        executebuiltin=lambda *_: None,
        LOGWARNING=2,
    ))
    monkeypatch.setattr(catalog, 'xbmcgui', SimpleNamespace(
        Window=lambda *_: SimpleNamespace(getProperty=lambda k: props.get(k, '')),
    ))
    monkeypatch.setattr(catalog, 'xbmcplugin', SimpleNamespace(
        endOfDirectory=lambda h, **kw: ended.append((h, kw)),
        addDirectoryItems=lambda h, rows: pytest.fail('cancelled search must not publish items') if rows else True,
        setContent=lambda *a: None,
        setPluginCategory=lambda *a: None,
    ))

    def fake_load(kind, section, page, query='', refresh=False):
        scope = metadata_transport._request_scope.get()
        assert scope is not None, 'TMDB search must execute inside request_budget'
        deadline, cancel_fn, quiet = scope
        observed_scope.append((deadline - time.monotonic(), quiet, cancel_fn()))
        props['Bobbi.CancelRead'] = 'true'
        assert cancel_fn() is True
        return None

    monkeypatch.setattr(catalog, '_load_streaming_page', fake_load)
    assert catalog.handle_am6b_streaming_search({'section': 'multi', 'query': 'Dune', 'page': '1'}) is True
    assert len(observed_scope) == 1
    assert 0 < observed_scope[0][0] <= catalog.AM6B_STREAMING_SEARCH_BUDGET_SECONDS + 0.5
    assert observed_scope[0][1] is True and observed_scope[0][2] is False
    assert ended == [(23, {'succeeded': False, 'cacheToDisc': False})]

    props.clear()
    ended.clear()
    monkeypatch.setattr(catalog, '_safe_fetch', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('unexpected')))
    assert catalog.handle_am6b_streaming_search({'section': 'multi', 'query': 'Dune', 'page': '1'}) is True
    assert ended == [(23, {'succeeded': False, 'cacheToDisc': False})]
