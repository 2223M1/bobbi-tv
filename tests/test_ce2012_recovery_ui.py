"""Actual user entry, transaction and Kodi host adapter; only Kodi IO is fake."""
import sys
from types import SimpleNamespace
from threading import Thread, Event
import time

import pytest
from bobbi_platform import ce_install_ui as ui, runtime
from bobbi_platform.host import Host
from bobbi_platform.instance_lock import InstanceLock
from bobbi_platform.ce_installer import MANAGED
from test_ce_install_recovery import installed
from test_ce_general_installer import signing


@pytest.mark.parametrize('outcome', ['kept', 'declined', 'exit', 'unchanged'])
def test_rollback_result_never_covers_kodis_keep_prompt(monkeypatch, outcome):
    events = []
    host = ui.KodiHost.__new__(ui.KodiHost)
    host.monitor = SimpleNamespace(abortRequested=lambda: outcome == 'exit' and bool(events))
    host.xbmc = SimpleNamespace(Player=lambda: SimpleNamespace(isPlaying=lambda: False))
    host.locale = lambda: 'resource.language.en_gb'
    host.close = lambda: None
    host.details = lambda _: None
    host.restore_stock_font = lambda: events.append('font')
    host.skin = lambda: 'skin.estuary'

    def choose(target, current, maintenance):
        assert maintenance and current() and target == 'skin.bobbi.cinema'
        events.append('native')
        return outcome == 'kept'

    host.wait_for_skin = choose
    monkeypatch.setattr(ui.kodi, 'rpc', lambda *a: True)
    host.restore('skin.estuary' if outcome == 'unchanged' else 'skin.bobbi.cinema', [])
    ui._restored(host, SimpleNamespace(notification=lambda *a, **kw: events.append('result')))
    assert events == {'kept': ['native', 'result'], 'declined': ['native', 'font', 'result'],
                      'exit': ['native'], 'unchanged': ['result']}[outcome]


@pytest.mark.parametrize('choice', ['exit', 'retry_exit', 'rollback', 'decline'])
def test_real_main_keeps_recovery_choices_reachable(installed, monkeypatch, choice):
    actor = installed
    before = actor.host.read()
    def fail(*args):
        raise RuntimeError('persistent activation error')
    actor.host.activate = fail
    with pytest.raises(RuntimeError):
        actor.apply(actor.addons.parent / 'two.zip')
    choices = iter([0, -1] if choice == 'retry_exit' else [1, -1] if choice in ('rollback', 'decline') else [-1])
    menus = []
    def select(title, actions, **kw):
        menus.append((title, actions))
        return next(choices)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace())
    confirmations = []
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: SimpleNamespace(
        select=select, yesno=lambda *a: confirmations.append(a) or choice == 'rollback')))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(actor.addons)))
    monkeypatch.setattr(ui, 'profile', lambda *a, **kw: actor.work)
    monkeypatch.setattr(ui, 'KodiHost', lambda: actor.host)
    monkeypatch.setattr(ui, 'Installer', lambda *a: actor)
    monkeypatch.setattr(ui.kodi, 'rpc', lambda method, params: {'value': 'Arial'})
    ui.main()
    assert menus[0][0] == '安装未完成'
    assert len(menus[0][1]) == 3
    assert len(confirmations) == int(choice in ('rollback', 'decline'))
    assert (actor.addons.parent / 'user-history').read_text() == 'new user data'
    if choice == 'rollback':
        assert actor._read()['phase'] == 'restored'
        assert actor.host.read() == before
        assert all('1.0.0' in (actor.addons/n/'addon.xml').read_text() for n in MANAGED)
    else:
        assert actor._read()['phase'] == 'activation_pending'
        assert len(menus) == (2 if choice == 'retry_exit' else 1)


@pytest.mark.parametrize('fallback', ['enabled', 'disabled', 'absent', 'unknown', 'malformed'])
def test_strict_snapshot_does_not_invent_disabled(monkeypatch, fallback):
    def rpc(method, params):
        if method == 'Addons.GetAddonDetails' or fallback == 'unknown':
            raise RuntimeError('unavailable')
        if fallback == 'malformed':
            return {'addons': [{'broken': True}]}
        return {'addons': [] if fallback == 'absent' else [
            {'addonid': 'plugin.video.bobbi', 'enabled': fallback == 'enabled', 'version': '1'}]}
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    host = ui.KodiHost.__new__(ui.KodiHost)
    if fallback in ('unknown', 'malformed'):
        with pytest.raises(RuntimeError): host.details('plugin.video.bobbi')
    else:
        value = host.details('plugin.video.bobbi')
        assert value == (None if fallback == 'absent' else
            dict(addonid='plugin.video.bobbi', enabled=fallback == 'enabled', version='1'))


def test_readiness_requires_actual_owner_queue_not_registration(tmp_path, monkeypatch):
    path = tmp_path/'runtime.json'
    monkeypatch.setattr(runtime, 'profile', lambda **_: path)
    monkeypatch.setattr('bobbi_platform.ce_kodi_host.profile', lambda **_: path)
    server = Host(tmp_path)
    server.start()
    server.bind_owner(lambda body: {'adapter': 'standard', 'desired': None})
    host = ui.KodiHost.__new__(ui.KodiHost)
    commands = []
    host.xbmc = SimpleNamespace(executebuiltin=commands.append)
    host.monitor = SimpleNamespace(waitForAbort=lambda _: False)
    finished = []
    worker = Thread(target=lambda: (host.ensure_running(), finished.append(True)))
    try:
        worker.start()
        end = time.monotonic()+1
        while server.calls.empty() and time.monotonic()<end: time.sleep(.005)
        assert not finished  # runtime file and enabled flags cannot complete it.
        server.tick()
        worker.join(1)
        assert finished == [True] and not commands
    finally:
        server.close()


def test_enabled_without_host_restarts_actual_service_once(tmp_path, monkeypatch):
    monkeypatch.setattr('bobbi_platform.ce_kodi_host.profile', lambda **_: tmp_path/'runtime.json')
    replies, commands, enabled = [False], [], [True]
    def call(*args, **kwargs):
        if not replies[0]: raise OSError('not running')
        return {'adapter': 'standard', 'desired': None}
    monkeypatch.setattr(runtime, 'call', call)
    host = ui.KodiHost.__new__(ui.KodiHost)
    host.xbmc = SimpleNamespace(executebuiltin=lambda command: pytest.fail('Unmanaged RunScript'))
    def rpc(method, params):
        assert params['addonid'] == 'plugin.video.bobbi'
        if method == 'Addons.GetAddonDetails':
            return {'addon': {'enabled': enabled[0], 'version': '1'}}
        assert method == 'Addons.SetAddonEnabled'
        commands.append(params['enabled'])
        enabled[0] = params['enabled']
        replies[0] = enabled[0]
        return 'OK'
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    host.monitor = SimpleNamespace(waitForAbort=lambda _: False)
    host.ensure_running()
    assert commands == [False, True] and enabled[0]


def test_host_shutdown_keeps_os_lease_through_dependency_close(tmp_path):
    host = Host(tmp_path)
    host.start()
    verified = []
    def close_stream():
        contender = InstanceLock(str(tmp_path/'runtime.json')+'.lock')
        with pytest.raises(OSError): contender.acquire()
        verified.append(True)
    host.streams = SimpleNamespace(close=close_stream)
    host.close()
    assert verified == [True]
    contender = InstanceLock(str(tmp_path/'runtime.json')+'.lock')
    contender.acquire()
    contender.close()


@pytest.mark.parametrize('worker_kind', ['http', 'engine', 'catalog'])
def test_runtime_lease_outlives_admitted_slow_work(tmp_path, monkeypatch, worker_kind):
    entered, release = Event(), Event()
    server = Host(tmp_path)
    server.start()
    monkeypatch.setattr(runtime, 'profile', lambda **_: tmp_path/'runtime.json')
    def slow(*args):
        entered.set()
        if not release.wait(4): raise RuntimeError('fixture was not released')
        return {}
    if worker_kind == 'http':
        server.runtime.server.dispatch = slow
        worker = Thread(target=lambda: runtime.call('status', {}, timeout=5))
    else:
        worker = Thread(target=slow)
        setattr(server, 'engine_worker' if worker_kind == 'engine' else 'refresh_worker', worker)
    worker.start()
    assert entered.wait(1)
    closed = Event()
    closer = Thread(target=lambda: (server.close(), closed.set()))
    closer.start()
    contender = InstanceLock(str(tmp_path/'runtime.json')+'.lock')
    try:
        assert not closed.wait(.5), 'unfinished work is not quiescence'
        with pytest.raises(OSError): contender.acquire()
    finally:
        release.set()
        worker.join(3)
        closer.join(3)
    assert closed.is_set()
    contender.acquire()
    contender.close()


def test_persistent_restore_failure_keeps_retry_and_exit_reachable(installed, monkeypatch):
    actor = installed
    actor.apply(actor.addons.parent/'two.zip')
    actor.host.restore = lambda *args: (_ for _ in ()).throw(RuntimeError('persistent restore'))
    with pytest.raises(RuntimeError): actor.rollback()
    menus, choices = [], iter([0, -1])
    def select(title, actions, **kw):
        menus.append(actions)
        return next(choices)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: SimpleNamespace(select=select)))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(actor.addons)))
    monkeypatch.setattr(ui, 'profile', lambda *a, **kw: actor.work)
    monkeypatch.setattr(ui, 'KodiHost', lambda: actor.host)
    monkeypatch.setattr(ui, 'Installer', lambda *a: actor)
    monkeypatch.setattr(ui.kodi, 'rpc', lambda method, params: {'value': 'Arial'})
    ui.main()
    assert len(menus) == 2 and all(len(menu) == 2 for menu in menus)
    assert actor._read()['host_pending'] == 'restore'
    assert (actor.addons.parent/'user-history').read_text() == 'new user data'
