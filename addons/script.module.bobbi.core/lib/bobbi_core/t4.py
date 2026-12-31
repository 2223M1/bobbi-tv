"""TVBox configuration and directory contract. Subscriptions are data, never executable."""
import base64
from dataclasses import dataclass, field
import hashlib
import json
import re
import zlib
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from uuid import uuid4

from .source_endpoint import endpoint as source_endpoint, media_endpoint
from . import tvbox_spider
from .library_contract import LibraryError, MAX_CATALOG_BYTES, Source, _json, _text, direct_url

MAX_SITES = 128
MAX_ROWS = 512
OPS = {'filter', 'ac', 't', 'pg', 'ext', 'ids', 'wd', 'quick', 'play', 'flag', 'extend'}
ALLOWED_HEADERS = {
    'user-agent': 'User-Agent',
    'referer': 'Referer',
    'accept': 'Accept',
    'accept-language': 'Accept-Language',
}
UNSUPPORTED_TOP_FIELDS = (
    'spider',
    'lives',
    'parses',
    'rules',
    'ijk',
    'ads',
    'doh',
    'hosts',
    'flags',
    'wallpaper',
    'logo',
)
_SENSITIVE_HEADER_VALUE_RE = re.compile(
    r'(?i)(?:'
    r'\b(?:bearer|basic|digest)\s+[A-Za-z0-9._~+/=-]{4,}'
    r'|(?:cookie|set-cookie|authorization|x-emby-token|x-plex-token|x-api-key)\s*[:=]'
    r'|(?:[?&;#]|^)(?:token|access_token|auth|api_?key|secret|password|passwd|pwd|sign|signature|session|sid|jwt)='
    r')'
)


def _png_subscription(raw):
    """Read a single TVBox Base64 trailer after IEND. Never decode the image."""
    offset = 8
    for _ in range(4096):
        size = int.from_bytes(raw[offset:offset+4], 'big')
        kind = raw[offset+4:offset+8]
        end = offset + 12 + size
        if (end > len(raw) or offset == 8 and (kind != b'IHDR' or size != 13)
                or zlib.crc32(raw[offset+4:end-4]) != int.from_bytes(raw[end-4:end], 'big')):
            break
        offset = end
        if kind == b'IEND':
            if size or not re.fullmatch(rb'[A-Za-z0-9]{8}\*\*', raw[end:end+10]):
                break
            try:
                return base64.b64decode(raw[end+10:].strip(), validate=True)
            except ValueError:
                break
    raise LibraryError('INVALID_DOCUMENT')


def _annotated_config(raw):
    """Subscription-only comments, trailing commas and literal line breaks in strings."""
    buf = bytearray(raw)
    out, start = bytearray(), 0
    index, last, before, quoted = 0, -1, 0, False
    while index < len(buf):
        ch = buf[index]
        if quoted:
            if ch == 92:  # escaped byte
                index += 1
            elif ch == 34:
                quoted, last = False, index
            elif ch in (9, 10, 13):
                # Preserve the control character in the parsed value so URL and
                # header validators can still reject it. Never join split URLs.
                out.extend(buf[start:index])
                out.extend({9: b'\\t', 10: b'\\n', 13: b'\\r'}[ch])
                start = index + 1
                if len(out) > MAX_CATALOG_BYTES:
                    raise LibraryError('T4_LIMIT')
        elif ch == 34:
            quoted = True
        elif ch == 47 and buf[index:index + 2] in (b'//', b'/*'):
            end = index + 2
            if buf[index + 1] == 47:
                while end < len(buf) and buf[end] not in b'\r\n':
                    end += 1
            else:
                close = buf.find(b'*/', end)
                if close < 0:
                    raise LibraryError('INVALID_DOCUMENT')
                end = close + 2
            buf[index:end] = b' ' * (end - index)
            index = end
            continue
        elif ch not in b' \r\n\t':
            if ch in b']}' and last >= 0 and buf[last] == 44 and before not in b'[{,':
                buf[last] = 32
            before, last = (buf[last] if last >= 0 else 0), index
        index += 1
    if not start:
        return _json(bytes(buf))
    out.extend(buf[start:])
    if len(out) > MAX_CATALOG_BYTES:
        raise LibraryError('T4_LIMIT')
    return _json(bytes(out))


def document(raw, *, config=False):
    if not isinstance(raw, bytes) or len(raw) > MAX_CATALOG_BYTES:
        raise LibraryError('T4_LIMIT')
    if config and raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raw = _png_subscription(raw)
    try:
        value = _json(raw)
    except LibraryError:
        if not config:
            raise
        value = _annotated_config(raw)
    if config and isinstance(value, list) and value and all(
            isinstance(row, dict) and {'key', 'type', 'api'} <= row.keys() for row in value):
        value = {'sites': value}
    stack, count = [(value, 0)], 0
    while stack:
        obj, depth = stack.pop()
        count += 1
        if depth > 32 or count > 100000:
            raise LibraryError('T4_LIMIT')
        if isinstance(obj, (dict, list)):
            stack.extend((child, depth + 1) for child in (obj.values() if isinstance(obj, dict) else obj))
        elif isinstance(obj, float) and not (-float('inf') < obj < float('inf')):
            raise LibraryError('INVALID_DOCUMENT')
    if not isinstance(value, dict):
        raise LibraryError('INVALID_DOCUMENT')
    return value


def endpoint(url):
    return source_endpoint(url, 'T4_URL')


def subscription_url(value):
    """Return a validated URL and whether the user must approve switching to TLS."""
    try:
        value = _text(value, 8192).strip()
        u = urlsplit(value)
        if (not u.hostname or '@' in u.netloc or u.netloc.endswith(':')
                or re.search(r'[\s\\|#]', value)):
            raise ValueError()
        if not u.hostname.isascii():
            host = u.hostname.encode('idna').decode('ascii')
            if not re.fullmatch(r'[a-zA-Z0-9.-]+', host):
                raise ValueError()
            port = '' if u.port is None else ':' + str(u.port)
            value = u._replace(netloc=host + port).geturl()
            u = urlsplit(value)
        try:
            return endpoint(value), False
        except LibraryError:
            if u.scheme != 'http' or u.port not in (None, 80):
                raise
            host = u.netloc[:-3] if u.netloc.endswith(':80') else u.netloc
            return endpoint(u._replace(scheme='https', netloc=host).geturl()), True
    except (UnicodeError, ValueError):
        raise LibraryError('T4_URL') from None


def image_url(value, base=''):
    """Kodi may cache artwork URLs. Only pass public image parameters, never signed links."""
    if not isinstance(value, str) or not value.strip():
        return ''
    try:
        value = _text(value.strip(), 8192)
        if base and value.startswith('/'):
            value = urljoin(base, value)
        url = endpoint(value)
        parts = urlsplit(url)
        path = unquote(parts.path)
        if (not path or any(c in path for c in ('|', '?', '#', '\\', '\r', '\n'))
                or _SENSITIVE_HEADER_VALUE_RE.search(path)):
            return ''
        if parts.query and not all(re.fullmatch(
                r'(?:(?:w|h|width|height|quality|q|v)=[0-9]{1,12}|(?:format|fit)=[a-zA-Z]{1,12})', arg)
                for arg in parts.query.split('&')):
            return ''
        return url
    except ValueError:
        return ''


def card_art(row, base=''):
    """Keep the portrait and wide images separate, with a native thumbnail fallback."""
    poster = image_url(row.get('vod_pic'), base)
    wide = image_url(row.get('vod_pic_slide'), base) or image_url(row.get('landscape'), base)
    thumb = image_url(row.get('vod_pic_thumb'), base) or image_url(row.get('thumb'), base)
    return {k: v for k, v in (('poster', poster), ('landscape', wide), ('thumb', thumb or wide or poster)) if v}


def _episode_images(row, lines, base):
    """Optional vod_play_pic groups must align exactly with the provider's lines and episodes."""
    raw = row.get('vod_play_pic')
    if not isinstance(raw, str) or not raw:
        return {}
    groups = raw.split('$$$', len(lines))
    if len(groups) != len(lines):
        return {}
    images = {}
    for (name, episodes), group in zip(lines, groups):
        pics = group.split('#', len(episodes))
        if len(pics) == len(episodes):
            images[name] = [image_url(pic.removeprefix(label + '$'), base)
                            for pic, (label, _) in zip(pics, episodes)]
    return images


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def identifier(value):
    # XML/JSON sites commonly encode category or item keys as integer IDs.
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return str(value)
    return _text(value, 4096)


def validate_headers(raw_headers, *, allowed_hosts=()):
    """Validate API or media request headers by both field name allowlist and value safety."""
    if raw_headers is None or raw_headers == '' or raw_headers == {}:
        return {}
    headers = raw_headers
    if isinstance(headers, str):
        try:
            headers = document(headers.encode('utf-8'))
        except LibraryError as exc:
            raise LibraryError('T4_HEADERS') from exc
    if not isinstance(headers, dict) or len(headers) > 8:
        raise LibraryError('T4_HEADERS')
    cleaned = {}
    for key, val in headers.items():
        if not isinstance(key, str):
            raise LibraryError('T4_HEADERS')
        canonical = ALLOWED_HEADERS.get(key.strip().lower())
        if not canonical or canonical in cleaned or not isinstance(val, str) or not val.isascii():
            raise LibraryError('T4_HEADERS')
        try:
            _text(val, 1024)
        except LibraryError:
            raise LibraryError('T4_HEADERS') from None
        if _SENSITIVE_HEADER_VALUE_RE.search(val):
            raise LibraryError('T4_HEADERS')
        if canonical == 'Referer':
            try:
                origin = urlsplit(endpoint(val))
            except LibraryError:
                raise LibraryError('T4_HEADERS') from None
            if origin.query or origin.fragment or origin.path not in ('', '/'):
                raise LibraryError('T4_HEADERS')
            if allowed_hosts and origin.netloc not in allowed_hosts:
                raise LibraryError('T4_HEADERS')
        cleaned[canonical] = val
    return cleaned


LOCAL_PREFIX = 'bobbi-runtime://installed/'


def _site(key, name, api, extend, searchable, headers=None, protocol='t4'):
    _text(key, 128)
    _text(name, 120)
    if protocol == 'localspider':
        if (extend != '' or headers is not None or type(searchable) is not bool or not isinstance(api, str)
                or not re.fullmatch(re.escape(LOCAL_PREFIX) + '[0-9a-f]{64}', api)):
            raise LibraryError('INVALID_SOURCE')
        return dict(key=key, name=name, api=api, extend='', searchable=searchable, protocol=protocol)
    api = endpoint(api)
    parts = urlsplit(api)
    if protocol not in ('t4', 'alist', 'app', 'cms0', 'cms1', 't3bridge', 'xbpq', 'spider'):
        raise LibraryError('INVALID_SOURCE')
    if protocol == 'alist':
        from .tvbox_alist import directory
        if parts.query or directory(extend) != extend or api.endswith('/'):
            raise LibraryError('INVALID_SOURCE')
    elif protocol == 'app':
        from .tvbox_app import supports
        if not supports(api) or extend:
            raise LibraryError('INVALID_SOURCE')
    elif protocol == 'xbpq':
        from .tvbox_xbpq import validate
        if not validate(api, extend) and searchable:
            raise LibraryError('INVALID_SOURCE')
    elif protocol == 'spider':
        tvbox_spider.validate(api, key)
        if extend or headers:
            raise LibraryError('INVALID_SOURCE')
    elif protocol != 't4' and extend:
        raise LibraryError('INVALID_SOURCE')
    reserved = OPS | {'site'} if protocol == 't3bridge' else OPS
    if protocol in ('cms0', 'cms1'):
        reserved = OPS - {'ac'}
    try:
        if any(k.lower() in reserved for k, _ in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=128)):
            raise ValueError()
    except ValueError:
        raise LibraryError('T4_URL') from None
    _text(extend, 16384 if protocol == 'xbpq' else 8192, True)
    if type(searchable) is not bool:
        raise LibraryError('INVALID_DOCUMENT')
    cleaned_headers = validate_headers(headers, allowed_hosts=(parts.netloc,))
    out = dict(key=key, name=name, api=api, extend=extend, searchable=searchable)
    if cleaned_headers:
        out['headers'] = cleaned_headers
    if protocol != 't4':
        out['protocol'] = protocol
    return out


@dataclass
class Preview:
    sites: list = field(repr=False)
    unsupported: int = 0
    invalid: int = 0
    unsupported_headers: int = 0
    header_rejected_keys: list = field(default_factory=list, repr=False)
    title: str = field(default='', repr=False)
    # Keyboard suggestion only. Never a saved site, diagnosis field or network probe.
    alist_https_hint: str = field(default='', repr=False, compare=False)

    def source(self, location, previous=None):
        if not self.sites:
            if self.unsupported_headers > 0 and self.unsupported == 0 and self.invalid == 0:
                raise LibraryError('T4_HEADERS')
            raise LibraryError('T4_NO_SITES')
        return Source(previous.id if previous else uuid4().hex,
                      previous.name if previous else self.title or self.sites[0]['name'],
                      't4', location=location, metadata={'sites': self.sites})


def _extract_site_header_field(row):
    if 'header' in row and 'headers' in row:
        raise LibraryError('T4_HEADERS')
    return row.get('header', row.get('headers'))


def _spider(row, api, jar, base):
    # The diagnosis can be displayed by the phone. Don't return any scripts,
    # extension values, URL paths, query strings or credentials.
    kind = ('csp_jar' if api.startswith('csp_') else 'remote_js' if '.js' in api.lower()
            or 'drpy' in api.lower() else 'python' if '.py' in api.lower() else 'custom_spider')
    value = str(row.get('jar') or jar or '').split(';', 1)[0].strip()
    hint = (row['key'] + ' ' + api).lower()
    native = next((h for h in ('alist', 'webdav', 'emby') if h in hint), None)
    if 'xiaoya' in hint or 'openlist' in hint:
        native = 'alist'
    return dict(key=row['key'], name=row.get('name') or row['key'], spider_kind=kind,
                has_site_jar=bool(row.get('jar')), relative_jar_missing_base=bool(value and '://' not in value and not base),
                searchable=row.get('searchable', 1) not in (0, '0'), native_hint=native)


def _base_url(value, base, diag):
    url = _text(value, 8192).strip()
    if not base and not urlsplit(url).scheme and not url.startswith('csp_'):
        diag['missing_base_count'] += 1
    if url.lower().startswith('csp_') or urlsplit(url).path.lower().endswith(('.js', '.py', '.jar', '.dex')):
        raise LibraryError('T4_URL')
    return endpoint(urljoin(base, url) if base else url)


def _alist_entries(ext):
    if isinstance(ext, str):
        text = ext.strip()
        if text.startswith(('[', '{', '/*', '//')):
            # Some exporters wrap the same annotated drive list in a JSON string.
            try:
                ext = _annotated_config(text.encode('utf-8'))
            except LibraryError:
                if text.startswith('/'):
                    return ()  # e.g. a protocol-relative external rule, still eligible for a bridge
                raise
        elif text.startswith(('https://', 'http://')) and not urlsplit(text).path.lower().endswith(('.json', '.txt', '.js', '.py')):
            ext = {'server': text}
    if isinstance(ext, dict):
        ext = [ext] if 'server' in ext else ext.get('drives')
    if not isinstance(ext, list) or len(ext) > MAX_SITES + 1:
        return ()
    return [v for v in ext if isinstance(v, dict) and v.get('type') != 'global' and v.get('server')]


def _alist_https_hint(server):
    """Only suggest an origin. Never echo private paths or infer another host."""
    match = re.fullmatch(r'http://([a-z0-9.-]+)(?::([0-9]{1,5}))?', server, re.ASCII | re.I)
    if not match:
        return ''
    host, port = match.groups()
    try:
        return endpoint('https://' + host.lower() + (':' + port if port and port != '80' else ''))
    except LibraryError:
        return ''


def _alist_sites(ext, common, base, diag, replacements):
    from .tvbox_alist import directory
    entries = _alist_entries(ext)
    result = []
    for entry in entries:
        try:
            server = _text(entry['server'], 8192).strip()
            if any(entry.get(k) for k in ('username', 'password', 'token', 'authorization', 'headers', 'header')):
                raise LibraryError('T4_HEADERS')
            root = directory(entry.get('startPage') or entry.get('path') or '/')
            label = _text(entry.get('name') or common['name'], 120)
            if '://' in label or _SENSITIVE_HEADER_VALUE_RE.search(label):
                label = common['name'][:110] + ' · ' + str(len(result) + 1)
            try:
                api = _base_url(server, base, diag)
            except LibraryError:
                parsed = urlsplit(server)
                if not (parsed.scheme == 'http' and parsed.hostname and not parsed.username and
                        not parsed.password and not parsed.query and not parsed.fragment):
                    raise
                replacements.setdefault(server.rstrip('/'), []).append(label)
                if not diag.get('_alist_url'):
                    continue
                api = diag['_alist_url']
            api = api.rstrip('/')
            key = common['key']
            if len(entries) > 1:
                # Site identity follows the configured root, never the display order.
                key = 'alist:' + hashlib.sha256(compact([key, api, root, label]).encode()).hexdigest()
            result.append(_site(key, label, api, root, common['searchable'] and
                                entry.get('search', True) not in (False, '0'), common['headers'], 'alist'))
        except (ValueError, UnicodeError):
            diag['invalid_alist_entries'] += 1
    return result


def _native_spider(api, ext, common, base, diag, replacements):
    impl = api.lower()
    if impl in ('csp_alistsh', 'csp_alist', 'csp_openlist', 'csp_xiaoya'):
        return _alist_sites(ext, common, base, diag, replacements)
    if impl == 'csp_xbpq':
        from .tvbox_xbpq import config
        rule = config(ext, base)
        if rule is None and not base and config(ext, 'https://base.invalid/') is not None:
            # Only ask for a base URL if it would actually complete these rules.
            diag['missing_base_count'] += 1
        if rule is not None:
            url, text, searchable = rule
            attrs = dict(common, searchable=common['searchable'] and searchable)
            return [_site(**attrs, api=url, extend=text, protocol='xbpq')]
        return []
    if impl in ('csp_appys', 'csp_appysv2', 'csp_maccms', 'csp_cms'):
        from .tvbox_app import supports
        if isinstance(ext, dict) and len(ext) == 1:
            ext = ext.get('url') or ext.get('api')
        if not isinstance(ext, str):
            return []
        try:
            url = _base_url(ext, base, diag)
        except ValueError:
            return []
        path = urlsplit(url).path.lower().rstrip('/')
        if path.endswith(('/provide/vod', '/provide/vod/at/xml', '/provide/vod/at/json')):
            xml = path.endswith('/at/xml') or ('at', 'xml') in parse_qsl(urlsplit(url).query, max_num_fields=128)
            return [_site(**common, api=url, extend='', protocol='cms0' if xml else 'cms1')]
        if impl in ('csp_appys', 'csp_appysv2') and supports(url):
            return [_site(**common, api=url, extend='', protocol='app')]
    return []


def _empty_diagnosis():
    return dict(ok=False, can_save=False, can_save_t4=False, missing_base_count=0,
                collection_count=0,
                alist_needs_server=0, invalid_alist_entries=0, alist_names=[],
                counts=dict(type4=0, type3=0, unsupported_type=0, unsupported_headers=0, invalid=0, lives=0),
                type4_sites=[], importable_sites=[], type3_spiders=[], pending_spiders=[],
                unsupported_type_sites=[], unsupported_header_sites=[], lives_subscriptions=[],
                unsupported_top_fields=[])


def _bridge_site_keys(values, limit=MAX_SITES):
    if not isinstance(values, list) or len(values) > limit:
        raise LibraryError('T4_CONFIG')
    keys = {_text(key, 128) for key in values}
    if len(keys) != len(values):
        raise LibraryError('T4_DUPLICATE')
    return sorted(keys)


def bridge_keys(address, fetch):
    site = _site('list', 'list', address, '', False, protocol='t3bridge')
    if tvbox_spider.directory(address):
        return tvbox_spider.inventory(fetch(address))
    u = urlsplit(site['api'])
    if any(k.lower() == 'bobbi' for k, _ in parse_qsl(u.query, keep_blank_values=True)):
        raise LibraryError('T4_URL')
    url = urlunsplit((u.scheme, u.netloc, u.path, (u.query + '&' if u.query else '') + 'bobbi=sites', ''))
    data = document(fetch(url))
    if 'urls' in data or isinstance(data.get('sites'), list) and any(isinstance(s, dict) for s in data['sites']):
        raise LibraryError('T4_BRIDGE_SUBSCRIPTION')
    return _bridge_site_keys(data.get('sites'))


def collection(raw, location=''):
    """A TVBox depot is a menu, never an instruction to fetch all its subscriptions."""
    data = document(raw, config=True)
    links = data.get('urls')
    if 'sites' in data or not isinstance(links, list) or not 1 <= len(links) <= MAX_SITES:
        raise LibraryError('T4_CONFIG')
    options = []
    for entry in links:
        if not isinstance(entry, dict):
            continue
        try:
            url = _base_url(entry.get('url'), location, {'missing_base_count': 0})
            name = _text(entry.get('name') or urlsplit(url).hostname, 120)
        except ValueError:
            continue
        if '://' in name or _SENSITIVE_HEADER_VALUE_RE.search(name):
            name = urlsplit(url).hostname
        options.append((name, url))
    return options


def _parse(raw, base, bridge_url, alist_url, diag, bridge_keys, local):
    base = endpoint(base.strip()) if base else ''
    bridge = endpoint(bridge_url.strip()) if bridge_url else ''
    host_bridge = tvbox_spider.directory(bridge)
    limit = tvbox_spider.MAX_HOST_KEYS if host_bridge else MAX_SITES
    registered = set(_bridge_site_keys(bridge_keys, limit)) if bridge else ()
    if alist_url:
        diag['_alist_url'] = endpoint(alist_url.strip())
    data = document(raw, config=True)
    diag['unsupported_top_fields'] = sorted(k for k in UNSUPPORTED_TOP_FIELDS if data.get(k))
    lives = data.get('lives')
    if isinstance(lives, list):
        for idx, entry in enumerate(lives[:128]):
            if not isinstance(entry, dict):
                continue
            scheme = str(entry.get('url') or '').strip().partition(':')[0].lower()
            diag['lives_subscriptions'].append(dict(index=idx,
                name=str(entry.get('name') or f'live_{idx + 1}')[:80],
                live_type=entry.get('type') if type(entry.get('type')) is int else None,
                scheme=scheme if scheme in ('http', 'https') else 'unsupported',
                has_epg=bool(entry.get('epg')), has_custom_ua=bool(entry.get('ua') or entry.get('header'))))
    rows = data.get('sites')
    if 'sites' not in data and data.get('urls'):
        entries = collection(raw, base)
        diag['collection_count'] = len(entries)
        if not base:
            diag['missing_base_count'] = sum(1 for row in data['urls'] if isinstance(row, dict)
                and isinstance(row.get('url'), str) and row['url'].strip()
                and not re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', row['url'].strip()))
        if entries or diag['missing_base_count']:
            return Preview([])
        raise LibraryError('T4_CONFIG')
    if rows is None and {'key', 'api', 'type'} <= data.keys():
        rows = [data]
    if 'sites' not in data and rows is None and diag['lives_subscriptions']:
        rows = []
    if not isinstance(rows, list) or len(rows) > MAX_SITES:
        raise LibraryError('T4_CONFIG')
    diag['live_only'] = not rows and bool(diag['lives_subscriptions'])
    result, seen, keys, replacements = Preview([]), set(), set(), {}
    hosted = tvbox_spider.directory(base) and any(
        isinstance(r, dict) and ('hasJar' in r or 'builtin' in r) for r in rows)
    aliases = tvbox_spider.aliases(rows) if host_bridge else {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('key'), str) or not row['key'].strip():
            result.invalid += 1
            continue
        key = row['key'].strip()
        if key in seen:
            raise LibraryError('T4_DUPLICATE')
        seen.add(key)
        typ = row.get('type')
        try:
            name = _text(row.get('name') or key, 120)
            if '://' in name or _SENSITIVE_HEADER_VALUE_RE.search(name):
                name = 'TVBox · ' + str(len(seen))
            _text(key, 128)
            if type(typ) is not int or typ not in (0, 1, 3, 4):
                diag['unsupported_type_sites'].append(dict(key=key, name=name, site_type=typ if type(typ) is int else None))
                result.unsupported += 1
                continue
            common = dict(key=key, name=name, searchable=row.get('searchable', 1) not in (0, '0'),
                          headers=_extract_site_header_field(row))
            if hosted:
                # Host owns all initialization parameters, scripts and credentials.
                if not tvbox_spider.supported(row):
                    result.invalid += 1
                    continue
                row = dict(key=key, name=name, api='hosted')
            ext = row.get('ext', '')
            api = _text(row.get('api'), 8192).strip()
            if typ in (0, 1, 3):
                from .tvbox_cms import reject_parser
                reject_parser(row)
            if typ == 3:
                info = _spider(dict(row, name=name), api, data.get('spider'), base)
                diag['type3_spiders'].append(info)
                if hosted:
                    sites = [_site(key, name, tvbox_spider.site_url(base, key), '',
                                   common['searchable'], protocol='spider')]
                else:
                    sites = _native_spider(api, ext, common, base, diag, replacements)
                if not sites and local and key in local:
                    sites = [_site(key, name, LOCAL_PREFIX + local[key], '', common['searchable'],
                                   protocol='localspider')]
                if not sites:
                    match = key
                    if host_bridge and key not in registered:
                        candidate = tvbox_spider.alias(key)
                        if aliases[candidate] == 1:
                            match = candidate
                    if match not in registered:
                        diag['pending_spiders'].append(info)
                        result.unsupported += 1
                        continue
                    # No credentials or executable configuration cross this boundary.
                    if host_bridge:
                        sites = [_site(key, name, tvbox_spider.site_url(bridge, match), '',
                                       common['searchable'], protocol='spider')]
                    else:
                        sites = [_site(key, name, bridge, '', common['searchable'], protocol='t3bridge')]
            elif typ == 4:
                sites = [_site(**common, api=_base_url(api, base, diag),
                               extend=ext if isinstance(ext, str) else compact(ext))]
            else:
                url = _base_url(api, base, diag)
                u = urlsplit(url)
                if u.path.lower().rstrip('/').endswith('/at/xml') or ('at', 'xml') in parse_qsl(u.query, max_num_fields=128):
                    typ = 0
                sites = [_site(**common, api=url, extend='', protocol='cms' + str(typ))]
        except LibraryError as exc:
            if exc.code == 'T4_HEADERS':
                result.unsupported_headers += 1
                result.header_rejected_keys.append(key[:80])
                diag['unsupported_header_sites'].append(dict(key=key[:80], reason=exc.code))
            else:
                result.invalid += 1
            continue
        except (ValueError, UnicodeError):
            result.invalid += 1
            continue
        for site in sites:
            if site['key'] in keys:
                raise LibraryError('T4_DUPLICATE')
            if len(keys) >= MAX_SITES:
                raise LibraryError('T4_LIMIT')
            keys.add(site['key'])
            if not result.sites and site.get('protocol') == 'alist' and len(sites) > 1:
                result.title = name
            result.sites.append(site)
            diag['importable_sites'].append(dict(key=site['key'], name=site['name'],
                                                 protocol=site.get('protocol', 't4'), searchable=site['searchable']))
            if typ == 4:
                u = urlsplit(site['api'])
                diag['type4_sites'].append(dict(key=key, name=name, origin=f'{u.scheme}://{u.netloc}',
                                               searchable=site['searchable'], has_headers=bool(site.get('headers'))))
    if len(replacements) == 1 and not alist_url:
        server, names = next(iter(replacements.items()))
        diag.update(alist_needs_server=len(names), alist_names=names[:12])
        result.alist_https_hint = _alist_https_hint(server)
    elif len(replacements) > 1 and alist_url:
        raise LibraryError('T4_CONFIG')
    return result


def preview(raw, location='', *, bridge_url='', alist_url='', bridge_keys=None, local=None):
    return _parse(raw, location, bridge_url, alist_url, _empty_diagnosis(), bridge_keys, local)


def diagnose_config(raw: bytes, base_url: str = '', *, bridge_url='', alist_url='', bridge_keys=None, local=None) -> dict:
    """Use the same parser as the save path. Never fetch a site or run its code."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError('raw bytes required')
    diag = _empty_diagnosis()
    diag.update(sha256=hashlib.sha256(raw).hexdigest(), byte_length=len(raw))
    try:
        result = _parse(bytes(raw), base_url, bridge_url, alist_url, diag, bridge_keys, local)
    except LibraryError as exc:
        diag.update(error_code=exc.code, importable_sites=[], type4_sites=[], pending_spiders=[],
                    summary_zh={'T4_CONFIG': '缺少有效的站点列表或站点数量超过上限。',
                                'T4_DUPLICATE': '站点标识重复，请检查配置。',
                                'T4_LIMIT': '配置大小、层级或站点数量超过上限。',
                                'T4_URL': '请使用 HTTPS 或局域网地址。'}.get(exc.code, '请选择有效的 TVBox JSON 配置。'))
        return diag
    finally:
        diag.pop('_alist_url', None)
    counts = dict(type4=len(diag['type4_sites']), type3=len(diag['type3_spiders']),
                  unsupported_type=len(diag['unsupported_type_sites']),
                  unsupported_headers=result.unsupported_headers, invalid=result.invalid, lives=len(diag['lives_subscriptions']))
    code = 'T4_HEADERS' if result.unsupported_headers and not result.unsupported and not result.invalid else 'T4_NO_SITES'
    parts = [f'可导入 {len(result.sites)} 项']
    if diag['pending_spiders']:
        parts.append(f"需 T3 服务 {len(diag['pending_spiders'])} 项")
    if counts['lives']:
        parts.append(f"直播订阅 {counts['lives']} 项")
    if result.invalid or result.unsupported_headers or counts['unsupported_type']:
        parts.append(f"已跳过 {result.invalid + result.unsupported_headers + counts['unsupported_type']} 项")
    diag.update(ok=True, error_code=None if result.sites else code,
                counts=counts, can_save=bool(result.sites), can_save_t4=bool(counts['type4']), summary_zh=' · '.join(parts))
    return diag


def validate_saved(source):
    if source.location:
        endpoint(source.location)
    if (source.username or source.password or source.items or set(source.metadata) != {'sites'} or
            type(source.metadata['sites']) is not list or not 1 <= len(source.metadata['sites']) <= MAX_SITES):
        raise LibraryError('INVALID_SOURCE')
    seen = set()
    for s in source.metadata['sites']:
        if not isinstance(s, dict) or set(s) - {'protocol'} not in (
            {'key', 'name', 'api', 'extend', 'searchable'},
            {'key', 'name', 'api', 'extend', 'searchable', 'headers'},
        ):
            raise LibraryError('INVALID_SOURCE')
        if _site(**s) != s:
            raise LibraryError('INVALID_SOURCE')
        if s['key'] in seen:
            raise LibraryError('T4_DUPLICATE')
        seen.add(s['key'])


def _page(page):
    if type(page) is not int or not 1 <= page <= 10000:
        raise LibraryError('INVALID_VALUE')
    return page


class Client:
    def __init__(self, site, fetch):
        self.site, self.fetch = site, fetch

    def _call(self, **query):
        protocol = self.site.get('protocol', 't4')
        if protocol == 'localspider':
            return document(self.fetch(self.site['api'], {k: str(v) for k, v in query.items()}))
        if protocol == 'spider':
            return tvbox_spider.call(self.site, self.fetch, query)
        if protocol == 'xbpq':
            from . import tvbox_xbpq
            return tvbox_xbpq.call(self.site, self.fetch, query)
        if protocol in ('cms0', 'cms1'):
            from . import tvbox_cms
            return tvbox_cms.call(self.site, self.fetch, query)
        if protocol == 'app':
            from . import tvbox_app
            return tvbox_app.call(self.site, self.fetch, query)
        if protocol == 'alist':
            from . import tvbox_alist
            return tvbox_alist.call(self.site, self.fetch, query)
        if protocol == 't3bridge':
            query['site'] = self.site['key']
        elif protocol != 't4':
            raise LibraryError('INVALID_SOURCE')
        api = self.site['api']
        if self.site['extend']:
            query['extend'] = self.site['extend']
        u = urlsplit(api)
        # Preserve unrelated raw query octets: decoded/re-encoded signatures may expire.
        query = (u.query + '&' if u.query else '') + urlencode(query)
        return document(self.fetch(urlunsplit((u.scheme, u.netloc, u.path, query, ''))))

    def home(self):
        return self._call(filter='true')

    def category(self, category, page, filters=None):
        encoded = base64.urlsafe_b64encode(compact(filters or {}).encode('utf-8')).decode('ascii')
        return self._call(ac='detail', t=_text(category, 512), pg=_page(page), ext=encoded)

    def search(self, term, page):
        if not self.site['searchable']:
            raise LibraryError('T4_NO_SEARCH')
        return self._call(wd=_text(term, 512), quick='false', pg=_page(page))

    def detail_record(self, item_id):
        rows = self._call(ac='detail', ids=_text(item_id, 4096)).get('list')
        if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                or identifier(rows[0].get('vod_id')) != item_id):
            raise LibraryError('T4_CHANGED')
        row = rows[0]
        names = _text(row.get('vod_play_from'), 8192).split('$$$')
        groups = _text(row.get('vod_play_url'), 1024 * 1024).split('$$$')
        if len(names) != len(groups) or len(set(names)) != len(names) or len(names) > MAX_SITES:
            raise LibraryError('T4_LINES')
        lines = []
        for name, group in zip(names, groups):
            episodes, seen = [], set()
            for pair in group.split('#'):
                label, sep, ident = pair.partition('$')
                if not sep or ident in seen or len(episodes) >= 2000:
                    raise LibraryError('T4_LINES')
                seen.add(ident)
                episodes.append((_text(label, 240), _text(ident, 8192)))
            lines.append((_text(name, 120), episodes))
        art = card_art(row, self.site['api'])
        return dict(
            vod_id=item_id,
            title=_text(row.get('vod_name') or item_id, 240),
            poster=art.get('poster', ''),
            landscape=art.get('landscape', ''),
            thumb=art.get('thumb', ''),
            episode_thumbs=_episode_images(row, lines, self.site['api']),
            remarks=str(row.get('vod_remarks') or '').strip()[:120],
            year=str(row.get('vod_year') or '').strip()[:16],
            type_name=str(row.get('type_name') or '').strip()[:80],
            plot=str(row.get('vod_content') or '').strip()[:4096],
            lines=lines,
        )

    def detail(self, item_id):
        return self.detail_record(item_id)['lines']

    def play(self, line, episode):
        value = self._call(play=_text(episode, 8192), flag=_text(line, 120))
        if (type(value.get('parse')) not in (int, str) or value.get('parse') not in (0, '0') or
                value.get('jx', 0) not in (0, '0') or any(value.get(k) for k in ('audio', 'audioUrl', 'playUrl', 'proxy'))):
            raise LibraryError('T4_PLAY_UNSUPPORTED')
        url = direct_url(media_endpoint(value.get('url'), 'T4_URL'))
        if urlsplit(url).path.lower().endswith(('.m3u', '.mpd')):
            raise LibraryError('T4_PLAY_UNSUPPORTED')
        cleaned = validate_headers(
            value.get('header', {}),
            allowed_hosts=(urlsplit(self.site['api']).netloc, urlsplit(url).netloc),
        )
        return url, cleaned
