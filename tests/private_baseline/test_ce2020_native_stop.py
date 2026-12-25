"""Full native owner-loop module cooperates with real Host/Runtime shutdown."""
import importlib.util
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import sys
import time


def test_native_owner_and_auxiliary_monitor_exit_without_kodi_disable(tmp_path, monkeypatch):
    from bobbi_platform.host import Host
    from bobbi_platform import runtime
    class Monitor:
        def abortRequested(self): return False  # Kodi addon remains enabled.
        def waitForAbort(self, seconds): time.sleep(seconds); return False
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', Monitor)
    path=Path(__file__).resolve().parents[2]/'addons/plugin.video.bobbi/lib/services/background_service.py'
    spec=importlib.util.spec_from_file_location('ce2020_native_service', path)
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    calls, account_bindings = [], []
    account_changed = lambda: None
    control=SimpleNamespace(authority=SimpleNamespace(dispatch=lambda body: {'boot_id': 'native'},
        configure_accounts=lambda accounts:account_bindings.append(accounts), account_changed=account_changed),
        native=SimpleNamespace(subtitle_fallback=SimpleNamespace()), tick=lambda:None, close=lambda:calls.append('control_drained'))
    monkeypatch.setitem(sys.modules,'lib.services.playback_control',SimpleNamespace(PlaybackControlServer=lambda **kw:control))
    server=Host(tmp_path); server.start(); server.can_quiesce=lambda:True
    monkeypatch.setattr(runtime,'profile',lambda **kw:tmp_path/'runtime.json')
    actor=module.NativePlaybackMonitor()
    entered, done=Event(), Event()
    def auxiliary():
        monitor=actor._worker_monitor()
        def work():
            entered.set()
            assert monitor.waitForAbort(600)  # owner stop, not Kodi abort
            done.set()
        actor._auxiliary_workers.append(actor._start_worker(work))
    monkeypatch.setattr(actor,'_start_auxiliary_services',auxiliary)
    errors=[]
    presentation_ticks=[]
    def service():
        try: actor.run_owner_loop(host=server, presentation_tick=lambda:presentation_ticks.append(True))
        except BaseException as error: errors.append(error)
        finally: server.close()
    worker=Thread(target=service); worker.start()
    try:
        assert entered.wait(1)
        assert account_bindings == [server.playback_accounts]
        assert server.playback_accounts.legacy is server.accounts
        assert server.playback_accounts.snapshot() == server.accounts.snapshot()
        assert server.pans is None  # Multi-pan startup is still lazy.
        assert server.owner_account_changed is account_changed
        assert runtime.call('quiesce',{'protocol':1}) == {'accepted':True}
        worker.join(3)
        assert not worker.is_alive() and not errors and done.is_set()
        assert calls == ['control_drained'] and server._shutdown_complete
        assert presentation_ticks
    finally:
        server.stopping.set(); actor._owner_stopped.set()
        worker.join(4); server.close()


def test_managed_stock_kodi_runs_one_set_of_idle_jobs_and_drains_them(monkeypatch):
    from bobbi_platform import ce_update_notice as notice
    from lib import portable_runtime
    class Monitor:
        def abortRequested(self):
            return False
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(xbmc, 'Monitor', Monitor)
    monkeypatch.setattr(notice, 'supported', lambda: True)
    path = Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi/lib/services/background_service.py'
    spec = importlib.util.spec_from_file_location('lib.services.background_service', path)
    service = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, service)
    spec.loader.exec_module(service)
    entered = [Event() for _ in range(3)]
    stopped = []

    def wait(monitor, index):
        entered[index].set()
        if monitor.waitForAbort(4):
            stopped.append(index)

    def preload(monitor):
        worker = Thread(target=wait, args=(monitor, 2))
        worker.start()
        return worker

    monkeypatch.setattr(service.UpdateCheck, 'run', lambda self: wait(self.monitor, 0))
    monkeypatch.setattr(service.AutoUpdateCheck, 'run', lambda self: wait(self.monitor, 1))
    monkeypatch.setitem(sys.modules, 'lib.services.preloader', SimpleNamespace(
        StartupPreloader=lambda monitor: SimpleNamespace(run=lambda: preload(monitor))))
    reports = []
    actor, close = portable_runtime._standard_monitor(xbmc, reports.append)
    assert type(actor) is service.CinemaMonitor and not reports
    try:
        assert all(event.wait(2) for event in entered)
        assert not actor._auto_update_wake.is_set()
        actor.onNotification('bobbi.setup', 'Other.AutoUpdatePolicyChanged', '')
        assert actor._auto_update_wake.is_set()
    finally:
        close()
    assert sorted(stopped) == [0, 1, 2]
    assert len(actor._auxiliary_workers) == 3
    assert all(not worker.is_alive() for worker in actor._auxiliary_workers)
    monkeypatch.setattr(notice, 'supported', lambda: False)
    assert portable_runtime._standard_monitor(xbmc, reports.append)[1] is None
