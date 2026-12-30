import time
from threading import Event, Thread

import xbmc

from lib.utils.kodi.settings import update_delay
from lib.utils.kodi.utils import (
    clear_cached_settings,
    clear_property,
    get_setting,
    kodilog,
    set_property_no_fallback,
)

pause_services_prop = "bobbi.pause_services"


def _start_optional_sync(module_name, class_name, flags, credentials=(), monitor=None):
    """Do not import provider clients or create idle threads for disabled sync."""
    if not all(str(get_setting(key)).lower() == "true" for key in flags):
        return None
    if not all(get_setting(key) for key in credentials):
        return None

    def run():
        try:
            from importlib import import_module
            service_type = getattr(import_module(module_name), class_name)
            service = service_type(monitor=monitor) if monitor is not None else service_type()
            # Each service retains its own auth/profile checks and stop loop.
            service.run()
        except Exception as error:
            kodilog(class_name + " failed: " + type(error).__name__, level=xbmc.LOGERROR)

    thread = Thread(target=run, name=class_name, daemon=True)
    thread.start()
    return thread


def updates_check_addon(*args, **kwargs):
    # Keep the existing updater and test seam; import only on its auxiliary job.
    from lib.updater import updates_check_addon as update
    return update(*args, **kwargs)


class UpdateCheck:
    def __init__(self, monitor=None):
        self.monitor = monitor

    def run(self):
        from bobbi_platform.ce_update_notice import supported
        if not supported():
            return
        monitor = self.monitor or xbmc.Monitor()
        delay = update_delay()
        while not monitor.waitForAbort(delay):
            try:
                result = updates_check_addon(automatic=True, monitor=monitor)
                delay = 60 if result == 'deferred' else 6 * 3600
            except Exception as error:
                # Discovery is advisory. No popup for transport errors, no
                # retries on the playback/GUI thread and no sensitive URLs.
                kodilog('Update discovery: ' + type(error).__name__, level=xbmc.LOGWARNING)
                delay = 15 * 60


class AutoUpdateCheck:
    """Idle automatic update worker (enabled by default; checks GitCode + GitHub)."""

    def __init__(self, monitor=None, wake_event=None):
        self.monitor = monitor
        self.wake_event = wake_event

    def _wait_or_wake(self, monitor, seconds):
        if self.wake_event is None:
            return monitor.waitForAbort(seconds)
        remaining = float(seconds)
        while remaining > 0:
            step = min(1.0, remaining)
            if monitor.waitForAbort(step):
                return True
            if self.wake_event.is_set():
                self.wake_event.clear()
                return False
            remaining -= step
        return False

    def run(self):
        import xbmcgui
        from bobbi_platform.ce_update_notice import (
            NoticeProfile,
            check_auto_update,
            coreelec,
            supported,
            sync_update_properties,
        )
        if not supported():
            return
        sync_update_properties()
        if not coreelec():
            return
        verify_entry = True
        monitor = self.monitor or xbmc.Monitor()
        delay = 25
        while not self._wait_or_wake(monitor, delay):
            try:
                binding = NoticeProfile()
                if not binding.is_current():
                    delay = 60
                    continue
                work = binding.root('script.bobbi.start')
                sync_update_properties(work, installation=binding.installation)
                player = getattr(monitor, 'player', None) or xbmc.Player()

                def cancelled():
                    return (
                        monitor.abortRequested()
                        or player.isPlaying()
                        or xbmc.getGlobalIdleTime() < 20
                        or xbmc.getCondVisibility('System.HasVisibleModalDialog')
                        or not binding.is_current()
                    )

                # Skin activation and the first Home directories have priority
                # over reading the recovery ZIP and taking the install lock.
                if verify_entry and not cancelled():
                    from bobbi_platform.ce_entry import ensure_entry_synced_from_recovery
                    ensure_entry_synced_from_recovery(binding.installation)
                    verify_entry = False

                def notify(tag):
                    from bobbi_platform.i18n import current_locale
                    en = current_locale() == 'en_gb'
                    xbmcgui.Dialog().notification(
                        'Bobbi TV Auto-Update' if en else '波比 TV 收到更新推送',
                        (f'Updating to {tag} in background...' if en else f'正在后台自动更新至 {tag}…'),
                        sound=False,
                    )

                def dispatch(_tag):
                    xbmc.executebuiltin('RunScript(script.bobbi.start,auto)', False)

                outcome = check_auto_update(work, cancelled, dispatch, notify=notify,
                                            installation=binding.installation)
                if outcome == 'deferred':
                    delay = 25
                elif outcome in ('dispatched', 'cooldown'):
                    delay = 300
                else:
                    delay = 1800
            except Exception as error:
                kodilog('Auto-update check: ' + type(error).__name__, level=xbmc.LOGWARNING)
                delay = 300


# Only these clients expose an expiry date. Do not import their network
# stacks until a provider is enabled and the current profile has a token.
_EXPIRY = (
    ('real_debrid', 'realdebrid', 'RealDebrid', 'Real-Debrid'),
    ('alldebrid', 'alldebrid', 'AllDebrid', 'AllDebrid'),
    ('torbox', 'torbox', 'Torbox', 'TorBox'),
    ('premiumize', 'premiumize', 'Premiumize', 'Premiumize'),
    ('debrider', 'debrider', 'Debrider', 'Debrider'),
)


def _subscription_token(key):
    if get_setting(key + '_enabled') is True:
        value = get_setting(key + '_token')
        if isinstance(value, str) and value.strip():
            return value


class _ExpirySession:
    """A single cancellable request at a time, including token initialization.

    Closing an idle requests pool alone cannot interrupt a blocked read.
    Use the existing bounded transport for DNS, TLS and the response body.
    """
    timeout = 2.0

    def __init__(self, stopping):
        self.stopping = stopping
        self.active = None

    def close(self):
        attempt = self.active
        if attempt is not None:
            attempt.abort()

    def request(self, method, url, *, headers, timeout, params=None, data=None, json=None):
        from contextlib import closing
        from requests import Request, Response
        from bobbi_core.bounded_http import AttemptHandle, open_connection

        if method not in ('GET', 'POST') or not url.startswith('https://'):
            raise ValueError('EXPIRY_ENDPOINT')
        req = Request(method, url, headers=headers, params=params, data=data, json=json).prepare()
        req.headers.update({'Accept-Encoding': 'identity', 'Connection': 'close'})
        deadline = time.monotonic() + min(timeout, self.timeout)
        with AttemptHandle(deadline=deadline, read_window=1.5, cancelled=self.stopping.is_set) as attempt:
            self.active = attempt
            try:
                attempt.check()
                conn, target = open_connection(req.url, attempt, connect_cap=1.5)
                with closing(conn):
                    conn.request(method, target, body=req.body, headers=req.headers)
                    with conn.getresponse() as reply:
                        if not 200 <= reply.status < 300:
                            raise OSError('EXPIRY_UNAVAILABLE')
                        content = reply.read(256 * 1024 + 1)
                        if len(content) > 256 * 1024:
                            raise ValueError('EXPIRY_TOO_LARGE')
                        attempt.finish()
                        response = Response()
                        response.status_code = reply.status
                        response.headers.update(reply.getheaders())
                        response._content = content
                        return response
            finally:
                self.active = None


def _check_expiry(current, session):
    """One pass on the existing startup worker. Never notify another profile."""
    if not current() or get_setting('debrid_expiration_enabled') is not True:
        return
    from importlib import import_module
    from contextlib import closing

    for key, module, name, label in _EXPIRY:
        if not current():
            return
        token = _subscription_token(key)
        if not token:
            continue
        try:
            client = getattr(import_module('lib.api.debrid.' + module), name)
            if not current() or token != _subscription_token(key):
                continue
            account = client(token, session=session, timeout=session.timeout)
            with closing(account.session):
                if not current():
                    return
                days = account.days_remaining()
            if days is None or not current() or get_setting('debrid_expiration_enabled') is not True:
                continue
            if days > int(get_setting('debrid_expiration_threshold', 3)):
                continue
            from lib.utils.kodi.utils import notification, translation
            text = translation(90231) % label if days == 0 else translation(90230) % (label, days)
            if token == _subscription_token(key) and current():
                notification(text, time=5000)
        except Exception as error:
            kodilog(label + ' expiry check failed: ' + type(error).__name__, level=xbmc.LOGERROR)


class CinemaServices:
    """Own idle catalogue warming, enabled account sync and signed updates."""

    def __init__(self, monitor, player, current):
        self._current = current
        self._monitor = monitor
        self._player = player
        self._owner_stopped = Event()
        self._expiry = _ExpirySession(self._owner_stopped)
        self._auxiliary_thread = None
        self._auxiliary_status = 'NOT_STARTED'
        self._auxiliary_workers = []
        self._auto_update_wake = Event()

    def start(self):
        self._auxiliary_thread = Thread(target=self._start_auxiliary_services,
                                        name='AuxiliaryStartup', daemon=True)
        self._auxiliary_thread.start()

    def close(self):
        self._owner_stopped.set()
        self._expiry.close()
        # One deadline for startup and all children, including a worker
        # registered while shutdown was being requested.
        deadline = time.monotonic() + 1.5
        def drain(worker):
            worker.join(max(0, deadline - time.monotonic()))
            if worker.is_alive():
                xbmc.log('[BOBBI-SHUTDOWN] still stopping ' + worker.name, xbmc.LOGWARNING)
        if self._auxiliary_thread is not None:
            drain(self._auxiliary_thread)
        for worker in tuple(self._auxiliary_workers):
            drain(worker)
        self._player = None

    def _start_worker(self, target):
        worker = Thread(target=target, daemon=True)
        worker.start()
        return worker

    def _worker_monitor(self):
        from bobbi_platform.stop_monitor import StopMonitor
        return StopMonitor(self._owner_stopped, self._monitor, self._player)

    def _start_auxiliary_services(self):
        self._auxiliary_status = 'RUNNING'
        try:
            if self._owner_stopped.is_set() or self._monitor.abortRequested():
                return
            self._start_maintenance()
            if not self._owner_stopped.is_set() and not self._monitor.abortRequested():
                self._start_integrations()
            self._auxiliary_status = 'STOPPED' if self._owner_stopped.is_set() else 'COMPLETE'
        except Exception as error:
            self._auxiliary_status = 'FAILED'
            # Preserve a real diagnostic without copying provider credentials.
            kodilog('Auxiliary startup failed: ' + type(error).__name__, level=xbmc.LOGERROR)

    def _start_maintenance(self):
        # Older launchers cannot request the handoff. This worker runs on
        # entry into Cinema, after the new platform's install has completed.
        try:
            from bobbi_platform.glass_settings import refresh_owned
            refresh_owned(current=lambda: self._active() and not self._player.isPlaying())
        except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
            kodilog('Optional glass launcher unchanged', level=xbmc.LOGWARNING)
        for job in (UpdateCheck(self._worker_monitor()),
                    AutoUpdateCheck(self._worker_monitor(), self._auto_update_wake)):
            self._auxiliary_workers.append(self._start_worker(job.run))
        from lib.services.preloader import StartupPreloader
        self._auxiliary_workers.append(StartupPreloader(self._worker_monitor()).run())

    def _active(self):
        return not self._owner_stopped.is_set() and not self._monitor.abortRequested() and self._current()

    def _start_integrations(self):
        """Start only the integrations explicitly enabled for this profile."""
        operations = (
            lambda: _start_optional_sync("lib.services.trakt_sync", "TraktSyncService",
                                         ("trakt_enabled", "is_trakt_auth"), monitor=self._worker_monitor()),
            lambda: _start_optional_sync("lib.services.simkl_sync", "SimklSyncService",
                                         ("simkl_enabled", "simkl_authenticated"),
                                         ("simkl_access_token",), monitor=self._worker_monitor()),
            lambda: _start_optional_sync("lib.services.nuvio_sync", "NuvioSyncService",
                                         ("nuvio_enabled", "nuvio_authenticated"),
                                         ("nuvio_access_token", "nuvio_profile_id"), monitor=self._worker_monitor()),
        )
        for operation in operations:
            if not self._active():
                return
            worker = operation()
            if worker is not None:
                self._auxiliary_workers.append(worker)
        if get_setting('auto_start_jacktook', False) is True and self._active():
            xbmc.executebuiltin("RunAddon(plugin.video.bobbi)")
        _check_expiry(self._active, self._expiry)

    def pause(self):
        set_property_no_fallback(pause_services_prop, "true")
        kodilog("PAUSING services due to device sleep", level=xbmc.LOGINFO)

    def resume(self):
        clear_property(pause_services_prop)
        self._auto_update_wake.set()
        kodilog("UNPAUSING services due to device awake", level=xbmc.LOGINFO)

    def settings_changed(self):
        clear_cached_settings()
        from lib.utils.tmdb_init import ensure_tmdb_init

        ensure_tmdb_init()
        try:
            from lib.portable_runtime import _sync_host_ui_properties
            _sync_host_ui_properties()
        except Exception:
            pass
        kodilog(
            "Cleared cached settings and refreshed TMDB language after Kodi settings change",
            level=xbmc.LOGINFO,
        )

    def notify(self, method):
        if method == "System.OnSleep":
            self.pause()
        elif method in ("System.OnWake", "Other.System.OnWake"):
            self.resume()
        elif method == "Other.AutoUpdatePolicyChanged":
            self._auto_update_wake.set()
