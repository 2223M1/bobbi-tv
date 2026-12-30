"""One provider IO lane, with durable decisions confined to the ledger owner.

next_action/complete belong to the single SQLite owner thread. perform may run
on one IO thread, never holding a database transaction. This module has no
Kodi imports and never treats provider acceptance as media qualification.
"""
from copy import deepcopy
from dataclasses import dataclass
import json
import math
import re
import time
from uuid import uuid4

from .preparation import IDLE_TARGET, MANUAL_RETRY, check_mapping, finished_task, in_manual_window, lookup_existing


def _target_key(value):
    if (type(value) is list and len(value) == 2
            and all(type(item) is str and 1 <= len(item) <= 256 for item in value)):
        return value
    return ('', '')


def next_qualification_target(db, task, payload, *, now=None, playing=False):
    """Read the next unbound target; the cursor is scheduling, not proof.

    A missing/deleted/already-bound cursor still divides the canonical ordering.
    New targets participate on the next round and a single target wraps to itself.
    """
    payload = payload if isinstance(payload, dict) else {}
    preferred = _target_key(payload.get('_manual_target'))
    cursor = _target_key(payload.get('_qualification_cursor'))
    if now is None:
        # Read-only diagnostics can open a pre-extension ledger. Never install
        # a schema, recover a task or discard its cursor just to inspect it.
        now = time.time()
        if not db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                AND name='preparation_target_schedule'""").fetchone():
            row = db.execute('''SELECT t.payload FROM preparation_targets t WHERE t.task=?
                AND NOT EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=t.task
                    AND b.media_id=t.media_id AND b.version_key=t.version_key)
                ORDER BY CASE WHEN (t.media_id,t.version_key)=(?,?) THEN 0
                              WHEN (t.media_id,t.version_key)>(?,?) THEN 1 ELSE 2 END,
                    t.media_id,t.version_key LIMIT 1''', (task, *preferred, *cursor)).fetchone()
            return json.loads(row[0]) if row else None
    row = db.execute('''SELECT t.payload FROM preparation_targets t
        LEFT JOIN preparation_target_schedule s USING(task,media_id,version_key)
        WHERE t.task=? AND COALESCE(s.retry_at,0) BETWEEN 0 AND ?
          AND (?=0 OR COALESCE(s.priority,0)<? OR (t.media_id,t.version_key)=(?,?))
        AND NOT EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=t.task
            AND b.media_id=t.media_id AND b.version_key=t.version_key)
        ORDER BY CASE WHEN (t.media_id,t.version_key)=(?,?) THEN -1
                      WHEN s.retry_at>0 THEN 4 ELSE COALESCE(s.priority,0) END,
            CASE WHEN (t.media_id,t.version_key)>(?,?) THEN 1 ELSE 2 END,
            t.media_id,t.version_key LIMIT 1''',
        (task, now, int(bool(playing)), IDLE_TARGET, *preferred, *preferred, *cursor)).fetchone()
    return json.loads(row[0]) if row else None


def _probe_metrics(value):
    """Allow only bounded numeric observations, never provider text/locators."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, maximum in (('read_bytes', 16 * 1024 * 1024), ('requests', 33)):
        number = value.get(key)
        if type(number) is int and 0 <= number <= maximum:
            result[key] = number
    seconds = value.get('seconds')
    if type(seconds) in (int, float) and 0 <= seconds <= 120 and math.isfinite(seconds):
        result['seconds'] = round(seconds, 3)
    return result


@dataclass(frozen=True)
class Action:
    token: str
    kind: str
    task: str
    request_json: str

    @property
    def request(self):
        return json.loads(self.request_json)


class PreparationWorker:
    def __init__(self, queue, provider, qualifier):
        if not callable(qualifier):
            raise ValueError('A real media qualifier is required before enabling cloud submissions')
        self.queue, self.provider, self.qualifier = queue, provider, qualifier
        self.pending = None
        self.followup = None
        self.magnet_guard = None
        queue.recover()

    def _action(self, kind, row, playing=False):
        value = {key: row[key] for key in ('account', 'destination', 'source_hash', 'reserved_bytes')}
        if kind == 'capacity' and lookup_existing(row['payload']):
            value['lookup_existing'] = True
        if kind == 'submit' and row['payload'].get('_manual_magnet'):
            value['manual_magnet'] = True
        if kind == 'qualify':
            value['observation'] = row['payload']['provider_observation']
            from .ledger import encode
            # Advance before IO. Idle-only siblings never inherit the click's
            # priority while the selected video is playing.
            with self.queue.ledger.transaction():
                payload = self.queue.status(row['id'])['payload']
                if not in_manual_window(payload, self.queue.now()):
                    payload.pop('_manual_target', None)
                target = next_qualification_target(self.queue.db, row['id'], payload,
                                                   now=self.queue.now(), playing=playing)
                if not target:
                    return None
                value['targets'] = [target]
                if payload.get('_manual_target') in (None, [target['media_id'], target['version_key']]):
                    payload.pop('_manual_target', None)
                    payload.pop('_manual_until', None)
                payload['_qualification_cursor'] = [target['media_id'], target['version_key']]
                self.queue.db.execute('UPDATE tasks SET payload=? WHERE id=?',
                                      (encode(payload), row['id']))
        self.pending = Action(uuid4().hex, kind, row['id'], json.dumps(value, sort_keys=True))
        return self.pending

    def next_action(self, playing=False):
        if self.pending is not None:
            return None
        if self.followup is not None:
            task, self.followup = self.followup, None
            current = self.queue.status(task)
            if current['state'] == 'submitting':
                return self._action('submit', current)
        for row in self.queue.due(playing=playing):
            state = row['state']
            if state in ('queued', 'space_blocked'):
                targets = self.queue.db.execute('SELECT payload FROM preparation_targets WHERE task=?', (row['id'],)).fetchall()
                if not targets or any('_selection' not in json.loads(target[0]) for target in targets):
                    self._defer(row['id'], 60, 'preparation_source_not_verified')
                    continue
                return self._action('capacity', row)
            if state in ('submitted', 'uncertain', 'downloading'):
                return self._action('poll', row)
            if state == 'mapping':
                # Exact user selections and current/next may qualify while
                # another video is playing. Recommendations stay paused.
                if not finished_task(row):
                    self._defer(row['id'], 60, 'preparation_unproved_completion')
                    continue
                return self._action('qualify', row, playing)
        return None

    def perform(self, action):
        """Network lane. Return typed failures without echoing URLs or tokens."""
        value = action.request
        try:
            if self.provider.account_scope() != value['account']:
                return {'ok': False, 'error': 'ACCOUNT_CHANGED'}
            if action.kind == 'poll' or value.get('lookup_existing'):
                rows = [row for row in self.provider.offline_tasks(value['destination'])
                        if row.get('info_hash') == value['source_hash']]
                observed = {'account': value['account'], 'destination': value['destination'],
                            'source_info_hash': value['source_hash'], 'state': 'missing',
                            'file_id': '', 'parent_id': ''}
                result = {'ok': True, 'observation': observed}
                if len(rows) == 1:
                    row = rows[0]
                    observed.update(state={0: 'downloading', 1: 'downloading', 2: 'finished', 3: 'failed'}.get(row['status'], 'unknown'),
                                    file_id=row.get('file_id', ''), parent_id=row.get('parent_id', ''))
                    if row['status'] == 1 and 'progress_percent' in row:
                        result.update(progress_percent=row['progress_percent'], total_bytes=row.get('bytes'))
                elif rows:
                    observed['state'] = 'unknown'
                if rows or action.kind == 'poll':
                    return result
            if action.kind == 'capacity':
                return {'ok': True, 'capacity': self.provider.space('/115open')}
            if action.kind == 'submit':
                if value.get('manual_magnet'):
                    try:
                        active = self.magnet_guard and self.magnet_guard(action.task)
                    except (OSError, ValueError, RuntimeError, KeyError):
                        active = False
                    if active is not True:
                        return {'ok': False, 'not_sent': True}
                # Identity of the magnet is fixed; no arbitrary request URL is
                # accepted and a timeout must never replay this mutation.
                result = self.provider.add_offline('magnet:?xt=urn:btih:' + value['source_hash'], value['destination'])
                if result != {'status': 'ACCEPTED_NOT_VERIFIED'}:
                    return {'ok': False, 'error': 'UNRECOGNIZED_SUBMISSION_RESULT'}
                return {'ok': True}
            if action.kind == 'qualify':
                # This callback is a service-owned adapter, never an IPC field.
                qualified = self.qualifier(self.provider, deepcopy(value))
                if qualified and self.provider.account_scope() != value['account']:
                    return {'ok': False, 'error': 'ACCOUNT_CHANGED'}
                return {'ok': True, 'qualified': qualified}
            return {'ok': False, 'error': 'UNKNOWN_ACTION'}
        except Exception as error:
            # Exception strings from HTTP libraries commonly contain auth URLs.
            result = {'ok': False, 'error': type(error).__name__[:64]}
            from bobbi_core.media_probe import ProbeError
            if isinstance(error, ProbeError) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', str(error)):
                result['code'] = str(error)
                metrics = _probe_metrics(getattr(error, 'metrics', None))
                if metrics:
                    result['probe'] = metrics
            return result

    def _defer(self, task, delay, event, detail=None, *, target=None, manual_only=False):
        with self.queue.ledger.transaction():
            now = self.queue.now()
            due = now + delay
            if target is not None:
                # Persist a per-episode cooldown. Yield one scheduler tick
                # after an IO failure, then let any other unbound file proceed.
                self.queue.db.execute('''INSERT INTO preparation_target_schedule
                    (task,media_id,version_key,priority,retry_at) VALUES(?,?,?,0,?)
                    ON CONFLICT(task,media_id,version_key) DO UPDATE SET retry_at=excluded.retry_at''',
                    (task, target['media_id'], target['version_key'], MANUAL_RETRY if manual_only else due))
                earliest = self.queue.db.execute('''SELECT MIN(COALESCE(s.retry_at,0))
                    FROM preparation_targets p LEFT JOIN preparation_target_schedule s USING(task,media_id,version_key)
                    WHERE p.task=? AND COALESCE(s.retry_at,0)>=0 AND NOT EXISTS(SELECT 1 FROM prepared_bindings b
                        WHERE b.task=p.task AND b.media_id=p.media_id AND b.version_key=p.version_key)''',
                    (task,)).fetchone()[0]
                if earliest is not None:
                    clicked = in_manual_window(self.queue.status(task)['payload'], now)
                    due = max(now if clicked else now + 1, earliest)
            self.queue.db.execute('UPDATE tasks SET next_poll=? WHERE id=?', (due, task))
            self.queue.ledger._audit(event, None, dict(task=task, **(detail or {})))

    def _current_target(self, row, request, target):
        """A late failure must not park a renewed selection or a bound file."""
        if (row['state'] != 'mapping' or not finished_task(row)
                or row['payload']['provider_observation'] != request['observation']
                or any(row[k] != request[k] for k in ('account', 'destination', 'source_hash', 'reserved_bytes'))):
            return False
        current = self.queue.db.execute('''SELECT p.payload FROM preparation_targets p
            WHERE p.task=? AND p.media_id=? AND p.version_key=?
            AND NOT EXISTS (SELECT 1 FROM prepared_bindings b WHERE b.task=p.task
                AND b.media_id=p.media_id AND b.version_key=p.version_key)''',
            (row['id'], target['media_id'], target['version_key'])).fetchone()
        return current is not None and json.loads(current[0]) == target

    def complete(self, action, result):
        """Consume a network result once on the SQLite owner thread."""
        if self.pending is None or action != self.pending:
            return False
        self.pending = None
        row = self.queue.status(action.task)
        if row['state'] == 'suppressed':
            return False  # Late IO after confirmed removal cannot republish.
        request = action.request if action.kind == 'qualify' else None
        target = request['targets'][0] if request else None
        if target is not None and not self._current_target(row, request, target):
            return False
        if action.kind == 'submit':
            if action.request.get('manual_magnet'):
                self.magnet_guard = None
                if result.get('not_sent') is True:
                    self.queue.withdraw_unsent_magnet(action.task)
                    return True
            self.queue.submitted(action.task, result.get('ok') is True)
            if result.get('ok') is not True:
                self._defer(action.task, 60, 'preparation_submit_uncertain')
            return True
        if result.get('ok') is not True:
            # Persist typed causes, never raw provider exception strings. This
            # distinguishes mapping, probe-budget and transport failures.
            detail = {'kind': action.kind}
            for key in ('error', 'code'):
                value = result.get(key)
                if isinstance(value, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', value):
                    detail[key] = value
            metrics = _probe_metrics(result.get('probe'))
            if action.kind == 'qualify' and metrics:
                detail['probe'] = metrics
            from .media_probe import ProbeError
            blocked = (target is not None and detail.get('error') == 'ProbeError'
                       and detail.get('code') in ProbeError.STRUCTURAL_LIMITS)
            self._defer(action.task, 60, 'preparation_io_failed', detail, target=target, manual_only=blocked)
            return True
        if action.kind == 'capacity' and 'observation' in result:
            # This account already has a task for the hash. Never add it a
            # second time or acquire cleanup rights to someone else's files.
            self.queue.observe(action.task, result['observation'], existing=True,
                               progress_percent=result.get('progress_percent'), total_bytes=result.get('total_bytes'))
        elif action.kind == 'capacity':
            capacity = result['capacity']
            if self.queue.begin_submission(action.task, capacity['total'], capacity['free']):
                self.followup = action.task
            else:
                self._defer(action.task, 30, 'preparation_wait_capacity_or_slot')
        elif action.kind == 'poll':
            self.queue.observe(action.task, result['observation'],
                               progress_percent=result.get('progress_percent'), total_bytes=result.get('total_bytes'))
        elif action.kind == 'qualify':
            value = result['qualified']
            if not isinstance(value, dict) or set(value) != {'file', 'qualification', 'mapping'}:
                self._defer(action.task, 60, 'preparation_qualification_unavailable', target=target)
                return True
            # Both checks may fail. Leave the task unresolved and preserve the
            # observed resource; there is no index publication before publish.
            try:
                file, mapping = value['file'], value['mapping']
                check_mapping(row, file, target, mapping)
                external = row['payload'].get('_existing_task')
                resource = self.queue.ledger.register(file, managed=not external, identity_verified=True)
                self.queue.ledger.mark_ready(resource, value['qualification'])
                self.queue.publish(action.task, resource, mapping)
            except (KeyError, ValueError, TypeError) as error:
                self._defer(action.task, 60, 'preparation_qualification_rejected',
                            dict(error=type(error).__name__), target=target)
        return True
