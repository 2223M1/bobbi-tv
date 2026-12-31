"""Exercise actual Cinema movie/episode continuations without starting Kodi or a player."""
import json
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from bobbi_core.source_list_session import SourceListSession
from lib.clients import owned_sources
from lib.domain.torrent import TorrentStream
from lib.utils.general.cinema_source_rank import rank_sources
from test_search_filter_settings import entry_filters, pipeline
from test_source_incremental_ui import window
from test_cinema_prepared_index_resolve import prepared


@pytest.mark.parametrize('case', ['enabled', 'poster', 'forced', 'disabled', 'non_ui', 'rescrape', 'autoplay_context'])
@pytest.mark.parametrize('mode', ['movies', 'tv'])
def test_explicit_detail_play_uses_captured_settings_only(entry_filters, monkeypatch, case, mode):
    from bobbi_platform import playback_client
    from lib import search
    from lib.clients import cinema_ui
    from lib.clients.tmdb import anime_fast_catalog as catalog
    fx = entry_filters
    fx.write('A', dict(auto_play=case != 'disabled', auto_play_quality='4K'))
    monkeypatch.setattr(cinema_ui, 'is_ui_action', lambda: case != 'non_ui')
    monkeypatch.setattr(playback_client, 'capture', lambda: object())
    monkeypatch.setattr(playback_client, 'capture_transport', lambda **kw: object())
    import xbmcgui
    props = {}
    monkeypatch.setattr(xbmcgui, 'Window', lambda _: SimpleNamespace(
        getProperty=props.get, setProperty=props.__setitem__))
    monkeypatch.setattr(search.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=lambda seconds: False))
    monkeypatch.setattr(search.xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(search, 'set_content_type', lambda *a: None)
    monkeypatch.setattr(search, 'set_watched_title', lambda *a, **kw: None)
    monkeypatch.setattr(search, 'get_setting', lambda k, default=None: default)
    monkeypatch.setattr(search, 'close_busy_dialog', lambda: None)
    from bobbi_core.progressive_search import ProgressiveSearch
    monkeypatch.setattr(ProgressiveSearch, 'start', lambda self: None)
    observed = []
    def show(*a, source_session, auto_select_sources, **kw):
        observed.append((auto_select_sources, getattr(source_session, 'auto_quality', None)))
    monkeypatch.setattr(search, 'show_source_select', show)
    params = dict(mode=mode)
    if case != 'poster':
        params['bobbi_play'] = '1'
    if case == 'forced':
        params['force_select'] = 'True'
    if case in ('rescrape', 'autoplay_context'):
        params[case] = '1'
    if mode == 'movies':
        monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
        monkeypatch.setitem(catalog._GLOBAL_OPEN_DETAIL_MEM, 'am6b_open_detail_en_v1|movies|42',
                            {'id': 42, 'title': 'Fixture', 'external_ids': {}})
        assert catalog.handle_am6b_open_item(dict(params, id='42'))
    else:
        from lib.search import run_search_entry
        run_search_entry(dict(params, query='Fixture', ids=json.dumps({'tmdb_id': 42}),
                               tv_data=json.dumps({'season': 1, 'episode': 2})))
    assert observed == ([(True, 2160)] if case == 'enabled' else [(False, None)])


def test_auto_play_reuses_rank_evidence(window, monkeypatch):
    from unittest.mock import Mock
    from lib.domain import torrent
    from lib.utils.general import cinema_source_rank, source_resolution

    source = owned('a')
    window.source_session = SimpleNamespace(auto_quality=1080, indexed_transport=True)
    context = dict(mode='movies', query='Fixture', ids=dict(tmdb_id=42))
    identity = Mock(wraps=torrent.catalog_identity_matches)
    resolution = Mock(wraps=source_resolution.source_resolution)
    for module in (cinema_source_rank, torrent):
        monkeypatch.setattr(module, 'catalog_identity_matches', identity)
    for module in (cinema_source_rank, source_resolution):
        monkeypatch.setattr(module, 'source_resolution', resolution)
    assert window._eligible_for_auto_play(source, context)
    identity.assert_called_once_with(source, context)
    resolution.assert_called_once()
    source.reviewed = False  # Inferred associations still require a deliberate choice.
    assert not window._eligible_for_auto_play(source, context)


def owned(file_id):
    def call(*a, **kw):
        return dict(scope='scope', truncated=False, auto_group=file_id*64, items=[dict(file=file_id, name='Fixture 1080p.mkv',
                    libraries={}, version='a', size=2**30, stamp='stamp')])
    target = owned_sources.target_for(dict(tmdb_id=42), 'movies', {})
    return owned_sources.candidates((None, None, call), 'emby', target)[0]


def test_ok_owns_picker_before_the_click_and_only_the_click_can_select(window, monkeypatch):
    from bobbi_core import share_failure
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    context = window.item_information = dict(mode='movies', query='Fixture', ids=dict(tmdb_id=42))
    session = window.source_session = SourceListSession(context, lambda rows: rank_sources(rows, context))
    session.auto_quality, session.auto_prepared = 1080, None
    session.indexed_transport = (SimpleNamespace(is_current=lambda: True), None, None)
    window.source_pump = SimpleNamespace(scope_current=lambda: True)
    window._auto_select_pending, window._auto_select_deadline = True, float('inf')
    window._selection_locked = window._source_interacted = False
    window._empty_dialog, window._source_closed = 13042, Event()
    window.action_exitkeys_id, window.list_sources = {10, 92}, []
    window.getFocusId = lambda: 1300
    actions = []
    window._handle_quality_select_action = lambda: actions.append('quality')
    window._resolve_item = lambda row, **kw: actions.append(row.guid)
    session.publish(session.epoch, 'owned', state='RUNNING')
    ok = SimpleNamespace(getId=lambda: 7)
    window.onAction(ok)
    first = owned('a')
    window.list_sources = [first]
    session.publish(session.epoch, 'owned', [first], state='COMPLETE')
    window._maybe_auto_select()
    assert not actions and not session.confirmed
    assert window._source_interacted and not window._auto_select_pending and not window._empty_dialog
    window.onClick(1300)
    window._source_cursor = lambda: (session.key(first), 0)
    window.onAction(ok)
    assert actions == ['quality']
    window.onClick(1000)
    assert actions == ['quality', first.guid]


@pytest.mark.parametrize('case', ['eligible', 'multiple', 'partial', 'pending', 'timeout', 'hand',
                                   'back', 'missing_transport', 'quality', 'wrong', 'risk', 'generic',
                                   'stale', 'filtered', 'failed', 'profile', 'post_hand', 'post_back',
                                   'post_profile', 'post_disabled', 'post_reopened', 'missing_group',
                                   'same_copies', 'other_cut_filtered', 'late_alias'])
def test_automatic_choice_is_single_exact_and_revocable(window, monkeypatch, case):
    from bobbi_core import share_failure
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    ctx = window.item_information = dict(mode='movies', query='Fixture', ids=dict(tmdb_id=42))
    session = window.source_session = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    session.auto_quality = 2160 if case == 'quality' else 1080
    session.auto_prepared = None
    session.indexed_transport = (object(), None, None)
    if case.startswith('post_'):
        capture = session.capture
        def interrupt(*args, **kw):
            captured = capture(*args, **kw)
            if case == 'post_hand':
                window.handle_action(3, 1000)
            elif case == 'post_back':
                window._source_closed.set()
            elif case == 'post_profile':
                window.source_pump.scope_current = lambda: False
            elif case == 'post_disabled':
                session.auto_play_current = lambda: False
            elif case == 'post_reopened':
                session.reopen()
            return captured
        monkeypatch.setattr(session, 'capture', interrupt)
    window.source_pump = SimpleNamespace(scope_current=lambda: case != 'profile')
    window._auto_select_pending = True
    window._auto_select_deadline = 0 if case == 'timeout' else float('inf')
    window._selection_locked = window._source_interacted = False
    window._source_closed = Event()
    if case == 'missing_transport':
        session.indexed_transport = None
    window.filter_applied = case in ('filtered', 'other_cut_filtered')
    window._filtered_rows = lambda rows: rows[:1] if case == 'other_cut_filtered' else []
    first = owned('a')
    if case == 'missing_group':
        first.auto_group = ''
    if case == 'late_alias':
        take = session.capture
        def changed(*args, **kwargs):
            selected = take(*args, **kwargs)
            session.set_metadata(dict(catalog_aliases=['Other']))
            return selected
        monkeypatch.setattr(session, 'capture', changed)
    if case == 'wrong':
        first.catalogIdentity['tmdb_id'] = '43'
    elif case == 'stale':
        first.match['target']['key'] = 'tmdb:movie:43'
    elif case == 'risk':
        first.title += ' AV1'
    elif case == 'generic':
        first = TorrentStream(type='Direct', title=first.title, guid='other', catalogIdentity=first.catalogIdentity)
    window.list_sources = [first]
    if case in ('multiple', 'other_cut_filtered', 'same_copies'):
        second = owned('b')
        if case == 'same_copies':
            second.auto_group = first.auto_group
        elif case == 'other_cut_filtered':
            second.title, second.sourceReleaseNote = 'Fixture.2160p.mkv', 'Extended cut'
        window.list_sources.append(second)
    state = {'partial': 'PARTIAL', 'pending': 'RUNNING', 'timeout': 'RUNNING'}.get(case, 'COMPLETE')
    session.publish(session.epoch, 'owned-emby:1', window.list_sources, state=state)
    if case == 'hand':
        window.handle_action(3, 1000)
    elif case == 'back':
        window._source_closed.set()
    selected = []
    def resolve(source, **kw):
        selected.append(source)
        window._selection_locked = case != 'failed'
    window._resolve_item = resolve
    window._maybe_auto_select()
    window._maybe_auto_select()
    if case in ('eligible', 'failed', 'same_copies', 'partial', 'timeout'):
        assert selected == [replace(first, match=dict(first.match, auto_group=first.auto_group))]
        assert 'auto_group' not in first.match
    else:
        assert not selected
    assert bool(session.confirmed) is (case in ('eligible', 'same_copies', 'partial', 'timeout'))
    if case == 'failed':
        assert session.capture(session.epoch, session.key(first)) == first


@pytest.mark.parametrize('case', ['current', 'changed', 'unmeasured', 'unbound', 'account_error'])
def test_prepared_file_requires_current_account_and_bound_probe(prepared, window, monkeypatch, case):
    from bobbi_core import share_failure
    from bobbi_core.prepared_index import document
    from lib.clients.bobbi_library import find_sources
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    data = document(prepared[0], 'account')
    entry = data['titles'][0]['sources'][0]
    if case != 'unmeasured':
        entry['prepared_media_profile'] = dict(schema=1,
            video=dict(codec='h264', width=1920, height=1080, pixel_format='yuv420p',
                       transfer='not_reported', primaries='not_reported', frame_rate=[25, 1]),
            main_audio=dict(codec='aac', sample_rate=48000, channels=2, layout='stereo', bits=0, language='ja'),
            commentary_count=0, streams_sha256='a'*64)
    first, = find_sources(data, 1, 'tv', 1, 1)
    if case == 'unbound':
        first.title = 'Altered S01E01 1080p.mkv'
    ctx = window.item_information = dict(mode='tv', ids=dict(tmdb_id=1), tv_data=dict(season=1, episode=1))
    pool = window.source_session = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    pool.auto_quality = 1080
    def account_current(account):
        if case == 'account_error':
            raise RuntimeError('Account unavailable')
        return case != 'changed'
    pool.auto_prepared = SimpleNamespace(account='account', account_current=account_current)
    pool.publish(pool.epoch, '115-local-index', [first])
    window.source_pump = SimpleNamespace(scope_current=lambda: True)
    window._auto_select_pending = True
    window._selection_locked = window._source_interacted = False
    window._source_closed = Event()
    window.list_sources = [first]
    selected = []
    window._resolve_item = lambda source, **kw: selected.append(source)
    window._maybe_auto_select()
    assert selected == ([first] if case == 'current' else [])
    assert pool.confirmed is None
    assert pool.capture(pool.epoch, pool.key(first)) == first


@pytest.mark.parametrize('mode,filename,ordered,eligible', [
    ('tv', 'Fixture.S02E03.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E03.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E02-E03.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E02.S01E03.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E02.1080p.mkv', False, True),
    ('tv', 'Fixture.S01E02.Extras.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E02.花絮.1080p.mkv', False, False),
    ('tv', 'Fixture.S01E02.1080p.Behind.the.Scenes.mkv', False, False),
    ('movies', 'Fixture.2024.1080p.預告片.mkv', False, False),
    ('movies', 'Fixture.2024.1080p.样片.mkv', False, False),
    ('tv', 'Alias.S001E0002.1080p.mkv', False, True),
    ('tv', 'Fixture.S02E03.1080p.mkv', True, True),
    ('tv', 'Fixture.S02E04.1080p.mkv', True, False),
    ('tv', 'Fixture.S01E02.1080p.mkv', True, False),
    ('tv', 'Other.S01E02.1080p.mkv', False, False),
    ('tv', 'Fixture.1080p.mkv', False, False),
    ('movies', 'Fixture.1980.1080p.mkv', False, False),
    ('movies', 'Fixture.2024.1080p.mkv', False, True),
    ('movies', 'Alias.2023.UHD.2160p.mkv', False, True),
    ('movies', 'Alias.UHD.1080p.mkv', False, True),
    ('movies', 'Other.2024.1080p.mkv', False, False),
    ('movies', 'Fixture.2024.S01E02.1080p.mkv', False, False),
    ('movies', 'Fixture.1920x1080.mkv', False, True),
    ('movies', 'Fixture.1080p.'.ljust(160, 'x'), False, False),
    ('movies', 'Fixture.2024.1980.1080p.mkv', False, False),
])
def test_filename_disagreement_cannot_auto_handoff(window, monkeypatch, mode, filename, ordered, eligible):
    from bobbi_core import share_failure
    from bobbi_core.movie_years import MovieYears
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    tv = dict(season=1, episode=2) if mode == 'tv' else {}
    ctx = window.item_information = dict(mode=mode, query='Fixture', ids=dict(tmdb_id='42'), tv_data=tv)
    target = owned_sources.target_for(ctx['ids'], mode, tv)
    def call(*a, **kw):
        return dict(scope='scope', truncated=False, auto_group='1'*64, items=[dict(file='one', name=filename,
                    libraries={'1'*32: 'Library'}, version='version-a', size=2**30, stamp='stamp')])
    pool = window.source_session = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    pool.indexed_transport = (SimpleNamespace(is_current=lambda: True), None, call)
    pool.auto_quality = 2160 if '2160p' in filename else 1080
    pool.movie_years = MovieYears(42, 2024, (2023, 2024))
    metadata = dict(catalog_aliases=['Fixture', 'Alias'])
    if ordered:
        metadata['release_order'] = dict(season=2, episode=3, catalog_season=1, catalog_episode=2,
                                         order_digest='a'*64, provider_group='b'*24)
    pool.set_metadata(metadata)
    rows = owned_sources.candidates(pool.indexed_transport, 'emby', target)
    pool.publish(pool.epoch, 'owned-emby:1', rows)
    window.source_pump = SimpleNamespace(scope_current=lambda: True)
    window._auto_select_pending = True
    window._selection_locked = window._source_interacted = False
    window._source_closed = Event()
    window._pending_selection = None
    window.list_sources = list(rows)
    window._maybe_auto_select()
    assert bool(pool.confirmed) is eligible
    if eligible:
        assert window._pending_selection == replace(rows[0], match=dict(rows[0].match, auto_group=rows[0].auto_group))
    else:
        assert window._pending_selection is None
        assert pool.capture(pool.epoch, pool.key(rows[0])) == rows[0]


@pytest.mark.parametrize('mode,change,extra', [
    (mode, change, '') for mode in ('tv', 'movies') for change in ('unchanged', 'disable', 'quality')
] + [('movies', 'unchanged', marker) for marker in (
    'Episode.03.WEB-DL', 'E03-E09', 'S01.Complete.WEB-DL', 'S01E03', 'Trailer',
    'Behind.the.Scenes', 'Featurette', 'Making-Of', '幕后花絮', '第03集', 'Season.1',
    'S00.Complete.WEB-DL', 'S01.Complete.DD5.1.x264',
)])
def test_detail_through_real_search_and_stock_picker(entry_filters, monkeypatch, mode, change, extra):
    from bobbi_core import share_failure
    from bobbi_core.movie_years import MovieYears
    from bobbi_platform import playback_client, prepared_sessions
    from lib import search, pan_playback
    from lib.clients import cinema_ui, mdsub_provider
    from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata, movie_years
    from lib.clients.tmdb.utils import utils as tmdb
    from lib.gui.source_select import SourceSelect
    entry_filters.write('A', dict(auto_play=True, auto_play_quality='1080p'))
    monkeypatch.setattr(cinema_ui, 'is_ui_action', lambda: True)
    import xbmcgui
    props = {}
    monkeypatch.setattr(xbmcgui, 'Window', lambda _: SimpleNamespace(
        getProperty=props.get, setProperty=props.__setitem__))
    monkeypatch.setattr(search.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=lambda seconds: False))
    monkeypatch.setattr(search.xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(search, 'get_setting', lambda k, default=None: default)
    monkeypatch.setattr(search, 'close_busy_dialog', lambda: None)
    monkeypatch.setattr(search, 'set_content_type', lambda *a: None)
    monkeypatch.setattr(search, 'set_watched_title', lambda *a, **kw: None)
    monkeypatch.setattr(search, 'reconcile_source_selection', lambda **kw: None)
    monkeypatch.setattr(search, '_build_search_cache_scope', lambda *a: 'fixture')
    monkeypatch.setattr(search, '_build_title_fallback_queries', lambda *a, **kw: ['Fixture'])
    monkeypatch.setattr(search, 'build_media_metadata', lambda *a, **kw: {})
    monkeypatch.setattr(search, '_submit_search_tasks_managed', lambda *a, **kw: None)
    monkeypatch.setattr(search, '_infer_tmdb_year', lambda *a, **kw: 2024)
    monkeypatch.setattr(search, '_movie_catalog_context', lambda *a: dict(
        tmdb_id=42, aliases=['Fixture'], evidence=MovieYears(42, 2024, (2024,))) if mode == 'movies' else None)
    monkeypatch.setattr(movie_years, 'cached_movie_years', lambda *a: None)
    monkeypatch.setattr(frontend_metadata, 'source_window', lambda *a: {})
    monkeypatch.setattr(tmdb, 'get_tmdb_media_details', lambda *a: dict(id=42, title='Fixture', name='Fixture'))
    monkeypatch.setattr(mdsub_provider, 'find_sources', lambda *a: [])
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    monkeypatch.setattr(prepared_sessions, 'capture', lambda *a, **kw: None)
    monkeypatch.setattr(owned_sources, 'has_index', lambda *a: True)
    def call(action, body, **kw):
        assert action == 'catalog_picker_variants' and set(body) == {'target'}
        marker = '2024' if mode == 'movies' else 'S01E02'
        if extra:
            marker += '.' + extra
        return dict(scope='scope', truncated=False, auto_group='1'*64, items=[dict(file='one', name=f'Fixture.{marker}.1080p.mkv',
                    route=dict(provider='emby', scope='scope'),
                    libraries={'1'*32: 'Library'}, version='version-a', size=2**30, stamp='stamp')])
    client = object()
    monkeypatch.setattr(playback_client, 'capture', lambda: client)
    monkeypatch.setattr(playback_client, 'capture_transport', lambda binding: (binding, client, call))
    selected = []
    monkeypatch.setattr(pan_playback, 'indexed', lambda params, **kw: selected.append((params, kw)) or True)
    def tick(self):
        self.source_pump.thread.join(3)
        assert not self.source_pump.thread.is_alive()
        pool = self.source_session
        assert pool.providers and all(row['state'] == 'COMPLETE' for row in pool.providers.values()), pool.providers
        self.list_sources = [row for _, row in pool.snapshot()['entries']]
        self._source_closed = Event()
        if change != 'unchanged':
            entry_filters.write('A', dict(auto_play=change != 'disable',
                                          auto_play_quality='4K' if change == 'quality' else '1080p'))
        self._maybe_auto_select()
        if extra:
            assert pool.confirmed is None and self._pending_selection is None
            assert len(self.list_sources) == 1
            assert pool.inspect(pool.epoch, pool.key(self.list_sources[0])) == self.list_sources[0]
    monkeypatch.setattr(SourceSelect, '_run_progressive_window', tick)
    if mode == 'movies':
        monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
        monkeypatch.setitem(catalog._GLOBAL_OPEN_DETAIL_MEM, 'am6b_open_detail_en_v1|movies|42',
                            {'id': 42, 'title': 'Fixture', 'external_ids': {}})
        assert catalog.handle_am6b_open_item(dict(mode=mode, id='42', bobbi_play='1'))
    else:
        from lib.search import run_search_entry
        run_search_entry(dict(mode=mode, bobbi_play='1', query='Fixture', ids=json.dumps({'tmdb_id': 42}),
                               tv_data=json.dumps({'season': 1, 'episode': 2})))
    if change != 'unchanged' or extra:
        assert not selected
        return
    assert len(selected) == 1
    params, options = selected[0]
    assert params == dict(scope='scope', object_id='one', provider='emby')
    assert options['single']['picker_match']['stamp'] == 'stamp'
    assert options['single']['picker_match']['auto_group'] == '1'*64
    assert options['transport'][1:] == (client, call)
    assert set(options) == {'single', 'transport', 'request_sink'}


@pytest.mark.parametrize('title', ['Episode 50', 'Behind the Scenes', 'The Interview', 'Featurette'])
def test_literal_film_title_is_not_a_supplement_marker(title):
    from bobbi_core.movie_years import MovieYears
    from lib.utils.general.cinema_source_rank import automatic_filename_matches
    ctx = dict(mode='movies', ids={'tmdb_id': 42}, catalog_aliases=[title])
    source = TorrentStream(title=title.replace(' ', '.') + '.2024.1080p.mkv')
    assert automatic_filename_matches(source, ctx, MovieYears(42, 2024, (2024,)))
