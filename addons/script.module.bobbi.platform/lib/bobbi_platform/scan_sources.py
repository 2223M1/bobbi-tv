"""One static CD2 mounted-path port, using existing Registry/mount evidence.

Not an SMB/NFS/WebDAV driver or a second login service. Cancellation/deadline
checks surround filesystem calls; Python cannot preempt a blocked FUSE syscall.
No stat evidence is promoted to a cryptographic identity or resume guarantee.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from threading import Event
import time

from bobbi_core import typed_ref
from bobbi_core.disc_media import disc_entry, disc_root
from bobbi_core.filename_semantics import STRONG
from bobbi_core.file_ref import from_selected
from bobbi_core.server_ref import MAX_ITEM_FILES
from . import cd2_mounts
from .libraries import ProfileRegistryGate, joined_path, VIDEO_EXTENSIONS, MAX_DIRECTORY_ITEMS
from .pan_providers import descriptor


def native_path(value):
    """Match existing local_listing on CE builds using an ASCII FS codec."""
    value = os.fspath(value)
    return value.encode('utf-8') if os.name == 'posix' and isinstance(value, str) else value


def mount_records():
    """Mount IDs + kernel boot ID distinguish detach/re-attach at one path."""
    try:
        with Path('/proc/self/mountinfo').open(encoding='utf-8') as stream:
            raw = stream.read(cd2_mounts.MAX_BYTES + 1)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()
        if not re.fullmatch('[0-9a-f-]{36}', boot):
            return ()
        allowed = set(cd2_mounts.parse_mounts(raw))
        result = []
        for line in raw.splitlines():
            before, _, after = line.partition(' - ')
            fields = before.split()
            if len(fields) < 6:
                continue
            path = cd2_mounts.mount_path(fields[4])
            if path in allowed:
                result.append(dict(path=path, generation=typed_ref.digest(boot, before, after)))
        return tuple(result)
    except (OSError, UnicodeError, ValueError):
        return ()


class NativePort:
    """Source-specific account CAS and native pagination proof, no traversal."""
    mounted = False

    def __init__(self, pans, index=None):
        self.pans = pans
        self.index = index

    def _page_files(self, expected, files):
        # Directory proof always counts item IDs. A listing with a different
        # Part or a missing sibling must still traverse the full item.
        if not files or self.index is None:
            return {}
        candidates = {}
        for item, (row, description) in files.items():
            if not description or not row['name'].lower().endswith(tuple(VIDEO_EXTENSIONS)):
                continue
            # Episode IDs identify the video, not the parent show. Re-read a
            # sparse listing instead of erasing the last server match.
            ids = description['ids']
            if description['item_type'] == 'episode':
                if 'series_tmdb' not in ids or description['season'] is None or description['episode'] is None:
                    continue
            elif 'tmdb' not in ids:
                continue
            ref = from_selected(expected, row, 'item:' + item)
            candidates[item] = dict(directory=None, reference=ref, description=description)
        if not candidates:
            return {}
        server = next(iter(candidates.values()))['reference']['namespace']
        known = self.index.server_members(expected, server, candidates)
        return {'item:' + key: row for key, row in candidates.items()
                if key not in known or known[key] == {row['reference']['id']}}

    def scan(self, expected, task, cancel, **budget):
        return self.pans.scan_operation(expected, task, **budget)

    def check(self, operation, local=False):
        operation.check()

    def publish(self, expected, write):
        return self.pans.accounts.run_if_current(expected, write)

    def revoked(self, expected):
        try:
            return not self.pans.accounts.is_current(expected)
        except OSError:
            # A busy registry during failure reporting proves no revocation.
            # Preserve the original failure and let the worker close its job.
            return False

    def page(self, operation, expected, parent, page, cursor, *, frontier_check=None):
        operation._last_scan_page_meta = None
        operation.frontier_verifier = frontier_check
        inferred_115_total = None
        try:
            result = self.pans.list_for_scan(expected, parent, page, cursor, operation=operation, size=20)
        finally:
            operation.frontier_verifier = None
            dirs_115 = getattr(operation, '_115_directories', None)
            if isinstance(dirs_115, dict):
                if parent in dirs_115 and isinstance(dirs_115[parent], tuple) and dirs_115[parent]:
                    inferred_115_total = dirs_115[parent][0]
                dirs_115.clear()
            operation._single_dir_window = None
        rows = result['items']
        limit = MAX_ITEM_FILES if hasattr(operation, 'server_roots') else 20
        if type(rows) is not list or len(rows) > limit:
            raise ValueError('SCAN_INVALID_PAGE')
        meta = getattr(operation, '_last_scan_page_meta', None)
        operation._last_scan_page_meta = None
        declared_total = result.get('declared_total')
        if declared_total is None and isinstance(meta, dict):
            declared_total = meta.get('declared_total')
        if declared_total is None and inferred_115_total is not None:
            declared_total = inferred_115_total
        has_more = result.get('has_more') is True
        if callable(frontier_check) and not getattr(frontier_check, 'verified', False):
            frontier_check(
                parent,
                rows,
                page=page,
                size=20,
                total=declared_total,
                has_more=has_more,
                from_adapter=(inferred_115_total is not None),
            )
        entries = []
        inline = self._page_files(expected, result.get('catalog_files'))
        excluded = bool(result.get('excluded_versions'))
        descriptions = result.get('catalog_descriptions', {})
        if type(descriptions) is not dict or set(descriptions) - {row.get('file_id') for row in rows}:
            raise ValueError('SCAN_INVALID_PAGE')
        for row in rows:
            if row.get('leaf_container') and row['file_id'] in inline:
                entries.append(inline[row['file_id']])
            elif row.get('directory') is True:
                entries.append(dict(
                    directory=row[descriptor(expected['provider']).parent_field],
                    reference=None,
                    leaf_container=bool(row.get('leaf_container')),
                ))
            else:
                reference = (from_selected(expected, row, parent)
                    if any(row.get('name', '').lower().endswith(ext) for ext in VIDEO_EXTENSIONS) else None)
                if reference is None and row.get('server_id'):
                    excluded = True
                entry = dict(directory=None, reference=reference)
                if reference is not None and row['file_id'] in descriptions:
                    entry['description'] = descriptions[row['file_id']]
                entries.append(entry)
        return dict(items=entries, signature=tuple((r.get('file_id'), r.get('directory')) for r in rows),
                    has_more=has_more, next_cursor=result.get('next_cursor'),
                    excluded_versions=excluded,
                    declared_total=declared_total,
                    **({'catalog_parents': result.get('catalog_parents', ())}
                       if getattr(operation, 'server_roots', ()) else {}))


class MountedPort:
    mounted = True
    capabilities = dict(reference_kind='mounted_path', identity_policy='registry_root_relative_path',
        enumeration=True, stat=True, cancellation='between_io', completeness='closed_directory_iterators',
        replay_cursor=False, authority='existing_cd2_mount', device_verified=False,
        strong_content_identity=False, exact_resume=False)

    def __init__(self, root, mounts=mount_records, clock=time.monotonic):
        self.root, self.mounts, self.clock = Path(root), mounts, clock
        self.registry = ProfileRegistryGate(self.root)

    def source(self, source_id):
        store = self.registry.open()
        try:
            return store.get(source_id)
        finally:
            store.close()

    def registration(self, source_id):
        """Name and scope share one registry read. No filesystem or playback checks."""
        source = self.source(source_id)
        return source, self.source_scope(source)

    def scope(self, source_id):
        return self.registration(source_id)[1]

    @staticmethod
    def source_scope(source):
        if (source.kind != 'vfs' or source.username or source.password or
                not (source.location.startswith('/') or re.match(r'^[A-Za-z]:[/\\]', source.location))):
            raise ValueError('CATALOG_SOURCE_UNSUPPORTED')
        return dict(reference_kind='mounted_path', source_id=source.id,
                    namespace=typed_ref.digest('cd2', source.location), generation='')

    def snapshot(self, expected):
        source = self.source(expected['source_id'])
        current = self.source_snapshot(source, self.mounts())
        if current['namespace'] != expected['namespace']:
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        return current

    @classmethod
    def source_snapshot(cls, source, mounts):
        """Reuse one kernel mount snapshot without stat/listing the FUSE root."""
        current = cls.source_scope(source)
        root = source.location.rstrip('/\\')
        mounts = [row for row in mounts if root == row['path'] or root.startswith(row['path'].rstrip('/') + '/')]
        if mounts:
            mount = max(mounts, key=lambda row: len(row['path']))
            current['generation'] = typed_ref.digest(current['namespace'], mount['generation'])
        return current

    def publish(self, expected, write):
        current = self.snapshot(expected)
        if expected.get('generation') and current != expected:
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        return write()

    def revoked(self, expected):
        return False  # Mount failures keep their explicit source error code.

    def check(self, operation, local=False):
        operation.check(validate_authority=not local)

    def page(self, operation, expected, parent, page, cursor, *, frontier_check=None):
        result = operation.list_page(parent)
        items = [dict(directory=row['relative'] if row['directory'] else None,
                      reference=row.get('reference')) for row in result['items']]
        if expected['reference_kind'] == 'local_path':
            for item in items:
                if item['reference']:
                    item['nfo'] = operation.local_nfo(item['reference'])
        return dict(items=items,
                    # A closed iterator, not repeated filenames, proves paging.
                    signature=None, has_more=result['has_more'], next_cursor=None)

    def scan(self, expected, task, cancel, **budget):
        return self.open_scan(expected, cancel, seconds=budget['seconds'],
                              max_pages=budget['max_pages'], max_items=budget['max_items'])

    def describe(self, source_id):
        source = self.source(source_id)
        authority = self.source_snapshot(source, self.mounts())
        root = source.location.rstrip('/\\')
        # Only kernel-observed CD2 local mounts qualify. A similarly named
        # folder, credential URL or ordinary registered NAS does not.
        if not authority['generation']:
            raise ValueError('CATALOG_SOURCE_UNAVAILABLE')
        path = native_path(root)
        if os.path.islink(path) or not os.path.isdir(path):
            raise ValueError('CATALOG_SOURCE_UNAVAILABLE')
        if os.path.realpath(path) != os.path.abspath(path):
            raise ValueError('CATALOG_SOURCE_UNSUPPORTED')
        return source, authority

    def require(self, authority):
        source, current = self.describe(authority['source_id'])
        if current != authority:
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        return source

    def path(self, source, relative):
        typed_ref.relative(relative, empty=True)
        root = os.path.realpath(native_path(source.location))
        # Resolve each ancestor under this registration. A link to an ancestor
        # or to a different source cannot enlarge this traversal.
        seen = {root}
        probe = root
        for part in relative.split('/') if relative else ():
            probe = os.path.join(probe, native_path(part))
            resolved = os.path.realpath(probe)
            try:
                if (os.path.commonpath((root, resolved)) != root or resolved in seen
                        or os.path.islink(resolved)):
                    raise ValueError
            except ValueError:
                raise ValueError('CATALOG_REFERENCE_INVALID') from None
            seen.add(resolved)
            probe = resolved
        return probe

    @contextmanager
    def open_scan(self, authority, cancel=None, seconds=1800, max_pages=1200, max_items=12000):
        session = MountedSession(self, authority, cancel or Event(), seconds, max_pages, max_items)
        try:
            session.check()
            yield session
        finally:
            session.close()

    def select_reference(self, authority, reference, session, live, allow_changed=False):
        """Select a live sibling, then re-stat it before issuing a ticket."""
        while True:
            live()
            page = session.list_page(reference['parent'])
            for row in page['items']:
                current = row.get('reference')
                if current and current['id'] == reference['id']:
                    if not allow_changed and not typed_ref.same_observation(reference, current):
                        raise ValueError('CATALOG_FILE_CHANGED')
                    self.stat_by_reference(authority, current, session.check)
                    return current
            if not page['has_more']:
                raise ValueError('CATALOG_FILE_CHANGED')

    def stat_by_reference(self, authority, reference, check=lambda: None):
        reference = typed_ref.validate(reference)
        check()
        source = self.require(authority)
        if (reference['reference_kind'], reference['source_id'], reference['namespace']) != (
                authority['reference_kind'], authority['source_id'], authority['namespace']):
            raise ValueError('CATALOG_REFERENCE_INVALID')
        path = self.path(source, reference['relative'])
        info = os.stat(path, follow_symlinks=False)
        check()
        self.require(authority)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('CATALOG_FILE_CHANGED')
        current = typed_ref.observed(authority, reference['relative'], info)
        if not typed_ref.same_observation(reference, current):
            raise ValueError('CATALOG_FILE_CHANGED')
        return current


class LocalPort(MountedPort):
    """One ordinary local Registry source, sharing bounded path I/O only.

    No remote VFS protocols or kernel mount authority are implied. Read-only
    scope/query/cancel inspect configuration, never stat a potentially blocked
    root. Every scan and play admission still checks the actual root and file.
    """
    capabilities = dict(MountedPort.capabilities, reference_kind='local_path',
                        authority='registered_local_root', device_verified=False)

    @staticmethod
    def source_scope(source):
        MountedPort.source_scope(source)  # Same strict absolute-local configuration boundary.
        return dict(reference_kind='local_path', source_id=source.id,
                    namespace=typed_ref.digest('local', source.location), generation='')

    @classmethod
    def source_snapshot(cls, source, mounts):
        current = cls.source_scope(source)
        root = source.location.rstrip('/\\')
        if any(root == row['path'] or root.startswith(row['path'].rstrip('/') + '/') for row in mounts):
            raise ValueError('CATALOG_SOURCE_UNSUPPORTED')
        current['generation'] = typed_ref.digest('local-config', source.id, current['namespace'])
        return current

    def describe(self, source_id):
        source = self.source(source_id)
        authority = self.source_snapshot(source, self.mounts())
        path = native_path(source.location)
        path = os.path.realpath(path)
        if not os.path.isdir(path):
            raise ValueError('CATALOG_SOURCE_UNAVAILABLE')
        info = os.stat(path, follow_symlinks=False)
        authority['root_signature'] = dict(device=info.st_dev, inode=info.st_ino)
        return source, authority

    def publish(self, expected, write):
        # Full root stat was checked outside the catalog owner lock; local
        # publication only rechecks Registry configuration, never blocking I/O.
        current = self.snapshot(expected)
        if any(current[key] != expected[key] for key in current):
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        return write()


class MountedSession:
    def __init__(self, port, authority, cancelled, seconds, max_pages, max_items):
        self.port, self.authority, self.cancelled = port, authority, cancelled
        self.deadline = port.clock() + seconds
        self.max_pages, self.max_items = max_pages, max_items
        self.pages = self.items = 0
        self.iterator = self.parent = None
        self.directory_count = 0
        self.sidecars = {}

    def check(self, validate_authority=True):
        if self.cancelled.is_set():
            raise ValueError('CATALOG_SCAN_STOPPED')
        if self.port.clock() >= self.deadline:
            raise ValueError('CATALOG_RECHECK_INCOMPLETE')
        if validate_authority:
            self.port.require(self.authority)

    def list_page(self, parent):
        self.check()
        if self.pages >= self.max_pages or self.items >= self.max_items:
            raise ValueError('CATALOG_RECHECK_INCOMPLETE')
        if self.iterator is None:
            self.source = source = self.port.require(self.authority)
            self.sidecars.clear()
            marker = self._disc(parent)
            if marker:
                self.check()
                self.items += 1
                self.pages += 1
                return dict(items=[dict(directory=False, reference=marker)], has_more=False)
            self.iterator = os.scandir(self.port.path(source, parent))
            self.parent, self.directory_count = parent, 0
        elif self.parent != parent:
            raise ValueError('CATALOG_QUERY_INVALID')
        rows, complete = [], False
        for _ in range(20):
            self.check(False)
            entry = next(self.iterator, None)
            if entry is None:
                complete = True
                self.close()
                break
            self.directory_count += 1
            self.items += 1
            if self.directory_count > MAX_DIRECTORY_ITEMS or self.items > self.max_items:
                raise ValueError('CATALOG_RECHECK_INCOMPLETE')
            name = entry.name.decode('utf-8') if isinstance(entry.name, bytes) else entry.name
            child = parent + '/' + name if parent else name
            typed_ref.relative(child)
            if entry.is_symlink():
                try:
                    resolved = self.port.path(self.source, child)
                    info = os.stat(resolved, follow_symlinks=False)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except ValueError as error:
                    if str(error) != 'CATALOG_REFERENCE_INVALID':
                        raise
                    # Circular links within the registration are harmless. A
                    # different root remains an incomplete, non-withdrawing scan.
                    root = os.path.realpath(native_path(self.source.location))
                    if os.path.commonpath((root, os.path.realpath(entry.path))) != root:
                        raise ValueError('CATALOG_SOURCE_UNSUPPORTED') from None
                    continue
            else:
                # Windows DirEntry.stat reports zero inode/device in CPython.
                info = (os.stat(entry.path, follow_symlinks=False) if os.name == 'nt'
                        else entry.stat(follow_symlinks=False))
            if stat.S_ISDIR(info.st_mode):
                rows.append(dict(directory=True, relative=child))
            elif stat.S_ISREG(info.st_mode) and any(name.lower().endswith(ext) for ext in VIDEO_EXTENSIONS):
                rows.append(dict(directory=False, reference=typed_ref.observed(self.authority, child, info)))
            elif stat.S_ISREG(info.st_mode) and name.lower().endswith('.strm'):
                rows.append(dict(directory=False, relative=child, reference=None))
            else:
                rows.append(dict(directory=False, reference=None))
        self.check()
        self.pages += 1
        return dict(items=rows, has_more=not complete)

    def _disc(self, parent):
        # Probe only actual disc folders. A directory name alone never hides
        # ordinary files, and an index gets the exact same recheck as a video.
        names = {'bdmv': ('index.bdmv', 'INDEX.BDMV'),
                 'video_ts': ('VIDEO_TS.IFO', 'video_ts.ifo')}.get(parent.rsplit('/', 1)[-1].casefold(), ())
        for name in names:
            child = parent + '/' + name
            try:
                info = os.stat(self.port.path(self.source, child), follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size:
                return typed_ref.observed(self.authority, child, info)
        return None

    def _read_nfo(self, relative):
        from .local_sidecars import read_nfo
        self.check(False)
        try:
            path = native_path(joined_path(self.source, relative))
            if not stat.S_ISREG(os.stat(path, follow_symlinks=False).st_mode):
                return None
            # Reuse the Registry root/ancestor checks before opening any file.
            return read_nfo(self.port.path(self.source, relative))
        except (OSError, ValueError):
            return None  # An unreadable optional sidecar cannot fail the scan.

    def local_nfo(self, ref):
        """Only the local scan reads sidecars. Play rechecks never touch them."""
        relative = ref['relative']
        folder = disc_root(relative) if disc_entry(relative) else ref['parent']
        prefix = folder + '/' if folder else ''
        if disc_entry(relative):
            return self._read_nfo(prefix + 'movie.nfo') or self._read_nfo(relative.rpartition('.')[0] + '.nfo')
        direct = self._read_nfo(relative.rpartition('.')[0] + '.nfo')
        if direct and direct.get('tmdb_id'):
            return direct
        if direct and direct['kind'] == 'tv' or any(pattern.search(ref['name']) for pattern in STRONG):
            if 'show' not in self.sidecars:
                show = self._read_nfo(prefix + 'tvshow.nfo')
                if not show and re.fullmatch(r'(?i)(?:season[ ._-]*|s)\d+', folder.rsplit('/', 1)[-1]):
                    grandparent = folder.rpartition('/')[0]
                    show = self._read_nfo((grandparent + '/' if grandparent else '') + 'tvshow.nfo')
                self.sidecars['show'] = show
            show = self.sidecars['show']
            if show and show['kind'] == 'tv' and not (direct and direct['kind'] != 'tv'):
                return dict(show, **{key: direct[key] for key in ('season', 'episode') if direct and direct.get(key) is not None})
        elif not direct:
            # A shared movie.nfo describes a single feature folder, never
            # every unrelated video or bonus in a multi-file directory.
            if 'movie' not in self.sidecars:
                movie = self._read_nfo(prefix + 'movie.nfo')
                if movie and movie['kind'] == 'movie':
                    try:
                        with os.scandir(self.port.path(self.source, folder)) as siblings:
                            count = 0
                            for number, sibling in enumerate(siblings):
                                self.check(False)
                                name = sibling.name.decode('utf-8') if isinstance(sibling.name, bytes) else sibling.name
                                count += int(name.lower().endswith(tuple(VIDEO_EXTENSIONS)))
                                if count > 1 or number >= MAX_DIRECTORY_ITEMS:
                                    movie = None
                                    break
                    except (OSError, UnicodeError):
                        movie = None
                self.sidecars['movie'] = movie if movie and movie['kind'] == 'movie' else None
            return self.sidecars['movie']
        return direct

    def close(self):
        if self.iterator is not None:
            self.iterator.close()
            self.iterator = None
