"""Tracker policy for public discovery and exact local BT delivery. No IO."""
from urllib.parse import quote, unquote_to_bytes


# Fixed UDP endpoints from Jackett/Jackett 303e6c4, MagnetUtil.cs
# (InfoHashToPublicMagnet). No remote list, redirects or HTTP credentials.
_PUBLIC = (
    'udp://tracker.opentrackr.org:1337/announce',
    'udp://open.demonii.com:1337/announce',
    'udp://open.stealth.si:80/announce',
    'udp://tracker.torrent.eu.org:451/announce',
    'udp://tracker.theoks.net:6969/announce',
    'udp://tracker.srv00.com:6969/announce',
    'udp://tracker.qu.ax:6969/announce',
    'udp://tracker.corpscorp.online:80/announce',
)
# Also recognize AnimeGarden's Moe endpoint and these MatriX.147 UDP defaults
# when already supplied by a public source.
_ALLOWED = frozenset(_PUBLIC + (
    'udp://tr.bangumi.moe:6969/announce',
    'udp://explodie.org:6969/announce',
    'udp://public.popcorn-tracker.org:6969/announce',
    'udp://opentor.org:2710',
))
_FIELDS = {url: '&tr=' + quote(url, safe='') for url in _ALLOWED}


def public_trackers(trackers):
    return all(tracker in _ALLOWED for tracker in trackers)


def public_magnet(info_hash, trackers):
    """For a known public feed only, never infer publicity from a BTIH or tr."""
    base = 'magnet:?xt=urn:btih:' + info_hash
    # Reject a mixed set as a whole. An unknown tracker could be private or
    # credentialed. Never reuse an arbitrary host, port, path or query.
    trackers = tuple(trackers)
    if not public_trackers(trackers):
        return base
    ordered = dict.fromkeys((*trackers, *_PUBLIC))
    return base + ''.join(_FIELDS[tracker] for tracker in list(ordered)[:8])


def delivery_magnet(magnet):
    """Keep the first spelling of each tr and every other selected field.

    A pasted magnet, a redirect, a cached BTIH or an indexer label cannot
    authorize additional trackers. Do not reserialize signed private URLs.
    """
    head, separator, query = magnet.partition('?')
    query, fragment, suffix = query.partition('#')
    seen, fields = set(), []
    for field in query.split('&'):
        name, _, raw = field.partition('=')
        if unquote_to_bytes(name) == b'tr':
            value = unquote_to_bytes(raw.replace('+', ' '))
            if value in seen:
                continue
            seen.add(value)
        fields.append(field)
    return head + separator + '&'.join(fields) + fragment + suffix
