"""Bounded non-blocking playback session reporter for Emby sessions.

Serializes Playing -> coalesced Progress (TimeUpdate / Pause / Unpause) ->
sealed Stopped per PlaySessionId, reports actual observed player clock ticks,
halts credential generations on HTTP 401 (AUTH_REQUIRED), and reconciles
offline pending Stopped events against live server UserData before replay.
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from queue import Empty, Full, Queue
import sys
from threading import Event, Lock, Thread, current_thread
import time
from typing import TYPE_CHECKING

from bobbi_core.library_contract import LibraryError
from bobbi_core.server_ref import PROVIDERS
from . import emby_version_resume
from .pan_accounts import PanError
from .server_progress import TICKS_PER_SECOND, seconds_to_ticks, ticks_to_seconds
from .server_online import progress_ticks, protocol

if TYPE_CHECKING:
    from .emby_ws_client import EmbyInvalidationHub
    from .server_emby import Client

PENDING_STOP_TTL_SECONDS = 600.0
ALLOWED_EVENT_NAMES = frozenset({'TimeUpdate', 'Pause', 'Unpause'})


def _scope_key(meta: dict) -> tuple[str, str, str, str]:
    return (
        str(meta.get('source_id', '')),
        str(meta.get('source_generation', '')),
        str(meta.get('server_id', '')),
        str(meta.get('user_id', '')),
    )


def _server_progress_key(meta: dict) -> tuple[str, str, str, str]:
    # UserData belongs to the item, even across cuts and browse revisions.
    return tuple(meta[key] for key in ('source_id', 'server_id', 'user_id', 'item_id'))


class _ShutdownAbort(Exception):
    """Internal marker raised when reporter shutdown begins before or during HTTP."""


class _SessionSuperseded(Exception):
    """A newer playback owns the same Emby UserData."""


def _emby_attr(name: str, default):
    facade = sys.modules.get('bobbi_platform.emby_session')
    return getattr(facade, name, default) if facade is not None else default


def _load_client(root: Path, source_id: str, generation: str):
    facade = sys.modules.get('bobbi_platform.emby_session')
    if facade is None:
        from . import emby_session as facade
    return facade._load_emby_client(root, source_id, generation)


class EmbySessionReporter:
    """Bounded non-blocking playback state reporter for Emby sessions."""

    def __init__(
        self,
        root: Path,
        invalidation: EmbyInvalidationHub,
        *,
        client_loader=None,
        clock=time.monotonic,
        start_worker: bool = True,
        current=lambda: True,
    ):
        self.root = Path(root)
        self.current = current
        self.invalidation = invalidation
        self.client_loader = client_loader or (lambda sid, gen: _load_client(self.root, sid, gen))
        self.clock = clock
        self._lock = Lock()
        self._queue: Queue = Queue(maxsize=64)
        self._coalesced_progress: OrderedDict[str, dict] = OrderedDict()
        self._queued_progress_markers: set[str] = set()
        self._storage_retries: OrderedDict[str, dict] = OrderedDict()
        self._sessions: OrderedDict[str, dict] = OrderedDict()
        self._version_owners: OrderedDict[str, str] = OrderedDict()
        self._pending_stops: OrderedDict[str, dict] = OrderedDict()
        self._auth_halted_scopes: set[tuple[str, str, str, str]] = set()
        self._inflight: list[tuple[object, str, str]] = []
        self._unknown_requests: list[dict] = []
        self._worker_errors: int = 0
        self._done = Event()
        self._worker: Thread | None = None
        if start_worker:
            self._worker = Thread(target=self._run, name='bobbi-emby-session', daemon=True)
            self._worker.start()

    @staticmethod
    def _initial_baseline_from_meta(meta: dict) -> dict | None:
        raw_ticks = meta.get('initial_ticks')
        raw_played = meta.get('initial_played')
        if raw_ticks is None or raw_played is None:
            return None
        try:
            ticks = int(raw_ticks)
        except (TypeError, ValueError):
            return None
        if ticks < 0:
            return None
        if str(raw_played) in ('1', 'true', 'True'):
            played = True
        elif str(raw_played) in ('0', 'false', 'False'):
            played = False
        else:
            return None
        return {'PlaybackPositionTicks': ticks, 'Played': played}

    def _evict_one_non_terminal_locked(self) -> bool:
        """Evict one non-terminal item (preferring PROGRESS marker) with exact task_done accounting."""
        count = self._queue.qsize()
        if count <= 0:
            return False
        pulled = []
        for _ in range(count):
            try:
                item = self._queue.get_nowait()
            except Empty:
                break
            self._queue.task_done()
            pulled.append(item)
        if not pulled:
            return False
        drop_idx = next((i for i, x in enumerate(pulled) if x.get('event') == 'PROGRESS'), None)
        if drop_idx is None:
            drop_idx = next((i for i, x in enumerate(pulled) if x.get('event') != 'TERMINAL'), None)
        if drop_idx is None:
            for item in pulled:
                try:
                    self._queue.put_nowait(item)
                except Full:
                    break
            return False
        dropped = pulled.pop(drop_idx)
        if dropped.get('event') == 'PROGRESS':
            self._queued_progress_markers.discard(dropped.get('request_id', ''))
        for item in pulled:
            try:
                self._queue.put_nowait(item)
            except Full:
                if item.get('event') == 'PROGRESS':
                    self._queued_progress_markers.discard(item.get('request_id', ''))
                break
        return True

    def _schedule_unqueued_locked(self, *, now: float | None = None, allow_retries: bool = True) -> None:
        if self._done.is_set():
            return
        if allow_retries and self._storage_retries:
            cur_now = self.clock() if now is None else now
            for req_id in list(self._storage_retries.keys()):
                entry = self._storage_retries.get(req_id)
                if entry is None or cur_now < entry['due_at']:
                    continue
                sess = self._sessions.get(req_id)
                local_only = entry['item'].get('local_only')
                if sess is None or (sess.get('sealed') and not local_only):
                    self._storage_retries.pop(req_id, None)
                    continue
                if entry['item']['event'] == 'PROGRESS':
                    continue  # The coalesced-progress loop below owns its wake.
                if sess.get('started_sent') and not local_only:
                    self._storage_retries.pop(req_id, None)
                    continue
                try:
                    self._queue.put_nowait(entry['item'])
                    self._storage_retries.pop(req_id, None)
                except Full:
                    break
        for req_id in list(self._coalesced_progress.keys()):
            if req_id in self._queued_progress_markers:
                continue
            sess = self._sessions.get(req_id)
            if sess is None or sess.get('sealed'):
                self._coalesced_progress.pop(req_id, None)
                continue
            retry = self._storage_retries.get(req_id)
            if retry is not None and retry['item']['event'] == 'PROGRESS':
                cur_now = self.clock() if now is None else now
                if not allow_retries or cur_now < retry['due_at']:
                    continue
                self._coalesced_progress[req_id]['storage_attempts'] = retry['item']['storage_attempts']
            try:
                self._queue.put_nowait({'event': 'PROGRESS', 'request_id': req_id})
                self._queued_progress_markers.add(req_id)
                if retry is not None and retry['item']['event'] == 'PROGRESS':
                    self._storage_retries.pop(req_id, None)
            except Full:
                break

    def _discard_queued_locked(self) -> None:
        self._coalesced_progress.clear()
        self._queued_progress_markers.clear()
        self._storage_retries.clear()
        while True:
            try:
                self._queue.get_nowait()
            except Empty:
                break
            self._queue.task_done()

    def on_playback_event(self, payload: dict) -> bool:
        """Non-blocking callback invoked from resident playback owner."""
        if not isinstance(payload, dict) or self._done.is_set():
            return False
        data = payload.get('data')
        meta = data.get('_owned_source') if isinstance(data, dict) else None
        if (not isinstance(meta, dict) or not isinstance(meta.get('provider'), str)
                or meta['provider'] not in PROVIDERS
                or not all(isinstance(meta.get(key), str) and meta[key] for key in (
                    'source_id', 'source_generation', 'server_id', 'user_id', 'item_id', 'media_source_id'))):
            return False
        req_id = payload.get('request_id')
        if not isinstance(req_id, str) or not req_id or data.get('request_id', req_id) != req_id:
            return False
        account = data.get('_account')
        if '_account' in data and (
                not isinstance(account, dict) or account.get('kind') != 'emby_source'
                or account.get('generation') != meta['source_generation']
                or any(account.get(key) != meta[key] for key in ('provider', 'source_id', 'server_id', 'user_id'))):
            return False
        observed = payload.get('observed_clock', True)
        position = payload.get('position') if observed else 0
        duration = payload.get('duration', 0)
        if type(observed) is not bool or any(type(value) not in (float, int) or not 0 <= value <= 864000
                                            for value in (position, duration)):
            return False
        event_kind = payload.get('event')
        if event_kind not in ('AV_START', 'PROGRESS', 'TERMINAL'):
            return False
        skey = _scope_key(meta)
        ver_resume = _emby_attr('emby_version_resume', emby_version_resume)
        with self._lock:
            if self._done.is_set() or skey in self._auth_halted_scopes:
                return False
            sess = self._sessions.get(req_id)
            # A request owns the immutable selection registered at AV_START.
            # Reject a mismatched event before it can seal the real session.
            if sess is not None and sess['meta'] != meta:
                return False
            if sess is not None and sess.get('sealed'):
                # Progress after Stopped/Terminal is strictly sealed out (REV-09 #4).
                return False
            snap = {
                'event': event_kind,
                'request_id': req_id,
                'meta': deepcopy(meta),
                'position': float(position),
                'duration': float(duration),
                'paused': bool(payload.get('paused', False)),
                'trigger': str(payload.get('trigger') or 'TimeUpdate'),
                'reason': str(payload.get('reason') or ''),
                'observed_clock': observed,
                'queued_at': self.clock(),
            }
            if event_kind == 'TERMINAL':
                if sess is not None:
                    sess['sealed'] = True
                else:
                    # Never started AV -> do NOT send Stopped or Playing on pre-AV cancel (R09-01)!
                    return False
                self._coalesced_progress.pop(req_id, None)
                self._storage_retries.pop(req_id, None)
            elif event_kind == 'AV_START':
                if sess is None:
                    progress_key = _server_progress_key(meta)
                    for previous in self._sessions.values():
                        if _server_progress_key(previous['meta']) == progress_key:
                            previous['server_superseded'] = True
                    for old_req, previous in list(self._pending_stops.items()):
                        if _server_progress_key(previous['meta']) == progress_key:
                            self._pending_stops.pop(old_req)
                    version_key = ver_resume.selection_key(meta)
                    if version_key is not None:
                        self._version_owners[version_key] = req_id
                        self._version_owners.move_to_end(version_key)
                        while len(self._version_owners) > 64:
                            self._version_owners.popitem(last=False)
                    init_base = self._initial_baseline_from_meta(meta)
                    self._sessions[req_id] = {
                        'meta': deepcopy(meta),
                        'scope': skey,
                        'started_sent': False,
                        'stopped_acked': False,
                        'reconciled': None,
                        'sealed': False,
                        'last_ticks': 0,
                        'baseline_userdata': init_base,
                        'initial_played': bool(init_base['Played']) if init_base is not None else False,
                        'seq': 0,
                    }
                    while len(self._sessions) > 32:
                        evicted_req, _ = self._sessions.popitem(last=False)
                        self._coalesced_progress.pop(evicted_req, None)
                        self._storage_retries.pop(evicted_req, None)
            elif event_kind == 'PROGRESS':
                if sess is None:
                    return False
                self._coalesced_progress[req_id] = snap
                self._coalesced_progress.move_to_end(req_id)
                while len(self._coalesced_progress) > 32:
                    old_req, _ = self._coalesced_progress.popitem(last=False)
                    if old_req == req_id:
                        break
                if req_id in self._queued_progress_markers:
                    return True
                retry = self._storage_retries.get(req_id)
                if retry is not None and retry['item']['event'] == 'PROGRESS':
                    return True  # Preserve the storage backoff while coalescing.
                try:
                    self._queue.put_nowait({'event': 'PROGRESS', 'request_id': req_id})
                    self._queued_progress_markers.add(req_id)
                except Full:
                    pass
                return True

            try:
                self._queue.put_nowait(snap)
                return True
            except Full:
                if not self._evict_one_non_terminal_locked():
                    return False
                try:
                    self._queue.put_nowait(snap)
                    return True
                except Full:
                    return False

    def drain_once(self, *, flush_pending: bool = True) -> int:
        """Process all currently queued events synchronously (for deterministic tests and drain)."""
        if self._done.is_set():
            return 0
        start_now = self.clock()
        with self._lock:
            self._schedule_unqueued_locked(now=start_now, allow_retries=True)
        processed = 0
        while not self._done.is_set():
            try:
                item = self._queue.get_nowait()
            except Empty:
                break
            try:
                self._process_event(item)
                processed += 1
            finally:
                self._queue.task_done()
                with self._lock:
                    self._schedule_unqueued_locked(now=start_now, allow_retries=False)
        if flush_pending and not self._done.is_set():
            self._flush_pending_stops()
        return processed

    def _run(self) -> None:
        next_retry = self.clock() + 5.0
        while not self._done.is_set():
            with self._lock:
                self._schedule_unqueued_locked(now=self.clock(), allow_retries=True)
            try:
                item = self._queue.get(timeout=1.0)
            except Empty:
                if self._done.is_set():
                    break
                if self.clock() >= next_retry:
                    try:
                        self._flush_pending_stops()
                    except _ShutdownAbort:
                        break
                    except Exception:
                        self._worker_errors += 1
                    next_retry = self.clock() + 5.0
                continue
            if item is None:
                self._queue.task_done()
                continue
            try:
                if not self._done.is_set():
                    self._process_event(item)
                    if not self._done.is_set():
                        self._flush_pending_stops()
            except _ShutdownAbort:
                pass
            except Exception:
                self._worker_errors += 1
            finally:
                self._queue.task_done()
                if not self._done.is_set():
                    with self._lock:
                        self._schedule_unqueued_locked(now=self.clock(), allow_retries=True)
        with self._lock:
            self._discard_queued_locked()

    def _call_http(self, client, req_id: str, label: str, fn, *, pending=None):
        token = (client, req_id, label)
        with self._lock:
            if self._done.is_set():
                raise _ShutdownAbort()
            sess = self._sessions.get(req_id)
            # The retry entry is its own lease. Its session may already have
            # been evicted while a worker still holds a retry snapshot.
            if ((pending is not None and self._pending_stops.get(req_id) is not pending)
                    or (sess is not None and sess.get('server_superseded'))):
                raise _SessionSuperseded()
            self._inflight.append(token)
        try:
            res = fn()
        except BaseException:
            with self._lock:
                if token in self._inflight:
                    self._inflight.remove(token)
                if self._done.is_set():
                    self._record_unknown_locked(req_id, label)
                    raise _ShutdownAbort() from None
                if pending is not None and self._pending_stops.get(req_id) is not pending:
                    raise _SessionSuperseded() from None
            raise
        with self._lock:
            if token in self._inflight:
                self._inflight.remove(token)
            if self._done.is_set():
                self._record_unknown_locked(req_id, label)
                raise _ShutdownAbort()
            if pending is not None and self._pending_stops.get(req_id) is not pending:
                raise _SessionSuperseded()
        return res

    def _record_unknown_locked(self, req_id: str, path: str) -> None:
        self._unknown_requests.append({
            'request_id': req_id,
            'path': path,
            'status': 'UNKNOWN',
            'at': self.clock(),
        })
        if len(self._unknown_requests) > 32:
            del self._unknown_requests[:-32]
        sess = self._sessions.get(req_id)
        if sess is not None:
            sess['shutdown_status'] = 'UNKNOWN'

    def _defer_storage_retry(self, item: dict) -> None:
        req_id = item['request_id']
        event_kind = item['event']
        now = self.clock()
        ver_resume = _emby_attr('emby_version_resume', emby_version_resume)
        with self._lock:
            if self._done.is_set():
                return
            sess = self._sessions.get(req_id)
            if sess is None:
                return
            if event_kind == 'PROGRESS':
                if sess.get('sealed'):
                    return
                if req_id not in self._coalesced_progress:
                    self._coalesced_progress[req_id] = item
            if event_kind == 'TERMINAL':
                if (not item['observed_clock'] and item['reason'] != 'NATURAL_EOF'
                        or ver_resume.key(item['meta']) is None):
                    return
                # Server reconciliation has its own baseline, TTL and retry
                # budget. A locked local bookmark must never resend Stopped.
                item = dict(item, local_only=True)
            if event_kind == 'AV_START' and (sess.get('sealed') or sess.get('started_sent')):
                return
            if event_kind != 'PROGRESS' and int(item.get('storage_attempts') or 0) >= 8:
                return
            if event_kind in ('AV_START', 'PROGRESS', 'TERMINAL'):
                attempts = min(8, int(item.get('storage_attempts') or 0) + 1)
                retry_item = dict(item, storage_attempts=attempts)
                backoff = min(1.0, 0.05 * (2 ** (attempts - 1)))
                self._storage_retries[req_id] = {'item': retry_item, 'due_at': now + backoff}
                self._storage_retries.move_to_end(req_id)
                while len(self._storage_retries) > 32:
                    self._storage_retries.popitem(last=False)

    def _record_local_version(self, item: dict, sess: dict, pos_ticks: int) -> None:
        """Persist observed terminal progress under the current version's request fence."""
        meta, req_id = item['meta'], item['request_id']
        ver_resume = _emby_attr('emby_version_resume', emby_version_resume)
        version_key = ver_resume.key(meta)
        if version_key is None:
            return
        with self._lock:
            if self._done.is_set() or self._version_owners.get(version_key) != req_id:
                return
        try:
            if not sess.get('local_version_begun'):
                sess['local_version_begun'] = ver_resume.begin(self.root, meta, req_id)
            if item['event'] == 'TERMINAL' and (item['observed_clock'] or item['reason'] == 'NATURAL_EOF'):
                with self._lock:
                    owns_version = not self._done.is_set() and self._version_owners.get(version_key) == req_id
                if owns_version and sess.get('local_version_begun'):
                    ver_resume.finish(self.root, meta, req_id, pos_ticks,
                        seconds_to_ticks(item['duration']), eof=item['reason'] == 'NATURAL_EOF')
        except LibraryError as exc:
            if item['event'] == 'TERMINAL' and str(exc) == 'STORAGE_UNAVAILABLE':
                self._defer_storage_retry(item)

    def _bound_client(self, meta, req_id, pending=None):
        """Recheck profile, source epoch and request ownership at the actual write."""
        if not self.current():
            raise PanError('PAN_ACCOUNT_CHANGED')
        client, saved = self.client_loader(meta['source_id'], meta['source_generation'])
        if any(saved.get(key, meta[key]) != meta[key] for key in ('provider', 'server_id', 'user_id')):
            raise PanError('PAN_ACCOUNT_CHANGED')

        def before_write():
            if self._done.is_set():
                raise _ShutdownAbort()
            if not self.current():
                raise PanError('PAN_ACCOUNT_CHANGED')
            # A switch of the default browsing account is harmless. A changed
            # credential, source removal or replacement invalidates this lease.
            _, latest = self.client_loader(meta['source_id'], meta['source_generation'])
            if latest != saved or not self.current():
                raise PanError('PAN_ACCOUNT_CHANGED')
            with self._lock:
                live = self._sessions.get(req_id)
                if (self._done.is_set()
                        or live is not None and (live.get('server_superseded') or live.get('meta') != meta)
                        or pending is not None and self._pending_stops.get(req_id) is not pending
                        or live is None and pending is None):
                    raise _SessionSuperseded()

        client.before_write = before_write
        return client

    def _read_baseline(self, client, req_id, meta, pending=None):
        from .server_progress import playback_baseline
        detail = self._call_http(client, req_id, 'read_progress', lambda: client._item(meta['item_id']),
                                 pending=pending)
        return playback_baseline(detail, meta)

    def _report(self, client, req_id, sess, meta, event, body, *, pending=None):
        """Read, compare, then submit one observed clock. Never take max(position)."""
        baseline = sess.get('baseline_userdata')
        timeline = protocol(meta['provider']).timeline
        if timeline:
            # PMS revalidates the account and the selected Media/Part before each write.
            if baseline is None:
                raise PanError('PAN_FILE_CHANGED')
            payload = dict(body, Baseline=baseline, DurationTicks=sess['duration_ticks'])
            reported = self._call_http(client, req_id, timeline,
                                       lambda: client.report_playback(event, payload), pending=pending)
            if reported is not None:
                sess['item_ticks'], sess['final_part'] = reported
        else:
            observed = self._read_baseline(client, req_id, meta, pending)
            if baseline is not None and observed != baseline:
                raise PanError('PAN_FILE_CHANGED')
            if baseline is None:
                # A legacy session without an initial snapshot must first prove
                # complete UserData. A retry can never establish a new baseline.
                if event != 'start' or pending is not None:
                    raise PanError('PAN_FILE_CHANGED')
                baseline = observed
                sess['initial_played'] = baseline['Played']
            path = '/Sessions/Playing' + {'start': '', 'progress': '/Progress', 'stop': '/Stopped'}[event]
            client.before_write()
            self._call_http(client, req_id, path, lambda: client.session.request(
                path, data=body, method='POST', success_statuses=(200, 204), empty_response=True),
                pending=pending)
        if event != 'stop':
            # Some servers acknowledge a Playing event before persisting its
            # position. Only a confirmed old value or this exact new one is ours.
            expected = dict(Played=baseline['Played'],
                            PlaybackPositionTicks=progress_ticks(meta['provider'], sess.get('item_ticks', body['PositionTicks'])))
            observed = self._read_baseline(client, req_id, meta, pending)
            if observed != baseline and observed != expected:
                raise PanError('PAN_FILE_CHANGED')
            sess['baseline_userdata'] = observed
            sess['last_ticks'] = body['PositionTicks']
            sess['started_sent'] = True

    def _conflict(self, req_id, meta):
        with self._lock:
            self._pending_stops.pop(req_id, None)
            sess = self._sessions.get(req_id)
            if sess is not None:
                sess.update(server_superseded=True, reconciled='conflict_discarded')
        self.invalidation.notify_event(meta['source_id'], meta['source_generation'],
                                       item_ids=[meta['item_id']], kind='ProgressConflict')

    def _process_event(self, item: dict) -> None:
        if self._done.is_set():
            raise _ShutdownAbort()
        req_id = item['request_id']
        event_kind = item['event']
        if item.get('local_only'):
            with self._lock:
                sess = self._sessions.get(req_id)
            if sess is not None:
                self._record_local_version(item, sess, seconds_to_ticks(item['position']))
            return
        if event_kind == 'PROGRESS':
            with self._lock:
                self._queued_progress_markers.discard(req_id)
                latest = self._coalesced_progress.pop(req_id, None)
                if latest is None:
                    return
                item = latest
        meta = item['meta']
        skey = _scope_key(meta)
        with self._lock:
            if self._done.is_set():
                raise _ShutdownAbort()
            if skey in self._auth_halted_scopes:
                return
            sess = self._sessions.get(req_id)
            if sess is None:
                return
            if event_kind == 'PROGRESS' and sess.get('sealed'):
                return
            if event_kind == 'AV_START' and sess.get('started_sent'):
                return
            if event_kind == 'TERMINAL' and (sess.get('stopped_acked')
                    or sess.get('reconciled') is not None and not sess.get('server_superseded')):
                return
            needs_playing_first = not sess.get('started_sent')

        if not item['observed_clock'] and needs_playing_first:
            # Player identity can be known before its clock is readable. Wait
            # for the first real sample; inventing zero clears server resume.
            if event_kind == 'TERMINAL':
                if item['reason'] == 'NATURAL_EOF':
                    # A real completion clears only this observed file. It
                    # does not require inventing an unreadable player clock.
                    self._record_local_version(item, sess, 0)
                with self._lock:
                    sess['reconciled'] = 'clock_unavailable'
            return
        pos_ticks = (seconds_to_ticks(item['position']) if item['observed_clock']
                     else sess['last_ticks'])
        sess['seq'] += 1
        body = {
            'ItemId': meta['item_id'],
            'MediaSourceId': meta['media_source_id'],
            'PositionTicks': pos_ticks,
            'IsPaused': bool(item['paused']),
            'CanSeek': True,
            'PlayMethod': 'DirectPlay',
        }
        if meta.get('play_session_id'):
            body['PlaySessionId'] = meta['play_session_id']
        stop_body = {
            'ItemId': meta['item_id'],
            'MediaSourceId': meta['media_source_id'],
            'PositionTicks': pos_ticks,
            'Failed': item['reason'] == 'ERROR',
        }
        if meta.get('play_session_id'):
            stop_body['PlaySessionId'] = meta['play_session_id']

        try:
            client = self._bound_client(meta, req_id)
            sess['duration_ticks'] = seconds_to_ticks(item['duration'])
        except PanError as exc:
            code = str(exc)
            if code == 'PAN_STORAGE_UNAVAILABLE':
                if event_kind == 'TERMINAL':
                    self._queue_pending_stop(req_id, meta, stop_body, item['reason'], sess.get('baseline_userdata'))
                self._defer_storage_retry(item)
                return
            if code == 'PAN_ACCOUNT_CHANGED':
                with self._lock:
                    self._sessions.pop(req_id, None)
                    self._coalesced_progress.pop(req_id, None)
                    self._storage_retries.pop(req_id, None)
                    self._pending_stops.pop(req_id, None)
            return

        # Local progress uses the same verified account and actual clock as
        # the server reporter, but is independent of a remote Stopped ACK.
        # Callback ownership is checked again after I/O: an older terminal
        # must not overwrite a later playback of this exact version.
        self._record_local_version(item, sess, pos_ticks)

        if sess.get('server_superseded'):
            return
        try:
            with client.session.budget(6):
                if needs_playing_first:
                    self._report(client, req_id, sess, meta, 'start', body)
                if event_kind == 'PROGRESS':
                    body['EventName'] = item['trigger'] if item['trigger'] in ALLOWED_EVENT_NAMES else 'TimeUpdate'
                    self._report(client, req_id, sess, meta, 'progress', body)
                elif event_kind == 'TERMINAL':
                    self._send_stop_with_readback(client, req_id, sess, meta, stop_body, item['reason'])
        except _ShutdownAbort:
            raise
        except _SessionSuperseded:
            return
        except PanError as exc:
            if self._done.is_set():
                raise _ShutdownAbort() from None
            code = str(exc)
            if code in ('PAN_FILE_CHANGED', 'PAN_ACCOUNT_CHANGED'):
                self._conflict(req_id, meta)
            elif code == 'PAN_SERVER_UNAUTHORIZED':
                with self._lock:
                    self._auth_halted_scopes.add(skey)
                    for k in [k for k, v in self._pending_stops.items() if _scope_key(v['meta']) == skey]:
                        self._pending_stops.pop(k, None)
                self.invalidation.mark_auth_state(meta['source_id'], meta['source_generation'], 'AUTH_REQUIRED')
            elif code == 'PAN_SERVER_FORBIDDEN':
                self.invalidation.mark_auth_state(meta['source_id'], meta['source_generation'], 'FORBIDDEN')
            elif event_kind == 'TERMINAL' and code in (
                'PAN_NETWORK_ERROR',
                'PAN_BUDGET_EXHAUSTED',
                'PAN_RATE_LIMITED',
                'PAN_STORAGE_UNAVAILABLE',
            ):
                self._queue_pending_stop(req_id, meta, stop_body, item['reason'], sess.get('baseline_userdata'))
                self.invalidation.mark_confirmed(meta['source_id'], meta['source_generation'], offline=True)

    def _send_stop_with_readback(
        self,
        client: Client,
        req_id: str,
        sess: dict,
        meta: dict,
        stop_body: dict,
        reason: str,
        *,
        pending=None,
    ) -> None:
        self._report(client, req_id, sess, meta, 'stop', stop_body, pending=pending)
        if reason == 'NATURAL_EOF' and not sess.get('final_part', True):
            reason = 'PART_END'
        try:
            fresh = self._read_baseline(client, req_id, meta, pending)
            if reason == 'NATURAL_EOF' and not fresh['Played']:
                position = progress_ticks(meta['provider'], sess.get('item_ticks', stop_body['PositionTicks']))
                if fresh['PlaybackPositionTicks'] == position or fresh == sess.get('baseline_userdata'):
                    self._call_http(client, req_id, 'mark_completed',
                                    lambda: client.set_played(meta['item_id'], True), pending=pending)
        except _ShutdownAbort:
            raise
        except PanError:
            pass
        with self._lock:
            sess['stopped_acked'] = True
            sess['reconciled'] = 'acked'
            sess['baseline_userdata'] = {
                'PlaybackPositionTicks': 0 if reason == 'NATURAL_EOF' else sess.get('item_ticks', stop_body['PositionTicks']),
                'Played': True if reason == 'NATURAL_EOF' else bool(sess.get('initial_played', False)),
            }
            self._pending_stops.pop(req_id, None)
        self.invalidation.notify_event(
            meta['source_id'],
            meta['source_generation'],
            item_ids=[meta['item_id']],
            kind='LocalPlaybackStopped',
        )

    def _queue_pending_stop(self, req_id: str, meta: dict, stop_body: dict, reason: str, baseline_userdata) -> None:
        if self._done.is_set():
            return
        now = self.clock()
        ttl = _emby_attr('PENDING_STOP_TTL_SECONDS', PENDING_STOP_TTL_SECONDS)
        with self._lock:
            if (self._done.is_set() or req_id in self._pending_stops
                    or self._sessions.get(req_id, {}).get('server_superseded')):
                return
            self._pending_stops[req_id] = {
                'meta': deepcopy(meta),
                'scope': _scope_key(meta),
                'duration_ticks': self._sessions.get(req_id, {}).get('duration_ticks', 0),
                'play_session_id': str(meta.get('play_session_id') or ''),
                'stop_body': deepcopy(stop_body),
                'reason': reason,
                'expires_at': now + ttl,
                'attempts': 1,
                'storage_waits': 0,
                'last_ticks': stop_body['PositionTicks'],
                'baseline_userdata': deepcopy(baseline_userdata),
            }
            while len(self._pending_stops) > 16:
                self._pending_stops.popitem(last=False)

    def _flush_pending_stops(self) -> None:
        if self._done.is_set():
            return
        now = self.clock()
        with self._lock:
            items = list(self._pending_stops.items())
        for req_id, entry in items:
            if self._done.is_set():
                raise _ShutdownAbort()
            meta = entry['meta']
            skey = entry.get('scope') or _scope_key(meta)
            if now >= entry['expires_at'] or entry['attempts'] >= 5:
                with self._lock:
                    self._pending_stops.pop(req_id, None)
                continue
            with self._lock:
                if self._pending_stops.get(req_id) is not entry or skey in self._auth_halted_scopes:
                    self._pending_stops.pop(req_id, None)
                    continue
            try:
                client = self._bound_client(meta, req_id, entry)
            except PanError as exc:
                if str(exc) == 'PAN_STORAGE_UNAVAILABLE':
                    entry['storage_waits'] = int(entry.get('storage_waits') or 0) + 1
                    if entry['storage_waits'] >= 16:
                        with self._lock:
                            self._pending_stops.pop(req_id, None)
                    continue
                # Scope/account changed or removed -> never carry pending stop to new account (R09-06)!
                with self._lock:
                    self._pending_stops.pop(req_id, None)
                continue
            try:
                with client.session.budget(6):
                    # Check server UserData FIRST before replaying an uncertain/offline Stopped (REV-09 #4, #10):
                    udata = self._read_baseline(client, req_id, meta, entry)
                    srv_ticks = udata['PlaybackPositionTicks']
                    srv_played = udata['Played']
                    with self._lock:
                        sess = self._sessions.get(req_id) or {
                            'started_sent': True,
                            'stopped_acked': False,
                            'reconciled': None,
                            'initial_played': False,
                        }
                    baseline = entry.get('baseline_userdata')
                    sess['baseline_userdata'] = baseline
                    sess.setdefault('duration_ticks', entry.get('duration_ticks', 0))

                    # 1. Effect already observed on server: reconcile as effect_observed without re-POSTing
                    #    or claiming a specific POST/PlaySessionId ACK.
                    if entry['reason'] == 'NATURAL_EOF' and srv_played is True:
                        with self._lock:
                            self._pending_stops.pop(req_id, None)
                            sess['reconciled'] = 'effect_observed'
                        self.invalidation.mark_confirmed(meta['source_id'], meta['source_generation'], offline=False)
                        continue
                    expected_played = baseline.get('Played') if isinstance(baseline, dict) else False
                    if (
                        entry['reason'] != 'NATURAL_EOF'
                        and type(srv_ticks) is int
                        and srv_played == expected_played
                        and abs(srv_ticks - entry['last_ticks']) <= 2 * TICKS_PER_SECOND
                        and (
                            not isinstance(baseline, dict)
                            or entry['last_ticks'] != baseline.get('PlaybackPositionTicks')
                        )
                    ):
                        with self._lock:
                            self._pending_stops.pop(req_id, None)
                            sess['reconciled'] = 'effect_observed'
                        self.invalidation.mark_confirmed(meta['source_id'], meta['source_generation'], offline=False)
                        continue

                    # 2. Proven baseline check (PB-07): never use max(position) or numeric ordering.
                    #    Only replay if server UserData still matches our session's proven last-confirmed baseline.
                    baseline_matches = (
                        isinstance(baseline, dict)
                        and type(baseline.get('PlaybackPositionTicks')) is int
                        and type(baseline.get('Played')) is bool
                        and srv_played == baseline['Played']
                        and type(srv_ticks) is int
                        and srv_ticks == baseline['PlaybackPositionTicks']
                    )
                    if not baseline_matches:
                        with self._lock:
                            self._pending_stops.pop(req_id, None)
                            sess['reconciled'] = 'conflict_discarded'
                        self.invalidation.notify_event(
                            meta['source_id'],
                            meta['source_generation'],
                            item_ids=[meta['item_id']],
                            kind='OfflineConflictDiscarded',
                        )
                        continue

                    entry['attempts'] += 1
                    if not sess.get('started_sent'):
                        playing_body = dict(entry['stop_body'], IsPaused=False, CanSeek=True, PlayMethod='DirectPlay')
                        playing_body.pop('Failed', None)
                        self._report(client, req_id, sess, meta, 'start', playing_body, pending=entry)
                    self._send_stop_with_readback(
                        client, req_id, sess, meta, entry['stop_body'], entry['reason'], pending=entry)
                    self.invalidation.mark_confirmed(meta['source_id'], meta['source_generation'], offline=False)
            except _ShutdownAbort:
                raise
            except _SessionSuperseded:
                continue
            except PanError as exc:
                if str(exc) in ('PAN_FILE_CHANGED', 'PAN_ACCOUNT_CHANGED'):
                    self._conflict(req_id, meta)
                elif str(exc) == 'PAN_SERVER_UNAUTHORIZED':
                    with self._lock:
                        self._auth_halted_scopes.add(skey)
                        self._pending_stops.pop(req_id, None)
                    self.invalidation.mark_auth_state(meta['source_id'], meta['source_generation'], 'AUTH_REQUIRED')

    def close(self, *, timeout: float = 3.0) -> bool:
        self._done.set()
        with self._lock:
            inflight = list(self._inflight)
            self._discard_queued_locked()
        if self._worker is not None and self._worker.is_alive() and self._worker is not current_thread():
            try:
                self._queue.put_nowait(None)
            except Full:
                pass
        for client, _req_id, _path in inflight:
            sess_http = getattr(client, 'session', None)
            attempt = getattr(sess_http, '_active_attempt', None)
            if attempt is not None and hasattr(attempt, 'abort'):
                try:
                    attempt.abort()
                except Exception:
                    pass
        if self._worker is not None and self._worker is not current_thread():
            self._worker.join(timeout)
            return not self._worker.is_alive()
        return True
