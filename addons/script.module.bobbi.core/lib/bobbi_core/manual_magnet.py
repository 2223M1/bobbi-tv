"""One picker-owned cloud lookup. Only the transfer can outlive the picker."""
from collections import namedtuple
from copy import deepcopy
from hashlib import sha256
import json
import re
from threading import Lock
import time
from uuid import uuid4

from .preparation import MANUAL_WINDOW, download_status, finished_task, transfer_key
from .source_intent import _check_media

# The single IO lane can be finishing a preceding CD2 call. Once it is
# available, allow the task list and the optional capacity read their own
# 15-second RPC deadlines. File verification uses the whole manual window.
QUEUE_SECONDS = 15
LOOKUP_SECONDS = 30
_Prefetch = namedtuple('_Prefetch', 'media expires')


class MagnetLoginRequired(RuntimeError):
    """Only an explicit 115 task-list HTTP 401 permits a foreground login."""


def _coordinates(media):
    return tuple(media[k] for k in ('kind', 'tmdb_id', 'season', 'episode', 'anime'))


def checked(body):
    if (not isinstance(body, dict) or set(body) != {
            'request_id', 'generation', 'source_info_hash', 'media', 'release_bytes'}
            or not isinstance(body['request_id'], str) or not re.fullmatch('[a-f0-9]{32}', body['request_id'])
            or type(body['generation']) is not int or body['generation'] < 1
            or not isinstance(body['source_info_hash'], str) or not re.fullmatch('[a-f0-9]{40}', body['source_info_hash'])
            or type(body['release_bytes']) is not int or not 0 <= body['release_bytes'] < 2**63):
        raise ValueError('MANUAL_MAGNET_INVALID')
    _check_media(body['media'])
    return body


def authorize(row, intent, *, status):
    try:
        checked(intent)
    except (TypeError, ValueError):
        return False
    if (row.state != 'selected' or row.source.mode != 'offline_115'
            or row.request_id != intent['request_id'] or row.generation != intent['generation']
            or not row.source.matches(intent['source_info_hash'])
            or row.source.ticket.startswith('transport:')
            and (row.source.target or {}).get('selection_identity') != row.source.ticket):
        return False
    # A lookup without an entire release size cannot spend the write grant.
    if not intent['release_bytes']:
        return row.source.intent is None
    if (row.source.target or {}).get('release_bytes') != intent['release_bytes']:
        return False
    return row.source.intent == intent if status else row.source.pin(intent)


class ManualMagnet:
    """SQLite stays on the preparation owner. IO shares its one provider lane."""

    def __init__(self, queue, worker, catalog, current, clock=time.monotonic):
        self.queue, self.worker, self.catalog = queue, worker, catalog
        self.current, self.clock = current, clock
        self.intent = self.reply = self.observation = None
        self.due = self.expires = 0
        self.lookup_end = 0
        self.submittable = False
        self._lock, self._grant = Lock(), None
        self._pack = self._next = None
        self._preview = self._snapshot = None
        self._preview_after = 0

    def prefetch(self, body):
        """No transfer, playback grant, URL, file inspection or result across IPC."""
        if not isinstance(body, dict) or set(body) != {'media'}:
            raise ValueError('MAGNET_PREFETCH_INVALID')
        _check_media(body['media'])
        now = self.clock()
        existing = self._preview or (self._snapshot and self._snapshot[0])
        if existing and now < existing.expires and _coordinates(existing.media) == _coordinates(body['media']):
            return dict(state='accepted', queued=False, active=True)
        if now >= self._preview_after and not self.worker.followup and not (
                self.intent and now < self.expires and self.reply['state'] == 'pending'):
            self._preview = _Prefetch(dict(body['media']), now + 30)
            self._preview_after = now + 10
            self._snapshot = None
            return dict(state='accepted', queued=True)
        return dict(state='accepted', queued=False)

    def _warm(self, action):
        from concurrent.futures import ThreadPoolExecutor
        provider = self.worker.provider
        if (self._preview is not action or self.clock() >= action.expires
                or self.worker.qualifier.cancelled() or provider.account_scope() != self.queue.account):
            return {}
        # The catalog and provider have separate sessions. Join before giving
        # the IO lane back to discovery, the preparation worker or shutdown.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='bobbi-magnet-list') as pool:
            pending = pool.submit(self._read_tasks)
            try:
                getattr(self.catalog, 'prefetch', self.catalog.lookup)(action.media)
            except (OSError, ValueError, RuntimeError):
                pass  # The real click must still obtain authoritative identity.
            try:
                rows = pending.result()
            except MagnetLoginRequired:
                return {}  # No login dialog until an explicit foreground read.
        if self.worker.qualifier.cancelled() or provider.account_scope() != self.queue.account:
            return {}
        return dict(rows=rows)

    def _read_tasks(self):
        from .magnet_file import native_tasks
        provider = self.worker.provider
        rows = native_tasks(provider)
        if rows is None:
            rows = provider.offline_tasks(self.queue.destination)
        # A negative snapshot never authorizes an add. Remove duplicate
        # hashes even when only one occurrence has finished.
        matches = {}
        for row in rows:
            source = row['info_hash']
            if not re.fullmatch('[a-f0-9]{40}', source):
                continue
            if (source in matches or row['status'] != 2
                    or any(not isinstance(row.get(k), str) or not 0 < len(row[k]) <= 256
                           for k in ('file_id', 'parent_id'))):
                matches[source] = None
            else:
                matches[source] = {k: row[k] for k in ('info_hash', 'status', 'file_id', 'parent_id')}
        return matches

    def claim(self, row, data, subtitles):
        """The resident consumes the exact result once, without a provider call."""
        from .preparation_client import source_media
        with self._lock:
            grant = self._grant
            if not grant:
                return False
            intent, result, expires, capture = grant
            if (self.clock() >= expires or not authorize(row, intent, status=True)
                    or row.cancel.is_set() or data.get('request_id') != intent['request_id']
                    or data.get('_account') != row.account or data.get('selection_policy') != 'exact'
                    or data.get('info_hash') != intent['source_info_hash'] or data.get('transient_url') is not True
                    or any(k in data for k in ('_torrent', 'prepared_resource_id', 'resolved_backend', 'file_evidence',
                                                'file_id', 'torrent_path', '_pan_file', '_owned_source', '_share'))
                    or data.get('url') != result['path'] or data.get('filename') != result['filename']
                    or type(data.get('size')) is not int or data['size'] != result['bytes']):
                return False
            try:
                if source_media(data) != intent['media']:
                    return False
            except (KeyError, TypeError, ValueError):
                return False
            self._grant = None
            pack = capture.get('pack')
            self._pack = (self._identity(data), pack) if pack else None
            if capture['siblings']:
                subtitles.remember_magnet(data, self.queue.account, capture['siblings'])
            return True

    @staticmethod
    def _identity(data):
        from .preparation_client import source_media
        return (data['request_id'], data['info_hash'], source_media(data), data['filename'], data['size'],
                sha256(data['url'].encode()).digest())

    def next_file(self, current, request, subtitles, cancelled):
        from .episode_sequence import catalog_following, continuation_direction
        from .magnet_file import successor
        from .prepared_continuity import failed_step
        from .source_intent import SourceIntentError
        current.pop('_continuation_order', None)
        current.pop('_continuation_result', None)
        with self._lock:
            anchor = self._pack
        if not anchor or anchor[0] != self._identity(current) or cancelled():
            return failed_step(current, 'cancelled' if cancelled() else 'identity')
        identity, pack = anchor
        final = current.get('_continuation_final') is True
        manual = '_continuation_direction' in current
        capture = {}
        try:
            reverse = continuation_direction(current) < 0
            if not reverse:
                media = identity[2]
                order = catalog_following(pack['catalog'], media['season'], media['episode'])
                if order is not None:
                    current['_continuation_order'] = order
                elif manual:
                    return failed_step(current, 'order_unknown')
            result = successor(pack, identity[2], self.queue.destination, request, subtitles.provider_factory,
                               subtitles.qualifier, cancelled, final=final, capture=capture, reverse=reverse)
        except SourceIntentError as error:
            return failed_step(current, 'cancelled' if cancelled() else error.reason)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            from .prepared_transport import verification_reason
            return failed_step(current, 'cancelled' if cancelled() else verification_reason(error))
        if not result or cancelled():
            return failed_step(current, 'cancelled' if cancelled() else 'unavailable')
        with self._lock:
            if self._pack is not anchor:
                return failed_step(current, 'cancelled')
            if final:
                media = dict(identity[2], season=result['season'], episode=result['episode'])
                target = (request, result['info_hash'], media, result['filename'], result['size'],
                          sha256(result['url'].encode()).digest())
                self._next = target, capture['siblings'], manual, self.clock() + 10
            return result

    def claim_next(self, current, data, subtitles, *, playing=False):
        with self._lock:
            if (not self._pack or self._pack[0] != self._identity(current)
                    or not self._next or self._next[0] != self._identity(data)):
                return False
            target, siblings, manual, expires = self._next
            if self.clock() >= expires or (playing and not manual):
                return False
            self._pack, self._next = (target, self._pack[1]), None
            if siblings:
                subtitles.remember_magnet(data, self.queue.account, siblings)
            return True

    def _transfer(self):
        key = transfer_key(self.queue.account, self.queue.destination, self.intent['source_info_hash'])
        row = self.queue.db.execute('SELECT * FROM tasks WHERE dedup_key=?', (key,)).fetchone()
        if (row and row['state'] == 'suppressed' and self.intent['release_bytes']
                and self.queue.can_reopen_magnet(row, self.intent['request_id'])):
            return None
        return row

    def retire(self, source):
        self._preview = self._snapshot = None
        with self._lock:
            if self._pack and self._pack[0][1] == source:
                self._pack = self._next = None
        if self.intent and self.intent['source_info_hash'] == source:
            with self._lock:
                self._grant = None
            self.expires = 0
            self.reply = dict(state='unavailable')

    def _can_submit(self, body):
        return (self.intent is body and self.clock() < self.lookup_end and self.clock() < self.expires
                and self.current(body))

    def request(self, body, *, status, retry=False):
        checked(body)
        now = self.clock()
        if retry:
            # Only the interrupted read can resume. Never recreate an expired
            # selection or restore a write permission consumed by the first IO.
            if (body != self.intent or now >= self.expires or self.renewed
                    or self.reply.get('state') != 'login_required'):
                return dict(state='unavailable')
            self.renewed = True
            self.submittable = False
            self.due = now
            self.reply = dict(state='pending')
        elif body != self.intent:
            if status or self.intent and body['request_id'] == self.intent['request_id']:
                return dict(state='unavailable')
            with self._lock:
                self._grant = None
                self._pack = self._next = None
            self.intent = deepcopy(body)
            self.renewed = False
            self.observation = None
            self.reply = dict(state='pending')
            self.due, self.expires = now, now + MANUAL_WINDOW
            self.lookup_end = now + QUEUE_SECONDS
            self.submittable = bool(body['release_bytes'])
        if now >= self.expires:
            self.reply = dict(state='unavailable')
        transfer = self._transfer()
        if transfer and json.loads(transfer['payload']).get('_removed_from_cloud'):
            # A previously bound BT job needs the original live-table checks
            # before a new click can reuse its deduplication key.
            self.reply = dict(state='retired')
            self.due = float('inf')
        elif transfer and transfer['state'] in ('failed', 'suppressed', 'space_blocked'):
            self.reply = dict(state='unavailable')
            self.due = float('inf')
        reply = self.reply
        if transfer and reply['state'] == 'pending':
            reply = dict(reply, task=dict(state=transfer['state'], **download_status(transfer, self.queue.now())))
        return dict(reply, request_id=body['request_id'], source_info_hash=body['source_info_hash'])

    def take(self):
        now = self.clock()
        if self._preview and now >= self._preview.expires:
            self._preview = None
        if self._snapshot and now >= self._snapshot[0].expires:
            self._snapshot = None
        if self.intent and now >= self.expires:
            with self._lock:
                self._grant = None
            self.intent = self.reply = self.observation = None
        if self.worker.followup:
            return None
        if not self.intent or now < self.due:
            return self._preview
        self._preview = None
        snapshot, self._snapshot = self._snapshot, None
        transfer = self._transfer()
        if transfer and transfer['state'] not in ('ready', 'mapping'):
            # Pending and uncertain transfers already have a read-only poller.
            self.submittable = False
            return None
        if transfer is None and self.submittable and self.clock() >= self.lookup_end:
            self.reply = dict(state='unavailable')
            self.due = float('inf')
            return None
        if not self.observation and transfer and finished_task(transfer):
            # The ordinary poller already established this task's two IDs.
            # resolve_file still checks both in a fresh list at handoff.
            root = json.loads(transfer['payload'])['provider_observation']
            self.observation = dict(status=2, info_hash=transfer['source_hash'],
                                    file_id=root['file_id'], parent_id=root['parent_id'])
        if not self.observation and not transfer and snapshot:
            preview, rows = snapshot
            if _coordinates(preview.media) == _coordinates(self.intent['media']):
                self.observation = rows.get(self.intent['source_info_hash'])
                if self.observation:
                    self.submittable = False
                    self.reply = dict(state='pending', task=dict(state='checking'))
        if not self.observation and self.reply.get('task') is None:
            self.lookup_end = self.clock() + LOOKUP_SECONDS
            self.reply = dict(state='pending', task=dict(state='lookup'))
        self.due = float('inf')
        may_submit, self.submittable = self.submittable and transfer is None, False
        return self.intent, may_submit, self.observation

    def perform(self, action):
        if isinstance(action, _Prefetch):
            return self._warm(action)
        try:
            return self._perform(action)
        except MagnetLoginRequired:
            return dict(state='login_required')

    def _perform(self, action):
        from .magnet_file import resolve_file, matching_tasks
        body, may_submit, observation = action
        source = body['source_info_hash']
        provider, destination = self.worker.provider, self.queue.destination

        def cancelled():
            return self.intent is not body or self.clock() >= self.expires or self.worker.qualifier.cancelled()

        if cancelled() or not self.current(body) or provider.account_scope() != self.queue.account:
            return dict(state='unavailable')
        if observation:
            media = body['media']
            catalog = self.catalog.lookup(media)
            capture = {}
            result = resolve_file(provider, destination, observation, media, catalog, self.worker.qualifier,
                                  cancelled, capture=capture)
            if cancelled() or not self.current(body) or provider.account_scope() != self.queue.account:
                return dict(state='unavailable')
            return dict(state='ready', capture=capture, **result)
        rows = matching_tasks(provider, destination, source)
        if not rows and may_submit and self.clock() < self.lookup_end:
            capacity = provider.space('/115open')
            if not cancelled() and self.current(body):
                return dict(state='capacity', capacity=capacity)
        if not rows:
            return dict(state='missing')
        if len(rows) != 1 or type(rows[0]['status']) is not int:
            return dict(state='unavailable')
        row = rows[0]
        if row['status'] in (0, 1):
            return dict(state='pending', task=dict(state='downloading', progress_percent=row.get('progress_percent')))
        if row['status'] != 2 or cancelled():
            return dict(state='unavailable')
        return dict(state='inspect', observation=row)

    def complete(self, action, result):
        if isinstance(action, _Prefetch):
            if action is self._preview:
                self._preview = None
                if result.get('rows') and self.clock() < action.expires:
                    self._snapshot = action, result['rows']
            return
        body, may_submit, _ = action
        if body is not self.intent or self.clock() >= self.expires:
            return
        if result['state'] == 'capacity' and may_submit:
            task = uuid4().hex
            capacity = result['capacity']
            if self.clock() < self.lookup_end and not self.worker.followup and self.queue.begin_submission(
                    task, capacity['total'], capacity['free'],
                    magnet=(body['source_info_hash'], body['release_bytes']), click=body['request_id']):
                # The durable submitting row is consumed by the existing
                # single-shot writer, including its lost-reply recovery.
                self.worker.magnet_guard = lambda key: key == task and self._can_submit(body)
                self.worker.followup = task
                result = dict(state='pending')
            else:
                result = dict(state='unavailable')
        if result['state'] == 'inspect':
            self.observation = result['observation']
            self.due = self.clock()
            result = dict(state='pending', task=dict(state='checking'))
        elif result['state'] == 'pending':
            self.due = self.clock() + 2
        elif result['state'] == 'ready':
            self.expires = min(self.expires, self.clock() + 10)
            with self._lock:
                capture = result.pop('capture')
                self._grant = (body, result, self.expires, capture)
        self.reply = result
