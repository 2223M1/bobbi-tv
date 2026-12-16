"""Remote TVBox Spider host. Protocol only, no plugin loading or config writes."""
import base64
from collections import Counter
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from .library_contract import LibraryError, _text


MAX_HOST_KEYS = 4096


def directory(url):
    u = urlsplit(url)
    return not u.query and u.path.rstrip('/').endswith('/api/sites')


def alias(key):
    """Match the host's Java char-based key normalization (including surrogates)."""
    raw = key.encode('utf-16-be', 'surrogatepass')
    chars = (chr(int.from_bytes(raw[i:i+2], 'big')) for i in range(0, len(raw), 2))
    return ''.join(c if c.isalpha() or c.isdecimal() or c in '_.-' else '_' for c in chars)


def aliases(rows):
    return Counter(alias(r['key'].strip()) for r in rows if isinstance(r, dict)
                   and isinstance(r.get('key'), str) and len(r['key']) <= 128)


def _key(value):
    value = _text(value, 128)
    if (value != value.strip() or value in ('.', '..') or
            any(c in value for c in '/\\%?#') or not value.isprintable()):
        raise LibraryError('T4_CONFIG')
    return value


def site_url(address, key):
    from .t4 import endpoint
    u = urlsplit(endpoint(address))
    if not directory(address):
        raise LibraryError('T4_URL')
    path = u.path.rstrip('/')[:-len('sites')] + 'spider/' + quote(_key(key), safe='')
    return endpoint(urlunsplit((u.scheme, u.netloc, path, '', '')))


def supported(row):
    # A host may lazy-load a registered jar on first use. Don't trigger probe=1.
    return (type(row.get('type')) is int and row['type'] == 3 and not row.get('error') and not row.get('reason')
            and (row.get('builtin') is True or row.get('hasJar') is True))


def validate(api, key):
    u = urlsplit(api)
    _, segment, suffix = u.path.rpartition('/api/spider/')
    if not segment or u.query:
        raise LibraryError('INVALID_SOURCE')
    if suffix != quote(_key(alias(key)), safe='') and suffix != quote(_key(key), safe=''):
        raise LibraryError('INVALID_SOURCE')


def inventory(raw):
    from .t4 import document
    data = document(raw, config=True)
    rows = data.get('sites')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_HOST_KEYS:
        raise LibraryError('T4_CONFIG')
    keys = set()
    for row in rows:
        if not isinstance(row, dict) or not ('hasJar' in row or 'builtin' in row):
            raise LibraryError('T4_BRIDGE_SUBSCRIPTION')
        if supported(row):
            key = _key(row.get('key'))
            if key in keys:
                raise LibraryError('T4_DUPLICATE')
            keys.add(key)
    return sorted(keys)


def call(site, fetch, query):
    from .t4 import document

    def request(action, **args):
        url = site['api'] + '?' + urlencode(dict(do=action, **args))
        data = document(fetch(url))
        if data.get('error'):
            if data['error'] in ('site_not_registered', 'site_not_ready', 'spider_unavailable'):
                raise LibraryError('T4_SPIDER_UNAVAILABLE')
            raise LibraryError('T4_SPIDER_RESPONSE')
        return data

    if 't' in query:
        ext = base64.b64decode(query['ext'], altchars=b'-_', validate=True).decode('utf-8')
        return request('category', tid=query['t'], pg=query['pg'], filter=1, extend=ext)
    if 'ids' in query:
        return request('detail', ids=query['ids'])
    if 'wd' in query:
        return request('search', key=query['wd'], quick=0, pg=query['pg'])
    if 'play' in query:
        return request('player', flag=query['flag'], id=query['play'], vipFlags='')
    home = request('home', filter=1)
    if not home.get('list') and not home.get('class'):
        home['list'] = request('homeVideo').get('list', [])
    return home
