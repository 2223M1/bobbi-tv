"""A finite, literal subset of inline XBPQ. No script, regex or parser execution."""
from html import unescape
from urllib.parse import quote, urlsplit

from . import t4, tvbox_cms
from .library_contract import LibraryError, MAX_CATALOG_BYTES, _json, _text


_CARDS = {'二次截取', '数组', '标题', '链接', '图片', '副标题'}
_DETAILS = {'简介': 'vod_content', '影片类型': 'type_name', '影片年代': 'vod_year',
            '导演': 'vod_director', '主演': 'vod_actor', '影片地区': 'vod_area', '影片状态': 'vod_remarks'}
_LINES = {'线路二次截取', '线路数组', '线路标题', '播放二次截取', '播放数组', '列表二次截取',
          '播放列表', '播放标题', '播放链接'}
_MARKERS = _CARDS | {'搜索' + k for k in _CARDS} | _LINES | set(_DETAILS)
_FIELDS = _MARKERS | {'主页url', '分类', '分类值', '分类url', '搜索url', '搜索模式', '直接播放',
                       '编码', '免嗅', '站名', '数组二次截取'}


def _classes(rules):
    raw = rules['分类']
    if '分类值' in rules:
        names, ids = raw.split('&'), rules['分类值'].split('&')
        if len(names) != len(ids):
            raise LibraryError('INVALID_SOURCE')
        pairs = zip(names, ids)
    else:
        pairs = (part.split('$') for part in raw.split('#'))
    result = {}
    for name, key in pairs:
        if (key in result or len(result) >= t4.MAX_SITES or
                not all(c.isalnum() or c in '-_' for c in key)):
            raise LibraryError('INVALID_SOURCE')
        result[_text(key, 128)] = _text(name.strip(), 120)
    return result


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme + '://' + parts.netloc.lower()


def _page_url(api, base, value):
    url = tvbox_cms.address(base, value)
    if _origin(url) != api:
        raise LibraryError('T4_URL')
    return url


def _template(base, raw, variable):
    if (raw.count(variable) != 1 or raw.count('{catePg}') > 1 or
            any(s in raw for s in (';', '|', '[', ']', '#', '*', '\\'))):
        raise LibraryError('INVALID_SOURCE')
    rest = raw.replace(variable, '').replace('{catePg}', '')
    if '{' in rest or '}' in rest:
        raise LibraryError('INVALID_SOURCE')
    url = tvbox_cms.address(base, raw)
    if variable not in url or urlsplit(url).path.lower().endswith(('.py', '.js', '.jar')):
        raise LibraryError('INVALID_SOURCE')
    return _text(url, 4096)


def config(ext, base_url=''):
    """Return a complete, normalized site or None so unsupported rules can use the bridge."""
    try:
        if isinstance(ext, str):
            if len(ext) > 16384 or not ext.lstrip().startswith('{'):
                return None
            ext = t4.document(ext.encode('utf-8'))
        if not isinstance(ext, dict) or ext.keys() - _FIELDS:
            return None
        rules = {}
        for k, v in ext.items():
            if k in ('免嗅', '直接播放', '搜索模式') and type(v) is int:
                v = str(v)
            if v != '':
                rules[k] = _text(v, 4096)
        if '数组二次截取' in rules:
            if '二次截取' in rules:
                return None
            rules['二次截取'] = rules.pop('数组二次截取')
        if (not {'分类', '分类url', '数组', '标题', '链接'} <= rules.keys() or
                rules.get('编码', 'utf-8').lower() != 'utf-8' or
                rules.get('免嗅', '1') not in ('0', '1') or rules.get('直接播放', '0') not in ('0', '1') or
                rules.get('搜索模式', '1') != '1'):
            return None
        if rules.get('直接播放') == '1':
            if rules.keys() & (_LINES | set(_DETAILS)):
                return None
        elif not {'播放数组', '播放列表'} <= rules.keys():
            return None
        if ('线路标题' in rules or '线路二次截取' in rules) and '线路数组' not in rules:
            return None
        for field in rules.keys() & _MARKERS:
            marker = rules[field]
            left, sep, right = marker.partition('&&')
            if (not sep or not left or not right or len(marker) > 512 or
                    any(c in left + right for c in '*+|[]()\\#$&{}') or
                    any(s in marker.lower() for s in ('javascript:', '<script', 'regex:', 'js:'))):
                return None
        _classes(rules)
        home = rules.pop('主页url', '')
        root = tvbox_cms.address(base_url, home) if home else ''
        category = _template(root or base_url, rules['分类url'], '{cateId}')
        api = _origin(root or category)
        if _origin(category) != api:
            return None
        rules['分类url'] = category
        if '搜索url' in rules:
            search = _template(root or api, rules['搜索url'], '{wd}')
            if _origin(search) != api:
                return None
            rules['搜索url'] = search
        elif any(k.startswith('搜索') for k in rules):
            return None
        return api, _text(t4.compact(rules), 16384), '搜索url' in rules
    except (ValueError, UnicodeError):
        return None


def validate(api, extend):
    saved = config(extend)
    if not saved or saved[:2] != (api, extend):
        raise LibraryError('INVALID_SOURCE')
    return saved[2]


def _blocks(page, marker, limit):
    """Keep enclosing tag boundaries for nested fields such as >&&< in <a&&</a>."""
    left, right = marker.split('&&')
    offset = 0
    for i in range(limit + 1):
        start = page.find(left, offset)
        if start < 0:
            return
        if i == limit:
            raise LibraryError('T4_LIMIT')
        end = page.find(right, start + len(left))
        if end < 0:
            raise LibraryError('INVALID_DOCUMENT')
        offset = end + len(right)
        yield page[start:offset]


def _part(page, marker):
    if not marker:
        return page
    left, right = marker.split('&&')
    block = next(_blocks(page, marker, 1), '')
    return block[len(left):-len(right)]


def _value(block, marker):
    if not marker:
        return ''
    if marker == '>&&<':
        # A list item may wrap its anchor. Use the first nonempty text node.
        value = next((s[1:-1] for s in _blocks(block, marker, 32) if s[1:-1].strip()), '')
    else:
        value = _part(block, marker)
    if len(value) > 8192:
        raise LibraryError('T4_LIMIT')
    return unescape(value).strip()


def _read(fetch, url):
    raw = fetch(url)
    if not isinstance(raw, bytes) or len(raw) > MAX_CATALOG_BYTES:
        raise LibraryError('T4_LIMIT')
    try:
        if b'\0' in raw:
            raise LibraryError('INVALID_DOCUMENT')
        return raw.decode('utf-8-sig')
    except UnicodeError:
        raise LibraryError('INVALID_DOCUMENT') from None


def _media(base, value):
    url = tvbox_cms.play({'api': base}, value)['url']
    if '$$$' in url or '#' in url:
        raise LibraryError('T4_LINES')
    return url


def _next_link(html, page_url, target):
    # A page template alone does not prove that another page exists.
    for delimiter in ('"', "'"):
        prefix = 'href=' + delimiter
        for link in _blocks(html, prefix + '&&' + delimiter, 4096):
            try:
                if tvbox_cms.address(page_url, unescape(link[len(prefix):-1])) == target:
                    return True
            except LibraryError:
                continue
    return False


def _listing(site, rules, fetch, query):
    search = 'wd' in query
    if search and (not site['searchable'] or '搜索url' not in rules):
        raise LibraryError('T4_NO_SEARCH')
    if not search and query['t'] not in _classes(rules):
        raise LibraryError('T4_CHANGED')
    variable, value = ('{wd}', query['wd']) if search else ('{cateId}', query['t'])
    page = t4._page(query['pg'])
    template = rules['搜索url' if search else '分类url'].replace(variable, quote(value, safe=''))
    if page > 1 and '{catePg}' not in template:
        raise LibraryError('INVALID_VALUE')
    api = site['api']
    url = _page_url(api, api, template.replace('{catePg}', str(page)))
    html = _read(fetch, url)
    fields = {key: rules.get('搜索' + key, rules.get(key)) if search else rules.get(key) for key in _CARDS}
    if search and '搜索数组' in rules:
        fields['二次截取'] = rules.get('搜索二次截取')
    text = _part(html, fields['二次截取'])
    cards, seen = [], set()
    for block in _blocks(text, fields['数组'], t4.MAX_ROWS):
        name = _text(_value(block, fields['标题']), 240)
        href = _value(block, fields['链接'])
        target = _media(url, href) if rules.get('直接播放') == '1' else _page_url(api, url, href)
        if target in seen:
            continue
        seen.add(target)
        poster = _value(block, fields['图片'])
        if poster:
            try:
                poster = _page_url(api, url, poster)
            except LibraryError:
                poster = ''
        # The opaque item token keeps the listing title for detail pages that
        # declare only a playlist. Never display the target URL as a title.
        ident = _text(t4.compact([name, target]), 4096)
        cards.append(dict(vod_id=ident, vod_name=name, vod_pic=poster, vod_remarks=_value(block, fields['副标题'])))
    if not cards and page == 1 and not search:
        raise LibraryError('INVALID_DOCUMENT')
    more = (bool(cards) and '{catePg}' in template and page < 10000 and
            _next_link(html, url, template.replace('{catePg}', str(page + 1))))
    return dict(list=cards, page=page, pagecount=page + int(more))


def _detail(site, rules, fetch, ident):
    item = _json(_text(ident, 4096))
    if not isinstance(item, list) or len(item) != 2:
        raise LibraryError('T4_CHANGED')
    row = dict(vod_id=ident, vod_name=_text(item[0], 240))
    if rules.get('直接播放') == '1':
        row.update(vod_play_from='1', vod_play_url='1$' + _media(site['api'], item[1]))
        return {'list': [row]}
    url = _page_url(site['api'], site['api'], item[1])
    text = _read(fetch, url)
    for field, key in _DETAILS.items():
        if field in rules:
            row[key] = _value(text, rules[field])
    names, groups = [], []
    if '线路数组' in rules:
        section = _part(text, rules.get('线路二次截取'))
        for block in _blocks(section, rules['线路数组'], t4.MAX_SITES):
            name = _text(_value(block, rules.get('线路标题', '>&&<')), 120)
            if '$' in name:
                raise LibraryError('T4_LINES')
            names.append(name)
    section = _part(text, rules.get('播放二次截取'))
    remaining = 2000
    for block in _blocks(section, rules['播放数组'], t4.MAX_SITES):
        episodes = []
        for entry in _blocks(_part(block, rules.get('列表二次截取')), rules['播放列表'], remaining):
            remaining -= 1
            label = _text(_value(entry, rules.get('播放标题', '>&&<')), 240)
            if '$' in label or '#' in label:
                raise LibraryError('T4_LINES')
            episodes.append(label + '$' + _media(url, _value(entry, rules.get('播放链接', 'href="&&"'))))
        if not episodes:
            raise LibraryError('T4_LINES')
        groups.append('#'.join(episodes))
    if '线路数组' not in rules:
        names = [str(i + 1) for i in range(len(groups))]
    if not groups or len(names) != len(groups):
        raise LibraryError('T4_LINES')
    row.update(vod_play_from='$$$'.join(names), vod_play_url='$$$'.join(groups))
    return {'list': [row]}


def call(site, fetch, query):
    """One validated Client operation. Only list, search and detail pages can issue GETs."""
    rules = t4.document(site['extend'].encode('utf-8'))
    if 'filter' in query:
        return {'class': [dict(type_id=k, type_name=v) for k, v in _classes(rules).items()]}
    if 'play' in query:
        return tvbox_cms.play(site, query['play'])
    if 'ids' in query:
        return _detail(site, rules, fetch, query['ids'])
    return _listing(site, rules, fetch, query)
