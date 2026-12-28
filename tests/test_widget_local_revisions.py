"""One dependency reader feeds a bounded owner-side revision publication."""
import importlib.util
from pathlib import Path
import sqlite3
import sys
from threading import RLock
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def widgets(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT/'addons/plugin.video.bobbi'))
    state = SimpleNamespace(props={}, reads=0, initialized=0,
        values={'jt:lfh': {}, 'files': {}}, broken=False)
    state.path = tmp_path/'history.pkl'
    state.path.write_bytes(b'initial')
    class Database:
        def __init__(self):
            state.initialized += 1
            self._database_path = str(state.path)
        def get_keys_checked(self, keys):
            state.reads += 1
            if state.broken: raise OSError('broken history')
            return state.values
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', SimpleNamespace(PickleDatabase=Database))
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='files'))
    state.pins = set()
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(getSkinDir=lambda: 'skin.bobbi.cinema',
        getCondVisibility=lambda expression: expression in state.pins))
    window = SimpleNamespace(getProperty=lambda key: state.props.get(key, ''),
        setProperty=lambda key, value: state.props.update({key: value}))
    spec = importlib.util.spec_from_file_location('widget_local_test',
        ROOT/'addons/plugin.video.bobbi/lib/services/widget_refresh.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    state.module = module
    state.host = SimpleNamespace(catalog=None)
    state.service = module.WidgetRefreshService(host=state.host, window=window)
    def sample():
        state.service.refresh_dependencies()
        state.service.tick()
    state.sample = sample
    return state


def test_unchanged_samples_do_not_reload_history_or_refresh_other_rows(widgets):
    widgets.props['Bobbi.Rail.Revision.popular_tv'] = '7'
    for _ in range(10): widgets.sample()
    assert widgets.initialized == 1 and widgets.reads == 1
    assert widgets.props == {'Bobbi.Rail.Revision.popular_tv': '7',
                             'Bobbi.Rail.Revision.continue_watching': '1'}
    assert widgets.host.catalog is None


def test_quiet_home_does_not_requeue_a_published_change(widgets):
    service = widgets.service
    service.seed_initial = True
    service._offer({'emby_resume': '1', 'personal_library': None})
    service._offer({'emby_resume': '2'})
    service.tick()
    for _ in range(30):
        service._offer({'emby_resume': '2', 'personal_library': None})
    assert service.mailbox.empty()
    service._offer({'personal_library': 'new'})
    service._offer({'emby_resume': '1'})
    service.tick()
    assert widgets.props == {'Bobbi.Rail.Revision.emby_resume': '2',
                             'Bobbi.Rail.Revision.continue_watching': '2',
                             'Bobbi.Rail.Revision.personal_library': '1'}


def test_one_merged_revision_after_server_and_history_changes_and_only_enabled_pins(widgets):
    widgets.pins.add('Skin.HasSetting(BobbiPinned2)')
    service = widgets.service
    service._offer({'emby_resume': 'new', 'continue_watching': 'history'})
    service.tick()
    assert list(widgets.props) == ['Bobbi.Rail.Revision.emby_resume', 'Bobbi.Rail.Revision.pinned_2',
                                    'Bobbi.Rail.Revision.continue_watching']
    assert set(widgets.props.values()) == {'1'}


def test_home_loading_defers_only_the_latest_local_history_revision(widgets):
    service = widgets.service
    widgets.pins.add('Window.IsActive(home) + Container(9810).IsUpdating')
    service._offer({'continue_watching': 'ended', 'personal_library': 'scan'})
    service.tick()
    assert widgets.props == {'Bobbi.Rail.Revision.personal_library': '1'}
    assert service.pending == {'continue_watching': 'ended'}
    service._offer({'continue_watching': 'newer'})
    service.tick()
    assert service.pending == {'continue_watching': 'newer'}
    widgets.pins.clear()
    service.tick()
    service.tick()
    assert widgets.props == {'Bobbi.Rail.Revision.personal_library': '1',
                             'Bobbi.Rail.Revision.continue_watching': '1'}
    assert service.revisions['continue_watching'] == 'newer' and service.pending is None


@pytest.mark.parametrize('change', ['server', 'profile', 'stuck'])
def test_busy_home_never_holds_a_server_or_profile_change_or_waits_forever(widgets, change, monkeypatch):
    service = widgets.service
    now = [100.]
    monkeypatch.setattr(widgets.module, 'monotonic', lambda: now[0])
    widgets.pins.add('Window.IsActive(home) + Container(9810).IsUpdating')
    service._offer({'continue_watching': 'ended'})
    service.tick()
    assert not widgets.props
    if change == 'server':
        service._offer({'emby_resume': 'new selection'})
    elif change == 'profile':
        widgets.host.check_profile = lambda: False
    else:
        now[0] += service.interval
    service.tick()
    assert service.pending is None
    if change == 'profile':
        assert not widgets.props
    else:
        assert widgets.props['Bobbi.Rail.Revision.continue_watching'] == '1'
        if change == 'server':
            assert widgets.props['Bobbi.Rail.Revision.emby_resume'] == '1'


@pytest.fixture
def reconnected_home(widgets, monkeypatch, tmp_path):
    """A successful WS handshake after deliberately retiring the previous skin's listener."""
    from threading import Event
    from bobbi_platform import emby_ws_client as ws
    now = [100.]
    hub = ws.EmbyInvalidationHub(tmp_path, clock=lambda: now[0])
    sources = (('a' * 32, 'b' * 64), ('d' * 32, 'e' * 64))
    monkeypatch.setattr(widgets.module, 'monotonic', lambda: now[0])
    monkeypatch.setattr(widgets.module, '_on_home', lambda: True)
    monkeypatch.setattr(ws, '_load_client', lambda *_: (None, dict(
        provider='emby', location='http://127.0.0.1:8096', token='fixture', user_id='one')))
    def connect(*args):
        reply = SimpleNamespace(status=101, headers={'Upgrade': 'websocket', 'Connection': 'Upgrade'})
        def send(method, target, headers):
            reply.headers['Sec-WebSocket-Accept'] = ws.ws_accept_digest(headers['Sec-WebSocket-Key'])
        sock = SimpleNamespace(setblocking=lambda _: None, shutdown=lambda _: None)
        return SimpleNamespace(request=send, getresponse=lambda: reply, sock=sock), '/'
    widgets.host.emby_invalidation = hub
    widgets.host.emby_widget_sources = lambda: sources
    widgets.host.emby_widget_revision = lambda *k: hub.snapshot(*k)['revision']
    service = widgets.service
    service.seed_initial = True
    for key in sources:
        first = hub.snapshot(*key)['revision']
        holder = dict(connect=connect)
        assert hub._open_ws(key, Event(), holder)
        stopped = Event()
        stopped.set()
        hub._retire_ws(key, stopped, holder)
        assert hub.snapshot(*key)['revision'] == first
    service.refresh_emby_realtime()
    assert service.mailbox.empty()
    for key in sources:
        assert hub._open_ws(key, Event(), dict(connect=connect))
        assert hub.snapshot(*key)['revision'] == service._emby_seen_revisions[key] + 1
    widgets.pins.add('Window.IsActive(home) + [Container(9810).IsUpdating | Container(9825).IsUpdating]')
    widgets.hub, widgets.source, widgets.now = hub, sources[0], now
    yield widgets
    hub.close()


@pytest.mark.parametrize('event', ['settled', 'notification', 'auth', 'deadline', 'changed_source', 'removed'])
def test_reconnect_only_waits_for_loading_home_and_never_hides_a_real_change(reconnected_home, event):
    state = reconnected_home
    service = state.service
    service.refresh_emby_realtime()
    service.tick()
    assert not state.props
    if event == 'settled':
        state.pins.clear()
    elif event == 'notification':
        state.hub.notify_event(*state.source, kind='UserDataChanged')
    elif event == 'auth':
        state.hub.mark_auth_state(*state.source, 'AUTH_REQUIRED')
    elif event == 'changed_source':
        state.host.emby_widget_sources = lambda: ((state.source[0], 'c' * 64),)
        service._active_emby_sources = None
    elif event == 'removed':
        state.host.emby_widget_sources = lambda: (state.source,)
        service._active_emby_sources = None
    else:
        state.now[0] += state.hub.WS_REFRESH_BUDGET_SECONDS
    service.refresh_emby_realtime()
    service.tick()
    assert state.props['Bobbi.Rail.Revision.emby_recent'] == '1'
    state.pins.clear()  # A mixed batch must not reissue the reconnect separately.
    service.refresh_emby_realtime()
    service.tick()
    assert state.props == {'Bobbi.Rail.Revision.' + name: '1'
                           for name in ('emby_server', 'emby_recent', 'emby_resume', 'continue_watching')}


def test_history_content_revision_changes_only_continue_row(widgets):
    widgets.sample()
    widgets.path.write_bytes(b'new unrelated data')
    widgets.sample()
    assert widgets.props['Bobbi.Rail.Revision.continue_watching'] == '1'
    widgets.values['jt:lfh']['record'] = {'progress': 50}
    widgets.path.write_bytes(b'new history')
    widgets.sample()
    assert widgets.props == {'Bobbi.Rail.Revision.continue_watching': '2'}


@pytest.mark.parametrize('seeded', [False, True])
def test_committed_history_wakes_the_existing_reader_even_before_home_opens(widgets, monkeypatch, seeded):
    from threading import Event
    service = widgets.service
    service.seed_initial = True
    service.interval = 60
    service.player = SimpleNamespace(isPlayingVideo=lambda: False)
    service.monitor = SimpleNamespace(abortRequested=lambda: False)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        get_property=lambda key: '', kodilog=lambda *a, **kw: None))
    monkeypatch.setattr(widgets.module, '_on_home', lambda: False)
    if seeded:
        widgets.sample()
    waiting = Event()
    wait = service._wait
    def ready(*args, **kw):
        waiting.set()
        return wait(*args, **kw)
    monkeypatch.setattr(service, '_wait', ready)
    service.start()
    try:
        assert waiting.wait(2)
        for position, expected in ((94, '1'), (94, '1'), (120, '2'), (None, '3')):
            widgets.values['jt:lfh'] = {} if position is None else {'movie': {'current_time': position}}
            widgets.path.write_bytes(str(position).encode())
            waiting.clear()
            service.history_changed.set()
            assert waiting.wait(2)
            assert service.worker.is_alive()
            service.tick()
            assert widgets.props == {'Bobbi.Rail.Revision.continue_watching': expected}
        reads = widgets.reads
        widgets.host.check_profile = lambda: False
        waiting.clear()
        service.history_changed.set()
        assert waiting.wait(2)
        service.tick()
        assert widgets.reads == reads and widgets.props == {'Bobbi.Rail.Revision.continue_watching': '3'}
    finally:
        service.close()
    assert not service.worker.is_alive()


def test_file_progress_refreshes_the_saved_view_and_only_the_pinned_wall(widgets):
    db = catalog_dependency(widgets)
    widgets.service.seed_initial = True
    widgets.pins.add('Skin.HasSetting(BobbiPinned2) + String.IsEqual(Skin.String(BobbiPinned2Kind),wall)')
    try:
        widgets.sample()
        assert not widgets.props
        widgets.values['files'] = {'file': {'position': 42}}
        widgets.path.write_bytes(b'file progress changed')
        widgets.sample()
        widgets.sample()
        assert widgets.props == {'Bobbi.Rail.Revision.' + k: '1'
                                 for k in ('continue_watching', 'personal_library', 'pinned_2')}
    finally:
        db.close()


def test_broken_history_does_not_block_existing_catalog_revision(widgets):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE catalog_meta(singleton,generation,revision)')
    db.execute("INSERT INTO catalog_meta VALUES(1,'boot',1)")
    widgets.host.catalog = SimpleNamespace(index=SimpleNamespace(db=db, lock=RLock()))
    widgets.broken = True
    widgets.sample()
    assert widgets.props == {'Bobbi.Rail.Revision.personal_library': '1'}
    db.execute('UPDATE catalog_meta SET revision=2')
    widgets.sample()
    assert widgets.props == {'Bobbi.Rail.Revision.personal_library': '2'}
    db.close()


def test_owner_ticks_never_read_storage_and_worker_never_writes_window(widgets):
    for _ in range(100): widgets.service.tick()
    assert widgets.reads == 0 and widgets.initialized == 0
    widgets.service.refresh_dependencies()
    assert widgets.reads == 1 and widgets.props == {}
    widgets.service.tick()
    assert widgets.props['Bobbi.Rail.Revision.continue_watching'] == '1'
    for _ in range(100): widgets.service.tick()
    assert widgets.reads == 1


def test_mailbox_coalesces_changes_and_failed_window_write_retries(widgets, monkeypatch):
    for number in range(50):
        widgets.service._offer({'personal_library': ('generation', number)})
    assert widgets.service.mailbox.qsize() == 1
    original = widgets.service.window.setProperty
    failed = []
    def write(key, value):
        if not failed:
            failed.append(key)
            raise RuntimeError('Temporary Window failure')
        original(key, value)
    monkeypatch.setattr(widgets.service.window, 'setProperty', write)
    with pytest.raises(RuntimeError): widgets.service.tick()
    widgets.service.tick()
    assert widgets.props['Bobbi.Rail.Revision.personal_library'] == '1'
    assert widgets.service.revisions['personal_library'] == ('generation', 49)


def catalog_dependency(widgets, lock=None):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE catalog_meta(singleton,generation,revision)')
    db.execute("INSERT INTO catalog_meta VALUES(1,'boot',1)")
    widgets.host.catalog = SimpleNamespace(index=SimpleNamespace(db=db, lock=lock or RLock()))
    return db


def test_named_views_change_only_personal_library_revision(widgets):
    from lib.db.catalog_views import KEY
    db = catalog_dependency(widgets)
    widgets.sample()
    widgets.values[KEY] = {'schema': 1, 'items': [], 'active': 'a'*32}
    widgets.path.write_bytes(b'named view updated')
    widgets.sample()
    assert widgets.props == {'Bobbi.Rail.Revision.continue_watching': '1',
                             'Bobbi.Rail.Revision.personal_library': '2'}
    assert widgets.reads == 2
    widgets.sample()
    assert widgets.reads == 2 and widgets.props['Bobbi.Rail.Revision.personal_library'] == '2'
    db.close()


def test_busy_index_defers_view_revision_until_real_catalog_snapshot(widgets):
    from lib.db.catalog_views import KEY
    locked = [False]
    lock = SimpleNamespace(acquire=lambda **kw: not locked[0], release=lambda: None)
    db = catalog_dependency(widgets, lock)
    widgets.sample()
    original = widgets.service.revisions['personal_library']
    locked[0] = True
    widgets.values[KEY] = {'changed': True}
    widgets.path.write_bytes(b'changed saved views with held lock')
    widgets.sample()
    assert widgets.service.revisions['personal_library'] == original
    assert widgets.props['Bobbi.Rail.Revision.personal_library'] == '1'
    locked[0] = False
    widgets.sample()
    assert widgets.service.revisions['personal_library'][:2] == original[:2]
    assert widgets.props['Bobbi.Rail.Revision.personal_library'] == '2'
    db.close()


def test_profile_change_after_worker_read_cannot_publish_old_profile(widgets):
    current = [True]
    widgets.host.check_profile = lambda: current[0]
    widgets.service.refresh_dependencies()
    assert widgets.service.mailbox.qsize() == 1 and not widgets.props
    current[0] = False
    widgets.service.tick()
    widgets.service.refresh_dependencies()
    assert not widgets.props and widgets.reads == 1


def test_dependency_database_uses_captured_host_profile_root(widgets, monkeypatch, tmp_path):
    roots = []
    original = sys.modules['lib.db.pickle_db'].PickleDatabase
    monkeypatch.setattr(sys.modules['lib.db.pickle_db'], 'PickleDatabase',
                        lambda profile_root: (roots.append(profile_root) or original()))
    widgets.host.plugin_root = tmp_path/'captured-profile'
    widgets.sample()
    assert roots == [widgets.host.plugin_root]
