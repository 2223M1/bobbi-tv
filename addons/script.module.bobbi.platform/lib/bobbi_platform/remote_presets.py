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


def _previous(profile):
    # Do not re-enable a hand-edited file from an unrelated backup.
    saved = ProfileFile(profile, 'keymaps/bobbi_remote.xml.bak').read()
    proof = ProfileFile(profile, 'keymaps/bobbi_remote.xml.bak.sha256').read()
    if saved and proof == hashlib.sha256(saved).hexdigest().encode('ascii'):
        return saved


def remove_owned(profile, current):
    target = ProfileFile(profile, 'keymaps/bobbi_remote.xml')
    before = target.read()
    if before:
        marker, _, content = before.partition(b'\n')
        if content and marker == _marker(content):
            target.replace(before, _previous(profile), current)
            return True
    return False


def choose(dialog, host, extras):
    t = host.text
    title = t('遥控器按键预设', 'Remote key presets')
    target = ProfileFile(host.profile, 'keymaps/bobbi_remote.xml')
    before = target.read()
    backup = ProfileFile(host.profile, 'keymaps/bobbi_remote.xml.bak')
    marker, _, content = (before or b'').partition(b'\n')
    custom = before is not None and (not content or marker != _marker(content))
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
    if custom:
        options[0] = (t('自定义按键', 'Custom keys'), before)
        active = 0
    elif active is None:
        options.insert(0, (t('保留已安装预设', 'Keep installed preset'), before))
        active = 0
    if not host.unlocked():
        return
    labels = [name for name, _ in options]
    if before is None:
        labels[active] = t('原有按键', 'Original keymap')
    labels[active] += t(' · 当前', ' · Current')
    pick = dialog.select(title, labels, preselect=active)
    if not 0 <= pick < len(options) or pick == active or not host.unlocked():
        return
    label, data = options[pick]
    if custom:
        saved = backup.read()
        proof = ProfileFile(host.profile, 'keymaps/bobbi_remote.xml.bak.sha256')
        if saved is not None and saved != before:
            # Preserve older user customizations on subsequent preset changes.
            prior = ProfileFile(host.profile, 'keymaps/bobbi_remote.xml.' + hashlib.sha256(saved).hexdigest() + '.bak')
            if prior.read() != saved:
                prior.replace(None, saved, host.unlocked)
        if saved != before:
            backup.replace(saved, before, host.unlocked)
        proof.replace(proof.read(), hashlib.sha256(before).hexdigest().encode('ascii'), host.unlocked)
    if data is None and before is not None:
        data = _previous(host.profile)
    target.replace(before, data, host.unlocked)
    if not host.current():
        return
    host.execute('Action(ReloadKeymaps)')
    if host.current():
        from .i18n import toast
        toast(dialog, title, label)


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
            dialog.ok(host.text('按键设置失败', 'Cannot apply preset'),
                      host.text('请检查按键文件和档案权限。',
                                'Check the keymap and profile permissions.'))
