"""Exercise actual Cinema movie/episode continuations without starting Kodi or a player."""
import json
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


@pytest.mark.parametrize('case', ['enabled', 'poster', 'forced', 'disabled', 'non_ui'])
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
    if mode == 'movies':
        monkeypatch.setattr(catalog, '_ensure_tmdb_key', lambda: None)
        monkeypatch.setitem(catalog._GLOBAL_OPEN_DETAIL_MEM, 'am6b_open_detail_en_v1|movies|42',
                            {'id': 42, 'title': 'Fixture', 'external_ids': {}})
        assert catalog.handle_am6b_open_item(dict(params, id='42'))
    else:
        from lib import navigation
        navigation.search(dict(params, query='Fixture', ids=json.dumps({'tmdb_id': 42}),
                               tv_data=json.dumps({'season': 1, 'episode': 2})))
    assert observed == ([(True, 2160)] if case == 'enabled' else [(False, None)])


def owned(file_id):
    def call(*a, **kw):
        return dict(scope='scope', truncated=False, items=[dict(file=file_id, name='Fixture 1080p.mkv',
                    libraries={}, version='a', size=2**30, stamp='stamp')])
    target = owned_sources.target_for(dict(tmdb_id=42), 'movies', {})
    return owned_sources.candidates((None, None, call), 'emby', target)[0]


@pytest.mark.parametrize('case', ['eligible', 'multiple', 'partial', 'pending', 'timeout', 'hand',
                                   'back', 'non_native', 'quality', 'wrong', 'risk', 'generic',
                                   'stale', 'filtered', 'failed', 'profile'])
def test_automatic_choice_is_single_exact_and_revocable(window, monkeypatch, case):
    from bobbi_core import share_failure
    monkeypatch.setattr(share_failure, 'account_scope', lambda **kw: None)
    ctx = window.item_information = dict(mode='movies', query='Fixture', ids=dict(tmdb_id=42))
    session = window.source_session = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    session.auto_quality = 2160 if case == 'quality' else 1080
    session.auto_prepared = None
    session.indexed_transport = (object(), None, None)
    window.source_pump = SimpleNamespace(scope_current=lambda: case != 'profile')
    window._auto_select_pending = True
    window._auto_select_deadline = 0 if case == 'timeout' else float('inf')
    window._selection_locked = window._source_interacted = False
    window._source_closed = Event()
    window._native_owner = case != 'non_native'
    window.filter_applied = case == 'filtered'
    window._filtered_rows = lambda rows: []
    first = owned('a')
    if case == 'wrong':
        first.catalogIdentity['tmdb_id'] = '43'
    elif case == 'stale':
        first.match['target']['key'] = 'tmdb:movie:43'
    elif case == 'risk':
        first.title += ' AV1'
    elif case == 'generic':
        first = TorrentStream(type='Direct', title=first.title, guid='other', catalogIdentity=first.catalogIdentity)
    window.list_sources = [first, owned('b')] if case == 'multiple' else [first]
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
    assert selected == ([first] if case in ('eligible', 'failed') else [])
    assert bool(session.confirmed) is (case == 'eligible')
    if case == 'failed':
        assert session.capture(session.epoch, session.key(first)) == first


@pytest.mark.parametrize('case', ['current', 'changed', 'unmeasured', 'unbound'])
def test_prepared_file_requires_current_account_and_bound_probe(prepared, window, monkeypatch, case):
    from bobbi_core import share_failure
    from lib.cinema.prepared_index import document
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
    pool.auto_prepared = SimpleNamespace(account='account', account_current=lambda account: case != 'changed')
    pool.publish(pool.epoch, '115-local-index', [first])
    window.source_pump = SimpleNamespace(scope_current=lambda: True)
    window._auto_select_pending = window._native_owner = True
    window._selection_locked = window._source_interacted = False
    window._source_closed = Event()
    window.list_sources = [first]
    selected = []
    window._resolve_item = lambda source, **kw: selected.append(source)
    window._maybe_auto_select()
    assert selected == ([first] if case == 'current' else [])
