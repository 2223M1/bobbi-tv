"""Read the JSON APIs used by AppYs and AppYsV2 without loading Spider code."""
import base64
import re
from urllib.parse import urlencode, urlsplit

from . import t4, tvbox_cms
from .library_contract import LibraryError, _text


_BASE_PATH = re.compile(r'/(?:api\.php/app|xgapp\.php/v[123]|(?:[A-Za-z0-9]+_)?api\.php/v1\.vod)/?\Z')
_FACETS = {'class': '类型', 'area': '地区', 'lang': '语言', 'year': '年份'}
_LIMIT = 18


def supports(api):
    """Match known endpoint suffixes only. A name or script URL is not an API."""
    try:
        path = urlsplit(t4.endpoint(api)).path
    except ValueError:
        return False
    return '?' not in api and '#' not in api and bool(_BASE_PATH.search(path))


def _request(api, query):
    base = api.rstrip('/')
    vod = base.endswith('.vod')
    if 'filter' in query:
        url = base + ('/types' if vod else '/nav?token=')
    elif 'ids' in query:
        url = (base + '/detail?' + urlencode({'vod_id': query['ids']}) if vod
               else base + '/video_detail?' + urlencode({'id': query['ids']}))
    elif 'wd' in query:
        url = (base + '?' + urlencode({'wd': query['wd'], 'page': query['pg']}) if vod
               else base + '/search?' + urlencode({'text': query['wd'], 'pg': query['pg']}))
    else:
        # Client.category supplies a base64url JSON object. Never forward arbitrary
        # filter names, since they might override the selected category or page.
        try:
            raw = base64.b64decode(query['ext'], altchars=b'-_', validate=True)
        except (ValueError, TypeError):
            raise LibraryError('INVALID_VALUE') from None
        selected = t4.document(raw)
        facets = {k: _text(selected.get(k, ''), 256, True) for k in _FACETS}
        if vod:
            url = base + '?' + urlencode(dict(type=query['t'], **facets, by='', limit=_LIMIT, page=query['pg']))
        else:
            url = base + '/video?' + urlencode(dict(tid=query['t'], **facets, limit=_LIMIT, pg=query['pg']))
    return t4.endpoint(url)


def _home(rows):
    categories, filters = [], {}
    for row in rows:
        ident = _text(t4.identifier(row.get('type_id')), 512)
        categories.append(dict(type_id=ident, type_name=_text(row.get('type_name'), 240)))
        extension = row.get('type_extend')
        if not isinstance(extension, dict):
            continue
        for key, label in _FACETS.items():
            values = extension.get(key)
            if not isinstance(values, str) or not values.strip():
                continue
            choices = [{'n': '全部', 'v': ''}]
            for value in values.split(',', 127)[:127]:
                value = value.strip()
                if value:
                    choices.append({'n': _text(value, 256), 'v': value})
            filters.setdefault(ident, []).append(dict(key=key, name=label, value=choices))
    return {'class': categories, 'filters': filters}


def _number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch('[0-9]{1,18}', value):
        return int(value)
    return None


def _listing(api, rows, paging, page):
    for row in rows:
        tvbox_cms.normalize_poster(api, row)
    pages = _number(paging.get('pagecount', paging.get('totalpage')))
    total = _number(paging.get('total'))
    limit = _number(paging.get('limit')) or _LIMIT
    if pages is None:
        pages = (total + limit - 1) // limit if total is not None else page + int(len(rows) >= limit)
    result = dict(list=rows, page=page, pagecount=min(pages, 10000), limit=limit)
    if total is not None:
        result['total'] = total
    return result


def _detail(api, data):
    if not isinstance(data, dict):
        raise LibraryError('INVALID_DOCUMENT')
    tvbox_cms.reject_parser(data)
    row = data.get('vod_info', data)
    if not isinstance(row, dict):
        raise LibraryError('INVALID_DOCUMENT')
    providers = row.get('vod_url_with_player', row.get('vod_play_list'))
    if providers is not None:
        if not isinstance(providers, list) or not 1 <= len(providers) <= t4.MAX_SITES:
            raise LibraryError('T4_LINES')
        names, groups = [], []
        for provider in providers:
            if not isinstance(provider, dict) or not isinstance(provider.get('player_info', {}), dict):
                raise LibraryError('T4_LINES')
            player = provider.get('player_info', {})
            # Some responses mix direct lines with web parsers. Only expose
            # lines which can play independently of any parser or proxy.
            try:
                tvbox_cms.reject_parser(provider)
                tvbox_cms.reject_parser(player)
            except LibraryError:
                continue
            label = player.get('from') or player.get('show') or provider.get('code') or provider.get('name')
            name = _text(label, 120).strip()
            group = _text(provider.get('url'), 1024 * 1024)
            if '$$$' in name or '$$$' in group:
                raise LibraryError('T4_LINES')
            names.append(name)
            groups.append(group)
        if not groups:
            raise LibraryError('T4_PLAY_UNSUPPORTED')
        row.update(vod_play_from='$$$'.join(names), vod_play_url='$$$'.join(groups))
    tvbox_cms.normalize_lines(row)
    tvbox_cms.normalize_poster(api, row)
    if not row.get('type_name'):
        row['type_name'] = row.get('vod_class', '')
    return {'list': [row]}


def call(site, fetch, query):
    """Translate one validated t4.Client operation, using only its supplied transport."""
    if not supports(site['api']):
        raise LibraryError('T4_URL')
    # API operations are children of this directory, with or without a trailing slash.
    api = site['api'].rstrip('/') + '/'
    if 'play' in query:
        return tvbox_cms.play(dict(site, api=api), query['play'])
    response = t4.document(fetch(_request(api, query)))
    tvbox_cms.reject_parser(response)
    if response.get('code', 200) not in (0, '0', 1, '1', 200, '200'):
        raise LibraryError('INVALID_DOCUMENT')
    data = response.get('data', response)
    if 'ids' in query:
        return _detail(api, data)
    if 'list' in response:
        data = response
    rows = data.get('list') if isinstance(data, dict) else data
    if not isinstance(rows, list) or len(rows) > t4.MAX_ROWS or any(not isinstance(r, dict) for r in rows):
        raise LibraryError('INVALID_DOCUMENT')
    if 'filter' in query:
        return _home(rows)
    paging = {**response, **data} if isinstance(data, dict) else response
    return _listing(api, rows, paging, query['pg'])
