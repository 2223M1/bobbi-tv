"""Bounded server hints share the foreground scanner's worker and publication locks."""
from collections import OrderedDict
from contextlib import closing
import sqlite3
from threading import Event, Thread

from bobbi_core.media_library_index import identifier
from bobbi_core.server_ref import PROVIDERS, identifier as server_item
from .scan_sources import NativePort


class ServerUpdates:
    def __init__(self, owner):
        self.owner = owner
        self.pending = OrderedDict()

    def _queue(self, source_id, generation, item_ids, added):
        if not isinstance(item_ids, (tuple, list)) or not 1 <= len(item_ids) <= 16:
            return False
        try:
            identifier(source_id)
            identifier(generation, 64)
            items = tuple(server_item(item) for item in item_ids)
            if not isinstance(added, (tuple, list)) or len(added) > 16 or not set(added).issubset(items):
                return False
        except (TypeError, ValueError):
            return False
        for item in items:
            key = source_id, generation, item
            self.pending[key] = item in added or self.pending.get(key, False)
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

    def flush(self, inbox=None):
        """An idle Host tick only admits pending work. No polling thread or IO."""
        owner = self.owner
        if not (inbox or self.pending) or owner.playing() or not owner.lock.acquire(blocking=False):
            return
        try:
            if owner.stop.is_set() or owner.profile_revoked.is_set():
                return
            if inbox:
                for _ in range(len(inbox)):
                    self._queue(*inbox.popleft())
            if not self.pending or owner.worker and owner.worker.is_alive():
                return
            source, generation, _ = next(iter(self.pending))
            keys = [key for key in self.pending if key[:2] == (source, generation)][:16]
            items = {key[2]: self.pending[key] for key in keys}
            owner.task, owner.cancel_event = None, Event()
            owner.worker = Thread(target=self._run, args=(owner, source, generation, items),
                                  daemon=True, name='bobbi-catalog-update')
            try:
                owner.worker.start()
            except RuntimeError:
                owner.worker = None
                return
            for item in items:
                self.pending.pop((source, generation, item))
        finally:
            owner.lock.release()

    @staticmethod
    def _run(owner, source_id, generation, items):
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

            def postpone(offset):
                if not owner.playing():
                    return False
                rest = eligible[offset:]
                owner.observe_server(source_id, generation, rest, tuple(i for i in rest if items[i]))
                return True

            port = NativePort(owner.pans)
            with owner.pans.scan_operation(expected, max_pages=16, max_items=320,
                                           max_requests=48, seconds=20) as operation:
                with owner.lock:
                    if owner.stop.is_set():
                        return
                    owner.operation = operation
                for offset, item in enumerate(eligible):
                    operation.server_roots = roots if items[item] else ()
                    page = 1
                    while True:
                        owner._profile()
                        if postpone(offset):
                            return
                        operation.check()
                        try:
                            result = port.page(operation, expected, 'item:' + item, page, None)
                        except ValueError as error:
                            if str(error) not in ('PAN_SERVER_NOT_FOUND', 'PAN_FILE_CHANGED', 'PAN_MEDIA_UNSUPPORTED'):
                                raise
                            break  # A pushed folder or a vanished item cannot hide a sibling.
                        owner._profile()
                        if postpone(offset):
                            return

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
                        if not result['has_more'] or not result['items']:
                            break
                        page += 1
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            # An event is an optional hint. A later event or explicit scan can
            # retry. Never infer deletion or log transport exceptions here.
            pass
        finally:
            with owner.lock:
                owner.operation = None
