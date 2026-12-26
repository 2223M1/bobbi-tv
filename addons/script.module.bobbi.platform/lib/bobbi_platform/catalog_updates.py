"""Bounded server hints share the foreground scanner's worker and publication locks."""
from collections import OrderedDict
from contextlib import closing
import sqlite3
from threading import Event, Thread

from bobbi_core.media_library_index import identifier
from bobbi_core.server_ref import PROVIDERS, identifier as server_item
from .libraries import Registry
from .scan_sources import NativePort


class ServerUpdates:
    def __init__(self, owner):
        self.owner = owner
        self.pending = OrderedDict()

    def observe(self, source_id, generation, item_ids):
        owner = self.owner
        if not isinstance(item_ids, (tuple, list)) or not 1 <= len(item_ids) <= 16:
            return False
        try:
            identifier(source_id)
            identifier(generation, 64)
            items = tuple(server_item(item) for item in item_ids)
        except ValueError:
            return False
        with owner.lock:
            if owner.stop.is_set() or owner.profile_revoked.is_set():
                return False
            self.pending.update(((source_id, generation, item), None) for item in items)
            while len(self.pending) > 64:
                self.pending.popitem(last=False)
        self.flush()
        return True

    def flush(self):
        """An idle Host tick only admits pending work. No polling thread or IO."""
        owner = self.owner
        if not self.pending or owner.playing() or not owner.lock.acquire(blocking=False):
            return
        try:
            if (not self.pending or owner.stop.is_set() or owner.profile_revoked.is_set()
                    or owner.worker and owner.worker.is_alive()):
                return
            source, generation, _ = next(iter(self.pending))
            items = tuple(item for sid, rev, item in self.pending if (sid, rev) == (source, generation))[:16]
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
            with closing(Registry(owner.root / 'libraries.sqlite3', read_only=True, timeout=.15)) as store:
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
                    return [row['id'] for row in registry.directories()
                            if (row['provider'], row['account_id']) == (provider, expected['account_id'])]

                known = owner.index.indexed_server_items(expected, registered(store),
                                                         source.metadata['server_id'], items)
            if not known:
                return
            port = NativePort(owner.pans)
            with owner.pans.scan_operation(expected, max_pages=16, max_items=320,
                                           max_requests=48, seconds=20) as operation:
                with owner.lock:
                    if owner.stop.is_set():
                        return
                    owner.operation = operation
                for offset, item in enumerate(known):
                    page = 1
                    while True:
                        owner._profile()
                        if owner.playing():
                            owner.observe_server(source_id, generation, known[offset:])
                            return
                        operation.check()
                        result = port.page(operation, expected, 'item:' + item, page, None)
                        owner._profile()
                        if owner.playing():
                            owner.observe_server(source_id, generation, known[offset:])
                            return
                        with owner.lock:
                            owner._live_profile()
                            if owner.stop.is_set() or operation.cancelled.is_set():
                                return
                            owner.pans.servers.run_in_registry(expected, lambda current:
                                owner.index.refresh_server(expected, registered(current), item, result['items']),
                                read_only=True)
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
