"""Browse one registered NAS share through stock Kodi. No address crosses IPC."""
from contextlib import closing
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

from bobbi_core.library_contract import SCHEMES, LibraryError, MAX_DIRECTORY_ITEMS, joined_path, relative_path
from .libraries import ProfileRegistryGate
from .library_listing import media_listing, native_listing


def kodi_listing(path):
    """Read sizes and dates in the same Kodi request, never stat each sibling."""
    from .kodi import rpc
    try:
        result = rpc('Files.GetDirectory', dict(directory=path, media='files',
                     properties=['size', 'lastmodified'], limits=dict(start=0, end=MAX_DIRECTORY_ITEMS + 1)))
        return native_listing(dict(result=result), path)
    except LibraryError:
        raise
    except (AttributeError, TypeError, ValueError, RuntimeError):
        import xbmcvfs
        return media_listing(path, *xbmcvfs.listdir(path)), {}


class SharedDirectory:
    """One short-lived directory snapshot per Host. A blocked share cannot take all slots."""
    def __init__(self, root, current):
        self.registry = ProfileRegistryGate(root, current)
        self.current = current
        self.slots = BoundedSemaphore(2)
        self.snapshot = None

    def _source(self, source, rev):
        with closing(self.registry.open(read_only=True, timeout=.1)) as store:
            record, revision = store.source_snapshot(source)
        if (not self.current() or revision != rev or record.kind != 'vfs'
                or urlsplit(record.location).scheme not in SCHEMES):
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        return record

    def read(self, source, rev, relative, offset, limit):
        from .runtime import MAX_MESSAGE_BYTES, encode_message
        key = source, rev, relative_path(relative)
        if (type(offset) is not int or not 0 <= offset < MAX_DIRECTORY_ITEMS
                or type(limit) is not int or not 1 <= limit <= 200):
            raise LibraryError('INVALID_VALUE')
        if not self.slots.acquire(blocking=False):
            raise OSError('Directory busy')
        try:
            record = self._source(source, rev)
            cached = self.snapshot
            if cached and key == cached[0] and monotonic() < cached[1]:
                rows = cached[2]
            else:
                path = joined_path(record, relative).rstrip('/') + '/'
                listing, info = kodi_listing(path)
                # Keep only the public sibling projection, never the response paths.
                rows = [encode_message([folder, name, info.get(name)]) for folder, name in listing]
                self._source(source, rev)
                if sum(map(len, rows)) <= 2 * 1024 * 1024:
                    self.snapshot = key, monotonic() + 12, rows
            # Long UTF-8 names can exhaust IPC before reaching the visible row limit.
            end, budget = offset, MAX_MESSAGE_BYTES - 128
            for row in rows[offset:offset + limit]:
                budget -= len(row) + 1
                if budget < 0:
                    break
                end += 1
            if end == offset and end < len(rows):
                raise LibraryError('DIRECTORY_TOO_LARGE')
            from json import loads
            return dict(items=loads(b'[' + b','.join(rows[offset:end]) + b']'),
                        next=end if end < len(rows) else None)
        finally:
            self.slots.release()


def read_page(binding, source, revision, relative, offset, limit, cancelled):
    runtime = binding.root() / 'runtime.json'
    if not runtime.is_file():
        return None  # The library also runs independently of the optional Host.
    # The standalone directory needs no HTTP service. Resolve its transport
    # only for this request, after confirming that a Host is registered.
    from .runtime import bind_call
    binding.require_current()
    try:
        result = bind_call(runtime)('library_directory',
            dict(source=source, rev=revision, relative=relative, offset=offset, limit=limit),
            timeout=27, cancelled=cancelled)
    except InterruptedError:
        return (), {}, None
    except (OSError, ValueError, RuntimeError):
        raise LibraryError('SOURCE_UNAVAILABLE') from None
    binding.require_current()
    rows = result['items']
    return (tuple((folder, name) for folder, name, _ in rows),
            {name: info for _, name, info in rows if info}, result['next'])
