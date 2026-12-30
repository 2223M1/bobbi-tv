"""Bounded server hints share the foreground scanner's worker and publication locks."""
from collections import OrderedDict, deque
from contextlib import closing
import sqlite3
from threading import Event, Thread
import time

from bobbi_core.media_library_index import identifier
from bobbi_core.server_ref import PROVIDERS, identifier as server_item
from .scan_sources import NativePort

# Match a websocket batch. A new nested item can cost an identity read,
# a user check, the item itself and its ancestors.
PAGE = 16


class ServerUpdates:
    def __init__(self, owner, directories):
        self.owner = owner
        self.pending = OrderedDict()
        pending = any(r['provider'] in PROVIDERS for r in directories) or owner.index.waiting_scan()
        self.due, self.idle = (0 if pending else float('inf')), False
        self.folders = deque()

    def _queue(self, source_id, generation, item_ids, added, *, idle_only=False):
        if not isinstance(item_ids, (tuple, list)) or not 1 <= len(item_ids) <= PAGE:
            return False
        try:
            identifier(source_id)
            identifier(generation, 64)
            items = tuple(server_item(item) for item in item_ids)
            if not isinstance(added, (tuple, list)) or len(added) > PAGE or not set(added).issubset(items):
                return False
        except (TypeError, ValueError):
            return False
        for item in items:
            key = source_id, generation, item
            was_added, deferred = self.pending.get(key, (False, True))
            self.pending[key] = (item in added or was_added, idle_only and deferred)
            self.pending.move_to_end(key)
        while len(self.pending) > 64:
            self.pending.popitem(last=False)
        return True

    def observe(self, source_id, generation, item_ids, added=()):
        owner = self.owner
        with owner.lock:
            if owner.stop.is_set() or owner.profile_revoked.is_set():
                return False
            if not self._queue(source_id, generation, item_ids, added):
                return False
        self.flush()
        return True

    def flush(self, inbox=None, *, idle=None):
        """An idle Host tick only admits pending work. No polling thread or IO."""
        owner = self.owner
        if idle is not None:
            self.idle = idle
        due = idle and time.monotonic() >= self.due
        if not (inbox or self.pending or due) or owner.playing() or not owner.lock.acquire(blocking=False):
            return
        try:
            if owner.stop.is_set() or owner.profile_revoked.is_set():
                return
            if inbox:
                for _ in range(len(inbox)):
                    self._queue(*inbox.popleft())
            if owner.worker and owner.worker.is_alive():
                return
            # A live websocket hint may promote a deferred id, never the reverse.
            ready = [key for key, (_, deferred) in self.pending.items() if not deferred]
            if not ready and idle:
                ready = list(self.pending)
            if ready:
                source, generation, _ = ready[0]
                keys = [key for key in ready if key[:2] == (source, generation)][:PAGE]
                items = {key[2]: self.pending[key][0] for key in keys}
                target, args = self._run, (source, generation, items, self.pending[keys[0]][1])
            elif due:
                keys = ()
                target, args = self._idle_turn, ()
            else:
                return
            owner.task, owner.cancel_event = None, Event()
            owner.worker = Thread(target=target, args=args,
                                  daemon=True, name='bobbi-catalog-update')
            try:
                owner.worker.start()
            except RuntimeError:
                owner.worker = None
                return
            for key in keys:
                self.pending.pop(key)
        finally:
            owner.lock.release()

    def _idle_turn(self):
        """Run one confirmed request or inspect one page of a registered library."""
        owner = self.owner
        self.due = time.monotonic() + 300
        try:
            owner._profile()
            if owner.playing() or not self.idle or owner.stop.is_set():
                self.due = 0
                return
            waiting = owner.index.waiting_scan()
            if waiting:
                self.due = 0
                task, source, expected = waiting
                try:
                    owner._guard(expected)
                    parent = owner._source(source, expected)['parent']
                except (ValueError, OSError, RuntimeError, sqlite3.Error):
                    owner.index.finish(task, 'interrupted', 'CATALOG_AUTHORITY_CHANGED')
                else:
                    with owner.lock:
                        if owner.stop.is_set() or owner.playing() or not self.idle:
                            return
                        owner.task, owner.max_queue = task, 1
                    repairing = expected['provider'] in PROVIDERS and owner.index.needs_server_scan(expected, source)
                    owner._scan(task, NativePort(owner.pans, owner.index, source), parent, expected, repairing=repairing)
                return
            with closing(owner.registry.open(read_only=True, timeout=.15)) as store:
                rows = {r['id']: r for r in store.directories() if r['provider'] in PROVIDERS}
            if not self.folders:
                self.folders.extend((key, 1) for key in rows)
            if self.folders:
                source, page = self.folders.popleft()
                if source in rows:
                    self._recent(rows[source], page)
            with owner.lock:
                if self.due:  # An explicit request made during IO goes first.
                    delay = 1800 if rows else float('inf')
                    self.due = time.monotonic() + (1 if self.folders else delay)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            # Give the next directory a turn even if this server is offline.
            if self.folders:
                self.due = time.monotonic() + 1
        finally:
            with owner.lock:
                owner.operation = None

    def _recent(self, row, page):
        owner = self.owner
        source, parent = row['id'], row['parent']
        expected = owner.pans.accounts.snapshot(row['provider'])
        if not expected['authenticated'] or expected['account_id'] != row['account_id']:
            return
        task = owner.index.completed_server_scans(expected, [source]).get(source)
        if not task:
            if owner.index.needs_server_scan(expected, source):
                owner.start_scan(expected, source, defer=True)
            return
        if parent.startswith('item:'):
            return
        with closing(owner.registry.open(read_only=True, timeout=.15)) as registry:
            server, generation = registry.source_snapshot(expected['source_id'])
            if generation != expected['generation'] or registry.directory(source) != row:
                return
        with owner.pans.scan_operation(expected, max_pages=1, max_items=PAGE, max_requests=6, seconds=8) as operation:
            with owner.lock:
                if not self.idle or owner.stop.is_set() or owner.playing():
                    return
                owner.operation = operation
            items, total = owner.pans.recent_server_ids(expected, parent, page, PAGE, operation)
        owner._profile()
        if owner.playing() or not self.idle:
            self.folders.appendleft((source, page))
            self.due = 0
            return
        known = owner.index.indexed_server_items(expected, [source], server.metadata['server_id'], items)
        added = tuple(item for item in items if item not in known)
        if added:
            with owner.lock:
                if not owner.stop.is_set():
                    self._queue(expected['source_id'], generation, added, added, idle_only=True)
        # No absence inference. Only newly observed ids go through the same
        # authenticated detail + ancestor checks used for a websocket event.
        if owner.index.continue_recent(source, task, page, bool(added), page * PAGE < min(total, 12000)):
            self.folders.append((source, page + 1))

    def _run(self, source_id, generation, items, idle_only):
        owner = self.owner
        try:
            owner._profile()
            with closing(owner.registry.open(read_only=True, timeout=.15)) as store:
                source, revision = store.source_snapshot(source_id)
                if source.kind != 'media_server' or revision != generation:
                    return
                provider = source.metadata['provider']
                if provider not in PROVIDERS:
                    return
                expected = owner.pans.accounts.snapshot(provider)
                if (expected.get('source_id'), expected.get('generation')) != (source_id, generation):
                    return

                def registered(registry):
                    return {row['id']: row['parent'] for row in registry.directories()
                            if (row['provider'], row['account_id']) == (provider, expected['account_id'])}

                directories = registered(store)
                server_id = source.metadata['server_id']
                known = owner.index.indexed_server_items(expected, directories, server_id, items)
                completed = owner.index.completed_server_scans(expected, directories) if any(items.values()) else {}
            roots = {directories[key] for key in completed}
            broad = any(not parent.startswith('item:') for parent in roots)
            eligible = tuple(item for item, added in items.items()
                             if item in known or added and (broad or 'item:' + item in roots))
            if not eligible:
                return

            def postpone(offset, *, budget=False):
                if not budget and not owner.playing() and (self.idle or not idle_only):
                    return False
                rest = eligible[offset:]
                with owner.lock:
                    if not owner.stop.is_set():
                        self._queue(source_id, generation, rest, tuple(i for i in rest if items[i]),
                                    idle_only=idle_only)
                return True

            port = NativePort(owner.pans)
            with owner.pans.scan_operation(expected, max_pages=PAGE, max_items=320,
                                           max_requests=4 * PAGE, seconds=20) as operation:
                with owner.lock:
                    if owner.stop.is_set():
                        return
                    owner.operation = operation
                for offset, item in enumerate(eligible):
                    operation.server_roots = roots if items[item] else ()
                    owner._profile()
                    if postpone(offset):
                        return
                    operation.check()
                    try:
                        result = port.page(operation, expected, 'item:' + item, 1, None)
                    except ValueError as error:
                        if str(error) == 'PAN_BUDGET_EXHAUSTED' and offset:
                            # A batch of large version sets may need another turn.
                            # Never requeue the first item on an exhausted deadline.
                            postpone(offset, budget=True)
                            return
                        if str(error) not in ('PAN_SERVER_NOT_FOUND', 'PAN_FILE_CHANGED', 'PAN_MEDIA_UNSUPPORTED',
                                              'PAN_REPLY_INVALID'):
                            raise
                        continue  # A pushed folder or a vanished item cannot hide a sibling.
                    owner._profile()
                    if postpone(offset):
                        return
                    if result['has_more'] or not result['items'] or result.get('excluded_versions'):
                        continue

                    def publish(current):
                        active = registered(current)
                        parents = result.get('catalog_parents', ()) if items[item] else ()
                        admitted = {key: task for key, task in completed.items()
                                    if active.get(key) == directories[key] and directories[key] in parents}
                        owner.index.refresh_server(expected, active, item, result['items'],
                                                   server_id=server_id, admitted=admitted)

                    with owner.lock:
                        owner._live_profile()
                        if owner.stop.is_set() or operation.cancelled.is_set():
                            return
                        owner.pans.servers.run_in_registry(expected, publish, read_only=True)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            # An event is an optional hint. A later event or explicit scan can
            # retry. Never infer deletion or log transport exceptions here.
            pass
        finally:
            with owner.lock:
                owner.operation = None
