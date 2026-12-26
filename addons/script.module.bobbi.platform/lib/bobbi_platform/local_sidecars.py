"""Bounded local metadata reads for library listings and explicit chapter taps."""
import os
import stat


def ordinary_file(info):
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def checked_directory(path):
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


def local_storage(path, *, seek=False):
    """Classify the closest mount before reading any file contents."""
    if os.name != 'posix':
        return not seek
    try:
        from .cd2_mounts import MAX_BYTES, mount_path
        with open('/proc/self/mountinfo', encoding='utf-8') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return False
        nearest, local = -1, False
        for line in raw.splitlines():
            mount, _, fields = line.partition(' - ')
            prefix = mount_path(mount.split()[4]).rstrip('/')
            if len(prefix) < nearest or not (path.rstrip('/') == prefix or path.startswith(prefix + '/')):
                continue
            if len(prefix) == nearest:  # Stacked mounts do not prove which file is visible.
                local = False
                continue
            nearest = len(prefix)
            kind, device, options = fields.split(' ', 2)
            if seek:
                local = kind in ('ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'f2fs', 'ntfs3', 'vfat', 'exfat', 'tmpfs')
                continue
            # NTFS/exFAT USB disks can be block-backed FUSE. WSL exposes its
            # local drive letters over 9p, distinct from a remote 9p share.
            disk = kind in ('fuseblk', 'fuse.ntfs-3g', 'fuse.exfat') and device.startswith('/dev/')
            drive = (kind == '9p' and len(device) == 6 and device[1:] == r':\134'
                     and 'aname=drvfs;' in options and 'trans=fd' in options)
            local = disk or drive or not kind.startswith(('fuse', 'nfs', 'cifs', 'smb', 'dav', '9p'))
        return local
    except (OSError, IndexError, ValueError):
        return False


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _read(path, limit, *, whole):
    before = os.stat(path, follow_symlinks=False)
    if not ordinary_file(before) or before.st_size <= 0 or (whole and before.st_size > limit):
        raise ValueError('METADATA_FILE_INVALID')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags | getattr(os, 'O_BINARY', 0)), 'rb') as stream:
        stamp = _stamp(before)
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError('METADATA_FILE_CHANGED')
        block = stream.read(limit)
        if (len(block) != min(limit, before.st_size) or _stamp(os.fstat(stream.fileno())) != stamp
                or _stamp(os.stat(path, follow_symlinks=False)) != stamp):
            raise ValueError('METADATA_FILE_CHANGED')
        return block, before.st_size


def read_nfo(path):
    from bobbi_core.catalog_match import NFO_BYTES, parse_nfo
    try:
        raw, _ = _read(path, NFO_BYTES, whole=True)
        return parse_nfo(raw)
    except (OSError, ValueError):
        return None


def local_chapters(path, seconds, markers):
    """Read at most 64 KiB of the playing local file. Never probe a URL or a cloud mount."""
    if (not markers or not isinstance(path, str) or not path.startswith('/') or path.startswith('//')
            or not path.lower().endswith('.mkv') or len(path) > 4096 or path != os.path.normpath(path)):
        return markers
    try:
        if not local_storage(path, seek=True):
            return markers
        raw = path.encode('utf-8')
        if not checked_directory(os.path.dirname(raw)):
            return markers
        from bobbi_core.matroska_qualification import refine_chapters
        block, size = _read(raw, 65536, whole=False)
        return refine_chapters(block, size, seconds, markers)
    except (OSError, ValueError):
        return markers
