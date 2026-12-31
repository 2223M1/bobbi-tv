"""Start the selected profile after Kodi has kept Cinema. Optional settings
must never block the first visit or overwrite a prior user choice.
"""
from contextlib import ExitStack

from . import glass_settings as glass
from .ce_installer import installed_sequence, read_installation
from .paths import installation_root
from .updates import Busy, _Lock


def first_install():
    """Repairs, upgrades and reinstalls keep the previous profile choices."""
    state = read_installation(installation_root())
    if (installed_sequence(state) and state['phase'] == 'complete' and not state.get('previous_tx')
            and {glass.SKIN, 'plugin.video.bobbi'} <= {row['id'] for row in state['items']}
            and not any(row['had_old'] for row in state['items'])):
        return state


def after_switch(profile, dialog, *, first=None, upgrade=None, optics=None, live=False):
    """Observe the single native keep-skin decision before optional changes."""
    from .ce_install_ui import KodiHost
    kodi = KodiHost()
    xbmc, monitor = kodi.xbmc, kodi.monitor

    def current():
        return (not monitor.abortRequested() and profile.is_current()
                and not xbmc.Player().isPlaying())

    def kept():
        return current() and xbmc.getSkinDir() == glass.SKIN

    try:
        if not kodi.kept_cinema(current):
            return
        if first is not None:
            try:
                from .track_preferences import initialize_original
                initialize_original(profile, kodi, first, kept)
            except Exception:
                if hasattr(xbmc, 'log'):
                    xbmc.log('[bobbi] AUDIO_PREFERENCE_UNCONFIRMED', getattr(xbmc, 'LOGWARNING', 2))
            if not kept() or kodi.skin() != glass.SKIN:
                return
            try:
                from .subtitle_defaults import SubtitleDefaults
                SubtitleDefaults(kodi, profile, current=kept).initialize(first)
            except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
                pass  # Older versions have no first-visit subtitle preference.
        # An older Cinema may predate the sound pack. Only the sound choice
        # is eligible on upgrade, never first-install track initialization.
        if first is not None or upgrade is not None:
            try:
                from .ui_sounds import show_theme
                show_theme(dialog, host=kodi, binding=profile, first=first or upgrade)
            except Exception:
                # A missing optional resource cannot cancel the user's
                # independent choice of appearance. Recheck the visit below.
                if hasattr(xbmc, 'log'):
                    xbmc.log('[bobbi] SOUND_THEME_UNCONFIRMED', getattr(xbmc, 'LOGWARNING', 2))
        if optics is not None and kept() and kodi.skin() == glass.SKIN:
            optics.activate(dialog, kodi, kept, live=live)
    except (OSError, RuntimeError, ValueError, ImportError, AttributeError) as error:
        if hasattr(xbmc, 'log'):
            xbmc.log('[bobbi] CINEMA_START_' + type(error).__name__, xbmc.LOGWARNING)


class FirstCinema:
    def __init__(self, profile, host, work, state):
        self.profile, self.host, self.work, self.state = profile, host, work, state
        self.already_running = host.running_packaged_renderer()

    @classmethod
    def offer(cls, profile):
        """Qualify the installed generation, without creating a startup file."""
        try:
            if not glass.coreelec() or not glass._is_master_profile():
                return None
            host = glass.HostOptics(True)
            # Respect previous opt-outs and allow an opted-in repair.
            if not glass._fresh_profile() and not glass.boot.opted_in(host.storage / '.kodi/userdata'):
                return None
            work = installation_root()
            state = read_installation(work)
            if (installed_sequence(state) and state['phase'] == 'complete'
                    and host.inspect_dropins()['status'] == 'CLEAN'
                    and host.available() and profile.is_current()):
                return cls(profile, host, work, state)
        except (AttributeError, ImportError, OSError, KeyError, RuntimeError, ValueError):
            pass  # An optional renderer must not delay entry on another host.
        return None

    def activate(self, dialog, kodi, kept, *, live):
        from .i18n import is_english
        xbmc, monitor = kodi.xbmc, kodi.monitor
        try:
            with ExitStack() as locks:
                for attempt in range(21):
                    try:
                        locks.enter_context(_Lock(self.work / 'installation.lock'))
                        break
                    except Busy:
                        if attempt == 20 or monitor.waitForAbort(.1) or not kept():
                            raise
                if (read_installation(self.work) != self.state or not kept()
                        or glass._has(xbmc, glass.DISABLED)):
                    return
                if not live:
                    glass.apply_appearance(xbmc, kept, False)
                    return
                if self.host.inspect_dropins()['status'] != 'CLEAN' or not kept():
                    return
                receipt = self.host.enable()
                if not kept() or glass._has(xbmc, glass.DISABLED):
                    self.host.disable()
                    return
                glass.apply_appearance(xbmc, kept, True)
                if not kept() or not glass._has(xbmc, glass.SETTING):
                    self.host.disable()
                    return
            if not receipt or receipt.get('stage') != 'confirmed':
                raise ValueError('GLASS_START_UNCONFIRMED')
            if self.host.running_packaged_renderer():
                return  # Native skin repair in the same process needs no restart.
            if receipt.get('daemon_reloaded') is True and self._ready(kodi, kept):
                # CoreELEC supervises the original Kodi process. RestartApp is
                # an application action. Restart would reboot the entire box.
                xbmc.executebuiltin('RestartApp')
            elif kept():
                dialog.notification(*glass.glass_host.activation_notice(False, cjk=not is_english()))
        except (OSError, RuntimeError, ValueError, ImportError, AttributeError) as error:
            if hasattr(xbmc, 'log'):
                xbmc.log('[bobbi] FIRST_GLASS_' + type(error).__name__, xbmc.LOGWARNING)
            if kept():
                dialog.notification(*(
                    ('Liquid Glass', 'Using classic appearance. Try again in Appearance settings.')
                    if is_english() else ('液态玻璃', '已使用经典外观，可在外观设置中重试。')))

    def _ready(self, kodi, kept):
        """Wait for Kodi to persist the preference itself. Never edit its XML."""
        xbmc = kodi.xbmc
        for _ in range(24):
            if not kept() or xbmc.getCondVisibility('System.HasVisibleModalDialog'):
                return False
            if glass.boot.opted_in(self.host.storage / '.kodi/userdata'):
                return (read_installation(self.work) == self.state
                        and glass._has(xbmc, glass.SETTING) and kept())
            if kodi.monitor.waitForAbort(.1):
                return False
        return False
