"""Own one profile, one stock Kodi playback loop and its cancellable background work."""
from contextlib import ExitStack, nullcontext
from pathlib import Path
import sys
import time


def _detect_vs10_support(*, sys_root=Path('/sys'), platform_name=None):
    plat = sys.platform if platform_name is None else platform_name
    if not str(plat).startswith('linux'):
        return False
    root = Path(sys_root)
    try:
        if (root / 'module/amdolby_vision').exists():
            return True
    except OSError:
        pass
    dv_cap = root / 'class/amhdmitx/amhdmitx0/dv_cap'
    try:
        if dv_cap.is_file():
            with dv_cap.open('rb') as handle:
                handle.read(64)
            return True
    except OSError:
        pass
    return False


def _is_noisy_chunk_observation(code: str) -> bool:
    """Route high-frequency per-chunk playback read yields/completions to LOGDEBUG.

    Keeps begin, end, retry, failure, and 20s READ_WINDOW summaries at LOGINFO so
    production CoreELEC TF cards do not flush thousands of synchronous log lines
    during high-bitrate playback while handling Yatse / remote input.
    """
    if not isinstance(code, str):
        return False
    if code.startswith('READ_YIELDED '):
        return True
    if '"event":"share_read"' in code and '"outcome":"failed"' not in code:
        if all(tag not in code for tag in ('"phase":"begin"', '"phase":"end"', '"phase":"retry"')):
            return True
    return False


def _sync_host_ui_properties(*, sys_root=Path('/sys'), platform_name=None):
    try:
        import xbmcgui
        supports_vs10 = _detect_vs10_support(sys_root=sys_root, platform_name=platform_name)
        xbmcgui.Window(10000).setProperty('Bobbi.Host.SupportsVS10', 'true' if supports_vs10 else '')
    except Exception:
        pass
    # The renderer observer owns live status. The settings panel can still
    # request a full diagnostics scan. Startup must not contend for its locks.
    try:
        from bobbi_platform.ce_update_notice import sync_update_properties
        sync_update_properties()
    except Exception:
        pass


def _maintenance(monitor, report, player, current):
    """Only an installed generation may run maintenance and signed update checks."""
    try:
        from bobbi_platform.ce_update_notice import supported
        if supported() and not monitor.abortRequested():
            from lib.services.background_service import CinemaServices
            jobs = CinemaServices(monitor, player, current)
            jobs.start()
            return jobs
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        report('MAINTENANCE_UNAVAILABLE')


def main(monitor):
    import xbmc
    from sqlite3 import Error as SQLiteError
    from bobbi_platform.host import Host
    from bobbi_platform.paths import ProfileBinding, file_stamp
    from bobbi_core.runtime_paths import configure
    if monitor.abortRequested():
        return
    binding = ProfileBinding()
    plugin_root = binding.root('plugin.video.bobbi')
    subtitle_root = configure(plugin_root, current=binding.is_current)
    debug_level = getattr(xbmc, 'LOGDEBUG', 0)
    report = lambda code: xbmc.log(
        '[bobbi] ' + code,
        debug_level if _is_noisy_chunk_observation(code) else xbmc.LOGINFO,
    )
    try:
        from lib.db.file_history import FileHistory
        from lib.db.pickle_db import PickleDatabase
        file_history = FileHistory(PickleDatabase(profile_root=plugin_root), report=report)
    except (ImportError, OSError, ValueError, RuntimeError, SQLiteError):
        file_history = None  # Playback can run without history, never with a global fallback.
    try:
        from bobbi_platform.server_accounts import PlexBinding
        import xbmcaddon
        plex_settings = xbmcaddon.Addon('plugin.video.bobbi')
        def read_plex():
            binding.require_current()
            return dict(location=plex_settings.getSetting('plex_streaming_url'),
                token=plex_settings.getSetting('plex_server_token'), user_token=plex_settings.getSetting('plex_token'))
        plex_binding = PlexBinding(read_plex, binding.is_current)
    except (ImportError, OSError, ValueError, RuntimeError):
        plex_binding = None  # Optional Plex settings cannot stop other sources/playback.
        report('PLEX_BINDING_UNAVAILABLE')
    def catalog_titles(identities=None):
        from lib.db.cached import cache, cache_profile
        with cache_profile(binding):
            return cache.db.public_titles(identities)

    if monitor.abortRequested():
        return
    host = Host(binding.root(), report=report,
                profile_current=binding.is_current,
                plugin_root=plugin_root, file_history=file_history, plex_binding=plex_binding,
                subtitle_root=subtitle_root, catalog_titles=catalog_titles)
    if file_history is None:
        host.report('FILE_HISTORY_UNAVAILABLE')
    try:
        host.tick_scope = getattr(binding, 'tick_scope', nullcontext)
        host.start()
        if monitor.abortRequested():
            return
        from lib.services.standard_playback import StandardPlayback
        if monitor.abortRequested():
            return
        playback = StandardPlayback(host)
        player = getattr(playback, 'player', None) or xbmc.Player()
        host.can_quiesce = lambda: not player.isPlaying()
        host.configure_preparation(plugin_root)
        source_lib_state = {'next': 0.0, 'stamp': object()}
        def idle():
            host.playing = player.isPlaying()
            if not _in_cinema(xbmc):
                return False  # A foreign Home never owns a background catalogue refresh.
            libraries = getattr(host, 'source_libraries', None)
            if libraries is not None:
                now = time.monotonic()
                needs_clear = getattr(host, '_source_library', None) is None and host.refresh is not None and host.refresh_worker is None
                if now >= source_lib_state['next'] or needs_clear:
                    source_lib_state['next'] = now + 2.0
                    settings_path = getattr(libraries, 'settings', None)
                    if settings_path is None:
                        stamp = object()
                    else:
                        try:
                            stamp = file_stamp(settings_path)
                        except FileNotFoundError:
                            stamp = None
                        except OSError:
                            stamp = object()
                    if stamp != source_lib_state['stamp'] or needs_clear:
                        libraries.observe_host(host)
                        source_lib_state['stamp'] = stamp
            return (not host.playing and xbmc.getGlobalIdleTime() >= 30
                    and not xbmc.getCondVisibility('System.HasVisibleModalDialog'))
        # Remote refresh is attached lazily only after an explicit URL is saved.
        host.idle_probe = idle
        _run(host, playback, xbmc, report, monitor)
    finally:
        host.close()


def _in_cinema(xbmc):
    return getattr(xbmc, 'getSkinDir', lambda: '')() == 'skin.bobbi.cinema'


def _run(host, player, xbmc, report, monitor):
    """Keep the stock player independent of renewable skin visits.

    A change of skin closes every Bobbi UI consumer. Switching back starts a
    new visit, without replacing the current playback session or its history.
    """
    addons = Path(__file__).resolve().parents[2]
    skin = addons / 'skin.bobbi.cinema'
    check_missing_at = 0.
    restore_at = None
    skin_dir = getattr(xbmc, 'getSkinDir', lambda: '')
    previous_active = None

    def sound_current():
        return not host.stopping.is_set() and not monitor.abortRequested() and host.check_profile()

    while not host.stopping.is_set() and not monitor.abortRequested():
        selected_skin = skin_dir()
        active = selected_skin == 'skin.bobbi.cinema'
        # Allow Kodi's keep-skin prompt and rollback to settle before restoring defaults.
        check_subtitles_at = time.monotonic() + 12
        sound_visit = None
        try:
            from bobbi_platform.sound_theme import visit as observe_sounds
            sound_visit = observe_sounds(host.root, sound_current, entered=active and previous_active is False,
                                         initial=previous_active is None)
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
            report('SOUND_VISIT_UNAVAILABLE')
        previous_active = active
        with ExitStack() as visit:
            home = glass = osd = None
            next_sample = 0.
            if active:
                from lib.services.standard_osd import attach
                _sync_host_ui_properties()
                native = player.player
                def current():
                    return not host.stopping.is_set() and host.check_profile() and _in_cinema(xbmc)
                jobs = _maintenance(monitor, report, native, current)
                if jobs:
                    monitor.maintenance = jobs
                    visit.callback(jobs.close)
                    visit.callback(setattr, monitor, 'maintenance', None)
                if monitor.abortRequested():
                    return
                home = _open_home(host, visit, monitor, native)
                try:
                    from bobbi_platform.glass_settings import RendererWatch
                    glass = RendererWatch()
                    visit.callback(_close_optional, glass, report)
                except Exception:
                    report('GLASS_OBSERVER_UNAVAILABLE')
                osd = attach(player, monitor)
                if osd:
                    visit.callback(osd.close)

            while not host.stopping.is_set():
                aborted = osd.wait() if osd else monitor.waitForAbort(.1)
                if aborted:
                    return
                if skin_dir() != selected_skin:
                    restore_at = time.monotonic() + 1 if active else None
                    break
                if time.monotonic() >= check_subtitles_at:
                    check_subtitles_at = time.monotonic() + 5
                    try:
                        from bobbi_platform.subtitle_defaults import observe
                        observe(host.root, sound_current, selected_skin)
                    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
                        report('SUBTITLE_DEFAULTS_UNCONFIRMED')
                if sound_visit:
                    try:
                        if not sound_visit():
                            sound_visit = None
                    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
                        report('SOUND_VISIT_UNCONFIRMED')
                        sound_visit = None
                if restore_at and time.monotonic() >= restore_at:
                    if _restore_estuary_text():
                        restore_at = None
                if not active and time.monotonic() >= check_missing_at:
                    check_missing_at = time.monotonic() + 2
                    if not skin.exists():
                        try:
                            from bobbi_platform.ce_removal import detached
                            if detached(addons, current=sound_current):
                                return
                        except (ImportError, OSError, ValueError, RuntimeError):
                            check_missing_at += 15  # A concurrent transaction owns the programs.
                quiet = (getattr(xbmc, 'getGlobalIdleTime', lambda: 0)() >= 4
                         and not xbmc.getCondVisibility('System.HasVisibleModalDialog')
                         and (not player.player.isPlaying() or xbmc.getCondVisibility('Player.Paused')))
                host.owner_idle_wait = .399 if quiet else .099
                with getattr(host, 'tick_scope', nullcontext)():
                    host.tick()
                    if host.stopping.is_set():
                        return
                    # Revoke old account rows before playback snapshots this
                    # tick. Sample the renderer only after servicing user input.
                    if home is not None:
                        _tick_optional(home)
                    player.tick()
                    if osd:
                        osd.process()
                    if glass is not None and time.monotonic() >= next_sample:
                        next_sample = time.monotonic() + (.8 if quiet else .25)
                        glass.video = getattr(native, 'isPlayingVideo', lambda: False)()
                        _tick_optional(glass)
        # The last widget probe has joined. It cannot reopen a subscription
        # behind another skin. Process shutdown instead goes through Host.close.
        if active:
            host.leave_home()


def _restore_estuary_text():
    # Native Kodi skin changes may come from the add-on manager too. Wait
    # until its confirmation dialog closes before restoring a previous choice.
    try:
        import xbmcgui
        if xbmcgui.getCurrentWindowDialogId() == 10100:
            return False
        from bobbi_platform.ce_kodi_host import KodiHost
        KodiHost().restore_stock_font()
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
        pass
    return True


def _open_home(host, visit, monitor, player):
    try:
        import xbmcgui
        from lib.cinema.focus_anchor import HomeRailLifecycle
        from lib.services.widget_refresh import WidgetRefreshService
        window = xbmcgui.Window(10000)
        revisions = WidgetRefreshService(host=host, window=window, seed_initial=True,
                                         monitor=monitor, player=player)
        visit.callback(revisions.close)
        home = HomeRailLifecycle(host, window, refresh=revisions.tick)
        visit.callback(_close_optional, home, host.report)
        # Playback can outlive the skin. Retire the visit's wakeup before
        # draining its worker, without keeping a callback or profile alive.
        writer = getattr(getattr(host, 'playback', None), 'history', None)
        for owner in (writer, monitor):
            if hasattr(owner, 'home_history_changed'):
                owner.home_history_changed = revisions.history_changed
                visit.callback(setattr, owner, 'home_history_changed', None)
        # A returning visit has cleared its grants but kept the account owner.
        # Publish its current scopes and revisions before the worker releases
        # the first Home URLs. A cold visit still creates no account service.
        if getattr(host, 'pans', None) is not None and host.check_profile():
            _tick_optional(home)
        revisions.start()
        return home
    except Exception:
        host.report('HOME_PRESENTATION_UNAVAILABLE')


def _close_optional(component, report):
    try:
        component.close()
    except Exception:
        report('PRESENTATION_CLOSE_UNAVAILABLE')


def _tick_optional(component):
    try:
        component.tick()
    except Exception:
        pass  # A failed skin operation must not interrupt playback.
