"""Own one profile, one stock Kodi playback loop and its cancellable background work."""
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
    try:
        from bobbi_platform.glass_settings import sync_runtime_property
        sync_runtime_property()
    except Exception:
        pass
    try:
        from bobbi_platform.ce_update_notice import sync_update_properties
        sync_update_properties()
    except Exception:
        pass


def _standard_monitor(xbmc, report):
    """Only an installed generation may run maintenance and signed update checks."""
    try:
        from bobbi_platform.ce_update_notice import supported
        if supported():
            from lib.services.background_service import CinemaMonitor
            monitor = CinemaMonitor()
            monitor.start()
            return monitor, monitor.close
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        report('MAINTENANCE_UNAVAILABLE')
    return xbmc.Monitor(), None


def main():
    import xbmc
    from sqlite3 import Error as SQLiteError
    from bobbi_platform.host import Host
    from bobbi_platform.paths import ProfileBinding, file_stamp
    from bobbi_core.runtime_paths import configure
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

    host = Host(binding.root(), report=report,
                profile_current=binding.is_current,
                plugin_root=plugin_root, file_history=file_history, plex_binding=plex_binding,
                subtitle_root=subtitle_root, catalog_titles=catalog_titles)
    if file_history is None:
        host.report('FILE_HISTORY_UNAVAILABLE')
    presentation = revisions = None
    next_glass_poll = 0.0
    try:
        from bobbi_platform.glass_settings import RendererWatch
        glass_watch = RendererWatch()
    except Exception:
        glass_watch = None

    def tick_glass():
        nonlocal next_glass_poll
        now = time.monotonic()
        if glass_watch is not None and now >= next_glass_poll:
            next_glass_poll = now + 0.25
            try:
                glass_watch.tick()
            except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
                pass  # Optional presentation must never interrupt playback.

    try:
        host.start()
        _sync_host_ui_properties()
        try:
            import xbmcgui
            from lib.cinema.focus_anchor import HomeRailLifecycle
            from lib.services.widget_refresh import WidgetRefreshService
            window = xbmcgui.Window(10000)
            revisions = WidgetRefreshService(host=host, window=window, seed_initial=True)
            presentation = HomeRailLifecycle(host, window, refresh=revisions.tick)
            revisions.start()
        except Exception:
            host.report('HOME_PRESENTATION_UNAVAILABLE')
        player = xbmc.Player()
        host.can_quiesce = lambda: not player.isPlaying()
        host.configure_preparation(plugin_root)
        source_lib_state = {'next': 0.0, 'stamp': object()}
        def idle():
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
            host.playing = player.isPlaying()
            return not host.playing and xbmc.getGlobalIdleTime() >= 30
        # Remote refresh is attached lazily only after an explicit URL is saved.
        host.idle_probe = idle
        from lib.services.standard_playback import StandardPlayback
        from lib.services.standard_osd import attach
        standard = StandardPlayback(host)
        monitor, stop_maintenance = _standard_monitor(xbmc, report)
        osd = attach(standard, monitor)
        try:
            while not host.stopping.is_set() and not (osd.wait() if osd else monitor.waitForAbort(.1)):
                host.tick()
                if not host.stopping.is_set():
                    # Publish account revocations before playback observes
                    # this tick. Glass sampling can wait until after input.
                    if presentation is not None:
                        try:
                            presentation.tick()
                        except Exception:
                            pass  # Optional Home rows cannot stop playback.
                    standard.tick()
                    if osd:
                        osd.process()
                    tick_glass()
        finally:
            try:
                if osd:
                    osd.close()
            finally:
                if stop_maintenance is not None:
                    stop_maintenance()
    finally:
        try:
            if glass_watch is not None:
                glass_watch.close()
        except (ImportError, AttributeError, RuntimeError):
            pass
        try:
            if presentation is not None:
                presentation.close()
        except Exception:
            host.report('HOME_PRESENTATION_CLOSE_UNAVAILABLE')
        finally:
            try:
                if revisions is not None:
                    revisions.close()
            finally:
                host.close()
