"""AList v3 / OpenList guest folders. Reopen a file by path; never cache its stream URL."""
from urllib.parse import quote, unquote, urlencode, urljoin

from .library_contract import LibraryError, VIDEO_EXTENSIONS, _text
from .source_endpoint import endpoint

PAGE_SIZE = 100
MEDIA = tuple(VIDEO_EXTENSIONS) + ('.m3u8',)
LINE = 'AList'


def directory(path):
    _text(path, 512)
    if not path.startswith('/') or '\\' in path or '|' in path or any(
            part in ('.', '..') or '/' in part or '\\' in part or '\x00' in part
            for part in map(unquote, path.split('/'))):
        raise LibraryError('INVALID_VALUE')
    return '/' + '/'.join(p for p in path.split('/') if p)


def _inside(site, path):
    path = directory(path)
    if path != site['extend'] and not path.startswith(site['extend'].rstrip('/') + '/'):
        raise LibraryError('T4_CHANGED')
    return path


def _request(site, fetch, operation, **payload):
    from .t4 import document
    url = site['api'] + '/api/fs/' + operation
    result = document(fetch(url, payload))
    if result.get('code') in (401, 403, '401', '403'):
        raise LibraryError('T4_AUTH')
    if result.get('code') not in (200, '200') or not isinstance(result.get('data'), dict):
        raise LibraryError('T4_NETWORK')
    return result['data']


def _relative(site, path):
    return path[len(site['extend'].rstrip('/')):].strip('/')


def episode(path):
    # A path may contain a literal # or $, which delimit TVBox playlists.
    return 'fs:' + quote(path, safe='/')


def _listing(site, fetch, query):
    from .t4 import MAX_ROWS, image_url
    page = query.get('pg', 1)
    search = 'wd' in query
    base = _inside(site, query.get('t', site['extend']))
    args = dict(password='', page=page, per_page=PAGE_SIZE)
    if search:
        data = _request(site, fetch, 'search', parent=base, keywords=query['wd'], scope=0, **args)
    else:
        data = _request(site, fetch, 'list', path=base, refresh=False, **args)
    rows = data.get('content')
    if rows is None and data.get('total') == 0:
        rows = []
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise LibraryError('INVALID_DOCUMENT')
    total = data.get('total', len(rows))
    if type(total) is not int or total < 0:
        raise LibraryError('INVALID_DOCUMENT')
    folders, videos, seen = [], [], set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get('is_dir')) is not bool:
            raise LibraryError('INVALID_DOCUMENT')
        name = _text(row.get('name'), 240)
        if '/' in name or name in ('.', '..'):
            raise LibraryError('INVALID_DOCUMENT')
        parent = _inside(site, row.get('parent', base)) if search else base
        path = _inside(site, parent.rstrip('/') + '/' + name)
        if path in seen:
            continue
        seen.add(path)
        if row['is_dir']:
            entry = dict(type_id=path, type_name=name)
            folders.append(entry)
        elif name.lower().endswith(MEDIA):
            entry = dict(vod_id=path, vod_name=name, vod_remarks=_relative(site, parent) if search else '')
            videos.append(entry)
        else:
            continue
        thumb = image_url(row.get('thumb'), site['api'])
        if thumb:
            entry['thumb'] = thumb
    return {'class': folders, 'list': videos, 'page': page,
            'pagecount': max(page, (total + PAGE_SIZE - 1) // PAGE_SIZE)}


def _file(site, fetch, raw_id):
    path = _inside(site, raw_id)
    if path == site['extend'] or not path.lower().endswith(MEDIA):
        raise LibraryError('T4_CHANGED')
    data = _request(site, fetch, 'get', path=path, password='')
    if data.get('is_dir') is not False or data.get('name') != path.rsplit('/', 1)[-1]:
        raise LibraryError('T4_CHANGED')
    url = data.get('raw_url')
    if url:
        url = endpoint(urljoin(site['api'] + '/', _text(url, 8192)), 'T4_URL')
    else:
        sign = _text(data.get('sign') or '', 2048, True)
        url = site['api'] + '/d' + quote(path, safe='/') + ('?' + urlencode({'sign': sign}) if sign else '')
    return {'parse': 0, 'url': url}


def call(site, fetch, query):
    if 'play' in query:
        if query['flag'] != LINE or not query['play'].startswith('fs:'):
            raise LibraryError('T4_CHANGED')
        return _file(site, fetch, unquote(query['play'][3:]))
    if 'ids' in query:
        path = _inside(site, query['ids'])
        if path == site['extend'] or not path.lower().endswith(MEDIA):
            raise LibraryError('T4_CHANGED')
        return {'list': [dict(vod_id=path, vod_name=path.rsplit('/', 1)[-1],
                              vod_play_from=LINE, vod_play_url='1$' + episode(path))]}
    return _listing(site, fetch, query)
