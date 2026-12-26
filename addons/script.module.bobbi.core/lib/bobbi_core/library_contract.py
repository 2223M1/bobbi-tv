"""Pure user-library documents and path rules, with no environment lookup.

Registry storage and Kodi VFS stay in their adapters. Re-exported by the legacy
platform module as the same objects so saved integrations keep one contract.
"""
from dataclasses import dataclass, field
import json
import re
from datetime import datetime
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 2000
MAX_SOURCES = 32
# Installer reads this literal from the signed target, never imports target code.
REGISTRY_READ_FEATURES = ('t4', 'multi_emby', 'multi_server_v2', 't4_headers', 'tvbox_protocols')
MAX_DIRECTORY_ITEMS = 10000
SCHEMES = frozenset(('smb', 'nfs', 'dav', 'davs'))
VIDEO_EXTENSIONS = frozenset(('.mkv', '.mp4', '.m4v', '.mov', '.avi', '.webm', '.ts',
    '.m2ts', '.mpg', '.mpeg', '.vob', '.wmv', '.flv', '.iso'))
_VIDEO_SUFFIXES = tuple(VIDEO_EXTENSIONS)
_INVALID_NAME = re.compile(r'[/\\:|\x00-\x1f\x7f]')


class LibraryError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _text(value, maximum=2048, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or not empty and not value.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise LibraryError('INVALID_VALUE')
    return value


def _json(raw):
    def unique(pairs):
        values = {}
        for key, value in pairs:
            if key in values:
                raise LibraryError('INVALID_DOCUMENT')
            values[key] = value
        return values
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise LibraryError('INVALID_DOCUMENT') from None


def split_location(location):
    """Accept a Kodi-selected URL, keeping its credentials out of display URLs."""
    _text(location, 8192)
    if re.match(r'^[A-Za-z]:[/\\]', location) or location.startswith('/'):
        if '\x00' in location or '|' in location:
            raise LibraryError('INVALID_LOCATION')
        return location.rstrip('/\\') + ('/' if '/' in location else '\\'), '', ''
    try:
        value = urlsplit(location)
        if (value.scheme not in SCHEMES or not value.hostname or value.query or value.fragment
                or not value.port and value.netloc.endswith(':') or '|' in location):
            raise LibraryError('INVALID_LOCATION')
        # Read the port to reject malformed/non-numeric values before saving.
        port = value.port
        host = '[' + value.hostname + ']' if ':' in value.hostname else value.hostname
        if any(c.isspace() or c in '\\|%' for c in host):
            raise LibraryError('INVALID_LOCATION')
        host += ':' + str(port) if port is not None else ''
        decoded = unquote(value.path)
        _text(decoded, 8192, True)
        if '\\' in decoded or any(p in ('.', '..') for p in decoded.split('/')):
            raise LibraryError('INVALID_LOCATION')
        path = quote(decoded.rstrip('/') + '/', safe='/')
        username, password = unquote(value.username or ''), unquote(value.password or '')
        _text(username, 512, True)
        _text(password, 1024, True)
        return urlunsplit((value.scheme, host, path, '', '')), username, password
    except (ValueError, UnicodeError):
        raise LibraryError('INVALID_LOCATION') from None


def direct_url(value):
    _text(value, 8192)
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or '@' in parts.netloc
                or parts.fragment or '|' in value or any(c.isspace() for c in value)
                or '\\' in value or parts.netloc.endswith(':')
                or unquote(parts.path).lower().endswith(('.strm', '.py', '.sh', '.bat', '.cmd', '.torrent'))):
            raise LibraryError('INVALID_MEDIA_URL')
        parts.port
    except ValueError:
        raise LibraryError('INVALID_MEDIA_URL') from None
    return value


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    url: str = field(repr=False)
    year: int = 0
    size: int = None
    modified: str = ''


def validate_file_metadata(size, modified):
    if size is not None and (type(size) is not int or not 0 <= size <= 2**63 - 1):
        raise LibraryError('INVALID_DOCUMENT')
    if not isinstance(modified, str) or len(modified) > 32:
        raise LibraryError('INVALID_DOCUMENT')
    if modified:
        try:
            datetime.fromisoformat(modified)
        except ValueError:
            raise LibraryError('INVALID_DOCUMENT') from None


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    kind: str
    location: str = field(default='', repr=False)
    username: str = field(default='', repr=False)
    password: str = field(default='', repr=False)
    items: tuple = field(default=(), repr=False)
    metadata: dict = field(default_factory=dict, repr=False)


def server_location(value):
    value = direct_url(value)
    parts = urlsplit(value)
    if (parts.query or parts.username or parts.password or '%' in parts.netloc
            or any(p in ('.', '..') for p in unquote(parts.path).split('/'))
            or '%' in parts.path):
        raise LibraryError('INVALID_LOCATION')
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip('/'), '', ''))


def vfs_source(name, location, username='', password='', source_id=None):
    root, embedded_user, embedded_password = split_location(location)
    if (username or password) and (embedded_user or embedded_password):
        raise LibraryError('AMBIGUOUS_CREDENTIALS')
    source = Source(source_id or uuid4().hex, _text(name, 80), 'vfs', root,
                    username or embedded_user, password or embedded_password)
    return validate_source(source)


def import_catalog(raw, source_id=None):
    if not isinstance(raw, (str, bytes)) or len(raw.encode('utf-8') if isinstance(raw, str) else raw) > MAX_CATALOG_BYTES:
        raise LibraryError('CATALOG_TOO_LARGE')
    value = _json(raw)
    if (not isinstance(value, dict) or set(value) != {'schema', 'name', 'items'}
            or value['schema'] != 'bobbi-library-v1' or not isinstance(value['items'], list)
            or not 1 <= len(value['items']) <= MAX_ITEMS):
        raise LibraryError('INVALID_DOCUMENT')
    items, ids = [], set()
    for row in value['items']:
        if (not isinstance(row, dict) or not {'id', 'title', 'url'} <= set(row)
                or set(row) - {'id', 'title', 'url', 'year', 'size', 'modified'}):
            raise LibraryError('INVALID_DOCUMENT')
        item_id = _text(row['id'], 128)
        if item_id in ids:
            raise LibraryError('DUPLICATE_ITEM')
        year = row.get('year', 0)
        if type(year) is not int or year != 0 and not 1880 <= year <= 2200:
            raise LibraryError('INVALID_DOCUMENT')
        validate_file_metadata(row.get('size'), row.get('modified', ''))
        items.append(Item(item_id, _text(row['title'], 240), direct_url(row['url']), year,
                          row.get('size'), row.get('modified', '')))
        ids.add(item_id)
    return validate_source(Source(source_id or uuid4().hex, _text(value['name'], 80), 'catalog', items=tuple(items)))


def validate_source(source):
    if (not isinstance(source, Source) or not isinstance(source.id, str)
            or not re.fullmatch('[0-9a-f]{32}', source.id) or not isinstance(source.items, tuple)):
        raise LibraryError('INVALID_SOURCE')
    _text(source.name, 80)
    if type(source.metadata) is not dict or source.kind not in ('media_server', 't4') and source.metadata:
        raise LibraryError('INVALID_SOURCE')
    if source.kind == 'vfs':
        root, user, password = split_location(source.location)
        if root != source.location or user or password or source.items:
            raise LibraryError('INVALID_SOURCE')
        _text(source.username, 512, True)
        _text(source.password, 1024, True)
        if (source.username or source.password) and urlsplit(root).scheme not in ('smb', 'dav', 'davs'):
            raise LibraryError('UNSUPPORTED_AUTH')
    elif source.kind == 'catalog':
        if source.location or source.username or source.password or not 1 <= len(source.items) <= MAX_ITEMS:
            raise LibraryError('INVALID_SOURCE')
        seen = set()
        for item in source.items:
            if not isinstance(item, Item):
                raise LibraryError('INVALID_SOURCE')
            _text(item.id, 128)
            if item.id in seen:
                raise LibraryError('INVALID_SOURCE')
            _text(item.title, 240)
            direct_url(item.url)
            validate_file_metadata(item.size, item.modified)
            if type(item.year) is not int or item.year != 0 and not 1880 <= item.year <= 2200:
                raise LibraryError('INVALID_SOURCE')
            seen.add(item.id)
    elif source.kind == 't4':
        from .t4 import validate_saved
        validate_saved(source)
    elif source.kind == 'media_server':
        from .server_ref import identifier, PROVIDERS
        data = source.metadata
        if (set(data) != {'schema', 'provider', 'server_id', 'user_id'}
                or type(data['schema']) is not int
                or type(data['provider']) is not str or data['provider'] not in PROVIDERS or source.username or source.items
                or server_location(source.location) != source.location
                # Legacy Plex uses the external settings binding. A paired
                # source holds only that user's PMS credential, never the PIN.
                or data['schema'] != (2 if data['provider'] == 'plex' and source.password else 1)):
            raise LibraryError('INVALID_SOURCE')
        try:
            identifier(data['server_id'])
            identifier(data['user_id'])
        except ValueError:
            raise LibraryError('INVALID_SOURCE') from None
        _text(source.password, 4096, data['provider'] == 'plex')
        if source.password and not re.fullmatch(r'[A-Za-z0-9._~+/=-]{1,4096}', source.password):
            raise LibraryError('INVALID_SOURCE')
    else:
        raise LibraryError('UNSUPPORTED_SOURCE')
    return source


def relative_path(value):
    _text(value, 4096, True)
    if value and (value.startswith('/') or '\\' in value or ':' in value or '|' in value
                  or any(p in ('', '.', '..') for p in value.split('/'))):
        raise LibraryError('INVALID_RELATIVE_PATH')
    return value


def joined_path(source, relative=''):
    validate_source(source)
    if source.kind != 'vfs':
        raise LibraryError('UNSUPPORTED_SOURCE')
    relative_path(relative)
    value = urlsplit(source.location)
    if value.scheme in SCHEMES:
        auth = ''
        if source.username or source.password:
            auth = quote(source.username, safe='') + ':' + quote(source.password, safe='') + '@'
        return urlunsplit((value.scheme, auth + value.netloc, value.path + quote(relative, safe='/'), '', ''))
    return source.location + relative.replace('/', '\\') if '\\' in source.location else source.location + relative


def public_vfs_path(path):
    """The same VFS target without the login Kodi uses to open the share."""
    parts = urlsplit(path)
    if parts.scheme in SCHEMES and '@' in parts.netloc:
        return parts._replace(netloc=parts.netloc.rsplit('@', 1)[1]).geturl()
    return path


def directory_item(folder, name, *, pointers=False):
    """One safe child, also used by the bounded local page iterator."""
    if (not isinstance(name, str) or not name or len(name) > 4096
            or name in ('.', '..') or _INVALID_NAME.search(name)):
        return False
    return folder or name.lower().endswith(_VIDEO_SUFFIXES) or (pointers and name.lower().endswith('.strm'))


def directory_items(directories, files, *, pointers=False):
    """Only single-level listing, with no .strm/plugin execution or recursion."""
    result = []
    if (not isinstance(directories, (list, tuple)) or not isinstance(files, (list, tuple))
            or len(directories) + len(files) > MAX_DIRECTORY_ITEMS):
        raise LibraryError('DIRECTORY_TOO_LARGE')
    for folder, names in ((True, directories), (False, files)):
        for name in names:
            if directory_item(folder, name, pointers=pointers):
                result.append((folder, name))
    # Preserve page boundaries even for two names differing only in case.
    return tuple(sorted(set(result), key=lambda row: (not row[0], row[1].casefold(), row[1])))
