"""Actual stock playback loop, presentation and dependency worker. Only host IO is simulated."""
from copy import deepcopy
import sqlite3
import sys
from threading import Event, RLock, Thread
import time
from types import SimpleNamespace

import pytest

from test_focus_anchor import Accounts
from test_standard_history_profile import case
from test_standard_product import handoff, product, selected


@pytest.mark.parametrize('switch', ['episode', 'source', 'cancel', 'timeout', 'last'])
def test_terminal_write_during_stock_handoff_does_not_restart_the_home_rail(product, case, monkeypatch, switch):
    from bobbi_platform import kodi
    from lib.services import widget_refresh
    actor, state = product.actor, product.state
    actor.host.plugin_root = case.root / 'A'
    monkeypatch.setattr(widget_refresh, 'xbmc', sys.modules['xbmc'])
    monkeypatch.setattr(widget_refresh, 'monotonic', actor.session.clock)
    refresh = widget_refresh.WidgetRefreshService(host=actor.host, player=actor.player, window=state.home,
                                                   seed_initial=True)
    refresh.refresh_dependencies()
    writer = case.writer()
    writer.home_history_changed = refresh.history_changed
    actor.session.history = writer.save
    old = selected(product)
    new = dict(old, request_id='b' * 32, url='https://media.example/b.mkv', tv_data=dict(season=1, episode=2))
    actor.session.next_loader = lambda *_: new if switch == 'episode' else None
    handoff(product, old)
    actor.session.worker.join(1)
    state.position = 99
    actor.tick()
    if switch in ('episode', 'last'):
        state.playing = False
        actor.player.onPlayBackEnded()
    else:
        monkeypatch.setattr(kodi, 'rpc', lambda *_: None)
        actor.dispatch(dict(operation='select', request_id=new['request_id'], account=product.account,
                            replace_request=old['request_id']))
        state.playing = False
        actor.player.onPlayBackStopped()
    actor.tick()
    writer.close()
    assert refresh.history_changed.is_set() and not writer.failed
    refresh.refresh_dependencies()
    prop = 'Bobbi.Rail.Revision.continue_watching'
    refresh.tick()  # The old video is gone and Home reports an idle provider.
    assert prop not in state.props
    if switch in ('episode', 'last'):
        if switch == 'last':
            actor.session.worker.join(1)  # The final lookup confirms there is no next episode.
        product.clock[0] += .3
        actor.tick()
    if switch == 'episode':
        assert actor.session.current['state'] == 'submitted'
        refresh.tick()
        assert prop not in state.props
        state.url, state.item = state.opened[-1]
        assert state.url == new['url']
        state.playing, state.position = True, 0
        actor.session.history = actor.history.save
        actor.player.onAVStarted()
        actor.tick()
        assert actor.session.current['state'] == 'playing'
        with monkeypatch.context() as patch:
            patch.setattr(widget_refresh.xbmc, 'getCondVisibility',
                          lambda key: key == 'Window.IsActive(home) + Player.HasVideo')
            refresh.tick()
            assert prop not in state.props
    elif switch == 'source':
        assert actor.dispatch(dict(operation='register', request_id=new['request_id'], data=new))['accepted']
        refresh.tick()
        assert prop not in state.props
        actor.session.retire('UNCONFIRMED_START')
    elif switch == 'cancel':
        actor.session.retire('CANCELLED')
    elif switch == 'timeout':
        product.clock[0] += refresh.interval
    refresh.tick()
    refresh.tick()
    assert state.props[prop] == '1' and refresh.pending is None


def until(predicate):
    deadline = time.monotonic()+2
    while not predicate():
        assert time.monotonic() < deadline, 'controlled worker did not reach boundary'
        time.sleep(.001)


@pytest.fixture
def resident(product, monkeypatch, tmp_path):
    from lib import portable_runtime
    from lib.services import widget_refresh
    host = product.actor.host
    account = dict(provider='quark', account_id='quark:'+'b'*64, epoch=1, authenticated=True)
    legacy = Accounts({'115': dict(account_id='', epoch=0, authenticated=False)}, legacy=True)
    pans = Accounts({'quark': account})
    host.accounts, host.pans = legacy, SimpleNamespace(accounts=pans)
    trace = SimpleNamespace(ticks=0, limit=4, closed=False, snapshots=[],
        host_hook=lambda: None, read_hook=lambda: None,
        history={'jt:lfh': {}, 'files': {}}, sampler=None, history_read=Event(),
        close_entered=Event(), worker_alive_at_host_close=None)
    trace.path = tmp_path/'history.pkl'
    trace.path.write_bytes(b'initial')
    class Database:
        _database_path = str(trace.path)
        def get_keys_checked(self, keys):
            trace.history_read.set()
            trace.read_hook()
            return deepcopy(trace.history)
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', SimpleNamespace(PickleDatabase=Database))
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(KEY='files'))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        get_property=lambda key: product.state.props.get(key, ''), get_setting=lambda *a: 60,
        kodilog=lambda *a, **kw: None))
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE catalog_meta(singleton,generation,revision)')
    db.execute("INSERT INTO catalog_meta VALUES(1,'boot',1)")
    host.catalog = SimpleNamespace(index=SimpleNamespace(db=db, lock=RLock()))
    service_type = widget_refresh.WidgetRefreshService
    class WorkerMonitor:
        def abortRequested(self): return False
        def waitForAbort(self, seconds): time.sleep(seconds); return False
    def sampler(**kw):
        kw['monitor'] = WorkerMonitor()
        value = service_type(interval=.005, **kw)
        close = value.close
        def close_and_record():
            trace.close_entered.set()
            close()
        value.close = close_and_record
        trace.sampler = value
        return value
    monkeypatch.setattr(widget_refresh, 'WidgetRefreshService', sampler)
    def host_tick():
        trace.ticks += 1
        trace.host_hook()
    def host_close():
        trace.worker_alive_at_host_close = trace.sampler.worker.is_alive()
        trace.closed = True
    host.start = lambda: None
    host.configure_preparation = lambda *a: None
    host.tick, host.close = host_tick, host_close
    monkeypatch.setitem(sys.modules, 'bobbi_platform.host', SimpleNamespace(Host=lambda *a, **kw: host))
    class TestProfileBinding:
        # The update-notice module subclasses the real profile binding. This
        # fake is deliberately a class so isolated test collection has the same
        # import shape whether ce_update_notice was loaded by an earlier test.
        def root(self, *args):
            return tmp_path
        def require_current(self):
            return None
        def is_current(self):
            return True

    from bobbi_platform import paths
    monkeypatch.setattr(paths, 'ProfileBinding', TestProfileBinding)
    monkeypatch.setitem(sys.modules, 'bobbi_core.runtime_paths', SimpleNamespace(
        configure=lambda *a, **kw: None))
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(xbmc, 'log', lambda *a: None, raising=False)
    monkeypatch.setattr(xbmc, 'LOGINFO', 1, raising=False)
    monkeypatch.setattr(widget_refresh, 'xbmc', xbmc)
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema', raising=False)
    # This resident fixture has an active Home but no in-flight directory.
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda key: not key.endswith('.IsUpdating'), raising=False)
    monkeypatch.setattr(xbmc, 'LOGERROR', 4, raising=False)
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, bind_input=lambda callback: None,
        waitForAbort=lambda seconds: trace.ticks >= trace.limit), raising=False)
    real_standard_tick = product.actor.tick
    def standard_tick():
        real_standard_tick()
        trace.snapshots.append(dict(product.state.props))
    monkeypatch.setattr(product.actor, 'tick', standard_tick)
    monkeypatch.setitem(sys.modules, 'lib.services.standard_playback', SimpleNamespace(
        StandardPlayback=lambda h: product.actor))
    trace.invoke = lambda: portable_runtime.main(xbmc.Monitor())
    trace.account, trace.pans, trace.legacy = account, pans, legacy
    trace.host, trace.product, trace.db = host, product, db
    yield trace
    if trace.sampler is not None:
        trace.sampler.close()
    db.close()


def test_real_main_publishes_scopes_local_revisions_and_drains_on_close(resident):
    from lib.utils.views.personal_catalog import scope_key
    state = resident
    state.product.state.props['Bobbi.Rail.Revision.popular_tv'] = '77'
    revoked = []
    def on_tick():
        if state.ticks == 1:
            until(lambda: state.sampler.observed.get('personal_library', ())[:2] == ('boot', 1))
        if state.ticks == 2:
            old = state.sampler.observed['continue_watching']
            state.history['jt:lfh']['record'] = {'progress': 50}
            state.path.write_bytes(b'changed history')
            with state.host.catalog.index.lock:
                state.db.execute('UPDATE catalog_meta SET revision=2')
            until(lambda: state.sampler.observed.get('personal_library', ())[:2] == ('boot', 2)
                  and state.sampler.observed.get('continue_watching') != old)
        if state.ticks == 3:
            state.pans.change('quark', epoch=2)
            revoked.append(state.product.state.props['Bobbi.Rail.Scope.quark'] == ''
                and state.product.state.props['Bobbi.Rail.Account.quark'] == '')
    state.host_hook = on_tick
    state.invoke()
    assert state.closed and state.ticks == 4 and revoked == [True]
    first, changed, revoked_row, unchanged = state.snapshots
    assert first['Bobbi.Rail.Scope.quark'] == scope_key(state.account)
    assert revoked_row['Bobbi.Rail.Scope.quark'] == scope_key(dict(state.account, epoch=2))
    for key in ('personal_library', 'continue_watching'):
        prop = 'Bobbi.Rail.Revision.'+key
        assert int(changed[prop]) > int(first[prop])
        assert unchanged[prop] == revoked_row[prop]
    assert all(row['Bobbi.Rail.Revision.popular_tv'] == '77' for row in state.snapshots)
    assert not state.legacy.listeners and not state.pans.listeners
    assert all(not value for key, value in state.product.state.props.items()
               if '.Scope.' in key or '.Account.' in key)
    assert state.worker_alive_at_host_close is False
    assert not state.product.state.opened and not state.product.state.subtitles


def test_slow_history_does_not_block_owner_and_shutdown_waits_for_reader(resident):
    state = resident
    release, errors = Event(), []
    def read():
        assert release.wait(2), 'test must release controlled slow history'
    state.read_hook = read
    state.host_hook = lambda: state.history_read.wait(1) if state.ticks == 1 else None
    def run():
        try: state.invoke()
        except BaseException as error: errors.append(error)
    owner = Thread(target=run)
    owner.start()
    try:
        assert state.close_entered.wait(1)
        assert state.ticks == 4 and len(state.snapshots) == 4
        assert all(row['Bobbi.Rail.Scope.quark'] for row in state.snapshots)
        assert owner.is_alive() and not state.closed
        release.set()
        owner.join(2)
        assert not owner.is_alive() and not errors and state.closed
        assert state.worker_alive_at_host_close is False
    finally:
        release.set()
        owner.join(3)


def test_held_catalog_lock_does_not_block_owner_or_worker_drain(resident):
    state = resident
    state.host_hook = lambda: until(lambda: 'continue_watching' in state.sampler.observed) if state.ticks == 1 else None
    with state.host.catalog.index.lock:
        state.invoke()
        assert state.closed and state.ticks == 4
        assert 'personal_library' not in state.sampler.observed
        assert state.worker_alive_at_host_close is False
    assert all(row['Bobbi.Rail.Scope.quark'] for row in state.snapshots)


def test_native_skin_switch_retires_each_visit_but_keeps_the_stock_player(resident, monkeypatch):
    from lib import portable_runtime
    from lib.services import standard_osd

    state = resident
    active = ['skin.estuary']
    seen = []
    sessions = []
    browse = []
    state.host.leave_home = lambda: browse.append((active[0], state.sampler.stop.is_set()))
    old = state.product.actor
    old.history.home_history_changed = None
    signals = []
    state.limit = 6
    monkeypatch.setattr(sys.modules['xbmc'], 'getSkinDir', lambda: active[0])
    def host_tick():
        state.ticks += 1
        seen.append((active[0], len(state.pans.listeners), len(state.legacy.listeners)))
        if active[0] == 'skin.bobbi.cinema':
            assert old.history.home_history_changed is state.sampler.history_changed
            signals.append(old.history.home_history_changed)
        else:
            assert old.history.home_history_changed is None
        if state.ticks in (1, 4):
            active[0] = 'skin.bobbi.cinema'
        elif state.ticks == 3:
            active[0] = 'skin.estuary'

    owners = []
    state.host.check_profile = lambda: True
    def maintenance(owner, report, player, current):
        assert current()
        owners.append(owner)
        assert player is old.player
        sessions.append('start')
        return SimpleNamespace(close=lambda: sessions.append('stop'))

    def attach(player, monitor):
        assert player is old
        sessions.append('open')
        return SimpleNamespace(wait=lambda: monitor.waitForAbort(.1), process=lambda: None,
                               close=lambda: sessions.append('close'))

    state.host.tick = host_tick
    monkeypatch.setattr(portable_runtime, '_maintenance', maintenance)
    monkeypatch.setattr(standard_osd, 'attach', attach)
    state.invoke()
    assert state.closed and state.worker_alive_at_host_close is False
    assert sessions == ['start', 'open', 'close', 'stop'] * 2
    assert owners[0] is owners[1] and owners[0].maintenance is None
    assert [row[0] for row in seen] == ['skin.estuary', 'skin.bobbi.cinema', 'skin.bobbi.cinema'] * 2
    assert all(pans == legacy == 0 for skin, pans, legacy in seen if skin == 'skin.estuary')
    assert not state.pans.listeners and not state.legacy.listeners
    assert browse == [('skin.estuary', True)]  # First drain the old worker, then drop its subscriptions.
    assert old.history.home_history_changed is None and len(set(signals)) == 2
    assert not state.product.state.opened


def test_foreign_skin_is_not_a_global_library_refresh_target(resident, monkeypatch):
    from lib.services import widget_refresh

    state = resident
    calls = []
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.estuary')
    monkeypatch.setattr(xbmc, 'executebuiltin', lambda *args: calls.append(args), raising=False)
    monitor = SimpleNamespace(abortRequested=lambda: False, waitForAbort=lambda _: True)
    job = widget_refresh.WidgetRefreshService(host=state.host)
    job.monitor = monitor
    job.run()
    assert not calls and not state.history_read.is_set() and not job.observed


def test_user_refresh_timer_only_updates_public_bobbi_rows_while_idle(resident, monkeypatch):
    from lib.services import widget_refresh
    from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT

    p = resident
    minutes, idle, notices = [15], [0], []
    kodi = sys.modules['xbmc']
    utils = sys.modules['lib.utils.kodi.utils']
    monkeypatch.setattr(kodi, 'getGlobalIdleTime', lambda: idle[0], raising=False)
    monkeypatch.setattr(utils, 'get_setting', lambda name, *a: minutes[0] if name.endswith('_timer') else True)
    monkeypatch.setattr(utils, 'notification', lambda msg, **kw: notices.append(msg), raising=False)
    monkeypatch.setattr(kodi, 'executebuiltin', lambda *_: pytest.fail('No global library scan'), raising=False)
    job = widget_refresh.WidgetRefreshService(host=p.host, seed_initial=True)
    job._schedule_public(1)
    job._schedule_public(950)
    assert job.mailbox.empty()
    idle[0] = 35
    job._schedule_public(951)
    rows = job.mailbox.get_nowait()
    assert set(rows) == {'popular_tv', 'popular_movies', 'current_anime', 'anime_movies'} <= HOME_RAIL_CONTENT.keys()
    assert len(notices) == 1
    minutes[0] = 0
    job._schedule_public(1800)
    job._schedule_public(10800)
    assert job.mailbox.empty() and len(notices) == 1


def test_shutdown_while_loading_the_service_never_claims_the_new_profile(resident, monkeypatch):
    from lib import portable_runtime
    monitor = SimpleNamespace(abortRequested=lambda: True)
    monkeypatch.setattr(sys.modules['bobbi_platform.paths'], 'ProfileBinding',
                        lambda: pytest.fail("The abort preceded profile binding"))
    portable_runtime.main(monitor)
    assert resident.ticks == 0 and not resident.product.state.opened
