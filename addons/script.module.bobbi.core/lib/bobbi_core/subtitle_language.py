"""Chinese startup policy. Unknown language or release identity is not proof."""

import re


CHINESE_CODES = {'zh', 'chi', 'zho', 'zh-cn', 'zh-tw', 'zh-hans', 'zh-hant',
                 'zh-sg', 'zh-hk', 'chs', 'cht', 'sc', 'tc', 'gb', 'big5'}
_CHINESE_NAME = re.compile(r'(?i)\b(?:chinese|mandarin|sc|tc|gb|big5|chs|cht|jpsc|jptc|zh-hans|zh-hant)\b'
                           r'|[简簡繁][日体體中]|中字|双语|雙語|中文')
_SIMPLIFIED = re.compile(r'(?i)\b(?:sc|gb|chs|hans|jpsc|simplified)\b|简|簡')
_TRADITIONAL = re.compile(r'(?i)\b(?:tc|big5|cht|hant|jptc|traditional)\b|繁')
_SCRIPT_SUFFIX = re.compile(r'(?i)\.(sc|tc|gb|big5|chs|cht|jpsc|jptc)\.(?:ass|ssa|srt|vtt)$')
_PARTIAL = re.compile(r'(?i)\b(?:forced|commentary|signs|songs)\b|仅标识|僅標識|评论|評論|强制|強制')


def dialogue_track(stream):
    """Some containers label forced or commentary tracks only in their title."""
    return stream.get('isforced') is not True and not _PARTIAL.search(str(stream.get('name') or ''))


def chinese_track(streams, *, current=None, upgrade_traditional=True):
    """Rank full dialogue by script and bilingual labels, keeping a tie on the active stream."""
    candidates = []
    if not isinstance(streams, (list, tuple)):
        return None
    for stream in streams:
        if not isinstance(stream, dict) or type(stream.get('index')) is not int:
            continue
        language = str(stream.get('language') or '').casefold().replace('_', '-')
        name = str(stream.get('name') or '')
        # Explicit foreign language beats an ambiguous translated track name.
        known_chinese = language in CHINESE_CODES
        if not known_chinese and not (language in ('', 'und', 'unknown') and _CHINESE_NAME.search(name)):
            continue
        if not dialogue_track(stream):
            continue
        # A shared release title may advertise both scripts in every filename.
        suffix = _SCRIPT_SUFFIX.search(name)
        script = suffix[1] if suffix else name
        simplified = language in ('zh-cn', 'zh-sg', 'zh-hans', 'chs', 'sc', 'gb') or _SIMPLIFIED.search(script)
        traditional = language in ('zh-tw', 'zh-hk', 'zh-hant', 'cht', 'tc', 'big5') or _TRADITIONAL.search(script)
        active = stream['index'] == current
        if active and not upgrade_traditional:
            return stream
        bilingual = bool(re.search(r'(?i)双语|雙語|中英|bilingual|chs[&+ /]+eng|eng[&+ /]+chs', name))
        # Prefer simplified and bilingual over a traditional-only track.
        candidates.append(((not (simplified or bilingual), not simplified, not bilingual,
                            not traditional, not active, stream['index']), stream))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None
