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
                        or xbmc.getCondVisibility('System.HasModalDialog')
                        or not binding.is_current()
                    )

                # Skin activation and the first Home directories have priority
                # over reading the recovery ZIP and taking the install lock.
                if verify_entry and not cancelled():
                    from bobbi_platform.ce_install_ui import ensure_entry_synced_from_recovery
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


class DebridExpirationCheck:
    def run(self):
        kodilog("Debrid Expiration Check Service Started...", level=xbmc.LOGINFO)
        if not get_setting("debrid_expiration_enabled"):
            return

        try:
            threshold = int(get_setting("debrid_expiration_threshold", 3))

            def notify_expiration(name, days):
                from lib.utils.kodi.utils import notification, translation

                if days == 0:
                    msg = translation(90231) % name
                else:
                    msg = translation(90230) % (name, days)
                notification(msg, time=5000)

            if get_setting("real_debrid_enabled") and get_setting("real_debrid_token"):
                from lib.api.debrid.realdebrid import RealDebrid

                rd = RealDebrid(str(get_setting("real_debrid_token", "")))
                days = rd.days_remaining()
                if days is not None and days <= threshold:
                    notify_expiration("Real-Debrid", days)

            alldebrid_token = get_setting("alldebrid_token")
            if get_setting("alldebrid_enabled") and alldebrid_token:
                from lib.api.debrid.alldebrid import AllDebrid

                ad = AllDebrid(str(alldebrid_token))
                days = ad.days_remaining()
                if days is not None and days <= threshold:
                    notify_expiration("AllDebrid", days)

            if get_setting("torbox_enabled") and get_setting("torbox_token"):
                from lib.api.debrid.torbox import Torbox

                tb = Torbox(get_setting("torbox_token"))
                days = tb.days_remaining()
                if days is not None and days <= threshold:
                    notify_expiration("Torbox", days)

            if get_setting("premiumize_enabled") and get_setting("premiumize_token"):
                from lib.api.debrid.premiumize import Premiumize

                pm = Premiumize(str(get_setting("premiumize_token", "")))
                days = pm.days_remaining()
                if days is not None and days <= threshold:
                    notify_expiration("Premiumize", days)

            if get_setting("debrider_enabled") and get_setting("debrider_token"):
                from lib.api.debrid.debrider import Debrider

                db = Debrider(get_setting("debrider_token"))
                days = db.days_remaining()
                if days is not None and days <= threshold:
                    notify_expiration("Debrider", days)

        except Exception as e:
            kodilog(f"Error in DebridExpirationCheck: {e}", level=xbmc.LOGERROR)


class CinemaMonitor(xbmc.Monitor):
    """Own idle catalogue warming, enabled account sync and signed updates."""

    def __init__(self, player=None):
        super().__init__()
        self._player = player
        self._on_input = None
        self._owner_stopped = Event()
        self._auxiliary_thread = None
        self._auxiliary_status = 'NOT_STARTED'
        self._auxiliary_workers = []
        self._auto_update_wake = Event()

    def start(self):
        self._auxiliary_thread = Thread(target=self._start_auxiliary_services,
                                        name='AuxiliaryStartup', daemon=True)
        self._auxiliary_thread.start()

    def bind_input(self, callback):
        self._on_input = callback

    def close(self):
        self._on_input = None
        self._owner_stopped.set()
        # Startup can still be registering child jobs. Drain it before taking
        # the final child inventory; Kodi's addon abort wakes their stop loops.
        if self._auxiliary_thread is not None:
            xbmc.log('[BOBBI-SHUTDOWN] auxiliary startup join ' + self._auxiliary_status, xbmc.LOGINFO)
            self._auxiliary_thread.join()
        for worker in self._auxiliary_workers:
            xbmc.log('[BOBBI-SHUTDOWN] auxiliary worker join ' + worker.name, xbmc.LOGINFO)
            worker.join()
        self._player = None
        xbmc.log('[BOBBI-SHUTDOWN] auxiliary workers drained', xbmc.LOGINFO)

    def _start_worker(self, target):
        worker = Thread(target=target, daemon=True)
        worker.start()
        return worker

    def _worker_monitor(self):
        from bobbi_platform.stop_monitor import StopMonitor
        return StopMonitor(self._owner_stopped, self, self._player)

    def _start_auxiliary_services(self):
        self._auxiliary_status = 'RUNNING'
        try:
            if self._owner_stopped.is_set() or self.abortRequested():
                return
            self._start_maintenance()
            if not self._owner_stopped.is_set() and not self.abortRequested():
                self._start_integrations()
            self._auxiliary_status = 'STOPPED' if self._owner_stopped.is_set() else 'COMPLETE'
        except Exception as error:
            self._auxiliary_status = 'FAILED'
            # Preserve a real diagnostic without copying provider credentials.
            kodilog('Auxiliary startup failed: ' + type(error).__name__, level=xbmc.LOGERROR)

    def _start_maintenance(self):
        for job in (UpdateCheck(self._worker_monitor()),
                    AutoUpdateCheck(self._worker_monitor(), self._auto_update_wake)):
            self._auxiliary_workers.append(self._start_worker(job.run))
        from lib.services.preloader import StartupPreloader
        self._auxiliary_workers.append(StartupPreloader(self._worker_monitor()).run())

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
            lambda: (self._start_worker(DebridExpirationCheck().run)
                     if get_setting("debrid_expiration_enabled") else None),
        )
        for operation in operations:
            if self._owner_stopped.is_set() or self.abortRequested():
                return
            worker = operation()
            if worker is not None:
                self._auxiliary_workers.append(worker)
        if get_setting("auto_start_jacktook", False) and not self._owner_stopped.is_set():
            xbmc.executebuiltin("RunAddon(plugin.video.bobbi)")

    def onScreensaverActivated(self):
        set_property_no_fallback(pause_services_prop, "true")
        kodilog("PAUSING services due to device sleep", level=xbmc.LOGINFO)

    def onScreensaverDeactivated(self):
        clear_property(pause_services_prop)
        self._auto_update_wake.set()
        kodilog("UNPAUSING services due to device awake", level=xbmc.LOGINFO)

    def onSettingsChanged(self):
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

    def onNotification(self, sender, method, data):
        if self._on_input is not None:
            self._on_input(sender, method)
        # Player state belongs to the file-bound standard session.
        if method == "System.OnSleep":
            set_property_no_fallback(pause_services_prop, "true")
            kodilog(
                "PAUSING services due to device sleep",
                level=xbmc.LOGINFO,
            )
        elif method in ("System.OnWake", "Other.System.OnWake"):
            clear_property(pause_services_prop)
            self._auto_update_wake.set()
            kodilog(
                "UNPAUSING services due to device awake",
                level=xbmc.LOGINFO,
            )
        elif method == "Other.AutoUpdatePolicyChanged":
            self._auto_update_wake.set()
