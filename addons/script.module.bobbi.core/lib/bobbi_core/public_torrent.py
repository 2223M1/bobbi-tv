"""Public BT origins and magnet fields shared by the picker and next-episode discovery. No IO."""
import re
from urllib.parse import parse_qsl, urlsplit


# These are download routes, never a substring match on a provider's label.
PUBLIC_INDEXERS = frozenset(('acgrip', 'nyaasi', 'dmhy', 'mikan', 'mikanani', 'bangumimoe',
                             'bangumi-moe', 'acgnx', 'tokyotosho', 'knaben'))
_DOWNLOADS = {
    'acg.rip': ('acgrip', r'/t/[1-9][0-9]*\.torrent'),
    'nyaa.si': ('nyaasi', r'/download/[1-9][0-9]*\.torrent'),
    'mikanani.me': ('mikan', r'/Download/(?:[0-9]{8}/)?[0-9a-fA-F]{40}\.torrent'),
    'mikanime.tv': ('mikan', r'/Download/(?:[0-9]{8}/)?[0-9a-fA-F]{40}\.torrent'),
}


def download_origin(url):
    if not isinstance(url, str) or not 0 < len(url) <= 512 or re.search(r'[\x00-\x20\x7f?#]', url):
        return ''
    try:
        parts = urlsplit(url)
    except ValueError:
        return ''
    origin, path = _DOWNLOADS.get(parts.netloc.lower(), ('', ''))
    return origin if parts.scheme == 'https' and re.fullmatch(path, parts.path) else ''


def valid_target(target):
    """A picker can reserve only an opaque transport and its optional reported BTIH."""
    return (isinstance(target, dict) and set(target) == {'selection_identity', 'info_hash'}
            and isinstance(target['selection_identity'], str)
            and re.fullmatch('transport:[0-9a-f]{64}', target['selection_identity']) is not None
            and isinstance(target['info_hash'], str)
            and (not target['info_hash'] or re.fullmatch('[0-9a-f]{40}', target['info_hash']) is not None))


def valid_binding(body):
    fields = {'operation', 'request_id', 'selection_identity', 'generation', 'info_hash'}
    if 'release_bytes' in body:
        if type(body['release_bytes']) is not int or not 0 < body['release_bytes'] < 2**63:
            return False
        fields.add('release_bytes')
    return (set(body) == fields
            and type(body['generation']) is int and body['generation'] > 0 and bool(body['info_hash'])
            and valid_target(dict(selection_identity=body['selection_identity'], info_hash=body['info_hash'])))


def valid_pick_target(target):
    return valid_target(target) or (
        isinstance(target, dict) and set(target) == {'selection_identity', 'info_hash', 'release_bytes'}
        and isinstance(target['info_hash'], str) and re.fullmatch('[0-9a-f]{40}', target['info_hash']) is not None
        and target['selection_identity'] == 'bt:' + target['info_hash']
        and type(target['release_bytes']) is int and 0 < target['release_bytes'] < 2**63)


def source_origin(station, link):
    """A cached marker belongs to one link, even after another station joins the card."""
    from .source_candidates import digest
    return station + ':' + digest(link) if station else ''


def selected_origin(receipt, link):
    if not isinstance(receipt, str) or not isinstance(link, str):
        return ''
    station = receipt.partition(':')[0]
    if station not in PUBLIC_INDEXERS and station not in ('moe', 'ani'):
        return ''
    return station if source_origin(station, link) == receipt else ''


def restricted(key, value):
    key = str(key).lower().lstrip('@')
    return (key in ('private', 'isprivate', 'is_private') and str(value).lower() not in ('false', '0')
            or key in ('public', 'ispublic', 'is_public') and str(value).lower() not in ('true', '1')
            or key in ('access', 'visibility', 'privacy') and str(value).lower() != 'public'
            or key in ('passkey', 'token', 'auth', 'password'))


def jackett_origin(station, endpoint, link, attrs, item):
    """Bind a private Jackett relay to its own public indexer before caching."""
    indexer = item.get('jackettindexer')
    if (not isinstance(indexer, dict) or station != indexer.get('@id') or station not in PUBLIC_INDEXERS
            or not isinstance(link, str) or not 0 < len(link) <= 16384
            or re.search(r'[\x00-\x20\x7f#]', link)
            or any(restricted(k, v) for fields in (item, indexer) for k, v in fields.items())
            or sum(str(attr.get('@name')).lower() == 'infohash' for attr in attrs) > 1
            or any(restricted(attr.get('@name'), attr.get('@value')) for attr in attrs)):
        return ''
    if link.startswith('magnet:?') or download_origin(link) == station:
        return source_origin(station, link)
    try:
        source, target = urlsplit(endpoint), urlsplit(link)
        pairs = parse_qsl(target.query, strict_parsing=True, keep_blank_values=True, max_num_fields=6)
        query = dict(pairs)
        if (source.scheme in ('http', 'https') and source.netloc
                and source.username is None and source.password is None
                and (target.scheme, target.netloc) == (source.scheme, source.netloc)
                and target.path.rstrip('/') == '/dl/' + station and query.get('path')
                and len(pairs) == len(query) and set(query) <= {'path', 'file', 'jackett_apikey', 'apikey'}):
            return source_origin(station, link)
    except (ValueError, TypeError):
        pass
    return ''


def public_tracker(value):
    """On an established public feed, reject passkeys, private paths and LAN trackers."""
    if not isinstance(value, str) or len(value) > 512:
        return False
    # Old public DMHY magnets also contain this shared, fixed announce route.
    # No tracker URL, public or otherwise, is ever sent to 115.
    if value == 'https://t-115.rhcloud.com/only_for_ylbud':
        return True
    match = re.fullmatch(r'(?:udp|https?|wss?)://(\[[a-f0-9:]+\]|[a-z0-9.-]+)(?::[0-9]{1,5})?'
                         r'(?:/annou?nce(?:\.php)?/?)?', value, re.I | re.ASCII)
    if not match:
        return False
    host = match[1].lower()
    if host.startswith('[') or re.fullmatch(r'[0-9.]+', host):
        from ipaddress import ip_address
        try:
            address = ip_address(host.strip('[]'))
            return address.is_global and not address.is_multicast
        except ValueError:
            return False
    return bool(re.fullmatch(
        r'(?:[a-z0-9-]+\.)+(?!(?:local|lan|internal|localhost|invalid|test|onion)\b)[a-z]{2,}', host))


def public_magnet_parameters(magnet, *, from_feed=False):
    """Unknown extensions may carry a private tracker or a second locator."""
    from .torrent_trackers import public_trackers
    parts = urlsplit(magnet)
    if parts.fragment:
        return None
    fields = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=128)
    if all(key.lower() in ('xt', 'dn') or key.lower() == 'tr'
           and (public_tracker(value) if from_feed else public_trackers((value,)))
           for key, value in fields):
        return fields
    return None


def public_magnet_fields(magnet, *, from_feed=False):
    return public_magnet_parameters(magnet, from_feed=from_feed) is not None
