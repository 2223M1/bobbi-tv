"""Selection rights survive a completed query but never a revoked profile."""
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from bobbi_core.progressive_search import ProgressiveSearch
from bobbi_core.search_admission import try_acquire
from bobbi_core.source_list_session import SourceListSession
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.playback import Handoff
from bobbi_platform.standard_session import StandardSession
from lib import portable, search
from lib.clients.stremio import addon_client
from lib.domain.torrent import TorrentStream
from lib.gui.source_select import SourceSelect
from lib.search_planner import SearchSelectionSnapshot
from test_ce2089_shared_search import shared
from test_ce2095_picker_startup import build


_fallback = search._build_title_fallback_queries
_aliases = search._cinema_catalog_aliases


@pytest.mark.parametrize('lost', ['skin', 'window'])
def test_picker_checks_scope_once_per_window_visit_and_rechecks_after_wait(shared, monkeypatch, lost):
    props, checks = {}, []
    skin = ['skin.bobbi.cinema']
    monkeypatch.setattr(search.xbmc, 'getSkinDir', lambda: checks.append('skin') or skin[0])
    monkeypatch.setattr(portable.xbmcgui, 'Window', lambda _: SimpleNamespace(
        setProperty=props.__setitem__, getProperty=lambda key: checks.append('window') or props.get(key, '')))
    monkeypatch.setattr(ProgressiveSearch, 'start', lambda self: None)
    monkeypatch.setattr(search, 'close_busy_dialog', lambda: None)

    def wait(_):
        if lost == 'skin':
            skin[0] = 'skin.estuary'
        else:
            props['Bobbi.SourceSearch'] = 'replaced'
        return False

    monkeypatch.setattr(search.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=wait))

    def choose(*args, source_pump, source_session, **kw):
        source_session.indexed_transport = (source_pump.current.__self__, None, None)
        picker = SourceSelect.__new__(SourceSelect)
        picker.source_pump, picker.source_session = source_pump, source_session
        picker.sources, picker._selection_locked = [], False
        picker.show = lambda: picker._source_ready.set()
        picker._refresh_progressive_sources = lambda: pytest.fail('refresh after losing the visit')
        checks.clear()
        assert portable.selection_current(picker)
        assert checks == ['window', 'skin']
        picker._run_progressive_window()
        skin[0] = 'skin.bobbi.cinema'
        assert picker._source_closed.is_set()
        assert source_session.cancelled == (lost == 'skin')
        assert not portable.selection_current(picker)
        return True

    monkeypatch.setattr(search, 'show_source_select', choose)
    assert search._run_progressive_source_entry({}, 'Fixture', {'tmdb_id': 123}, 'tv', 'tv',
        {'season': 1, 'episode': 1}, False, '', 'default', 'localized_first', 2020, False, {}, [])


def test_leaving_cinema_revokes_search_even_if_skin_returns(shared, monkeypatch):
    skin = ['skin.bobbi.cinema']
    monkeypatch.setattr(search.xbmc, 'getSkinDir', lambda: skin[0])
    session, pump = build(shared)
    try:
        assert pump.scope_current()
        skin[0] = 'skin.estuary'
        assert pump.scope_cancelled() and session.cancelled
        # Revoking a picker must not revoke an independent active player's profile.
        assert pump.current.__self__.is_current()
        skin[0] = 'skin.bobbi.cinema'
        assert not pump.scope_current() and not pump.retry_failed()
    finally:
        pump.cancel()


@pytest.mark.parametrize('switch', [
    'before', 'resolve', 'make_item', 'never', 'back', 'window_before', 'window_return',
    'window_resolve', 'window_make_item', 'window_submitted',
])
def test_standard_picker_stays_with_original_profile_and_window(monkeypatch, tmp_path, switch):
    profile = ['A']
    props, opened, calls = {}, [], []
    binding = ProfileBinding(lambda addon: tmp_path / profile[0] / addon)
    session = SourceListSession({'mode': 'movies'}, lambda rows: rows)
    pump = ProgressiveSearch(session, lambda _: None, lambda v: v, current=binding.is_current,
                             admission=lambda: try_acquire(tmp_path / 'admission'))
    src = TorrentStream(type='Direct', guid='fixture', title='Film', url='https://media.example.test/film.mkv')
    session.publish(session.epoch, 'fixture', [src])
    key = session.key(src)
    account = {'account_id': '', 'authenticated': False, 'epoch': 0}
    actor = StandardSession(SimpleNamespace(is_current=lambda s: s == account,
                                           require_current=lambda *a, **kw: None))

    def control(action, body):
        calls.append((profile[0], body.get('operation', action)))
        if action == 'account_status':
            return dict(account)
        if body['operation'] == 'subtitle_start':
            return {}
        return actor.dispatch(body)

    # A replacement picker publishes its token before it can take this
    # search's admission. The old profile itself remains current.
    if switch.startswith('window_'):
        props['Bobbi.SourceSearch'] = 'original'
        pump.window_current = lambda: props['Bobbi.SourceSearch'] == 'original' and pump.scope_current()

    def move(phase):
        if switch == phase:
            profile[0] = 'B'
        if switch == 'window_' + phase:
            props['Bobbi.SourceSearch'] = 'replaced'
            assert pump.scope_current() and not pump.window_current()

    def play(url, item):
        opened.append((profile[0], url))
        move('submitted')

    def resolve(row):
        move('resolve')
        return {'url': row.url, 'title': row.title}

    def make_item(url, data):
        move('make_item')
        return dict(data)

    session.indexed_transport = (binding, None, control)
    monkeypatch.setattr(portable, 'call', lambda *a, **kw: pytest.fail('unbound playback call'))
    monkeypatch.setattr(portable.xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(portable.xbmcgui, 'Window', lambda _: SimpleNamespace(
        setProperty=props.__setitem__, getProperty=lambda k: props.get(k, '')))
    monkeypatch.setattr(portable, 'standard_handoff', lambda identity, handle, ready:
        Handoff(identity, -1, None, play, make_item, ready))
    win = SimpleNamespace(_selection_locked=False, item_information={}, playback_client=object(),
        position=0, source_session=session, source_pump=pump, list_sources=[src], resolved=False,
        close=lambda: None, setProperty=lambda *a: None, set_cached_focus=lambda *a: None,
        _source_cursor=lambda: (key, 0), _ensure_playback_info=resolve)
    win._resolve_item = lambda *a, **kw: SourceSelect._resolve_item(win, *a, **kw)

    def choose():
        if switch == 'back':
            return  # Closed without a pending choice.
        move('before')
        if switch == 'before':
            assert not pump.scope_current()
        SourceSelect._handle_select_action(win, 1000)
        move('return')

    win._run_progressive_window = choose
    pump.start()
    pump.thread.join(2)
    assert not pump.thread.is_alive() and pump.cancelled.is_set()
    try:
        accepted = switch in ('never', 'window_submitted')
        assert portable.manual_modal(win, lambda: None) is accepted
        assert opened == ([('A', src.url)] if accepted else [])
        if switch == 'window_submitted':
            assert actor.current.state == 'submitted' and not actor.current.cancel.is_set()
        if switch in ('window_before', 'back'):
            assert not calls and session.cancelled
        assert all(owner == 'A' for owner, _ in calls)
        if switch == 'before':
            assert not calls and session.cancelled and session.capture(session.epoch, key) is None
    finally:
        pump.cancel()
        actor.close()


@pytest.mark.parametrize('replaced', [False, True])
def test_auto_picker_uses_the_same_window_check_after_capture(monkeypatch, replaced):
    from bobbi_core import share_failure
    from lib import pan_playback
    from test_explicit_cinema_play import owned

    monkeypatch.setattr(share_failure, 'account_scope', lambda **kwargs: None)
    played = []
    monkeypatch.setattr(pan_playback, 'indexed', lambda params, **kw: played.append(params['object_id']) or True)
    monkeypatch.setattr(portable.xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    movie = dict(mode='movies', query='Fixture', ids=dict(tmdb_id=42), auto_select_sources=True)
    session = SourceListSession(movie, list)
    session.auto_quality = 1080
    session.indexed_transport = (SimpleNamespace(is_current=lambda: True), None, None)
    row = owned('one')
    session.publish(session.epoch, 'fixture', [row])
    win = SourceSelect.__new__(SourceSelect)
    win.source_session, win.item_information = session, movie
    win.source_pump = SimpleNamespace(scope_current=lambda: True, window_current=lambda: True, cancel=lambda: None)
    win.list_sources = [row]
    win.filter_applied = win._source_interacted = False
    win._source_closed = Event()
    win.setProperty = lambda *a: None

    def choose():
        win._maybe_auto_select()
        assert session.confirmed == session.key(row)
        if replaced:
            win.source_pump.window_current = lambda: False

    win._run_progressive_window = choose
    assert portable.manual_modal(win, None) is (not replaced)
    assert played == ([] if replaced else ['one'])


def test_provider_cancellation_drains_original_lease_and_late_result_cannot_write(tmp_path, monkeypatch):
    started, release, drained, next_setup = Event(), Event(), Event(), Event()
    saved, network, readers = [], [], []

    def request(*args, **options):
        network.append((options['deadline'] - monotonic(), options.get('cancelled')))
        started.set()
        if not release.wait(3):
            raise TimeoutError
        return SimpleNamespace(status_code=200)

    def read(*args, **options):
        readers.append(options)
        return {'streams': []}

    monkeypatch.setattr(addon_client, 'request_with_safe_redirects', request)
    monkeypatch.setattr(addon_client, 'response_json', read)
    backend = SimpleNamespace(get=lambda k: None, set=lambda *a: saved.append(a[0]))
    addon = SimpleNamespace(transport_name='nuvio', url=lambda: 'https://provider.example.test',
        isSupported=lambda *args: True, key=lambda: 'fixture', manifest=SimpleNamespace(id='fixture', name='Fixture'))
    snapshot = SearchSelectionSnapshot(selected_sources=frozenset({'Nuvio:fixture'}), nuvio_addons=(addon,))

    def setting(key, default=None):
        return {'nuvio_enabled': True, 'cache_enabled': True, 'stremio_timeout': 30}.get(key, default)

    def setup(manager):
        search._submit_search_tasks_managed(manager, None, 'Fixture', 'movies', 'movies', 1, 1,
            {'imdb_id': 'tt1234567'}, '', None, 'tt1234567', cache_backend=backend,
            settings_getter=setting, selection_snapshot=snapshot)

    def lease():
        return try_acquire(tmp_path / 'admission')

    first = ProgressiveSearch(SourceListSession({}, list), setup, list, budget=1,
                             admission=lease, on_close=drained.set)
    second = ProgressiveSearch(SourceListSession({}, list), lambda m: next_setup.set(), list, budget=1,
                              admission=lease)
    try:
        first.start()
        assert started.wait(2)
        first.cancel()
        first.thread.join(2)
        assert not drained.is_set()
        assert 0 < network[0][0] <= first.budget and network[0][1]()
        release.set()
        assert drained.wait(2)
        assert not saved
        assert not readers or readers[0]['cancelled']()
        second.start()
        second.thread.join(2)
        assert next_setup.is_set()
    finally:
        release.set()
        first.cancel()
        second.cancel()


@pytest.mark.parametrize('result', [None, {'id': 123, 'name': 'Fixture'}])
def test_missing_or_present_details_are_consumed_once(shared, monkeypatch, result):
    from lib.clients.tmdb.utils import utils as tmdb
    calls = []
    monkeypatch.setattr(search.xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(search, '_build_title_fallback_queries', _fallback)
    monkeypatch.setattr(search, '_cinema_catalog_aliases', _aliases)
    monkeypatch.setattr(tmdb, 'get_tmdb_media_details', lambda *a: calls.append(a) or result)
    _, pump = build(shared)
    try:
        pump.start()
        pump.thread.join(3)
        assert not pump.thread.is_alive()
        assert len(calls) == 1
    finally:
        pump.cancel()


@pytest.mark.parametrize('year,collect,cancel', [
    (1985, True, False), (1985, False, False), (2024, True, False), (1985, True, True),
])
def test_late_episode_identity_rechecks_reopened_picker_without_mutating_the_pick(
        shared, monkeypatch, year, collect, cancel):
    from lib import search_planner
    from lib.clients.tmdb.utils import utils as tmdb

    started, release = Event(), Event()

    def details(*args):
        started.set()
        assert release.wait(3)
        return dict(id=42, name='Frost Voyage', status='Ended', in_production=False,
                    first_air_date='2024-01-01', last_air_date='2024-06-01', number_of_seasons=1,
                    seasons=[dict(season_number=1, episode_count=8, air_date='2024-01-01')])

    # Keep the real Stremio projection and the real completed-series filter.
    # No later provider publishes a new card to invalidate the initial ranking.
    monkeypatch.setattr(tmdb, 'get_tmdb_media_details', details)
    monkeypatch.setattr(search, 'read_cached_tmdb_details', lambda *a: ({}, False))
    monkeypatch.setattr(search, '_tv_completed_context', search_planner.tv_completed_context)
    monkeypatch.setattr(search, '_filter_tv_completed_candidates', search_planner.filter_tv_completed_candidates)
    monkeypatch.setattr(search, '_prepare_stremio_results', search_planner.prepare_stremio_results)
    monkeypatch.setattr(search, '_submit_search_tasks_managed', lambda *a, **kw: None)
    monkeypatch.setattr(search_planner, 'current_stremio_playback_capabilities', lambda: {})
    monkeypatch.setattr(search_planner.cache, 'get', lambda *a, **kw: None)
    title = f'Frost Voyage.{year}.S01E01.1080p.mkv'
    preferred = search_planner.preferred_stremio_results([dict(infoHash='a'*40, title=title)])
    session, pump = search._create_source_search({}, 'Frost Voyage', {'tmdb_id': 42}, 'tv', 'tv',
        {'season': 1, 'episode': 1}, False, '', 'default', 'localized_first', None, False, {}, preferred)
    arrived = Event()
    update = session.set_metadata

    def publish_metadata(metadata):
        update(metadata)
        arrived.set()

    monkeypatch.setattr(session, 'set_metadata', publish_metadata)
    pump.start()
    try:
        assert started.wait(2)
        (key, initial), = session.snapshot()['entries']
        chosen = session.capture(session.epoch, key, collect_siblings=collect)
        if cancel:
            session.cancel()
        release.set()
        assert arrived.wait(3)
        assert chosen == initial and chosen is not session.entries[key]
        assert session.confirmed == key and session.capture(session.epoch, key) is None
        session.reopen()
        if cancel:
            assert session.cancelled and not session.metadata and session.capture(session.epoch, key) is None
        else:
            assert bool(session.snapshot()['entries']) == (year == 2024)
            assert bool(session.capture(session.epoch, key)) == (year == 2024)
    finally:
        release.set()
        pump.cancel()
        pump.thread.join(3)
        assert not pump.thread.is_alive()
