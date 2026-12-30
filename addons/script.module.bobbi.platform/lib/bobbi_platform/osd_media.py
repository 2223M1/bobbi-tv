"""Small per-file OSD hints. Never put a media URL or server response in skin properties."""
import re

from bobbi_core.server_ref import identifier


_MAX_MS = 864_000_000
_MAX_CHAPTERS = 80
_MAX_AUDIO = 24
# Only the first portion of a remote reply is considered. Leave room in the
# 16 KiB playback registration for art, identity and continuation metadata.
_TITLE_BYTES = 1800


def hdmi_signal():
    """Snapshot the transmitter only when its two read-only reports agree."""
    from pathlib import Path
    from .power_menu import _read_sysfs_line

    hdmi = Path('/sys/class/amhdmitx/amhdmitx0')
    status = _read_sysfs_line(hdmi / 'hdmi_hdr_status')
    value = {'DolbyVision-Std': 'DV-Std', 'DolbyVision-Lowlatency': 'DV-LL',
             'HDR10-GAMMA_ST2084': 'HDR10', 'HDR10Plus-VSIF': 'HDR10+',
             'HDR10-GAMMA_HLG': 'HLG', 'SDR': 'SDR'}.get(status)
    if not value:
        return ''
    try:
        with (hdmi / 'config').open(encoding='ascii', errors='replace') as stream:
            config = stream.read(4097)
    except OSError:
        return ''
    formats = [line[5:].strip() for line in config.splitlines() if line.startswith('EOTF:')]
    return value if len(config) <= 4096 and formats == [value] else ''


def _text(value, limit=128):
    if not isinstance(value, str):
        return ''
    text = ' '.join(value[:limit].split()).replace('[', '［').replace(']', '］')
    if '://' in text or re.search(r'(api[_-]?key|token|password)\s*=', text, re.I):
        return ''
    return text


def audio_format(*signals):
    """Require explicit object-audio evidence. TrueHD, E-AC-3 and MA alone say nothing."""
    text = ' '.join(_text(signal) for signal in signals).casefold()
    atmos = re.search(r'(?<![a-z0-9])atmos(?![a-z0-9])|(?:truehd|eac3)atmos\b', text)
    dtsx = re.search(r'(?<![a-z0-9])(?:dts[\s:_-]*x|dtshd_ma_x)(?![a-z0-9])', text)
    if bool(atmos) == bool(dtsx):
        return ''
    return 'Atmos' if atmos else 'DTS:X'


def track_format(codec, *labels):
    """A filename or arbitrary track label cannot turn stereo AAC into Atmos."""
    badge = audio_format(codec, *labels)
    if not badge or audio_format(codec):
        return badge
    base = re.sub('[^a-z0-9+]', '', _text(codec).casefold())
    if badge == 'DTS:X':
        return badge if base.startswith(('dts', 'dca')) else ''
    return badge if base.startswith(('truehd', 'dolbytruehd', 'eac3', 'dd+', 'ac4')) else ''


_AUDIO_NAMES = {
    'aac': 'AAC', 'aac_latm': 'AAC', 'ac3': 'AC-3', 'eac3': 'E-AC-3', 'eac3_atmos': 'E-AC-3',
    'ac4': 'AC-4', 'truehd': 'TrueHD', 'truehd_atmos': 'TrueHD', 'dca': 'DTS', 'dts': 'DTS',
    'dtshd_ma': 'DTS-HD MA', 'dtshd_hra': 'DTS-HD HR', 'dtsx': 'DTS:X', 'dtshd_ma_x': 'DTS:X',
    'flac': 'FLAC', 'alac': 'ALAC', 'opus': 'Opus', 'vorbis': 'Vorbis', 'mp3': 'MP3', 'mp2': 'MP2', 'pcm': 'PCM',
}


def process_audio(seen, hints):
    """Summarize Kodi's file-bound stream table separately from its active track."""
    formats, badges, current = {}, set(), ''
    available = hints.get('audio') if isinstance(hints, dict) else None
    for row in seen['rows']:
        codec = _text(row.get('codec')).casefold()
        if codec.startswith('pcm_'):
            codec = 'pcm'
        name = _AUDIO_NAMES.get(codec)
        if not name:
            continue
        badge = track_format(codec, row.get('name'))
        if type(seen['current']) is int and seen['current'] == row['index']:
            current = badge
        if badge:
            badges.add(badge)
        # An exact-edition server hint can supplement the file's formats,
        # but cannot identify which stream carries them or what HDMI emits.
        if isinstance(available, list):
            for tag in ('Atmos', 'DTS:X'):
                if tag in available and track_format(codec, tag) == tag:
                    badges.add(tag)
        channels = row.get('channels')
        if type(channels) is int and 0 < channels <= 64:
            name += f' {channels}ch'
        formats[name] = None
    parts = [tag for tag in ('Atmos', 'DTS:X') if tag in badges and not any(s.startswith(tag) for s in formats)]
    for name in formats:
        if len(' · '.join([*parts, name])) > 36:  # 568 px, single unscrolled line
            parts.append('…')
            break
        parts.append(name)
    return ' · '.join(parts), current


def _ms(ticks):
    if type(ticks) is int and 0 <= ticks < _MAX_MS * 10000:
        return ticks // 10000
    return None


def _chapters(source):
    rows = source.get('Chapters')
    titles, budget = {}, _TITLE_BYTES
    if isinstance(rows, list):
        for row in rows[:_MAX_CHAPTERS]:
            at = _ms(row.get('StartPositionTicks')) if isinstance(row, dict) else None
            if at is None or at in titles or row.get('MarkerType') not in (None, 'Chapter'):
                continue
            raw = _text(row.get('Name'), 56).encode('utf8', 'ignore')[:budget]
            budget -= len(raw)
            titles[at] = raw.decode('utf8', 'ignore')
    return [[at, titles[at]] for at in sorted(titles)]


def _markers(source):
    rows = source.get('Markers')
    intro = source.get('IntroStartPositionTicks'), source.get('IntroEndPositionTicks')
    credits = source.get('CreditsStartPositionTicks'), source.get('CreditsEndPositionTicks')
    # Emby represents chapter boundaries as separate typed points. Never
    # infer a segment from a localized chapter name or pair ambiguous edits.
    chapters = source.get('Chapters')
    if isinstance(chapters, list):
        typed = {name: set() for name in ('IntroStart', 'IntroEnd', 'CreditsStart')}
        for row in chapters[:256]:
            if not isinstance(row, dict):
                continue
            kind, ticks = row.get('MarkerType'), row.get('StartPositionTicks')
            if isinstance(kind, str) and kind in typed and _ms(ticks) is not None:
                typed[kind].add(ticks)
        if intro == (None, None) and len(typed['IntroStart']) == len(typed['IntroEnd']) == 1:
            intro = next(iter(typed['IntroStart'])), next(iter(typed['IntroEnd']))
        if credits[0] is None and len(typed['CreditsStart']) == 1:
            credits = next(iter(typed['CreditsStart'])), None
    if isinstance(rows, list):
        for row in rows[:32]:
            if not isinstance(row, dict):
                continue
            if row.get('Type') == 'Intro':
                intro = row.get('StartPositionTicks'), row.get('EndPositionTicks')
            if row.get('Type') == 'Credits':
                credits = row.get('StartPositionTicks'), row.get('EndPositionTicks')
    start, end = map(_ms, intro)
    result = {}
    if start is not None and end is not None and start < end:
        result.update(intro=start, after_intro=end)
    start, end = map(_ms, credits)
    if start and (end is None or start < end):
        result['credits'] = start
        if end:
            result['after_credits'] = end
    return result


def _same_item(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    if left == right:
        return True
    # Jellyfin can serialize the GUID with or without dashes.
    from uuid import UUID
    try:
        return UUID(left) == UUID(right)
    except ValueError:
        return False


def _segments(detail, selected, single):
    """One unambiguous interval per kind. Never infer an end or a file identity."""
    scoped = 'MediaSegments' in selected
    value = (selected if scoped else detail).get('MediaSegments')
    if isinstance(value, dict):
        value = value.get('Items')
    if type(value) is not list or not 1 <= len(value) <= 64:
        return {}
    kinds = {'Intro': 'intro', 5: 'intro', 'Outro': 'credits', 'Credits': 'credits', 4: 'credits'}
    spans = {'intro': set(), 'credits': set()}
    for row in value:
        if type(row) is not dict or type(row.get('Type')) not in (str, int):
            continue
        kind = kinds.get(row['Type'])
        if not kind or 'ItemId' in row and not _same_item(row['ItemId'], detail.get('Id')):
            continue
        media = row.get('MediaSourceId')
        if media is not None or not (single or scoped):
            if media != selected['Id']:
                continue
        start = _ms(row.get('StartTicks', row.get('StartPositionTicks')))
        end = _ms(row.get('EndTicks', row.get('EndPositionTicks')))
        if start is not None and end is not None and start < end and (kind == 'intro' or start):
            spans[kind].add((start, end))
    result = {}
    for key, intervals in spans.items():
        if len(intervals) == 1:
            result[key], result['after_' + key] = next(iter(intervals))
    return result


def _audio(media):
    streams = media.get('MediaStreams')
    if not isinstance(streams, list) or len(streams) > 256:
        return []
    tracks = [row for row in streams if isinstance(row, dict) and row.get('Type') == 'Audio']
    if len(tracks) > _MAX_AUDIO:
        return []
    result = []
    for track in tracks:
        codec = _text(track.get('Codec'), 20)
        badge = track_format(codec, track.get('Profile'), track.get('DisplayTitle'))
        if badge and badge not in result:
            result.append(badge)
    return result


def server_projection(detail, media_source_id):
    """Extract bounded display data only for the selected file, never another cut."""
    media = detail.get('MediaSources') if isinstance(detail, dict) else None
    if not isinstance(media, list) or not 1 <= len(media) <= 256:
        return {}
    try:
        ids = [identifier(row.get('Id')) for row in media]
    except (AttributeError, TypeError, ValueError):
        return {}
    if len(set(ids)) != len(ids) or media_source_id not in ids:
        return {}
    selected = media[ids.index(media_source_id)]
    # With several different edits an item-level chapter table can belong
    # to another file. Require the server to identify the exact timeline.
    single = len(media) == 1 or detail.get('MediaSourceId') == media_source_id
    source = {**detail, **selected} if single else selected
    markers = _markers(source)
    segments = _segments(detail, selected, single)
    for key in ('intro', 'credits'):
        if key in segments and key not in markers:
            markers[key] = segments[key]
            markers['after_' + key] = segments['after_' + key]
    hints = dict(versions=len(ids), chapters=_chapters(source), markers=markers,
                 audio=_audio(selected), duration_ms=_ms(source.get('RunTimeTicks')) or 0)
    # OpenSubtitles wants the parent show ID, never an episode's provider ID.
    field = {'Movie': 'ProviderIds', 'Episode': 'SeriesProviderIds'}.get(detail.get('Type'))
    external = detail.get(field) if field else None
    if isinstance(external, dict):
        tmdb, imdb = str(external.get('Tmdb')), str(external.get('Imdb'))
        if re.fullmatch('[1-9][0-9]{0,8}', tmdb):
            hints['tmdb'] = int(tmdb)
        if re.fullmatch('tt[0-9]{5,12}', imdb):
            hints['imdb'] = imdb
    return hints


def chapter_marks(ranges, count, seconds):
    """Kodi exposes adjacent [from, to] percentages, omitting a start at 0.

    The demuxer's current chapter can be ahead of the displayed frame. Read
    the same marks as the native progress bar. Reject incomplete lists.
    """
    if (not isinstance(ranges, str) or not 0 < len(ranges) <= _MAX_CHAPTERS * 24
            or not isinstance(count, str) or not re.fullmatch(r'[0-9]{1,3}', count)
            or type(seconds) not in (float, int) or not 0 < seconds < _MAX_MS / 1000):
        return ()
    fields = ranges.split(',')
    chapters = int(count)
    if not 1 <= chapters <= _MAX_CHAPTERS or len(fields) not in (2 * chapters, 2 * (chapters - 1)):
        return ()
    if not all(re.fullmatch(r'[0-9]{1,3}(?:[.][0-9]{1,5})?', s) for s in fields):
        return ()
    points = []
    previous = 0
    for start, end in zip(fields[::2], fields[1::2]):
        value = float(end)
        if float(start) != previous or not previous < value < 100:
            return ()
        ms = round(seconds * 10 * value)
        if ms <= (points[-1] if points else 0) or ms >= seconds * 1000:
            return ()
        points.append(ms)
        previous = value
    return tuple(points)


def timeline(hints, seconds):
    """Return validated seek points plus the percentage pairs Kodi ranges consumes."""
    if not isinstance(hints, dict) or type(seconds) not in (float, int) or not 0 < seconds < _MAX_MS / 1000:
        return [], '', ''
    duration = int(seconds * 1000)
    declared = hints.get('duration_ms')
    if type(declared) is int and declared > 0 and abs(declared - duration) > 3000:
        return [], '', ''  # Don't transplant markers from a different edit.

    def valid(ms):
        return type(ms) is int and 0 <= ms < duration

    chapters = hints.get('chapters')
    points = {}
    if isinstance(chapters, list):
        for row in chapters[:_MAX_CHAPTERS]:
            if isinstance(row, list) and len(row) == 2 and valid(row[0]):
                points.setdefault(row[0], ('chapter', _text(row[1], 56)))
    markers = hints.get('markers')
    spans = []
    if isinstance(markers, dict):
        start, end, credits = (markers.get(key) for key in ('intro', 'after_intro', 'credits'))
        if valid(start) and valid(end) and start < end:
            spans.extend((start, end))
            points[start] = ('intro', points.get(start, ('', ''))[1])
            points[end] = ('after_intro', points.get(end, ('', ''))[1])
        if valid(credits) and credits and (not spans or credits >= spans[-1]):
            finish = markers.get('after_credits', duration)
            if type(finish) is int and credits < finish <= duration:
                spans.extend((credits, finish))
            points[credits] = ('credits', points.get(credits, ('', ''))[1])

    def csv(times):
        return ','.join(f'{100 * at / duration:.5f}' for at in times)

    rows = [(at, *points[at]) for at in sorted(points)]
    # Kodi renders only the left texture for zero-length ranges. Like
    # Player.Chapters, emit adjacent spans whose right ends are the marks.
    edges = [0] + [at for at in sorted(points) if at > 0]
    return rows, csv(t for pair in zip(edges, edges[1:]) for t in pair), csv(spans)
