"""IO-free descriptions shared by version rows, history and management clients."""
from datetime import datetime, timezone
import re


_AUDIO = re.compile(r'(?<![a-z0-9])(atmos|dts[ ._:-]*x|dts[ ._-]*hd(?:[ ._-]*ma)?|'
                    r'true[ ._-]*hd|e[ ._-]*ac[ ._-]*3|flac)(?![a-z0-9])', re.I | re.ASCII)
_AUDIO_NAMES = {'atmos': 'Atmos', 'dtsx': 'DTS:X', 'dtshd': 'DTS-HD', 'dtshdma': 'DTS-HD MA',
                'truehd': 'TrueHD', 'eac3': 'E-AC-3', 'flac': 'FLAC'}


def wide_title(text):
    """Use the compact detail heading when the 74 px face approaches 1480 px."""
    if not text or len(text) <= 18:
        return False
    # Rounded-up advances from BobbiTV-Bold, with room for shaping and
    # fallback glyphs. Do not open font files while composing a directory.
    width = 0
    for char in text:
        if not char.isascii() or char in '%@MWm':
            width += 74
        elif char in " ',.:;Iijl|":
            width += 20
        elif char in r'!()/[\]frt{}':
            width += 30
        elif char.isupper() or char in '&w':
            width += 59
        else:
            width += 45 if char.islower() else 49
        if width > 1400:
            return True
    return False


def filename_specs(name):
    """Compact filename claims only. Never probes media or asserts a display mode."""
    from .release_quality import release_quality
    from .resolution import resolution_class
    if not isinstance(name, str) or not name:
        return ''
    quality = release_quality(name)
    pixels = resolution_class(name)
    resolution = {2160: '4K', 4320: '8K'}.get(pixels, str(pixels) + 'p' if pixels else '')
    if pixels == 1080 and re.search(r'1080i(?![a-z0-9])', name, re.I):
        resolution = '1080i'
    audio = [_AUDIO_NAMES[re.sub(r'[^a-z0-9]', '', tag.lower())] for tag in _AUDIO.findall(name)]
    formats = [resolution, quality.codec, quality.hdr if quality.dynamic else '', *audio]
    if name.lower().endswith('.iso'):
        formats.append('ISO')
    return ' · '.join(dict.fromkeys(filter(None, formats)))


def _media_facts(card):
    from .file_media_facts import checked
    try:
        return checked(card.get('media_facts'), card.get('observation_key'))
    except (ValueError, TypeError, KeyError):
        return None


def _duration(value):
    seconds = int(value)
    return '%d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def size_label(value):
    if type(value) is not int or value <= 0:
        return ''
    for suffix in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024 or suffix == 'TiB':
            return ('%.1f' % value).rstrip('0').rstrip('.') + ' ' + suffix
        value /= 1024


def _file_details(card):
    pieces = []
    if card.get('version_label'):
        pieces.append('人工备注：' + card['version_label'])
    size = size_label(card.get('file_size'))
    if size:
        pieces.append(size + '（来源目录记录）')
    facts = _media_facts(card)
    changed = facts is not None and facts['state'] != 'matched'
    if changed:
        pieces.append('文件记录已变化，旧播放信息不适用')
        facts = None
    return pieces, facts, changed


def file_description(card, position=None, duration=None):
    pieces, facts, changed = _file_details(card)
    if facts and facts['duration_seconds'] is not None:
        pieces.append('历史观测时长 ' + _duration(facts['duration_seconds']))
    if position is not None and position > 0:
        progress = '历史进度' if changed else '上次播放此文件'
        pieces.append('%s · %d:%02d' % (progress, position // 60, position % 60))
        if not duration:
            pieces.append('总时长未知')
    return ' · '.join(pieces)


def _start_details(observed):
    lines = ['启动时：%d 条音轨 · %d 条字幕 · 字幕显示%s' % (
        observed['audio_count'], observed['subtitle_count'], '开启' if observed['subtitle_visible'] else '关闭')]

    def add(label, *values):
        detail = ' · '.join(filter(None, values))
        if detail:
            lines.append(label + '：' + detail)

    video = observed.get('video')
    if video:
        dimensions = ('%d × %d' % (video['width'], video['height'])
                      if video['width'] and video['height'] else None)
        add('视频', dimensions, video['codec'])
    audio = observed['audio']
    if audio:
        add('选中音轨', audio['codec'], '%d 声道' % audio['channels'] if audio['channels'] else None,
            audio['language'])
    subtitle = observed['subtitle']
    if subtitle:
        add('选中字幕', subtitle['language'], subtitle['name'],
            '强制' if subtitle['forced'] else None, '听障' if subtitle['impaired'] else None)
    return lines


def media_facts_text(card):
    # Only matching playback records supply duration and technical details.
    pieces, facts, changed = _file_details(card)
    lines = [card.get('file_name') or card.get('display_title'), ' · '.join(pieces)]
    # A file-only lookup can have memberships without a directory name lookup.
    sources = [row['name'] for row in card.get('sources') or ()
               if isinstance(row, dict) and isinstance(row.get('name'), str)
               and row['name'] not in ('', '已移除或未命名来源')]
    if sources:
        lines.append('来源：' + '、'.join(dict.fromkeys(sources)))
    if card.get('server_description') is not None:
        from .server_description import text
        try:
            lines.append(text(card['server_description']))
        except (ValueError, TypeError, KeyError):
            pass
    if facts:
        start = facts.get('playback_start')
        timestamp = start['recorded_at'] if start else facts['recorded_at']
        lines.append('上次播放 · ' + datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'))
        if facts['duration_seconds'] is not None:
            lines.append('播放器时长：' + _duration(facts['duration_seconds']))
        if start:
            lines.extend(_start_details(start['facts']))
    elif not changed:
        lines.append('暂无播放信息')
    return '\n'.join(filter(None, lines))
