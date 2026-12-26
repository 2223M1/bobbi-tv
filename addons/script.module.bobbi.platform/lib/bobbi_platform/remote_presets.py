"""Translate only packaged Kodi keyboard entries. Firmware and driver maps are out of scope."""
import hashlib
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from .profile_files import ProfileFile, read_plain


_PRESETS = (
    ('ur02', 'Ugoos UR02', ('gen.xml', 'keyboard.xml')),
    ('cmbremote', 'CMCC', ('gen.xml',)),
    ('zidoo', 'Zidoo V12', ('gen.xml',)),
)
_WINDOWS = frozenset(('global', 'home', 'settings', 'videomenu', 'playerprocessinfo', 'visualisation',
                      'fullscreenvideo', 'fullscreenlivetv', 'musicosd', 'videoosd', 'virtualkeyboard'))
_ACTIONS = frozenset(('back', 'contextmenu', 'fastforward', 'rewind', 'subtitleshiftup', 'subtitleshiftdown',
                      'playerdebug', 'playerprocessinfo', 'playercontrol(showvideomenu)', 'stop', 'osd',
                      'previousmenu', 'skipnext', 'skipprevious', 'activatewindow(playerprocessinfo)',
                      'activatewindow(settings)', 'activatewindow(home)', 'activatewindow(shutdownmenu)',
                      'activatewindow(pvrosdchannels)', 'activatewindow(pvrchannelguide)'))
# Keep working if the user changes skins. Avoid uninstalled third-party addons,
# fixed control IDs, and power actions. Back retains normal Kodi behavior.
_ADAPT = {
    'activatewindow(1144)': 'ActivateWindow(OSDSubtitleSettings)',
    'activatewindow(1145)': 'ActivateWindow(OSDAudioSettings)',
    'activatewindow(1116)': 'ActivateWindow(OSDVideoSettings)',
    'activatewindow(1126)': 'Back',
    'activatewindowandfocus(systemsettings, -193,0, -174,2)': 'ActivateWindow(SystemSettings)',
    'runaddon(script.globalsearch)': 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section=multi)',
}


def _key(node):
    attrs = node.attrib.copy()
    longpress = attrs.pop('mod', '')
    if longpress not in ('', 'longpress') or len(node):
        return None
    if node.tag == 'key':
        if set(attrs) != {'id'} or not re.fullmatch(r'61[0-9]{3}', attrs['id']):
            return None
    elif attrs or node.tag not in ('return', 'play_pause', 'browser_back', 'backspace', 'escape'):
        return None
    return node.tag, attrs.get('id'), longpress


def _compile(folder, sources):
    keys = {}
    for name in sources:
        raw = read_plain(folder / name)
        if not raw or b'<!' in raw or b'\x00' in raw:
            raise ValueError('PRESET_UNAVAILABLE')
        root = ET.fromstring(raw)
        if root.tag != 'keymap':
            raise ValueError('PRESET_UNAVAILABLE')
        for section in root:
            window = section.tag.lower()
            if window not in _WINDOWS:
                continue
            for node in section.findall('./keyboard/*'):
                key = _key(node)
                value = (node.text or '').strip().lower()
                action = _ADAPT.get(value, value if value in _ACTIONS else None)
                if key and action:
                    keys.setdefault(window, {})[key] = action
    if not keys:
        raise ValueError('PRESET_UNAVAILABLE')
    output = ET.Element('keymap')
    for window, entries in keys.items():
        keyboard = ET.SubElement(ET.SubElement(output, window), 'keyboard')
        for (tag, code, mod), action in entries.items():
            key = ET.SubElement(keyboard, tag)
            if code:
                key.set('id', code)
            if mod:
                key.set('mod', mod)
            key.text = action
    content = ET.tostring(output, encoding='utf-8') + b'\n'
    return _marker(content) + b'\n' + content


def _marker(content):
    # Permit removal after a skin change or upgrade, while preserving a user's
    # edits. This marker never authorizes running or importing existing XML.
    return b'<!-- bobbi-remote-v1 ' + hashlib.sha256(content).hexdigest().encode('ascii') + b' -->'


def remove_owned(profile, current):
    target = ProfileFile(profile, 'keymaps/bobbi_remote.xml')
    before = target.read()
    if before:
        marker, _, content = before.partition(b'\n')
        if content and marker == _marker(content):
            target.replace(before, None, current)
            return True
    return False


def choose(dialog, host, extras):
    t = host.text
    title = t('遥控器按键预设', 'Remote key presets')
    target = ProfileFile(host.profile, 'keymaps/bobbi_remote.xml')
    before = target.read()
    if before is not None:
        marker, _, content = before.partition(b'\n')
        if not content or marker != _marker(content):
            dialog.ok(title, t('已有自定义 bobbi_remote.xml，文件已保留。请先移走该文件。',
                               'An existing custom bobbi_remote.xml was kept. Move it aside before using a preset.'))
            return
    options = [(t('还原原有按键', 'Restore previous keymaps'), None)]
    if extras is not None:
        for key, label, sources in _PRESETS:
            try:
                options.append((label, _compile(extras / key, sources)))
            except (ET.ParseError, LookupError, ValueError, OSError):
                continue  # A missing package must not prevent undo.
    if len(options) == 1 and before is None:
        raise ValueError('PRESET_UNAVAILABLE')
    active = next((i for i, (_, data) in enumerate(options) if data == before), None)
    if active is None:
        options.insert(0, (t('保留已安装预设', 'Keep installed preset'), before))
        active = 0
    if not host.writable():
        return
    labels = [name for name, _ in options]
    if before is None:
        labels[active] = t('原有按键', 'Original keymap')
    labels[active] += t(' · 当前', ' · Current')
    pick = dialog.select(title, labels, preselect=active)
    if not 0 <= pick < len(options) or pick == active or not host.writable():
        return
    label, data = options[pick]
    if host.profile == host.master:
        scope = t('Kodi 主档案的按键会被其他档案继承。', 'Other profiles inherit the master keymap.')
    else:
        scope = t('仅更改当前档案。', 'Only this profile changes.')
    action = t('还原', 'Restore') if data is None else t('应用', 'Apply')
    message = scope + '\n' + t(
        '只更改 bobbi_remote.xml。若按键不匹配，可在这里还原。',
        'Only bobbi_remote.xml changes. Return here to restore the previous mapping.')
    if not dialog.yesno(label, message, t('取消', 'Cancel'), action):
        return
    target.replace(before, data, host.writable)
    if not host.current():
        return
    host.execute('Action(ReloadKeymaps)')
    if host.current():
        dialog.ok(title, label + '\n' + t('已保存。若按键未变化，请重新进入档案。',
                                         'Saved. If keys are unchanged, reopen the profile.'))


def show(dialog, host):
    import xbmcaddon
    import xbmcvfs
    try:
        skin = xbmcaddon.Addon('skin.bobbi.cinema').getAddonInfo('path')
        extras = Path(xbmcvfs.translatePath(skin)) / 'extras'
        if not extras.is_absolute():
            extras = None
    except (OSError, RuntimeError, ValueError):
        extras = None
    try:
        choose(dialog, host, extras)
    except (ET.ParseError, LookupError, ValueError, RuntimeError, OSError):
        if host.current():
            dialog.ok(host.text('未确认按键预设', 'Preset unconfirmed'),
                      host.text('请检查皮肤组件、档案权限和当前按键文件，再重新打开。',
                                'Check the skin, profile permissions and keymap file before reopening.'))
