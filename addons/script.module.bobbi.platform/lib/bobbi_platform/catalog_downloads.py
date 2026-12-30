"""Idle CD2 observations feed the same personal 115 files as a manual scan."""
from contextlib import closing, contextmanager
import sqlite3
from threading import Thread
import time

from bobbi_core.file_ref import from_selected
from bobbi_core.preparation import scope_path
from bobbi_core.preparation_host import DOWNLOADS as ROOT
from .libraries import VIDEO_EXTENSIONS
from .pan_115_accounts import projected
from .pan_tokens import decimal
from .scan_sources import NativePort

DIRECTORIES, PAGES, SECONDS = 8, 40, 12
VIDEO_SUFFIXES = tuple(VIDEO_EXTENSIONS)


def _id(value):
    if not isinstance(value, str) or decimal(value) == '0':
        raise ValueError('SCAN_INVALID_PAGE')
    return value


def _folder(rows, path):
    matches = [r for r in rows if r['path'] == path or r['name'] == path.rsplit('/', 1)[-1]]
    if (len(matches) != 1 or matches[0]['directory'] is not True or matches[0]['forbidden']
            or matches[0]['path'] != path or matches[0]['name'] != path.rsplit('/', 1)[-1]):
        raise ValueError('CATALOG_SOURCE_UNAVAILABLE')
    return _id(matches[0]['file_id'])


def _read(provider, path, check):
    # ScopedProvider verifies the numeric 115 UID and configured CD2 account
    # before the listing. Check both again before accepting even an empty result.
    check()
    try:
        rows = provider.identified_files(path)
    finally:
        check()
    provider.account_scope()
    check()
    return rows


class IdleDownloads:
    def __init__(self):
        self.due = time.monotonic() + 60
        self.turn = None

    def interrupt(self):
        self.turn = None

    def tick(self, host, now):
        if (now < self.due or host.stopping.is_set()
                or host.index_worker and host.index_worker.is_alive()
                or host.catalog and host.catalog.worker and host.catalog.worker.is_alive()):
            return
        source = host.preparation.download_source()
        if not source:
            return
        self.due = now + 300
        turn = self.turn = object()
        host.index_worker = Thread(target=self._start, args=(host, source, turn), name='bobbi-catalog-open', daemon=True)
        try:
            host.index_worker.start()
        except RuntimeError:
            host.index_worker = None

    def _start(self, host, source, turn):
        account, factory = source
        def check():
            if (turn is not self.turn or host.stopping.is_set() or not host.idle or host.playing
                    or host.preparation.download_source() != source):
                raise ValueError('SCAN_IDLE_PAUSED')
        try:
            check()
            owner = host._catalog()
            expected = owner._guard(projected(account))
            with closing(owner.registry.open(read_only=True)) as store:
                bound = store.download_directory(expected)  # Removed sources stop before any CD2 IO.
            provider = factory()
            with closing(provider.session):
                parent = _folder(_read(provider, '/115open', check), ROOT)
            owner._profile()
            # Only first registration needs the writer. Open before the owner
            # and account fences, with a short busy timeout for foreground edits.
            with closing(owner.registry.open(read_only=bound is not None, timeout=.02)) as store, owner.lock:
                check()
                if owner.stop.is_set() or owner.worker and owner.worker.is_alive():
                    return
                port = DownloadsPort(owner.pans, factory, check, self)
                if bound is None:
                    row = port.publish(expected, lambda: store.download_directory(expected, parent, check))
                else:
                    row = store.download_directory(expected)
                    if row != bound or row['parent'] != parent:
                        return
                check()
                # The prefixed frontier key distinguishes a CD2 checkpoint from
                # the same directory's manual, native 115 pagination proof.
                owner._admit(port, expected, row['id'], parent + ':' + ROOT)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            if str(error) == 'SCAN_IDLE_PAUSED':
                self.due = time.monotonic() + 15
            # Other discovery failures retain the five-minute backoff.


class DownloadsPort(NativePort):
    # GetSubFiles returns a complete direct-child listing. Consume its local
    # pages consecutively before opening another directory, keeping just one.
    page_priority = 0

    def __init__(self, pans, factory, current, scheduler):
        super().__init__(pans)
        self.factory, self.current, self.scheduler = factory, current, scheduler
        self.parent, self.rows = None, None
        self.folders = {}
        self.skipped_items = False

    @contextmanager
    def scan(self, expected, task, cancel, **budget):
        budget.update(max_requests=DIRECTORIES, max_pages=PAGES, max_items=20 * PAGES, seconds=SECONDS)
        self.current()
        self.provider = self.factory()
        try:
            with closing(self.provider.session), self.pans.scan_operation(expected, task, **budget) as operation:
                yield operation
        except Exception as error:
            if str(error) in ('PAN_BUDGET_EXHAUSTED', 'SCAN_IDLE_PAUSED'):
                self.scheduler.due = time.monotonic() + 15
                raise ValueError('SCAN_IDLE_PAUSED') from None
            raise
        else:
            self.scheduler.due = time.monotonic() + 3600

    def check(self, operation, local=False):
        self.current()
        operation.check()

    def _directory(self, operation, path, fid=None):
        from .catalog_service import MAX_DIRECTORIES
        operation.consume_request()
        rows = _read(self.provider, path, lambda: self.check(operation))
        names, ids, readable = set(), set(), []
        for row in rows:
            name = row['name']
            if name in names or '/' in name or scope_path(row['path']) != path + '/' + name:
                raise ValueError('SCAN_INVALID_PAGE')
            names.add(name)
            # An inaccessible sibling can have no usable ID at all. Never
            # admit it, but retain the incomplete observation across turns.
            if row['forbidden']:
                self.skipped_items = True
                continue
            try:
                key = _id(row['file_id'])
            except ValueError:
                self.skipped_items = True
                continue
            if key == fid or key in ids:
                raise ValueError('SCAN_INVALID_PAGE')
            ids.add(key)
            if row['directory']:
                if len(self.folders) >= MAX_DIRECTORIES:
                    raise ValueError('SCAN_DIRECTORY_LIMIT')
                self.folders[row['path']] = key
            readable.append(row)
        return readable

    def page(self, operation, expected, parent, page, cursor, *, frontier_check):
        fid, _, path = parent.partition(':')
        _id(fid)
        if (scope_path(path) != ROOT and not path.startswith(ROOT + '/')) or len(parent) > 4096:
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        if operation.pages >= PAGES:
            raise ValueError('SCAN_IDLE_PAUSED')
        if self.parent != parent:
            self.rows = None
            # A checkpoint contains a path and an ID, not permission to trust a
            # same-name replacement. Revalidate resumed siblings once per parent.
            if path != ROOT and path not in self.folders:
                self._directory(operation, path.rsplit('/', 1)[0])
            if path != ROOT and self.folders.get(path) != fid:
                raise ValueError('CATALOG_AUTHORITY_CHANGED')
            self.parent, self.rows = parent, self._directory(operation, path, fid)
        offset, total = (page - 1) * 20, len(self.rows)
        rows = self.rows[offset:offset + 20]
        operation.consume_page(len(rows))
        more = offset + len(rows) < total
        frontier_check(parent, rows, page=page, size=20, total=total, has_more=more)
        items = []
        for row in rows:
            folder = reference = None
            if row['directory']:
                folder = row['file_id'] + ':' + row['path']
            elif row['name'].lower().endswith(VIDEO_SUFFIXES):
                selected = dict(directory=False, file_id=row['file_id'], name=row['name'],
                                size=row['bytes'], sha1=row['hashes'].get('sha1'))
                try:
                    reference = from_selected(expected, selected, fid)
                except ValueError as error:
                    if str(error) != 'FILE_REF_INVALID':
                        raise
                    self.skipped_items = True
            items.append(dict(directory=folder, reference=reference))
        return dict(items=items, has_more=more, declared_total=total, incremental=True,
                    skipped_items=self.skipped_items,
                    signature=tuple((r['file_id'], r['directory']) for r in rows))
