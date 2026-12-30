"""Per-profile playback choices and optional subtitle service, never Kodi's locale."""
from . import kodi
from .ce_installer import read_installation
from .i18n import tr
from .paths import ProfileBinding, installation_root
from .updates import _Lock


PLUGIN = 'plugin.video.bobbi'
_KEYS = ('auto_audio', 'subtitle_automation')
_LANGUAGES = ('English', 'Spanish', 'Portuguese', 'German', 'French', 'Italian', 'Dutch',
              'Polish', 'Russian', 'Turkish', 'Greek', 'Hindi', 'Indonesia', 'Japanese',
              'Korean', 'Ukrainian', 'Chinese')


def _text(code, zh, en):
    return tr(code, zh, en, addon_id='script.bobbi.setup')


def native_labels_ready(addon):
    # The native settings window has no PO fallback after UpdateLocalAddons.
    return bool(addon.getLocalizedString(91100))  # First section of plugin.video.bobbi.


def pending_labels():
    return _text(32135, '播放偏好 · 重新打开 Kodi 后可用全部设置',
                 'Playback · Reopen Kodi for all settings')


def _read(addon):
    values = tuple(addon.getSetting(key) for key in (*_KEYS, 'auto_audio_language', 'subtitle_language'))
    if (any(value not in ('false', 'true') for value in values[:2])
            or any(value != 'None' and value not in _LANGUAGES for value in values[2:])):
        raise ValueError('UNKNOWN_TRACK_PREFERENCE')
    return values


def _set(addon, values, index, current, *, writable=lambda: True):
    if not current() or _read(addon) != values or not writable() or not current():
        raise ValueError('TRACK_PREFERENCES_CHANGED')
    new = 'true' if values[index] == 'false' else 'false'
    addon.setSetting(_KEYS[index], new)
    if not current() or addon.getSetting(_KEYS[index]) != new or not current():
        raise ValueError('TRACK_PREFERENCE_UNCONFIRMED')


def initialize_original(profile, host, first, kept):
    """Only the attended first installation with no saved plugin settings qualifies."""
    import xbmcaddon
    path = profile.root(PLUGIN) / 'settings.xml'
    work = installation_root()

    def fresh():
        if (not kept() or not profile.is_current() or host.xbmc.getCondVisibility('System.HasVisibleModalDialog')
                or installation_root() != work or read_installation(work) != first):
            return False
        try:
            path.lstat()
        except FileNotFoundError:
            return True
        return False  # Even a saved false matching the old default is a user choice.

    if not fresh():
        return
    addon = xbmcaddon.Addon(PLUGIN)
    values = _read(addon)
    if values != ('false', 'true', 'None', 'None'):
        return
    with _Lock(work / 'installation.lock'):
        native = kodi.rpc('Settings.GetSettingValue', {'setting': 'locale.audiolanguage'})
        if native.get('value') not in ('mediadefault', 'original') or not fresh():
            return
        # setSetting can itself create settings.xml. Only the pre-write check
        # requires absence. The readback stays bound to the same profile.
        _set(addon, values, 0, kept, writable=fresh)


def _label(value, default):
    if value == 'None':
        return tr(default, addon_id=PLUGIN)
    return tr(91109 + _LANGUAGES.index(value), value, value, addon_id=PLUGIN)


def show(dialog, binding=None):
    import xbmc
    import xbmcaddon
    binding = binding or ProfileBinding()
    skin, monitor = xbmc.getSkinDir(), xbmc.Monitor()

    def current():
        return not monitor.abortRequested() and binding.is_current() and xbmc.getSkinDir() == skin

    title = _text(32042, '原声与中文字幕', 'Original Audio & Subtitles')
    try:
        addon = xbmcaddon.Addon(PLUGIN)
        selected = 0
        while current():
            values = _read(addon)
            state = {'true': _text(32082, '已开启', 'On'), 'false': _text(32083, '已关闭', 'Off')}
            audio = _text(32043, '波比自动选音轨', 'Bobbi audio selection')
            subtitle = _text(32079, '自动匹配与下载字幕', 'Auto-Match & Download Subtitles')
            rows = [f'{audio} · {_label(values[2], 92083)} · {state[values[0]]}',
                    f'{subtitle} · {_label(values[3], 92084)} · {state[values[1]]}',
                    _text(32126, '更换首选语言 · 波比插件设置', 'Change languages in Bobbi settings'),
                    _text(32129, 'Kodi 默认字幕服务', 'Default Kodi subtitle service')]
            if not current():
                return
            selected = dialog.select(title, rows, preselect=selected)
            if not current() or selected not in (0, 1, 2, 3):
                return
            if selected == 3:
                from .ce_kodi_host import KodiHost
                from .subtitle_defaults import SubtitleDefaults
                try:
                    SubtitleDefaults(KodiHost(), binding, current).choose(dialog, _text)
                except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                    if current():
                        dialog.ok(title, _text(32133, '无法确认默认服务。请检查 Kodi 字幕设置和波比字幕插件。',
                                               'Could not verify the default service. Check Kodi subtitle settings and the Bobbi subtitle add-on.'))
                return
            if selected == 2:
                if native_labels_ready(addon):
                    addon.openSettings()
                else:
                    dialog.ok(title, pending_labels())
                return
            _set(addon, values, selected, current)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        if current():
            dialog.ok(title, _text(32127, '无法确认播放偏好。请在波比插件设置中检查音轨和字幕。',
                                   'Could not verify playback preferences. Check audio and subtitles in Bobbi settings.'))
