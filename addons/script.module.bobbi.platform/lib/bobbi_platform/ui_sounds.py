"""Adjust Kodi's GUI sound gain independently of application and device volume."""
from .i18n import tr
from .kodi import rpc
from .paths import ProfileBinding


_VOLUME = 'audiooutput.guisoundvolume'
_LABEL = 'Bobbi.UISoundVolume'
_SETUP = 'script.bobbi.setup'


def _text(code, zh, en):
    return tr(code, zh, en, addon_id=_SETUP)


def _title():
    return _text(32099, '界面音效音量', 'Interface sound volume')


def _label(level):
    return f'{level}%' if level else _text(32100, '静音', 'Mute')


def show_theme(dialog, *, host=None, binding=None, first=None):
    """Foreground only. Never infer consent from the installed sound resource."""
    from .ce_kodi_host import KodiHost
    from .sound_theme import BOBBI, CINEMA, SoundTheme
    host = host or KodiHost()
    title = _text(32117, '影院导航音效', 'Cinema navigation sounds')
    asked = False
    try:
        binding = binding or ProfileBinding()
        theme = SoundTheme(host, binding)
        preview = theme.preview(first)
        if preview is None:
            if first is None and theme.valid() and host.xbmc.getSkinDir() == CINEMA:
                if theme.selected():
                    message = _text(32128, 'Kodi 已选用波比音效包。切换皮肤时会保留这项设置。可在 Kodi 的“系统 → 音频”中更改。',
                                    'Kodi already uses the Bobbi sound theme. It stays selected across skin changes. Change it under System → Audio in Kodi.')
                else:
                    message = _text(32122, '已保留当前设置。请在 Kodi 的“系统 → 音频”中确认已选 Kodi 音效包、已开启界面音效且音量大于零。',
                                    'Current settings kept. In Kodi, open System → Audio and check the Kodi sound theme, GUI sounds and volume.')
                if theme.valid() and host.xbmc.getSkinDir() == CINEMA:
                    dialog.ok(title, message)
            return
        if preview[0] == BOBBI:
            message = _text(32118, '在影院使用波比导航音效？切换到其他皮肤时恢复 Kodi 音效，再次进入影院时沿用此选择。',
                            'Use Bobbi sounds in Cinema? Other skins keep Kodi sounds. This choice also applies on your next visit.')
            no = _text(32119, '保留 Kodi', 'Keep Kodi')
            yes = _text(32120, '使用波比', 'Use Bobbi')
        else:
            message = _text(32121, '恢复 Kodi 导航音效？下次进入影院时也会保留 Kodi 音效。',
                            'Restore Kodi sounds? Cinema will keep them on future visits too.')
            no = _text(32124, '保留波比', 'Keep Bobbi')
            yes = _text(32125, '恢复 Kodi', 'Restore Kodi')
        if not theme.valid() or host.xbmc.getSkinDir() != CINEMA:
            return
        asked = True
        consent = dialog.yesno(title, message, no, yes)
        if theme.valid() and host.xbmc.getSkinDir() == CINEMA:
            theme.choose(preview, consent, first=first is not None)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        if ((asked or first is None) and not host.monitor.abortRequested()
                and binding is not None and binding.is_current() and host.xbmc.getSkinDir() == CINEMA
                and not host.xbmc.Player().isPlaying() and not host.xbmc.getCondVisibility('System.HasVisibleModalDialog')):
            dialog.ok(title, _text(32123, '无法确认音效包。请在 Kodi 的“系统 → 音频”中检查界面音效。',
                                  'Could not verify the sound theme. Check GUI sounds under System → Audio in Kodi.'))


def _read(key):
    result = rpc('Settings.GetSettingValue', {'setting': key})
    if not isinstance(result, dict) or 'value' not in result:
        raise ValueError('Missing GUI sound setting')
    return result['value']


def _level():
    level = _read(_VOLUME)
    if type(level) is not int or not 0 <= level <= 100:
        raise ValueError('Invalid GUI sound volume')
    return level


def sync_volume_label():
    """The home window only holds the displayed label. Kodi owns the setting."""
    import xbmcgui
    try:
        window = xbmcgui.Window(10000)
        window.clearProperty(_LABEL)
        window.setProperty(_LABEL, _label(_level()))
    except (AttributeError, OSError, RuntimeError, ValueError):
        # Hosts without this optional setting can still open Settings.
        return


def _step(value, direction):
    # Keep an arbitrary native level on entry. A tap moves to the next tick.
    return max(0, (value - 1) // 5 * 5) if direction < 0 else min(100, (value // 5 + 1) * 5)


def _choose(dialog, initial):
    import xbmc
    import xbmcaddon
    import xbmcgui

    if xbmc.getSkinDir() != 'skin.bobbi.cinema':
        levels = sorted(set(range(0, 101, 5)) | {initial})
        index = dialog.select(_title(), [_label(n) for n in levels], preselect=levels.index(initial))
        return levels[index] if 0 <= index < len(levels) else None

    class VolumeDialog(xbmcgui.WindowXMLDialog):
        level = initial
        choice = None

        def onInit(self):
            self.render()
            self.setFocusId(6101)

        def render(self):
            self.getControl(6101).setLabel(f'{self.level}%')
            self.getControl(6103).setPercent(self.level)

        def onAction(self, action):
            key = action.getId()
            if key in (9, 10, 92):
                self.close()
            elif key in (1, 2) and self.getFocusId() == 6101:
                self.level = _step(self.level, -1 if key == 1 else 1)
                self.render()

        def onClick(self, control_id):
            if control_id in (6101, 6102):
                self.choice = self.level if control_id == 6101 else 0
                self.close()

    panel = VolumeDialog('ui-sound-volume.xml', xbmcaddon.Addon(_SETUP).getAddonInfo('path'), 'Default', '1080i')
    panel.doModal()
    return panel.choice


def show_volume(dialog):
    import xbmc
    monitor = xbmc.Monitor()
    try:
        binding = ProfileBinding()
        skin = xbmc.getSkinDir()
    except (OSError, RuntimeError, ValueError):
        return

    def current():
        return not monitor.abortRequested() and binding.is_current() and xbmc.getSkinDir() == skin

    try:
        if not current():
            return
        initial = _level()
        choice = _choose(dialog, initial)
        if choice is None or not current():
            return
        if type(choice) is not int or not 0 <= choice <= 100 or _level() != initial:
            raise ValueError('GUI sound setting changed')
        if choice != initial:
            if not current():
                return
            saved = rpc('Settings.SetSettingValue', {'setting': _VOLUME, 'value': choice})
            if saved is not True or _level() != choice:
                raise ValueError('GUI sound volume not confirmed')
    except (OSError, RuntimeError, ValueError):
        if current():
            dialog.ok(_title(), _text(32103, '无法确认音量。请在 Kodi 的“系统 → 音频”中检查界面音效。',
                                      'Could not verify the volume. Check GUI sounds under System → Audio in Kodi.'))
        return
    finally:
        if current():
            sync_volume_label()

    if choice and current():
        try:
            disabled = _read('audiooutput.guisoundmode') == 0 or _read('lookandfeel.soundskin') in ('', 'OFF')
        except (OSError, RuntimeError, ValueError):
            return
        if disabled and current() and dialog.yesno(_title(), _text(
                32104, 'Kodi 已关闭界面音效或未选择音效包。要打开系统音频设置吗？',
                'GUI sounds are off or no sound theme is selected. Open Kodi audio settings?')) and current():
            xbmc.executebuiltin('ActivateWindow(SystemSettings,audio)')
