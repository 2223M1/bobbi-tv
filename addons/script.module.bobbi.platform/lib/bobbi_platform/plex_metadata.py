"""Translate PMS media into the shared directory and player vocabulary.

Only a Part can identify the selected bytes. No stream key, file path, server
object or credential is copied to the presentation model.
"""
from datetime import datetime, timezone
import re
from urllib.parse import unquote

from bobbi_core.server_ref import identifier
from bobbi_core.server_description import ID_PATTERNS
from .pan_accounts import PanError
from .pan_tokens import number, text
from .server_online import Plex

KINDS = {'movie': 'Movie', 'show': 'Series', 'season': 'Season', 'episode': 'Episode',
         'collection': 'BoxSet'}
TICKS_PER_MS = 10000


def ident(value):
    try:
        return identifier(str(value) if type(value) is int else value)
    except ValueError:
        raise PanError('PAN_REPLY_INVALID') from None


def rows(value, key, limit=256):
    data = value.get(key, [])
    if type(data) is not list or len(data) > limit or any(type(row) is not dict for row in data):
        raise PanError('PAN_REPLY_INVALID')
    return data


def _ticks(ms):
    if type(ms) is not int or not 0 <= ms <= 864000000:
        raise PanError('PAN_REPLY_INVALID')
    return ms * TICKS_PER_MS


def user_data(item):
    if 'viewCount' not in item and 'viewOffset' not in item:
        return {}
    ticks = _ticks(item.get('viewOffset', 0))
    count = number(item.get('viewCount', 0))
    if count >= 2**31 or ticks and item.get('duration') and ticks > _ticks(item['duration']):
        raise PanError('PAN_REPLY_INVALID')
    # A nonzero bookmark can also be a rewatch.
    result = dict(PlaybackPositionTicks=ticks, Played=bool(count and not ticks))
    viewed = item.get('lastViewedAt')
    if type(viewed) is int and 0 < viewed <= 4102444800:
        result['LastPlayedDate'] = datetime.fromtimestamp(viewed, timezone.utc).isoformat()
    return result


def external_ids(item):
    guids = item.get('Guid')
    result = {}
    if type(guids) is list and len(guids) <= 32:
        for key, pattern in ID_PATTERNS.items():
            values = {row['id'][len(key) + 3:] for row in guids
                      if type(row) is dict and type(row.get('id')) is str
                      and row['id'].startswith(key + '://')}
            if len(values) == 1:
                value = values.pop()
                if re.fullmatch(pattern, value):
                    result[key] = value
    return result


def series_tmdb(item):
    parent = item.get('grandparentGuid')
    if type(parent) is str and re.fullmatch(r'tmdb://[1-9][0-9]{0,8}', parent):
        return parent[7:]


def parts(item):
    """All usable media/part identities. A repeated Part is never selectable."""
    seen = set()
    for media in rows(item, 'Media'):
        ident(media.get('id'))
        group = rows(media, 'Part')
        for index, part in enumerate(group, 1):
            pid = ident(part.get('id'))
            if pid in seen or len(seen) >= 256:
                raise PanError('PAN_REPLY_INVALID')
            seen.add(pid)
            yield media, part, index, len(group)


def part_key(part):
    key = part.get('key')
    match = Plex.original_path.fullmatch(key) if type(key) is str else None
    if not match or match[1] != ident(part.get('id')):
        raise PanError('PAN_REPLY_INVALID')
    if key.lower().endswith(('.strm', '.m3u', '.m3u8', '.mpd', '.ism')):
        raise PanError('PAN_MEDIA_UNSUPPORTED')
    return key


def basename(part, index, count):
    name = text(unquote(text(part.get('file'), 8192).replace('\\', '/').rsplit('/', 1)[-1]))
    if '/' in name or '\\' in name:
        raise PanError('PAN_REPLY_INVALID')
    if count > 1:
        stem, dot, ext = name.rpartition('.')
        name = (stem if dot else name) + ' [分卷 %d-%d]' % (index, count) + ('.' + ext if dot else '')
    return name


def _tracks(part):
    tracks = []
    for raw in rows(part, 'Stream'):
        code = raw.get('streamType')
        kind = {1: 'Video', 2: 'Audio', 3: 'Subtitle'}.get(code) if type(code) is int else None
        if not kind:
            continue
        track = dict(Type=kind, IsDefault=raw.get('default') is True, IsForced=raw.get('forced') is True,
                     IsExternal=bool(raw.get('key')), IsSelected=raw.get('selected') is True)
        for field, key in (('index', 'Index'), ('width', 'Width'), ('height', 'Height'),
                           ('channels', 'Channels'), ('bitDepth', 'BitDepth'), ('samplingRate', 'SampleRate')):
            if type(raw.get(field)) is int and 0 <= raw[field] < 2**31:
                track[key] = raw[field]
        for field, value in (('Codec', raw.get('codec')), ('Profile', raw.get('profile')),
                             ('DisplayTitle', raw.get('extendedDisplayTitle') or raw.get('displayTitle')),
                             ('Language', raw.get('languageCode') or raw.get('languageTag') or raw.get('language'))):
            if isinstance(value, str):
                track[field] = value[:160]
        if kind == 'Video':
            if raw.get('DOVIPresent') is True or raw.get('DOVIProfile'):
                track.update(VideoRange='HDR', VideoRangeType='DOVI')
                if type(raw.get('DOVIProfile')) is int:
                    track['DOVIProfile'] = raw['DOVIProfile']
            elif raw.get('colorTrc') in ('smpte2084', 'arib-std-b67'):
                track.update(VideoRange='HDR', VideoRangeType='HDR10' if raw['colorTrc'] == 'smpte2084' else 'HLG')
        tracks.append(track)
    return tracks


def _segments(item, result):
    duration = result.get('RunTimeTicks', 0)
    chapters, markers = [], []
    for raw in rows(item, 'Chapter'):
        start = raw.get('startTimeOffset')
        if type(start) is int and 0 <= start < duration // TICKS_PER_MS:
            title = raw.get('title')
            chapters.append(dict(StartPositionTicks=_ticks(start), Name=title[:160] if type(title) is str else ''))
    for raw in rows(item, 'Marker'):
        code = raw.get('type')
        name = {'intro': 'Intro', 'credits': 'Credits'}.get(code) if type(code) is str else None
        start, end = raw.get('startTimeOffset'), raw.get('endTimeOffset')
        if name and type(start) is int and type(end) is int and 0 <= start < end <= duration // TICKS_PER_MS:
            markers.append(dict(Type=name, StartPositionTicks=_ticks(start), EndPositionTicks=_ticks(end)))
    result['Chapters'] = sorted(chapters, key=lambda v: v['StartPositionTicks'])
    result['Markers'] = sorted(markers, key=lambda v: v['StartPositionTicks'])
    for marker in result['Markers']:
        for field in ('StartPositionTicks', 'EndPositionTicks'):
            result.setdefault(marker['Type'] + field, marker[field])


def card(item, *, detail=False):
    kind = KINDS.get(item.get('type')) if type(item.get('type')) is str else None
    if not kind or 'ratingKey' not in item:
        return None
    entry = ident(item['ratingKey'])
    folder = kind in ('Series', 'Season', 'BoxSet')
    result = dict(Id=entry, Type=kind, IsFolder=folder, Name=text(item.get('title'), 512),
                  UserData=user_data(item))
    for field, key in (('year', 'ProductionYear'), ('parentIndex', 'ParentIndexNumber'), ('index', 'IndexNumber')):
        if type(item.get(field)) is int:
            result[key] = item[field]
    for field, key, limit in (('summary', 'Overview', 4096), ('grandparentTitle', 'SeriesName', 512)):
        if type(item.get(field)) is str:
            result[key] = item[field][:limit]
    if kind in ('Movie', 'Series'):
        result['ProviderIds'] = {k.title(): v for k, v in external_ids(item).items()}
    if kind == 'Episode':
        parent = series_tmdb(item)
        if parent:
            result['SeriesProviderIds'] = {'Tmdb': parent}
        for field, key in (('parentRatingKey', 'SeasonId'), ('grandparentRatingKey', 'SeriesId')):
            if field in item:
                result[key] = ident(item[field])
    if item.get('duration') is not None:
        result['RunTimeTicks'] = _ticks(item['duration'])
    result['Genres'] = [r['tag'][:80] for r in rows(item, 'Genre') if type(r.get('tag')) is str][:16]
    thumb = item.get('thumb')
    if type(thumb) is str:
        match = re.fullmatch(r'/library/metadata/' + re.escape(entry) + r'/thumb/([0-9]{1,20})', thumb)
        if match:
            result['ImageTags'] = {'Primary': match[1]}
    if folder:
        return result
    versions = []
    for media, part, index, count in parts(item):
        version = dict(Id=ident(part['id']))
        if count > 1:
            version.update(PartCount=count, PartIndex=index, EditionId=ident(media['id']))
            # Without complete durations the files can still play in order,
            # but the item-level position cannot be translated into this part.
            durations = [part.get('duration') for part in media['Part']]
            if all(type(d) is int and d > 0 for d in durations):
                version['PartOffsetTicks'] = _ticks(sum(durations[:index-1]))
        if detail:
            part_key(part)
            container = part.get('container') or media.get('container')
            version.update(Protocol='File', Size=number(part.get('size'), 1),
                           Name=basename(part, index, count) if part.get('file') else
                           ('%d/%d' % (index, count) if count > 1 else ''),
                           Container=container[:24] if type(container) is str else '',
                           RunTimeTicks=_ticks(part.get('duration') or (media.get('duration') or item.get('duration') if count == 1 else 0) or 0),
                           MediaStreams=_tracks(part))
        versions.append(version)
    result['MediaSources'] = versions
    if detail and len(versions) == 1:
        # Markers and chapters belong to the item. Do not apply them to
        # another cut or to an individual span of a multi-part title.
        _segments(item, result)
    return result
