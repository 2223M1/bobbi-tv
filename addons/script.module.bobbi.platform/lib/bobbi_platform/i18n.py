"""Runtime-only UI localization helper for Bobbi platform & companion addons.

Strict invariants:
- Never imported by ``bobbi_core`` (``bobbi_core`` stays 100% pure Python).
- Never caches translated strings at module import time; active UI language is
  resolved at every call so live ``ZH -> EN -> ZH`` switching takes effect
  immediately without restarting Kodi or dropping in-memory state.
- Falls back cleanly to on-disk ``strings.po`` catalogs (cached only by file
  path + mtime, never pinned to one locale) when ``xbmcaddon`` is stubbed in
  headless tests or unavailable.
"""
import re

_PO_CACHE = {}
_GUI_LOCALE_CACHE = {}
_ENTRY_RE = re.compile(
    r'msgctxt\s+"#(\d+)"(?:\s*\n(?:#[^\n]*\n)*)\s*msgid\s+((?:"(?:[^"\\]|\\.)*"\s*\n?)+)(?:#[^\n]*\n)*\s*msgstr\s+((?:"(?:[^"\\]|\\.)*"\s*\n?)+)',
    re.MULTILINE,
)
_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _unquote(block):
    parts = _STR_RE.findall(block)
    raw = ''.join(parts)
    return (
        raw.replace('\\n', '\n')
        .replace('\\t', '\t')
        .replace('\\"', '"')
        .replace('\\\\', '\\')
    )


def parse_po_file(po_path):
    """Parse a Kodi ``strings.po`` file into ``{int_id: (msgid, msgstr)}``."""
    from pathlib import Path
    path = Path(po_path)
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _PO_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return {}
    entries = {}
    for match in _ENTRY_RE.finditer(text):
        code = int(match.group(1))
        if code not in entries:
            entries[code] = (_unquote(match.group(2)), _unquote(match.group(3)))
    _PO_CACHE[key] = entries
    return entries


def normalize_locale(raw_value):
    """Normalize a Kodi locale setting or language tag into ``'en_gb'`` or ``'zh_cn'``."""
    if not isinstance(raw_value, str):
        return ''
    lowered = raw_value.strip().lower().replace('-', '_')
    if not lowered:
        return ''
    if lowered.startswith(('resource.language.en', 'en_', 'english')) or lowered == 'en':
        return 'en_gb'
    if (
        lowered.startswith(('resource.language.zh', 'zh_', 'chinese'))
        or lowered in ('zh', 'chs', 'cht')
        or '中文' in lowered
        or '简体' in lowered
        or '繁體' in lowered
        or '繁体' in lowered
    ):
        return 'zh_cn'
    return ''


def _guisettings_fallback_locale():
    """Read-only stat-cached fallback when resource.language.zh_cn addon is absent on disk."""
    try:
        import xml.etree.ElementTree as ET
        import xbmcvfs
        from pathlib import Path
        gui_path = Path(xbmcvfs.translatePath('special://profile/guisettings.xml'))
        st = gui_path.stat()
    except Exception:
        return ''
    key = (str(gui_path), st.st_mtime_ns, st.st_size)
    cached = _GUI_LOCALE_CACHE.get(key)
    if cached is not None:
        return cached
    if st.st_size > 2 * 1024 * 1024:
        return ''
    try:
        raw = gui_path.read_bytes()
        if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
            return ''
        root = ET.fromstring(raw)
        val = ''
        for node in root.findall('./setting'):
            if node.get('id') == 'locale.language' and node.get('default') != 'true':
                val = normalize_locale(node.text or '')
                break
        _GUI_LOCALE_CACHE.clear()
        _GUI_LOCALE_CACHE[key] = val
        return val
    except Exception:
        return ''


def current_locale():
    """Return active Kodi UI locale (``'zh_cn'`` or ``'en_gb'``) at call time."""
    try:
        import xbmc
    except ImportError:
        return 'zh_cn'

    norm = ''
    get_info = getattr(xbmc, 'getInfoLabel', None)
    if callable(get_info):
        try:
            norm = normalize_locale(get_info('System.Language'))
        except Exception:
            norm = ''

    if not norm:
        get_lang = getattr(xbmc, 'getLanguage', None)
        if callable(get_lang):
            try:
                iso_flag = getattr(xbmc, 'ISO_639_1', 0)
                norm = normalize_locale(get_lang(iso_flag) if isinstance(iso_flag, int) else get_lang())
            except Exception:
                norm = ''

    if norm == 'en_gb':
        get_cond = getattr(xbmc, 'getCondVisibility', None)
        if callable(get_cond):
            try:
                has_zh_pack = bool(get_cond('System.HasAddon(resource.language.zh_cn)'))
            except Exception:
                has_zh_pack = True
            if not has_zh_pack:
                gui_norm = _guisettings_fallback_locale()
                if gui_norm == 'zh_cn':
                    return 'zh_cn'

    return norm or 'zh_cn'


def is_english():
    return current_locale() == 'en_gb'


def action_labels(zh, en):
    """Use one live locale for the Cancel and action labels in Kodi yes/no prompts."""
    return ('Cancel', en) if is_english() else ('取消', zh)


def addon_po_string(addon_id, msg_id, lang=None):
    """Lookup ``msg_id`` directly from shipped ``strings.po`` for ``addon_id``."""
    lang = lang or current_locale()
    from pathlib import Path
    base = Path(__file__).resolve().parents[3] / addon_id / 'resources' / 'language'
    code = int(msg_id)
    if lang == 'zh_cn':
        for candidate in (
            base / 'resource.language.zh_cn' / 'strings.po',
            base / 'Chinese (Simple)' / 'strings.po',
        ):
            entries = parse_po_file(candidate)
            if code in entries:
                msgid, msgstr = entries[code]
                if msgstr:
                    return msgstr
                if msgid:
                    return msgid
    for candidate in (
        base / 'resource.language.en_gb' / 'strings.po',
        base / 'English' / 'strings.po',
    ):
        entries = parse_po_file(candidate)
        if code in entries:
            msgid, msgstr = entries[code]
            return msgstr or msgid
    return ''


def tr(msg_id, zh_text='', en_text='', addon_id='script.module.bobbi.platform'):
    """Resolve localized UI copy at call time with safe PO and inline fallbacks."""
    if msg_id is not None:
        try:
            import xbmcaddon
            addon = xbmcaddon.Addon(addon_id)
            localized = addon.getLocalizedString(int(msg_id))
            if isinstance(localized, str) and localized and localized != str(int(msg_id)):
                return localized
        except Exception:
            pass
    # Kodi already returned the active translation on the hot path. Query
    # the GUI language only when we actually need the shipped catalog.
    lang = current_locale()
    if msg_id is not None:
        from_po = addon_po_string(addon_id, msg_id, lang=lang)
        if from_po:
            return from_po
    return en_text if (lang == 'en_gb' and en_text) else zh_text


def toast(dialog, title, message=''):
    """Non-blocking feedback. A closed window must never turn success into failure."""
    notify = getattr(dialog, 'notification', None)
    if notify is not None:
        try:
            notify(title if message else tr(None, '波比 TV', 'Bobbi TV'), message or title)
        except RuntimeError:
            pass


def set_window_labels(window, addon_id, codes):
    """WindowXML can open before Kodi has indexed the bundled add-on strings."""
    for code in codes:
        window.setProperty(f'bobbi.label.{code}', tr(code, addon_id=addon_id))
