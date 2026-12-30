"""Read-only observations for stock Kodi track picks. Never serializes the file locator."""
from hashlib import sha256
import json
import re
from typing import NamedTuple

PROPERTIES = {'audio': ('audiostreams', 'currentaudiostream'), 'subtitle': ('subtitles', 'currentsubtitle')}
TRACK_FIELDS = ('index', 'language', 'name', 'codec', 'channels', 'isforced', 'isdefault', 'isoriginal', 'isimpaired')
_CACHE_LABEL = re.compile(r'([a-f0-9]{32})(?:\.zh)?', re.I)
_SUBTITLE_EXTENSION = re.compile(r'\.(ass|ssa|srt|vtt|sub|idx|sup|ttml)$', re.I)


def selected_stream(table):
    index = table['current']
    if type(index) is int:
        return next((row for row in table['rows'] if row['index'] == index), None)


def startup_default(selected, rows):
    """Preserve a phone pick. Without declared defaults only the first row qualifies."""
    return selected and (selected.get('isforced') is True or selected.get('isdefault') is True
                        or (selected is rows[0] and not any(r.get('isdefault') is True for r in rows)))


def track_command(kind, player, target):
    if kind == 'audio':
        return 'Player.SetAudioStream', dict(playerid=player, stream=target)
    params = dict(playerid=player, subtitle=target)
    if type(target) is int:
        params['enable'] = True
    return 'Player.SetSubtitle', params


def subtitle_label(name, codec, marker, formats=None):
    title = name.strip() if isinstance(name, str) else ''
    external = False
    for suffix in (marker, '(External)'):
        if suffix and title.casefold().endswith(suffix.casefold()):
            title = title[:-len(suffix)].strip()
            external = True
            break
    extension = _SUBTITLE_EXTENSION.search(title)
    if extension:
        return '', codec or extension[1].upper(), True
    cached = _CACHE_LABEL.fullmatch(title)
    if cached:
        return '', codec or (formats or {}).get(cached[1].lower(), ''), True
    return title, codec, external


def external_marker():
    try:
        import xbmc
        marker = xbmc.getLocalizedString(21602)
        if isinstance(marker, str) and marker.strip():
            return marker.strip()
    except (AttributeError, ImportError, RuntimeError):
        pass
    return '(External)'


def ass_script_hint(row, marker):
    # Kodi consumes .sc as ISO 639-1 Sardinian but leaves .tc in the name.
    name = str(row.get('name') or '').strip().casefold()
    language = str(row.get('language') or '').casefold()
    if language == 'srd' and name == marker.casefold():
        return 'sc'
    if language in ('', 'und', 'unknown'):
        for tag in ('tc', 'gb', 'big5'):
            if name == tag + ' ' + marker.casefold():
                return tag


def mounted_ass_scripts(session, rows, marker):
    """Match two stock Kodi labels to the exact script tags on the verified mount."""
    pair = session and getattr(session.preparation.binding, 'mounted_ass_pair', None)
    if not pair:
        return {}
    from bobbi_core.prepared_transport import verified_playback
    if not verified_playback(session):
        return {}
    matches = {}
    for row in rows:
        script = ass_script_hint(row, marker)
        if script not in pair:
            continue
        if (script in matches or row.get('isforced') is True
                or str(row.get('codec') or '').casefold() not in ('', 'ass')):
            return {}
        matches[script] = row['index']
    if len(matches) == 2:
        return {matches[pair[0]]: 'sc', matches[pair[1]]: 'tc'}
    return {}


def magnet_projection(row):
    """Freeze the exact CD2 member only after the resident consumed its magnet grant."""
    from bobbi_core.prepared_transport import checked_url, exact_local_request
    from bobbi_core.prepared_subtitles import magnet_lookup
    from bobbi_core.preparation_client import source_media
    data = row.data
    try:
        if (data.get('resolved_backend') != 'cloud_magnet_115' or not exact_local_request(row)
                or row.cancel.is_set() or row.state not in ('submitted', 'playing')
                or data.get('transient_url') is not True or data.get('_torrent') or data.get('prepared_resource_id')
                or not re.match(r'http://127\.0\.0\.1:[0-9]+/static/http/', checked_url(data['url']))
                or not re.fullmatch('[0-9a-f]{40}', data['info_hash'])
                or type(data['size']) is not int or data['size'] <= 0):
            return None
        media = source_media(data)
        return (magnet_lookup(data), row.generation, row.account['account_id'], row.account['epoch'],
                data['filename'], data['size'], media['kind'], media['tmdb_id'], media['season'], media['episode'])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


class LocalProjection(NamedTuple):
    """A queryless GetItem label is never enough to control the player."""
    label: str
    path: str
    request: str
    generation: int
    proof: tuple

    @classmethod
    def capture(cls, row, label):
        from bobbi_core.prepared_transport import exact_local_request, verified_playback
        data = row.data
        url = data['url']
        base, _, query = url.partition('?')
        if not query or label != base:
            return None
        if data.get('prepared_resource_id'):
            proof = row.preparation.binding
            if not re.match(r'http://127\.0\.0\.1:[0-9]+/static/http/', base) or not verified_playback(row):
                return None
        elif data.get('resolved_backend') == 'cloud_magnet_115':
            proof = row.source.magnet_projection
            if not proof or proof != magnet_projection(row):
                return None
        elif data.get('resolved_backend') == 'local_torrserver' and exact_local_request(row):
            from lib.cinema.frontend_contract import history_torrent_identity, local_stream_path
            identity = history_torrent_identity(data)
            selected = row.source.ticket
            if (not identity or local_stream_path(data) != label or not isinstance(selected, str)
                    or (selected != 'bt:' + data['info_hash']
                        and not re.fullmatch('transport:[0-9a-f]{64}', selected))):
                return None
            proof = identity, selected
        else:
            return None
        return cls(label, url, row.request_id, row.generation, proof)

    def current(self, owner, row):
        if (owner.bound != self.request or owner.bound_epoch != self.generation
                or self.capture(row, self.label) != self):
            return False
        player = owner.player
        item = player.getPlayingItem()
        if item.getProperty('bobbi.standard.request') != self.request or item.getPath() != self.path:
            return False
        if (row.preparation.binding or row.source.magnet_projection) and (
                item.getVideoInfoTag().getUniqueID('bobbi_request') != self.request
                or player.getVideoInfoTag().getUniqueID('bobbi_request') != self.request):
            return False
        return player.getPlayingFile() == self.path


def _file_key(rpc, player, *, catalog_ids=None):
    properties = ['file'] if catalog_ids is None else ['file', 'uniqueid']
    item = rpc('Player.GetItem', dict(playerid=player, properties=properties))['item']
    locator = item.get('file')
    if not isinstance(locator, str) or not locator or len(locator) > 32768:
        raise ValueError('VIDEO_FILE_UNKNOWN')
    if catalog_ids is not None and isinstance(item.get('uniqueid'), dict):
        for name in ('tmdb', 'tmdb.tv', 'tvshow.tmdb'):
            catalog_ids[name] = item['uniqueid'].get(name)
    return (item.get('type'), item.get('id'), locator)


def current_video(rpc):
    players = [p['playerid'] for p in rpc('Player.GetActivePlayers', {}) if p.get('type') == 'video']
    if len(players) != 1 or type(players[0]) is not int:
        raise ValueError('NO_CURRENT_VIDEO')
    player = players[0]
    return player, _file_key(rpc, player)


def snapshot(rpc, kind, mode, *, observed=None, path_matches=None, catalog_ids=None):
    """Bracket the table with the same file, including a preceding OSD read."""
    listing, selected = PROPERTIES[kind]
    player, before = current_video(rpc) if observed is None else observed
    if path_matches is not None and not path_matches(before[-1]):
        raise ValueError('VIDEO_FILE_CHANGED')
    fields = [listing, selected] + (['subtitleenabled'] if kind == 'subtitle' else [])
    props = rpc('Player.GetProperties', dict(playerid=player, properties=fields))
    rows = props.get(listing)
    visible = props.get('subtitleenabled') if kind == 'subtitle' else None
    if (_file_key(rpc, player, catalog_ids=catalog_ids) != before or type(rows) is not list or len(rows) > 256
            or (kind == 'subtitle' and type(visible) is not bool)):
        raise ValueError('VIDEO_STREAMS_CHANGED')
    active = props.get(selected) or {}
    current = active.get('index')
    tracks, indices = [], set()
    for row in rows:
        i = row.get('index') if type(row) is dict else None
        if type(i) is not int or not 0 <= i <= 255 or i in indices:
            raise ValueError('INVALID_STREAM_INDEX')
        if i == current and any(k in active and k in row and
                (type(active[k]) is not type(row[k]) or active[k] != row[k]) for k in TRACK_FIELDS):
            raise ValueError('VIDEO_STREAMS_CHANGED')
        indices.add(i)
        tracks.append([row.get(key) for key in TRACK_FIELDS])
    raw = json.dumps([mode, player, before, kind, tracks, current, visible], separators=(',', ':')).encode()
    return dict(player=player, rows=rows, current=current, visible=visible, proof=sha256(raw).hexdigest())
