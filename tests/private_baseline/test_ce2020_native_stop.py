"""Full native owner-loop module cooperates with real Host/Runtime shutdown."""
import importlib.util
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
import sys

import pytest


def test_managed_stock_kodi_runs_one_set_of_idle_jobs_and_drains_them(monkeypatch):
    from bobbi_platform import ce_update_notice as notice, glass_settings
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
    # The reminder defaults to enabled even on a fresh installation, but
    # without configured accounts it must not create any additional workers.
    monkeypatch.setattr(service, 'get_setting',
                        lambda key, default=None: key == 'debrid_expiration_enabled')
    reports = []
    glass_calls = []
    monkeypatch.setattr(glass_settings, 'refresh_owned', lambda *, current: glass_calls.append((get_ident(), current)))
    player = SimpleNamespace(isPlaying=lambda: False)
    monitor = xbmc.Monitor()
    actor = portable_runtime._maintenance(monitor, reports.append, player, lambda: True)
    assert type(actor) is service.CinemaServices and not reports
    try:
        assert all(event.wait(2) for event in entered)
        actor._auxiliary_thread.join(2)
        assert actor._auxiliary_status == 'COMPLETE' and not actor._auxiliary_thread.is_alive()
        assert len(glass_calls) == 1
        thread_id, current = glass_calls[0]
        assert thread_id == actor._auxiliary_thread.ident and thread_id != owner and current()
        assert registrations == [owner]
        worker = actor._worker_monitor()
        assert worker.monitor is monitor and worker.player is player
        assert not actor._auto_update_wake.is_set()
        actor.notify('Other.AutoUpdatePolicyChanged')
        assert actor._auto_update_wake.is_set()
    finally:
        actor.close()
    assert sorted(stopped) == [0, 1, 2]
    assert not current()
    assert len(actor._auxiliary_workers) == 3
    assert all(not worker.is_alive() for worker in actor._auxiliary_workers)
    monkeypatch.setattr(notice, 'supported', lambda: False)
    assert portable_runtime._maintenance(monitor, reports.append, player, lambda: True) is None


@pytest.mark.parametrize('event', [
    'ok', 'due', 'future', 'disabled', 'empty', 'new_profile', 'new_token', 'closed', 'error',
])
def test_optional_expiry_runs_on_startup_worker_and_only_notifies_the_same_login(monkeypatch, event):
    from lib.services import background_service as service
    from lib.utils.kodi import utils
    from threading import get_ident

    active = [True]
    calls, messages, logs = [], [], []
    settings = dict(debrid_expiration_enabled=event != 'disabled',
                    real_debrid_enabled=True,
                    real_debrid_token=' ' if event == 'empty' else 'TEST-CREDENTIAL')
    monkeypatch.setattr(service, 'get_setting', settings.get)
    monkeypatch.setattr(service, 'kodilog', lambda text, **kw: logs.append(text))
    monkeypatch.setattr(utils, 'translation', lambda n: '%s today' if n == 90231 else '%s %d')
    monkeypatch.setattr(utils, 'notification', lambda text, **kw: messages.append(text))
    monitor = SimpleNamespace(abortRequested=lambda: False)
    jobs = service.CinemaServices(monitor, object(), lambda: active[0])

    class Account:
        def __init__(self, token, *, session, timeout):
            assert token == 'TEST-CREDENTIAL'
            assert session is jobs._expiry and 0 < timeout <= 2
            self.session = SimpleNamespace(close=lambda: calls.append('closed'))
        def days_remaining(self):
            calls.append(get_ident())
            if event == 'error':
                raise RuntimeError('TEST-CREDENTIAL')
            if event == 'new_token':
                settings['real_debrid_token'] = 'other'
            if event == 'new_profile':
                active[0] = False
            if event == 'closed':
                jobs._owner_stopped.set()
            return {'due': 0, 'future': 14}.get(event, 2)
    monkeypatch.setitem(sys.modules, 'lib.api.debrid.realdebrid', SimpleNamespace(RealDebrid=Account))
    jobs._start_integrations()
    assert not jobs._auxiliary_workers
    assert calls == ([] if event in ('empty', 'disabled') else [get_ident(), 'closed'])
    assert messages == {'ok':['Real-Debrid 2'], 'due':['Real-Debrid today']}.get(event, [])
    assert bool(logs) == (event == 'error') and 'TEST-CREDENTIAL' not in repr(logs)


@pytest.mark.parametrize('phase', ['headers', 'body'])
def test_shutdown_interrupts_expiry_read_and_blocks_the_next_attempt(monkeypatch, phase):
    from http.client import HTTPConnection
    from socket import socketpair
    from time import monotonic
    from bobbi_core import bounded_http
    from lib.services import background_service as service
    jobs = service.CinemaServices(SimpleNamespace(abortRequested=lambda: False), object(), lambda: True)
    errors = []
    local, peer = socketpair()
    with local, peer:
        def connected(url, attempt, **options):
            assert url == 'https://account.invalid/status'
            conn = HTTPConnection('account.invalid')
            # Inject the same non-blocking reader as BoundedHTTPSConnection.
            # A raw socketpair can stay blocked after shutdown on Windows.
            conn.sock = local
            return bounded_http.bind_connection(conn, attempt), '/status'
        monkeypatch.setattr(bounded_http, 'open_connection', connected)
        def request():
            return jobs._expiry.request('GET', 'https://account.invalid/status', headers={}, timeout=15)
        def worker():
            try:
                request()
            except OSError as error:
                errors.append(type(error).__name__)
        jobs._auxiliary_thread = Thread(target=worker, daemon=True)
        jobs._auxiliary_thread.start()
        peer.settimeout(2)
        assert peer.recv(2048).startswith(b'GET /status ')
        if phase == 'body':
            peer.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\npartial')
        start = monotonic()
        jobs.close()
        assert monotonic() - start < 1
        assert not jobs._auxiliary_thread.is_alive() and jobs._expiry.active is None and errors
        with pytest.raises(bounded_http.AttemptCancelled):
            request()


def test_workers_share_one_shutdown_deadline_and_interrupt_before_the_first_join(monkeypatch):
    from lib.services import background_service as service
    clock, seen = [42.], []
    monkeypatch.setattr(service, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    jobs = service.CinemaServices(SimpleNamespace(abortRequested=lambda: False), object(), lambda: True)
    jobs._expiry.active = SimpleNamespace(abort=lambda: seen.append('abort'))
    def wait(timeout):
        seen.append(timeout)
        clock[0] += timeout
    pending = SimpleNamespace(join=wait, is_alive=lambda: True, name='slow')
    jobs._auxiliary_thread, jobs._auxiliary_workers = pending, [pending]*5
    jobs.close()
    assert seen == ['abort', 1.5, 0, 0, 0, 0, 0]
    assert jobs._owner_stopped.is_set()
