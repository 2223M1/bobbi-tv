"""Presentation-only library metadata; never fetch media or expose credentials."""
from datetime import datetime
import os
import stat
from urllib.parse import unquote, urlsplit

from .libraries import LibraryError, MAX_DIRECTORY_ITEMS, directory_items


class _LocalMetadata(dict):
    """Keep artwork out of file_info and preserve the (listing, metadata) interface."""
    def __init__(self):
        super().__init__()
        self.artwork = {}


_ART_EXTENSIONS = ('.jpg', '.png', '.webp')


def _ordinary_file(info):
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _local_art_root(path):
    """Check ancestors once per listing, without resolving symlinks or junctions."""
    text = path.decode('utf-8') if isinstance(path, bytes) else path
    if (not os.path.isabs(text) or text.startswith(('//', '\\\\')) or '://' in text
            or any(c in text for c in ('|', '?', '\r', '\n')) or '..' in text.replace('\\', '/').split('/')):
        return ''
    current = os.path.normpath(path)
    ancestors = []
    while os.path.dirname(current) != current:
        ancestors.append(current)
        current = os.path.dirname(current)
    try:
        for parent in reversed(ancestors):
            info = os.lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return ''
    except OSError:
        return ''
    return text


def _local_artwork(root, listing, images):
    def find(stem):
        for ext in _ART_EXTENSIONS:
            name = images.get((stem + ext).casefold())
            if name:
                return os.path.join(root, name)
        return ''

    art = {}
    for folder, name in listing:
        stem = name if folder else os.path.splitext(name)[0]
        cover, poster = find(stem), find(stem + '-poster')
        thumb, wide = find(stem + '-thumb'), find(stem + '-fanart')
        if cover or poster or thumb or wide:
            fields = {'poster': poster or cover, 'thumb': thumb or cover or poster or wide,
                      'fanart': wide, 'landscape': wide}
            art[name] = {key: value for key, value in fields.items() if value}
    return art


def source_presentation(source):
    if source.kind == 'media_server':
        provider = {'emby': 'Emby', 'jellyfin': 'Jellyfin', 'plex': 'Plex'}[source.metadata['provider']]
        hint = '动态片库 · 在线浏览，无需同步到本机' if source.password else '· 使用已有服务器连接'
        return 'media_server', provider + ' ' + hint
    if source.kind == 't4':
        return 't4', '小雅 / TVBox · %d 个站点' % len(source.metadata['sites'])
    if source.kind == 'catalog':
        return 'catalog', '目录 · %d 项' % len(source.items)
    location = urlsplit(source.location)
    kind = {'smb': 'smb', 'nfs': 'nfs', 'dav': 'webdav', 'davs': 'webdav'}.get(location.scheme)
    if kind:
        # Host only: no username, password, path, query or access token.
        return kind, {'smb': 'SMB', 'nfs': 'NFS', 'webdav': 'WebDAV'}[kind] + ' · ' + location.hostname
    return 'local', '本机目录'


def file_info(size=None, modified=''):
    info = {}
    if type(size) is int and 0 <= size <= 2**63 - 1:
        info['size'] = size
    if isinstance(modified, str) and modified:
        try:
            value = datetime.fromisoformat(modified)
            # Kodi ListItem.setInfo's general "date" uses DD.MM.YYYY.
            info['date'] = value.strftime('%d.%m.%Y')
        except ValueError:
            pass
    return info


def native_listing(response, path):
    """Read one Kodi directory response, preserving the existing file grammar.

    Paths must remain immediate children of the exact authenticated directory.
    Invalid/unsupported metadata permits a plain VFS fallback, never a stat storm.
    """
    result = response.get('result', {})
    rows = result.get('files')
    if not isinstance(rows, list):
        raise ValueError('DIRECTORY_METADATA_UNAVAILABLE')
    total = result.get('limits', {}).get('total', len(rows))
    if type(total) is not int or total > MAX_DIRECTORY_ITEMS or len(rows) > MAX_DIRECTORY_ITEMS:
        raise LibraryError('DIRECTORY_TOO_LARGE')
    if total != len(rows):
        raise ValueError('INCOMPLETE_DIRECTORY')
    dirs, files, metadata = [], [], {}
    prefix = path.rstrip('/') + '/'
    for row in rows:
        if not isinstance(row, dict) or row.get('filetype') not in ('file', 'directory'):
            raise ValueError('INVALID_DIRECTORY_ROW')
        target = row.get('file', '')
        if not isinstance(target, str) or not target.startswith(prefix):
            raise ValueError('DIRECTORY_PATH_CHANGED')
        name = target[len(prefix):].rstrip('/')
        if urlsplit(path).scheme in ('smb', 'nfs', 'dav', 'davs'):
            name = unquote(name)
        if not name or '/' in name or '\\' in name:
            raise ValueError('NOT_IMMEDIATE_CHILD')
        folder = row['filetype'] == 'directory'
        (dirs if folder else files).append(name)
        if not folder:
            metadata[name] = file_info(row.get('size'), row.get('lastmodified'))
    return directory_items(dirs, files, pointers=True), metadata


def local_listing(path, *, page=slice(None), cancelled=lambda: False):
    """Sort all names, then stat only visible video files and their sidecars."""
    dirs, files, metadata, images = [], {}, _LocalMetadata(), {}
    # Embedded CE Python can use an ASCII filesystem codec. Kodi paths and
    # cloud filenames are UTF-8; a bytes scan avoids surrogate-escaped names
    # and also lets users enter a Chinese-named child directory. Windows keeps
    # its native Unicode path API. Do not change the process-wide locale.
    scan_path = os.fspath(path)
    if os.name == 'posix' and isinstance(scan_path, str):
        scan_path = scan_path.encode('utf-8')
    with os.scandir(scan_path) as entries:
        for index, entry in enumerate(entries):
            if index % 64 == 0 and cancelled():
                return (), metadata
            if index >= MAX_DIRECTORY_ITEMS:
                raise LibraryError('DIRECTORY_TOO_LARGE')
            try:
                name = entry.name.decode('utf-8') if isinstance(entry.name, bytes) else entry.name
            except UnicodeDecodeError:
                continue  # Invalid byte names cannot form a Kodi UTF-8 route.
            if entry.is_dir():
                dirs.append(name)
            else:
                files[name] = entry
    listing = directory_items(dirs, list(files), pointers=True)
    visible = listing[page]
    for folder, name in visible:
        if cancelled():
            return (), metadata
        if not folder:
            try:
                info = files[name].stat()
                metadata[name] = file_info(info.st_size, datetime.fromtimestamp(info.st_mtime).isoformat())
            except (OSError, ValueError, OverflowError):
                pass

    # Match case-insensitively, but never choose between ambiguous images.
    # Validate each matching sidecar without following a symlink or junction.
    stems = {name.casefold() if folder else name.rsplit('.', 1)[0].casefold()
             for folder, name in visible}
    wanted = {stem + suffix for stem in stems for suffix in ('', '-poster', '-thumb', '-fanart')}
    for name, entry in files.items():
        if not name.lower().endswith(_ART_EXTENSIONS):
            continue
        key = name.casefold()
        if key.rsplit('.', 1)[0] not in wanted or not name.isprintable() or any(c in name for c in '/\\:|?'):
            continue
        if cancelled():
            return (), metadata
        try:
            if _ordinary_file(entry.stat(follow_symlinks=False)):
                images[key] = name if key not in images else None
        except OSError:
            pass
    if images:
        root = _local_art_root(scan_path)
        if root:
            metadata.artwork = _local_artwork(root, visible, images)
    return listing, metadata
