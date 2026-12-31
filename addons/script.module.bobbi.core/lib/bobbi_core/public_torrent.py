"""Public BT origins and magnet fields shared by the picker and next-episode discovery. No IO."""
import re
from ipaddress import ip_address
from urllib.parse import parse_qsl, unquote, urlsplit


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
    """An uncredentialed public .torrent is a candidate, never upload authority."""
    from .source_endpoint import endpoint
    from .library_contract import LibraryError
    try:
        if not isinstance(url, str) or not url.startswith(('https://', 'http://')):
            return ''
        # Validate syntax without changing the selected locator. The connection
        # guard checks every resolved address, including after a redirect.
        parts = urlsplit(endpoint('https://' + url.partition('://')[2]))
        host = parts.hostname
        try:
            ip = ip_address(host)
        except ValueError:
            pass
        else:
            if not ip.is_global or ip.is_reserved or ip.is_multicast:
                return ''
        if (not host or '.' not in host or host.endswith(('.example', '.invalid', '.test', '.onion', '.internal'))
                or re.search(r'(?:^|[.-])(?:private|passkey|trackerkey|auth|token)(?:[.-]|$)', host, re.I)
                or len(url) > 4096 or parts.fragment):
            return ''
        path = unquote(parts.path)
        if (re.search(r'[\x00-\x20\x7f?#\\%]', path)
                or re.search(r'/(?:passkey|auth|token|private|user|account|login|[a-f0-9]{24,})/', path, re.I)
                or not path.lower().endswith('.torrent')):
            return ''
        fields = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
        if any(k.lower() not in ('id', 't', 'file', 'name', 'hash', 'download')
               or not re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', v) for k, v in fields):
            return ''
        origin, pattern = _DOWNLOADS.get(parts.netloc.lower(), ('', ''))
        if origin and re.fullmatch(pattern, path):
            return origin
        return 'web-' + host
    except (ValueError, TypeError, LibraryError):
        return ''


def file_index(*fields):
    """Stremio fileIdx and magnet so are zero-based, unlike TorrServer file IDs."""
    values = [row[key] for row in fields if isinstance(row, dict)
              for key in ('fileIdx', 'file_idx') if row.get(key) is not None]
    if not values:
        return None
    if any(type(n) is not int or n != values[0] or not 0 <= n < 4096 for n in values):
        raise ValueError('OFFLINE_FILE_INDEX_INVALID')
    return values[0]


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
    if not re.fullmatch('[a-zA-Z0-9_-]{1,96}', station) or station.lower() in ('private', 'pt'):
        return ''
    return station if source_origin(station, link) == receipt else ''


def restricted(key, value):
    key = str(key).lower().lstrip('@')
    return (key in ('type', 'mode', 'kind') and str(value).lower() in ('private', 'semi-private', 'semiprivate')
            or key in ('private', 'isprivate', 'is_private') and str(value).lower() not in ('false', '0')
            or key in ('public', 'ispublic', 'is_public') and str(value).lower() not in ('true', '1')
            or key in ('access', 'visibility', 'privacy') and str(value).lower() != 'public'
            or key in ('passkey', 'token', 'auth', 'password', 'apikey', 'api_key', 'cookie', 'authorization'))


def jackett_origin(station, endpoint, link, attrs, item):
    """Bind a private Jackett relay to its own public indexer before caching."""
    indexer = item.get('jackettindexer')
    if (not isinstance(indexer, dict) or station != indexer.get('@id')
            or not isinstance(station, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,96}', station)
            or (station not in PUBLIC_INDEXERS and not any(
                str(k).lower().lstrip('@') in ('type', 'visibility', 'access', 'privacy') and str(v).lower() == 'public'
                for fields in (item, indexer) for k, v in fields.items()))
            or not isinstance(link, str) or not 0 < len(link) <= 16384
            or re.search(r'[\x00-\x20\x7f#]', link)
            or any(restricted(k, v) for fields in (item, indexer) for k, v in fields.items())
            or sum(str(attr.get('@name')).lower() == 'infohash' for attr in attrs) > 1
            or any(restricted(attr.get('@name'), attr.get('@value')) for attr in attrs)):
        return ''
    if link.startswith('magnet:?'):
        return source_origin(station, link)
    if origin := download_origin(link):
        return source_origin(station, link) if origin == station or origin.startswith('web-') else ''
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
    if re.search(r'(?:^|[.-])(?:pt|private|passkey|auth|token)(?:[.-]|$)', host):
        return False
    try:
        if urlsplit(value).port == 0:
            return False
    except ValueError:
        return False
    if host.startswith('[') or re.fullmatch(r'[0-9.]+', host):
        try:
            address = ip_address(host.strip('[]'))
            address = getattr(address, 'ipv4_mapped', None) or address
            return address.is_global and not address.is_multicast and not address.is_reserved
        except ValueError:
            return False
    return bool(re.fullmatch(
        r'(?:[a-z0-9-]+\.)+(?!(?:local|lan|internal|localhost|invalid|test|onion)\b)[a-z]{2,}', host))


def public_magnet_parameters(magnet, *, from_feed=False):
    """Unknown extensions may carry a private tracker or a second locator."""
    from .torrent_trackers import public_trackers
    parts = urlsplit(magnet)
    if (not magnet.startswith('magnet:?') or len(magnet) > 16384 or parts.fragment
            or re.search(r'[\x00-\x20\x7f#]', magnet)):
        return None
    fields = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=128)
    if not any(k == 'xt' and v.lower().startswith('urn:btih:') for k, v in fields):
        return None
    for key, value in fields:
        key = key.lower()
        if re.search(r'[\x00-\x1f\x7f]', value):
            return None
        if key == 'xt' and re.fullmatch(r'urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})',value, re.I):
            continue
        if key in ('dn', 'kt') and len(value) <= 1024:
            continue
        if key == 'xl' and re.fullmatch('[1-9][0-9]{0,18}', value) and int(value) < 2**63:
            continue
        if key == 'so' and re.fullmatch('[0-9]{1,4}', value) and int(value) < 4096:
            continue
        if key == 'tr' and (public_tracker(value) if from_feed else public_trackers((value,))):
            continue
        return None
    return fields


def public_magnet_fields(magnet, *, from_feed=False):
    return public_magnet_parameters(magnet, from_feed=from_feed) is not None
