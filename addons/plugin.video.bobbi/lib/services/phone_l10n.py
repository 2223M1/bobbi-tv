"""Authoritative PO-backed UI string projection for paired phone management.

Single source of truth: ``addons/plugin.video.bobbi/resources/language/`` PO
catalogs (``English/strings.po`` and ``resource.language.zh_cn/strings.po``).
Never reads browser ``Accept-Language`` headers; TV locale is authoritative.
"""
from pathlib import Path

from bobbi_platform.i18n import current_locale, parse_po_file

_LANG_ROOT = Path(__file__).resolve().parents[2] / 'resources' / 'language'

_SHARED = (91302, 91311, 91312, 91375, 91376, 91377, 91378, 91381, 91382, 91484, 91499)
_UPLOAD = {'source_import': (91479, 91480), 'subtitle_upload': (91481, 91482, 91483)}


def _wanted_ids(scopes=None):
    return sorted((*_SHARED, *(i for scope in scopes or _UPLOAD for i in _UPLOAD.get(scope, ()))))


def session_locale_payload(scopes=None):
    """Return ``{'locale': 'zh-CN'|'en-GB', 'ui_strings': {str_id: text}}``."""
    kodi_lang = current_locale()
    is_en = kodi_lang == 'en_gb'
    locale_tag = 'en-GB' if is_en else 'zh-CN'

    en_entries = parse_po_file(_LANG_ROOT / 'English' / 'strings.po')
    zh_entries = parse_po_file(_LANG_ROOT / 'resource.language.zh_cn' / 'strings.po')

    ui_strings = {}
    for code in _wanted_ids(scopes):
        if is_en:
            entry = en_entries.get(code)
            if entry:
                msgid, msgstr = entry
                text = msgstr or msgid
                if text:
                    ui_strings[str(code)] = text
        else:
            entry = zh_entries.get(code)
            if entry:
                msgid, msgstr = entry
                text = msgstr or msgid
                if text:
                    ui_strings[str(code)] = text
    return {'locale': locale_tag, 'ui_strings': ui_strings}
