"""Read-only observations for stock Kodi track picks. Never serializes the file locator."""
from hashlib import sha256
import json

PROPERTIES = {'audio': ('audiostreams', 'currentaudiostream'), 'subtitle': ('subtitles', 'currentsubtitle')}
TRACK_FIELDS = ('index', 'language', 'name', 'codec', 'channels', 'isforced', 'isdefault', 'isoriginal', 'isimpaired')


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
    tracks, indices = [], set()
    for row in rows:
        i = row.get('index') if type(row) is dict else None
        if type(i) is not int or not 0 <= i <= 255 or i in indices:
            raise ValueError('INVALID_STREAM_INDEX')
        indices.add(i)
        tracks.append([row.get(key) for key in TRACK_FIELDS])
    current = (props.get(selected) or {}).get('index')
    raw = json.dumps([mode, player, before, kind, tracks, current, visible], separators=(',', ':')).encode()
    return dict(player=player, rows=rows, current=current, visible=visible, proof=sha256(raw).hexdigest())
