"""Per-account LRU of verified file tables. No torrent/media bodies or URLs.

One preparation owner holds the account directory lock. Its IO and preflight
threads can share this index, but never a SQLite connection or mutable proof.
The original namespace remains the only one available to automatic discovery.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import RLock
import time
from uuid import uuid4

LIMIT = 2 * 1024 * 1024
MAX_ENTRIES = 64
BACKEND = 'MatriX.144.1'
SELECTED_BACKEND = 'MatriX.147'
_SUFFIX = {BACKEND: '.json', SELECTED_BACKEND: '.147.json'}
_ENTRY = re.compile(r'([0-9a-f]{40})(\.147)?\.json')
_TOUCH_INTERVAL_NS = 30 * 1_000_000_000


def file_table_digest(files):
    """The intake ledger binds the ordered file table, including actual IDs."""
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def normalized(metadata):
    if not isinstance(metadata, dict):
        raise ValueError('A file table object is required')
    source = metadata.get('hash')
    files = metadata.get('file_stats')
    title = metadata.get('title', '')
    if (not isinstance(source, str) or not re.fullmatch('[0-9a-f]{40}', source)
            or not isinstance(title, str) or len(title) > 4096 or not isinstance(files, list)
            or not 1 <= len(files) <= 4096):
        raise ValueError('Invalid bounded immutable metadata')
    seen_ids, seen_paths = set(), set()
    for f in files:
        if (not isinstance(f, dict) or set(f) != {'id', 'path', 'length'} or type(f['id']) is not int
                or f['id'] < 0 or type(f['length']) is not int or f['length'] < 0
                or not isinstance(f['path'], str) or not 0 < len(f['path']) <= 4096
                or f['path'].startswith('/') or '\\' in f['path'] or '\x00' in f['path']
                or any(p in ('', '.', '..') for p in f['path'].split('/'))):
            raise ValueError('Cache stores only exact file tuples')
        if f['id'] in seen_ids or f['path'] in seen_paths:
            raise ValueError('Cache file identities must be unique')
        seen_ids.add(f['id'])
        seen_paths.add(f['path'])
    value = dict(hash=source, title=title, file_stats=files)
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    if len(raw) > LIMIT:
        raise ValueError('Metadata cache entry budget')
    return value, raw


@dataclass
class _Entry:
    accessed: int
    fingerprint: bytes = b''  # SHA-256 of the entire verified on-disk envelope.
    touched: int = 0
    fresh: bool = True


class MetadataCache:
    def __init__(self, root):
        self.root = Path(root)
        if any(p.is_symlink() for p in (self.root, *self.root.parents)):
            raise ValueError('No symlink metadata cache')
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._lock = RLock()
        self._pins = frozenset()
        self._scan()

    def _scan(self):
        entries = []
        with os.scandir(self.root) as files:
            for entry in files:
                match = _ENTRY.fullmatch(entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                key = match[1], SELECTED_BACKEND if match[2] else BACKEND
                entries.append((entry.stat(follow_symlinks=False).st_mtime_ns, key))
                if len(entries) > MAX_ENTRIES:
                    break  # A foreign over-budget directory is not a cleanup request.
        self._order = OrderedDict((key, _Entry(stamp)) for stamp, key in sorted(entries))
        self._directory_stamp = self.root.stat().st_mtime_ns

    def take_available(self):
        """One owner wakes waiting subtitle work on admission and restart."""
        with self._lock:
            sources = set()
            for (source, _), entry in self._order.items():
                if entry.fresh:
                    sources.add(source)
                    entry.fresh = False
            return sources

    def set_pins(self, sources):
        """Called by the ledger owner, before dispatching an IO writer."""
        with self._lock:
            self._pins = frozenset(source for source, _ in self._order if source in sources)

    def pin(self, source):
        """Protect a request admitted while an older IO operation is in flight."""
        if any((source, backend) in self._order for backend in _SUFFIX):
            self._pins = self._pins.union((source,))

    def indexed(self, source):
        """Scheduling hint for a default cache read. Only load() proves identity."""
        return (source, BACKEND) in self._order

    @property
    def full(self):
        return len(self._order) >= MAX_ENTRIES

    def all_pinned(self, source):
        """The two file-ID namespaces for the same hash never displace each other."""
        with self._lock:
            return self.full and all(h == source or h in self._pins for h, _ in self._order)

    def _path(self, source, backend):
        if (not isinstance(source, str) or not re.fullmatch('[0-9a-f]{40}', source)
                or not isinstance(backend, str) or backend not in _SUFFIX):
            raise ValueError('Exact metadata hash and backend required')
        return self.root / (source + _SUFFIX[backend])

    def _read(self, path, source, backend):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT + 1024:
            raise ValueError('Invalid metadata cache file')
        with path.open('rb') as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError('Metadata cache changed during read')
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError('Metadata cache size changed')
        # Always hash the actual bytes, including the backend and envelope.
        # Identical bytes already validated for this key need no re-encoding.
        entry = self._order.get((source, backend))
        fingerprint = hashlib.sha256(data).digest()
        try:
            document = json.loads(data)
        except RecursionError:
            raise ValueError('Invalid metadata cache document') from None
        if entry and entry.fingerprint == fingerprint:
            return document['metadata'], document['sha256'], fingerprint
        if (not isinstance(document, dict) or set(document) != {'schema', 'backend', 'sha256', 'metadata'}
                or type(document['schema']) is not int or document['schema'] != 1
                or document['backend'] != backend or not isinstance(document['metadata'], dict)):
            raise ValueError('Metadata cache format/backend drift')
        value, raw = normalized(document['metadata'])
        if (value != document['metadata'] or value['hash'] != source
                or hashlib.sha256(raw).hexdigest() != document['sha256']):
            raise ValueError('Metadata cache identity/integrity failed')
        self._check_ids(value, backend)
        return value, document['sha256'], fingerprint

    @staticmethod
    def _check_ids(value, backend):
        if backend == SELECTED_BACKEND and any(row['id'] < 1 for row in value['file_stats']):
            raise ValueError('MatriX.147 requires one-based file IDs')

    def _next_stamp(self, observed):
        # A file's creation mtime can tie or lag the preceding explicit touch.
        last = next(reversed(self._order.values()), None)
        return max(observed, last.accessed + 1000) if last else observed

    def _touch(self, path, entry):
        try:
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (not entry.touched or abs(info.st_mtime_ns - entry.touched) < 1000)):
                stamp = entry.accessed
                if os.utime in os.supports_follow_symlinks:
                    os.utime(path, ns=(stamp, stamp), follow_symlinks=False)
                else:  # Windows lacks the no-follow flag.
                    os.utime(path, ns=(stamp, stamp))
                entry.touched = stamp
        except (OSError, NotImplementedError):
            pass  # A read-only cache can still provide a verified proof.

    def close(self):
        """Flush recency only. A forced exit can lose recent touches, never identity."""
        with self._lock:
            for key, entry in self._order.items():
                if entry.touched and entry.accessed != entry.touched:
                    self._touch(self._path(*key), entry)

    def _load(self, source, backend, *, table=None, release=None):
        path = self._path(source, backend)
        key = source, backend
        try:
            value, digest, fingerprint = self._read(path, source, backend)
        except FileNotFoundError:
            self._order.pop(key, None)
            return None
        if ((table is not None and file_table_digest(value['file_stats']) != table)
                or (release is not None and digest != release)):
            return None
        entry = self._order.get(key)
        if entry and next(reversed(self._order)) != key:
            # Exact in-memory ordering. Coalesce repeated proof reads to avoid
            # metadata writes on every cloud, subtitle and font verification.
            entry.accessed = self._next_stamp(time.time_ns())
            if entry.accessed - entry.touched >= _TOUCH_INTERVAL_NS:
                self._touch(path, entry)
            self._order.move_to_end(key)
        if entry:
            entry.fingerprint = fingerprint
        if backend != BACKEND:
            value['backend'] = backend
        return value

    def load(self, source, *, backend=BACKEND):
        with self._lock:
            return self._load(source, backend)

    def load_selected(self, source, table, *, manual):
        """Never reinterpret a file ID or use 147 evidence for automatic work."""
        if not isinstance(table, str) or not re.fullmatch('[0-9a-f]{64}', table):
            raise ValueError('Original file table digest required')
        with self._lock:
            value = self._load(source, BACKEND, table=table)
            if value is None and manual is True:
                value = self._load(source, SELECTED_BACKEND, table=table)
            return value

    def load_release(self, source, digest):
        """A published subtitle pins its original normalized metadata digest."""
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('Original release digest required')
        with self._lock:
            return (self._load(source, BACKEND, release=digest)
                    or self._load(source, SELECTED_BACKEND, release=digest))

    def _victim(self, source):
        for key in self._order:
            if key[0] == source or key[0] in self._pins:
                continue
            path = self._path(*key)
            try:
                self._read(path, *key)  # Only remove our own valid envelopes.
            except (OSError, ValueError):
                continue
            if key[0] not in self._pins:
                return key
        return None

    def _publish(self, tmp, path, victim):
        if not victim:
            os.replace(tmp, path)
            return
        # Preserve the old table through both publication and cleanup. Neither
        # a failed exchange nor an interruption creates a 65th cache entry.
        previous, backup = self._path(*victim), tmp.with_suffix('.retired')
        previous.rename(backup)
        published = False
        try:
            os.replace(tmp, path)
            published = True
            backup.unlink()
        except BaseException:
            if published:
                path.rename(tmp)
            backup.rename(previous)
            raise
        del self._order[victim]

    def store(self, metadata):
        value, raw = normalized(metadata)
        backend = metadata.get('backend', BACKEND)
        key = value['hash'], backend
        path = self._path(*key)
        self._check_ids(value, backend)
        with self._lock:
            existing = self._load(*key)
            if existing is not None:
                # The same torrent can be registered under a translated
                # display title. Keep the original envelope (and subtitle
                # proof) intact. Only the bound, ordered file table matters.
                if existing['file_stats'] != value['file_stats']:
                    raise ValueError('An existing torrent cache entry is immutable')
                return True
            if self.root.stat().st_mtime_ns != self._directory_stamp:
                self._scan()
            if len(self._order) > MAX_ENTRIES or self.all_pinned(key[0]):
                return False
            document = dict(schema=1, backend=backend, sha256=hashlib.sha256(raw).hexdigest(), metadata=value)
            tmp = self.root / (value['hash'] + '.' + uuid4().hex + '.partial')
            stream = tmp.open('xb')
            try:
                with stream:
                    stream.write(json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                actual, _, fingerprint = self._read(tmp, *key)
                if actual != value:
                    raise ValueError('Persisted metadata proof failed')
                # Consult the latest pins after fsync, including late requests.
                victim = self._victim(key[0]) if self.full else None
                if self.full and not victim:
                    tmp.unlink()
                    return False
                self._publish(tmp, path, victim)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            recorded = path.stat().st_mtime_ns
            entry = _Entry(self._next_stamp(recorded), fingerprint)
            if entry.accessed != recorded:
                self._touch(path, entry)
            self._order[key] = entry
            self._directory_stamp = self.root.stat().st_mtime_ns
            return True
