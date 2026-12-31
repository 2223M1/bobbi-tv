"""Per-profile playback choices and optional subtitle service, never Kodi's locale."""
from .i18n import tr
from .paths import ProfileBinding


PLUGIN = 'plugin.video.bobbi'
_KEYS = ('auto_audio', 'subtitle_automation', 'auto_audio_language', 'subtitle_language')
_LANGUAGES = ('English', 'Spanish', 'Portuguese', 'German', 'French', 'Italian', 'Dutch',
              'Polish', 'Russian', 'Turkish', 'Greek', 'Hindi', 'Indonesia', 'Japanese',
              'Korean', 'Ukrainian', 'Chinese')


def _text(code, zh, en):
    return tr(code, zh, en, addon_id='script.bobbi.setup')


def native_labels_ready(addon):
    # The native settings window has no PO fallback after UpdateLocalAddons.
    return bool(addon.getLocalizedString(91100))  # First section of plugin.video.bobbi.


def pending_labels():
    return _text(32135, '播放偏好', 'Playback Preferences')


def _read(addon):
    values = tuple(addon.getSetting(key) for key in _KEYS)
    if (any(value not in ('false', 'true') for value in values[:2])
            or any(value != 'None' and value not in _LANGUAGES for value in values[2:])):
        raise ValueError('UNKNOWN_TRACK_PREFERENCE')
    return values


def _set(addon, values, index, current, new=None):
    if not current() or _read(addon) != values or not current():
        raise ValueError('TRACK_PREFERENCES_CHANGED')
    if new is None:
        new = 'true' if values[index] == 'false' else 'false'
    addon.setSetting(_KEYS[index], new)
    if not current() or addon.getSetting(_KEYS[index]) != new or not current():
        raise ValueError('TRACK_PREFERENCE_UNCONFIRMED')


def initialize_original(profile, host, first, kept):
    """Audio uses the plugin default. Only fill missing subtitle providers on first entry."""
    from .subtitle_defaults import SERVICE, SubtitleDefaults
    if kept() and profile.is_current() and any(row['id'] == SERVICE for row in first['items']):
        SubtitleDefaults(host, profile, kept).initialize(first)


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
                    _text(32126, '首选语言', 'Preferred Languages'),
                    _text(32129, '默认字幕服务', 'Default Subtitle Service')]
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
                        dialog.ok(title, _text(32133, '设置失败，请检查字幕服务',
                                               'Check your subtitle service and try again.'))
                return
            if selected == 2:
                kinds = [tr(90004, '音轨语言', 'Audio Language', addon_id=PLUGIN),
                         tr(30736, '字幕语言', 'Subtitle Language', addon_id=PLUGIN)]
                kind = dialog.select(rows[2], kinds, preselect=0)
                if kind not in (0, 1) or not current():
                    return
                options = ('None', *_LANGUAGES)
                labels = [_label(value, 92083 + kind) for value in options]
                index = kind + 2
                choice = dialog.select(kinds[kind], labels, preselect=options.index(values[index]))
                if not current() or not 0 <= choice < len(options):
                    return
                if options[choice] != values[index]:
                    _set(addon, values, index, current, options[choice])
                continue
            _set(addon, values, selected, current)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        if current():
            dialog.ok(title, _text(32127, '设置未保存，请重试', 'Could not save preferences. Try again.'))
