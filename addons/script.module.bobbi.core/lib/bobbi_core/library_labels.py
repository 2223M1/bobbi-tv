"""Display-only catalogue membership. A filter ID is never a playback locator."""
import hashlib
import json
import re
import unicodedata


def visible_name(value):
    if not isinstance(value, str) or not 0 < len(value) <= 120:
        return ''
    text = value.strip()
    if (not text or any(unicodedata.category(c).startswith('C') for c in text)
            or re.search(r'://|[/\\@?#=\[\]$]|(?:www\.|magnet:)|[a-z0-9_-]{32,}', text, re.I)):
        return ''
    return ' '.join(text.split())


def ref(scope, origin):
    return hashlib.sha256((scope + '\0' + origin).encode('utf8')).hexdigest()[:32]


def public_name(item):
    name = visible_name(item.get('name'))
    code = item.get('shareCode', '')
    code = str(code).casefold()
    return name if name and name.casefold() != code and not (len(code) >= 6 and code in name.casefold()) else ''


_REMARK_FACT = re.compile(
    r'(?<![a-z0-9.])(?:[1-9]\d{0,3}\s*(?:个文件|files?)|[1-9]\d{0,3}(?:\.\d{1,2})?\s*(?:[MGT]B|Mbps)|'
    r'4K|2160p|1080p|720p|WEB[- ]DL|Blu[- ]?Ray|REMUX|Dolby Vision|HDR10\+?|DDP[257]\.1)(?![a-z0-9])', re.I)


def release_note(text):
    """Project technical tokens only. A provider remark describes its listing, not measured playback."""
    if not isinstance(text, str) or len(text)>256 or re.search(r'://|magnet:|www\.|[/\\@?#=]|[\x00-\x1f]', text, re.I):
        return ''
    return ' '.join(dict.fromkeys(' '.join(m[0].strip().split()) for m in _REMARK_FACT.finditer(text)))[:120]


def public_facts(item):
    """Only display fields explicitly returned for a public library."""
    if item.get('isPublic', True) is not True:
        return {}
    out = {}
    for key in ('itemCount', 'item_count', 'movieCount'):
        count = item.get(key)
        if type(count) is int and 0 <= count <= 100000000:
            out['itemCount'] = count
            break
    mode = item.get('shareType', item.get('share_type'))
    if type(mode) is int and mode in (1, 2):
        out['shareType'] = mode
    creator = public_name(dict(name=item.get('creatorName') or item.get('creator_name'), shareCode=item.get('shareCode', '')))
    if creator:
        out['creatorName'] = creator
    return out


def _alias_map(cache):
    row = cache.db.execute("SELECT value FROM maintenance WHERE key='display-names-v1'").fetchone()
    try:
        names = json.loads(row[0]) if row else {}
        return {key: visible_name(name) for key, name in names.items()
                if re.fullmatch('[0-9a-f]{32}', key) and visible_name(name)}
    except (AttributeError, ValueError, TypeError):
        return {}


def directory(cache):
    """Read one bounded directory per search; the DB already belongs to the captured service."""
    if hasattr(cache, '_library_directory'):
        return cache._library_directory
    scope = 'sharelib:' + cache.root.name
    result = {}
    aliases = _alias_map(cache)
    row = cache.db.execute("SELECT value FROM maintenance WHERE key='directory'").fetchone()
    try:
        entries = json.loads(row[0])['items'] if row else []
        for item in entries[:1000]:
            if isinstance(item, dict) and item.get('isPublic', True) is True and isinstance(item.get('shareCode'), str):
                origin = 'shared:' + item['shareCode']
                alias = aliases.get(ref(scope, origin))
                result[origin] = public_name(dict(item, name=alias)) or public_name(item)
    except (ValueError, KeyError, TypeError, AttributeError):
        result = {}
    # Compute once, even for a search returning many files from one library.
    labels = _numbered({ref(scope, key): name or '未命名共享库' for key, name in result.items()})
    cache._library_directory = (scope, result, labels)
    return cache._library_directory


def display_headings(names):
    """Disambiguate missing or duplicate headings without showing tracking IDs."""
    labels = {}
    for key, name in names.items():
        suffix = key[:8].upper()
        placeholder = re.fullmatch(r'(补充共享库|腾讯文档源库) ' + suffix + r'（未返回名称）', name)
        if placeholder:
            name = '未命名共享库'
        elif name.endswith(' · ' + suffix):
            name = name.removesuffix(' · ' + suffix)
        labels[key] = name
    return _numbered(labels)


def _numbered(labels):
    grouped = {}
    for key in sorted(labels):
        grouped.setdefault(labels[key].casefold(), []).append(key)
    result = {}
    for keys in grouped.values():
        for i, key in enumerate(keys, 1):
            label = labels[key]
            if len(keys) > 1 or label == '未命名共享库':
                label += ' · ' + str(i)
            result[key] = label
    return result


def memberships(origins, lookup):
    scope, _, labels = lookup
    result = {}
    for origin in origins:
        if origin.startswith('main:'):
            origin, name = 'main', '自选服务主库'
        elif origin.startswith('shared:'):
            name = labels.get(ref(scope, origin), '未命名共享库')
        else:
            continue
        key = ref(scope, origin)
        result[key] = name
    return dict(sorted(result.items(), key=lambda item: (item[1].casefold(), item[0])))


# A configured Torznab endpoint identifies an indexer, never a release group.
PUBLIC_STATIONS = {'nyaasi': 'Nyaa.si', 'knaben': 'Knaben', 'mikan': 'Mikan',
                   'dmhy': '动漫花园', 'bangumi-moe': 'Bangumi Moe',
                   'bangumimoe': 'Bangumi Moe', 'tokyotosho': 'Tokyo Toshokan'}


def bt_station(identifier, feed_id='', feed_name=''):
    safe = visible_name(feed_name)
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', identifier or ''):
        identifier = feed_id if re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', feed_id or '') else ''
    if identifier == 'all':
        identifier = feed_id if feed_id != 'all' else ''
    if not identifier or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', identifier):
        return {}
    label = PUBLIC_STATIONS.get(identifier.casefold()) or (safe if identifier == feed_id else '')
    return {ref('jackett', identifier.casefold()): label} if label else {}


def merge_stations(retained, source):
    sites = getattr(source, 'sourceStations', None)
    if not sites or getattr(retained, 'type', '') != 'Torrent' or source.type != 'Torrent':
        return False
    before = getattr(retained, 'sourceStations', {}) or {}
    merged = dict(sorted({**sites, **before}.items())[:32])
    if before == merged:
        return False
    retained.sourceStations = merged
    return True
