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


@pytest.mark.parametrize('switch', ['before', 'resolve', 'make_item', 'never'])
def test_standard_picker_stays_with_original_profile(monkeypatch, tmp_path, switch):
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

    def move(phase):
        if switch == phase:
            profile[0] = 'B'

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
        Handoff(identity, -1, None, lambda url, item: opened.append((profile[0], url)), make_item, ready))
    win = SimpleNamespace(_selection_locked=False, item_information={}, playback_client=object(),
        position=0, source_session=session, source_pump=pump, list_sources=[src], resolved=False,
        close=lambda: None, setProperty=lambda *a: None, set_cached_focus=lambda *a: None,
        _source_cursor=lambda: (key, 0), _ensure_playback_info=resolve)
    win._resolve_item = lambda *a, **kw: SourceSelect._resolve_item(win, *a, **kw)

    def choose():
        move('before')
        if switch == 'before':
            assert not pump.scope_current()
        SourceSelect._handle_select_action(win, 1000)

    win._run_progressive_window = choose
    pump.start()
    pump.thread.join(2)
    assert not pump.thread.is_alive() and pump.cancelled.is_set()
    try:
        assert portable.manual_modal(win, lambda: None) is (switch == 'never')
        assert opened == ([('A', src.url)] if switch == 'never' else [])
        assert all(owner == 'A' for owner, _ in calls)
        if switch == 'before':
            assert not calls and session.cancelled and session.capture(session.epoch, key) is None
    finally:
        pump.cancel()
        actor.close()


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
