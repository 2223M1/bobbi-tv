"""Full native owner-loop module cooperates with real Host/Runtime shutdown."""
import importlib.util
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import sys
import time


def test_managed_stock_kodi_runs_one_set_of_idle_jobs_and_drains_them(monkeypatch):
    from bobbi_platform import ce_update_notice as notice
    from lib import portable_runtime
    from threading import get_ident
    registrations = []
    owner = get_ident()
    class Monitor:
        def __init__(self):
            registrations.append(get_ident())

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
    player = object()
    monitor = xbmc.Monitor()
    actor = portable_runtime._maintenance(monitor, reports.append, player)
    assert type(actor) is service.CinemaServices and not reports
    try:
        assert all(event.wait(2) for event in entered)
        assert registrations == [owner]
        worker = actor._worker_monitor()
        assert worker.monitor is monitor and worker.player is player
        assert not actor._auto_update_wake.is_set()
        actor.notify('Other.AutoUpdatePolicyChanged')
        assert actor._auto_update_wake.is_set()
    finally:
        actor.close()
    assert sorted(stopped) == [0, 1, 2]
    assert len(actor._auxiliary_workers) == 3
    assert all(not worker.is_alive() for worker in actor._auxiliary_workers)
    monkeypatch.setattr(notice, 'supported', lambda: False)
    assert portable_runtime._maintenance(monitor, reports.append, player) is None
