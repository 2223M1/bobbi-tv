"""The attended first-use choice owns the only automatic Kodi app restart.

Ordinary service startup, profile changes and updates never opt anyone in.
Nothing here can set an appearance until Kodi has kept the cinema skin.
"""
from contextlib import ExitStack

from . import glass_settings as glass
from .ce_installer import installed_sequence, read_installation
from .paths import installation_root
from .updates import Busy, _Lock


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
            # A reinstall can retain the profile preference, but activation
            # still requires a new attended choice after removing the loader.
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

    def after_switch(self, dialog, *, live):
        from .ce_install_ui import KodiHost
        from .i18n import is_english
        kodi = KodiHost()
        xbmc, monitor = kodi.xbmc, kodi.monitor

        def current():
            return (not monitor.abortRequested() and self.profile.is_current()
                    and not xbmc.Player().isPlaying())

        def kept():
            return current() and xbmc.getSkinDir() == glass.SKIN

        try:
            if not kodi.wait_for_skin(glass.SKIN, current=current):
                return
            # A declined prompt closes just before Kodi restores the previous
            # skin. Don't treat the transient setting as a confirmed choice.
            if monitor.waitForAbort(.35) or not kept() or kodi.skin() != glass.SKIN:
                return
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
