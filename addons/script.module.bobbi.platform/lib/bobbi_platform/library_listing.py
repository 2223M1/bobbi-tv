"""Presentation-only library metadata; never fetch media or expose credentials."""
from datetime import datetime
from heapq import nsmallest
import os
import stat
from urllib.parse import unquote, urlsplit

from bobbi_core.library_contract import SCHEMES, directory_item
from .libraries import LibraryError, MAX_DIRECTORY_ITEMS, directory_items


class _LocalMetadata(dict):
    """Keep artwork out of file_info and preserve the (listing, metadata) interface."""
    def __init__(self):
        super().__init__()
        self.artwork = {}
        self.discs = {}
        self.after = ''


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
    location = urlsplit(prefix)
    # Kodi can redact the username and password in its response. Accept only
    # that redaction of the exact same directory, never a different authority.
    public = (location._replace(netloc=location.netloc.rsplit('@', 1)[-1]).geturl()
              if location.scheme in SCHEMES else prefix)
    for row in rows:
        if not isinstance(row, dict) or row.get('filetype') not in ('file', 'directory'):
            raise ValueError('INVALID_DIRECTORY_ROW')
        target = row.get('file', '')
        if not isinstance(target, str) or not target.startswith((prefix, public)):
            raise ValueError('DIRECTORY_PATH_CHANGED')
        name = target[len(prefix if target.startswith(prefix) else public):].rstrip('/')
        if location.scheme in SCHEMES:
            if '?' in name or '#' in name:
                raise ValueError('DIRECTORY_PATH_CHANGED')
            name = unquote(name, errors='strict')
        if not name or '/' in name or '\\' in name:
            raise ValueError('NOT_IMMEDIATE_CHILD')
        folder = row['filetype'] == 'directory'
        (dirs if folder else files).append(name)
        if not folder:
            metadata[name] = file_info(row.get('size'), row.get('lastmodified'))
    return media_listing(path, dirs, files), metadata


def media_listing(path, directories, files):
    """Collapse only a known disc navigation entry in the current VFS response."""
    if path.rstrip('/\\').lower().endswith(('/bdmv', '/video_ts', '\\bdmv', '\\video_ts')):
        from bobbi_core.disc_media import disc_entry
        entries = [name for name in files if directory_item(True, name) and disc_entry(path.rstrip('/\\') + '/' + name)]
        if len(entries) == 1:
            return ((False, entries[0]),)
    return directory_items(directories, files, pointers=True)


def file_card(path, relative, folder, name, metadata):
    """Present sidecar titles while routing only the original child."""
    from bobbi_core.catalog_display import filename_specs, size_label
    marker = getattr(metadata, 'discs', {}).get(name)
    child = (relative + '/' if relative else '') + (marker or name)
    art = getattr(metadata, 'artwork', {}).get(name)
    if folder and not marker:
        return child, dict(label=name, folder=True, art=art)
    info = dict(metadata.get(name) or {})
    label = info.get('title') or name
    details = []
    if marker or name.lower() in ('index.bdmv', 'video_ts.ifo'):
        disc = 'Blu-ray' if child.lower().endswith('.bdmv') else 'DVD'
        label = info.get('title') or unquote(path.rstrip('/\\').replace('\\', '/').rsplit('/', 1)[-1])
        if not marker or not label or label.casefold() in ('bdmv', 'video_ts'):
            label = info.get('title') or disc
        info.pop('size', None)  # The index size is not the movie size.
        details.append(disc)
    elif label != name:
        details.append(name)
    details.extend([filename_specs(name), size_label(info.get('size'))])
    return child, dict(label=label, folder=False, label2=' · '.join(filter(None, details)), info=info, art=art)


def verify_disc(path):
    """A forged URL or a changed local marker cannot turn another file into a disc."""
    if not path.casefold().endswith(('index.bdmv', 'video_ts.ifo')):
        raise LibraryError('INVALID_MEDIA_URL')
    from bobbi_core.disc_media import disc_entry
    if not disc_entry(path):
        raise LibraryError('INVALID_MEDIA_URL')
    if urlsplit(path).scheme not in SCHEMES:
        native = path.encode('utf-8') if os.name == 'posix' else path
        if not _local_art_root(os.path.dirname(native)):
            raise LibraryError('INVALID_MEDIA_URL')
        info = os.lstat(native)
        if not _ordinary_file(info) or not info.st_size:
            raise LibraryError('INVALID_MEDIA_URL')


def _path(path, name):
    return os.path.join(path, name.encode('utf-8') if isinstance(path, bytes) else name)


def _name(entry):
    try:
        return entry.name.decode('utf-8') if isinstance(entry.name, bytes) else entry.name
    except UnicodeDecodeError:
        return ''  # Invalid byte names cannot form a Kodi UTF-8 route.


def _order(folder, name):
    return not folder, name.casefold(), name


def _disc_file(root, folder):
    candidates = {'bdmv': ('index.bdmv', 'INDEX.BDMV'),
                  'video_ts': ('VIDEO_TS.IFO', 'video_ts.ifo')}.get(folder.casefold(), ())
    for marker in candidates:
        try:
            folder_path = _path(root, folder)
            if not _local_art_root(folder_path):
                return ''
            info = os.lstat(_path(folder_path, marker))
            if _ordinary_file(info) and info.st_size > 0:
                return folder + '/' + marker
        except OSError:
            continue
    return ''


def _sidecars(root, visible, candidates, metadata, cancelled, fallback):
    """One visible page. Metadata is optional and cannot select a file or fetch a URL."""
    if not candidates:
        return
    stems = {name: name if folder else name.rsplit('.', 1)[0] for folder, name in visible}
    wanted = {stem.casefold() + suffix for stem in stems.values()
              for suffix in ('', '-poster', '-thumb', '-fanart')}
    if fallback:
        wanted.update(('movie', 'poster', 'fanart'))
    images, documents = {}, {}
    for entry in candidates:
        if cancelled():
            return
        name = _name(entry)
        key = name.casefold()
        if (key.rsplit('.', 1)[0] not in wanted or not name.isprintable()
                or any(c in name for c in '/\\:|?')):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if _ordinary_file(info):
                if key.endswith('.nfo'):
                    documents[key] = (name, info.st_size) if key not in documents else None
                else:
                    images[key] = name if key not in images else None
        except OSError:
            continue
    if not images and not documents:
        return
    safe = _local_art_root(root)
    if not safe:
        return
    if images:
        metadata.artwork = _local_artwork(safe, visible, images)
        if fallback:
            art = metadata.artwork.setdefault(fallback, {})
            for key in ('poster', 'fanart'):
                match = next((images[key + ext] for ext in _ART_EXTENSIONS if images.get(key + ext)), None)
                if match:
                    art.setdefault(key, os.path.join(safe, match))
            if 'poster' in art:
                art.setdefault('thumb', art['poster'])
    if not documents or not _local_storage(safe):
        return
    from .local_sidecars import read_nfo
    remaining = 2 * 1024 * 1024
    for folder, name in visible:
        if cancelled():
            return
        if (folder and name not in metadata.discs) or name.lower().endswith('.strm'):
            continue
        document = documents.get(stems[name].casefold() + '.nfo')
        if not document and name == fallback:
            document = documents.get('movie.nfo')
        if document and 0 < document[1] <= remaining:
            remaining -= document[1]
            data = read_nfo(_path(root, document[0]))
            if data:
                metadata.setdefault(name, {}).update({
                    k: data[k] for k in ('title', 'year', 'season', 'episode') if data.get(k) is not None})


def _local_storage(path):
    """No NFO body reads on mounted network or cloud filesystems."""
    if os.name != 'posix':
        return True
    try:
        from .cd2_mounts import MAX_BYTES
        with open('/proc/self/mountinfo', encoding='utf-8') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return False
        nearest, local = -1, False
        for line in raw.splitlines():
            mount, _, fields = line.partition(' - ')
            prefix = mount.split()[4].replace(r'\040', ' ').rstrip('/')
            if len(prefix) <= nearest or not (path.rstrip('/') == prefix or path.startswith(prefix + '/')):
                continue
            nearest = len(prefix)
            kind, device, options = fields.split(' ', 2)
            # NTFS/exFAT USB disks can be block-backed FUSE. WSL exposes its
            # local drive letters over 9p, distinct from a remote 9p share.
            disk = kind in ('fuseblk', 'fuse.ntfs-3g', 'fuse.exfat') and device.startswith('/dev/')
            drive = (kind == '9p' and len(device) == 6 and device[1:] == r':\134'
                     and 'aname=drvfs;' in options and 'trans=fd' in options)
            local = disk or drive or not kind.startswith(('fuse', 'nfs', 'cifs', 'smb', 'dav', '9p'))
        return local
    except (OSError, IndexError, ValueError):
        return False


def local_listing(path, *, page=slice(None), cancelled=lambda: False, after=''):
    """Keep only the requested sort window and one lookahead. No directory-wide stat."""
    metadata, sidecars, discs = _LocalMetadata(), [], []
    start = _order(after[:1] == 'd', after[1:]) if after else None
    # Embedded CE Python can use an ASCII filesystem codec. Kodi paths and
    # cloud filenames are UTF-8; a bytes scan avoids surrogate-escaped names
    # and also lets users enter a Chinese-named child directory. Windows keeps
    # its native Unicode path API. Do not change the process-wide locale.
    scan_path = os.fspath(path)
    if os.name == 'posix' and isinstance(scan_path, str):
        scan_path = scan_path.encode('utf-8')
    ending = os.fspath(path)
    ending = ending.decode('utf-8') if isinstance(ending, bytes) else ending
    parent = ending.rstrip('/\\').replace('\\', '/').rsplit('/', 1)[-1].casefold()

    def candidates(entries):
        companions = []
        for index, entry in enumerate(entries):
            if index % 64 == 0 and cancelled():
                return
            if page.stop is None and index >= MAX_DIRECTORY_ITEMS:
                raise LibraryError('DIRECTORY_TOO_LARGE')
            name = _name(entry)
            if not name or (hasattr(entry, 'is_symlink') and entry.is_symlink()):
                continue
            folder = entry.is_dir()
            if folder and name.casefold() in ('certificate', 'audio_ts'):
                companions.append((name, entry))
                continue
            if folder and name.casefold() in ('bdmv', 'video_ts'):
                relative = _disc_file(scan_path, name)
                if relative:
                    metadata.discs[name] = relative
            if not folder and name.lower().endswith(_ART_EXTENSIONS + ('.nfo',)):
                if len(sidecars) <= MAX_DIRECTORY_ITEMS:
                    sidecars.append(entry)
                continue
            if not folder and (parent, name.casefold()) in (('bdmv', 'index.bdmv'), ('video_ts', 'video_ts.ifo')):
                discs.append(entry)
                continue
            if directory_item(folder, name, pointers=True):
                key = _order(folder, name)
                if not start or key > start:
                    yield key, entry
        # Suppress companion folders only when a matching disc index exists.
        present = {name.casefold() for name in metadata.discs}
        for name, entry in companions:
            sibling = 'bdmv' if name.casefold() == 'certificate' else 'video_ts'
            key = _order(True, name)
            if sibling not in present and (not start or key > start):
                yield key, entry

    with os.scandir(scan_path) as entries:
        window = nsmallest((page.stop or MAX_DIRECTORY_ITEMS) + 1, candidates(entries), key=lambda row: row[0])
    if cancelled():
        return (), metadata
    if len(discs) == 1:
        info = discs[0].stat(follow_symlinks=False)
        if _ordinary_file(info) and info.st_size > 0:
            return ((False, _name(discs[0])),), metadata
    listing = tuple((not is_file, name) for (is_file, _, name), _ in window)
    visible = listing[page]
    if page.stop and len(listing) > page.stop and visible:
        folder, name = visible[-1]
        metadata.after = ('d' if folder else 'f') + name
    for (is_file, _, name), entry in window[page]:
        if cancelled():
            return (), metadata
        if is_file:
            try:
                info = entry.stat()
                metadata[name] = file_info(info.st_size, datetime.fromtimestamp(info.st_mtime).isoformat())
            except (OSError, ValueError, OverflowError):
                pass
    fallback = ''
    if len(metadata.discs) == 1:
        disc = next(iter(metadata.discs))
        if (True, disc) in visible:
            fallback = disc
    elif not after and len(listing) == 1 and not listing[0][0] and visible:
        fallback = listing[0][1]
    if len(sidecars) > MAX_DIRECTORY_ITEMS:
        # Huge poster folders get one more read of names, never 10,000 extra stats.
        sidecars.clear()
        with os.scandir(scan_path) as entries:
            selected = (entry for entry in entries if _name(entry).lower().endswith(_ART_EXTENSIONS + ('.nfo',)))
            _sidecars(scan_path, visible, selected, metadata, cancelled, fallback)
    else:
        _sidecars(scan_path, visible, sidecars, metadata, cancelled, fallback)
    if cancelled():
        return (), _LocalMetadata()
    return listing, metadata
