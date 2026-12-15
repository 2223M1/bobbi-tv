"""MacCMS Provide XML (TVBox 0) and JSON (TVBox 1) for the data-only T4 client."""
from urllib.parse import unquote_plus, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from . import t4
from .library_contract import LibraryError, MAX_CATALOG_BYTES, VIDEO_EXTENSIONS, _text, direct_url


_MEDIA_SUFFIXES = tuple(VIDEO_EXTENSIONS) + ('.m3u8',)
_XML_FIELDS = {
    'id': 'vod_id', 'name': 'vod_name', 'pic': 'vod_pic', 'type': 'type_name',
    'tid': 'type_id', 'year': 'vod_year', 'note': 'vod_remarks', 'des': 'vod_content',
    'actor': 'vod_actor', 'director': 'vod_director', 'lang': 'vod_lang', 'area': 'vod_area',
}


class _RssBuilder(ET.TreeBuilder):
    """Apply limits during parsing, before building a potentially large tree."""
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, name, pubid, system):
        raise LibraryError('INVALID_DOCUMENT')

    def start_ns(self, prefix, uri):
        # MacCMS RSS has no namespaces or external includes.
        raise LibraryError('INVALID_DOCUMENT')

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 32 or self.nodes > 100000 or len(attrs) > 32:
            raise LibraryError('T4_LIMIT')
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _video(node):
    reject_parser(node.attrib)
    row = {}
    for field in node:
        key = _XML_FIELDS.get(field.tag)
        if key:
            if key in row:
                raise LibraryError('INVALID_DOCUMENT')
            row[key] = (field.text or '').strip()
    names, groups = [], []
    for entry in node.iterfind('dl/dd'):
        reject_parser(entry.attrib)
        name = entry.get('flag', '').strip() or str(len(names) + 1)
        group = (entry.text or '').strip()
        if len(entry) or '$$$' in name or '$$$' in group or len(names) >= t4.MAX_SITES:
            raise LibraryError('T4_LINES')
        names.append(name)
        groups.append(group)
    if groups:
        row.update(vod_play_from='$$$'.join(names), vod_play_url='$$$'.join(groups))
    return row


def _xml(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_CATALOG_BYTES:
        raise LibraryError('T4_LIMIT')
    if b'\x00' in raw:
        raise LibraryError('INVALID_DOCUMENT')
    try:
        root = ET.fromstring(raw.decode('utf-8-sig'), parser=ET.XMLParser(target=_RssBuilder()))
    except (ET.ParseError, UnicodeError, LookupError):
        raise LibraryError('INVALID_DOCUMENT') from None
    if root.tag != 'rss' or len(root.findall('list')) > 1 or len(root.findall('class')) > 1:
        raise LibraryError('INVALID_DOCUMENT')
    reject_parser(root.attrib)
    value = {}
    classes = root.find('class')
    if classes is not None:
        if len(classes) > t4.MAX_ROWS:
            raise LibraryError('T4_LIMIT')
        value['class'] = [dict(type_id=e.get('id'), type_name=(e.text or '').strip())
                          for e in classes.iterfind('ty')]
    items = root.find('list')
    if items is not None:
        if len(items) > t4.MAX_ROWS:
            raise LibraryError('T4_LIMIT')
        value['list'] = [_video(e) for e in items.iterfind('video')]
        for attr, key in (('page', 'page'), ('pagecount', 'pagecount'),
                          ('pagesize', 'limit'), ('recordcount', 'total')):
            number = items.get(attr)
            if number and number.isascii() and number.isdecimal() and len(number) <= 18:
                value[key] = int(number)
    return value


def _request(api, xml, query):
    # The API can already carry an action or a signed query. Replace the action
    # without decoding and re-encoding the provider's unrelated query octets.
    u = urlsplit(api)
    fields = []
    need_xml = xml and not u.path.lower().rstrip('/').endswith('/at/xml')
    for field in u.query.split('&'):
        key, _, value = field.partition('=')
        key = unquote_plus(key).lower()
        if not field or key == 'ac':
            continue
        if xml and key == 'at':
            if not need_xml or unquote_plus(value).lower() != 'xml':
                continue
            need_xml = False
        fields.append(field)
    params = {'ac': 'videolist' if xml else 'detail'}
    if 'filter' in query or (xml and 'wd' in query):
        params['ac'] = 'list'
    if need_xml:
        params['at'] = 'xml'
    for key in ('t', 'pg', 'wd', 'ids'):
        if key in query:
            params[key] = query[key]
    fields.append(urlencode(params))
    return t4.endpoint(urlunsplit((u.scheme, u.netloc, u.path, '&'.join(fields), '')))


def reject_parser(value):
    if (any(value.get(k) not in (None, '', 0, '0') for k in ('parse', 'parse2', 'parse_api', 'jx')) or
            any(value.get(k) for k in ('playUrl', 'playerUrl', 'play_url', 'proxy', 'audio', 'audioUrl'))):
        raise LibraryError('T4_PLAY_UNSUPPORTED')


def normalize_lines(row):
    """Convert bare-address episodes and MacCMS's comma-separated filtered flags."""
    reject_parser(row)
    groups = _text(row.get('vod_play_url'), 1024 * 1024).split('$$$', t4.MAX_SITES)
    if len(groups) > t4.MAX_SITES:
        raise LibraryError('T4_LINES')
    flags = _text(row.get('vod_play_from') or '1', 8192)
    if len(groups) > 1 and '$$$' not in flags:
        flags = '$$$'.join(flags.split(','))
    for index, group in enumerate(groups):
        entries = group.strip().rstrip('#').split('#', 2000)
        if len(entries) > 2000:
            raise LibraryError('T4_LINES')
        for i, entry in enumerate(entries):
            label, sep, _ = entry.partition('$')
            bare_query = '?' in label and label.partition('?')[0].lower().endswith(_MEDIA_SUFFIXES)
            if not sep or '://' in label or label.startswith('/') or bare_query:
                entries[i] = f'{i + 1}${entry}'
        groups[index] = '#'.join(entries)
    row.update(vod_play_from=flags, vod_play_url='$$$'.join(groups))


def address(api, raw):
    try:
        parts = urlsplit(_text(raw, 8192))
        if parts.scheme and not parts.netloc:
            raise ValueError()
        return t4.endpoint(urljoin(api, raw))
    except ValueError:
        raise LibraryError('T4_URL') from None


def normalize_poster(api, row):
    """An invalid optional image must not prevent playback of a valid title."""
    if row.get('vod_pic'):
        try:
            row['vod_pic'] = address(api, row['vod_pic'])
        except LibraryError:
            row['vod_pic'] = ''


def play(site, episode):
    """Resolve a CMS-compatible direct episode without calling a remote parser."""
    reject_parser(site)
    url = direct_url(address(site['api'], episode))
    # CMS has no explicit parse=0 assurance. Keep web pages and opaque
    # parser IDs out of the media transport, even on an approved origin.
    if not urlsplit(url).path.lower().endswith(_MEDIA_SUFFIXES):
        raise LibraryError('T4_PLAY_UNSUPPORTED')
    return {'parse': 0, 'url': url}


def call(site, fetch, query):
    """Translate one validated Client operation. Playback never makes an API request."""
    if 'play' in query:
        return play(site, query['play'])
    api = site['api']
    reject_parser(site)
    xml = site['protocol'] == 'cms0'
    raw = fetch(_request(api, xml, query))
    value = _xml(raw) if xml else t4.document(raw)
    reject_parser(value)
    if (value.get('code', 1) not in (1, '1', 200, '200') or
            'list' not in value and not ('filter' in query and 'class' in value)):
        raise LibraryError('INVALID_DOCUMENT')
    for key in ('class', 'list'):
        rows = value.get(key, [])
        if not isinstance(rows, list) or len(rows) > t4.MAX_ROWS or any(not isinstance(r, dict) for r in rows):
            raise LibraryError('INVALID_DOCUMENT')
    for row in value.get('list', []):
        normalize_poster(api, row)
    if 'ids' in query and len(value['list']) == 1:
        normalize_lines(value['list'][0])
    return value
