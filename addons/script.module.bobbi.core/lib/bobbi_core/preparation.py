"""Durable account-scoped preparation state; no provider IO or Kodi imports.

The service owns this writer. UI clients can request/status/cancel a subscription,
but cannot call publication or manufacture verification evidence.
"""
import hashlib
import json
import re
from pathlib import PurePosixPath
from uuid import uuid4

from bobbi_core.ledger import encode
from bobbi_core.retention import required_free_bytes

PRIORITY = {'manual': -1, 'current': 0, 'next': 1, 'recommendation': 3}
BACKGROUND_TRANSFER = 2
IN_FLIGHT = ('submitting', 'submitted', 'uncertain', 'downloading', 'mapping', 'checking')
TERMINAL = ('ready', 'failed', 'suppressed')
MANUAL_WINDOW = 100
DOWNLOAD_POLL = 15
MEDIA = re.compile(r'tmdb:(?:movie:[1-9]\d*|tv:[1-9]\d*:s\d+:e[1-9]\d*)\Z')
TV_EPISODE = re.compile(r'tmdb:tv:([1-9]\d*):s(\d+):e([1-9]\d*)\Z')
IDLE_TARGET = 3
# A negative retry_at is not a date. Only a new explicit selection can
# re-arm a file that exhausted a structural probe limit.
MANUAL_RETRY = -1


def scope_path(value):
    if (not isinstance(value, str) or not value.startswith('/115open/')
            or '\\' in value or '\x00' in value
            or any(part in {'.', '..', ''} for part in value.split('/')[1:])
            or str(PurePosixPath(value)) != value):
        raise ValueError('Exact scoped 115 destination required')
    return value


def checked_request(request):
    required = {'provider', 'account', 'destination', 'source_info_hash', 'media_id',
                'version_key', 'bytes_required', 'purpose'}
    if not isinstance(request, dict) or set(request) != required:
        raise ValueError('Invalid preparation request fields')
    result = dict(request)
    if result['provider'] != '115':
        raise ValueError('Unsupported provider')
    for key in ('account', 'version_key'):
        if not isinstance(result[key], str) or not 1 <= len(result[key]) <= 256:
            raise ValueError('Stable account and release identities required')
    scope_path(result['destination'])
    if not isinstance(result['source_info_hash'], str) or not re.fullmatch('[0-9a-f]{40}', result['source_info_hash']):
        raise ValueError('Real normalized torrent info hash required')
    if not isinstance(result['media_id'], str) or not MEDIA.fullmatch(result['media_id']):
        raise ValueError('Exact media/episode identity required')
    if type(result['bytes_required']) is not int or result['bytes_required'] <= 0:
        raise ValueError('Positive bounded reservation required')
    if result['purpose'] not in PRIORITY:
        raise ValueError('Unknown preparation purpose')
    return result


def in_manual_window(payload, now, delay=0):
    deadline = payload.get('_manual_until')
    return type(deadline) in (int, float) and now + delay < deadline <= now + MANUAL_WINDOW


def lookup_existing(payload):
    """New local ledgers can still refer to an existing remote series pack."""
    return ('_manual_until' in payload or
            (payload.get('purpose') in ('current', 'next') and bool(TV_EPISODE.fullmatch(payload.get('media_id', '')))))


def transfer_key(account, destination, source_hash):
    return hashlib.sha256(encode(['115', account, destination, source_hash]).encode()).hexdigest()


def _valid_percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def _download_sample(row, now, percent, size):
    """Estimate bytes/sec between adjacent observations of the same CD2 task."""
    sample = {'progress_percent': percent}
    if type(size) is not int or not 0 < size < 2**64:
        return sample
    sample['bytes'] = size
    previous = row['payload'].get('_download')
    if not isinstance(previous, dict):
        return sample
    before = previous.get('progress_percent')
    elapsed = now - row['updated']
    if (row['state'] == 'downloading' and previous.get('bytes') == size
            and _valid_percent(before) and before <= percent and 1 <= elapsed <= 2 * DOWNLOAD_POLL):
        sample['download_bps'] = round((percent - before) * size / (100 * elapsed))
    return sample


def download_status(row, now):
    """Only fresh numeric display data can cross IPC. A deferred poll invalidates it."""
    if (row['state'] != 'downloading' or row['next_poll'] > row['updated'] + DOWNLOAD_POLL
            or not row['updated'] <= now <= row['next_poll'] + DOWNLOAD_POLL):
        return {}
    sample = json.loads(row['payload']).get('_download', {})
    if not isinstance(sample, dict) or not _valid_percent(sample.get('progress_percent')):
        return {}
    result = {'progress_percent': sample['progress_percent']}
    speed = sample.get('download_bps')
    if type(speed) is int and 0 <= speed < 2**64:
        result['download_bps'] = speed
    return result


def finished_task(row):
    """A persisted completion, never a file qualification or a fresh cloud read.

    A mapping/checking label alone is insufficient (including legacy rows).
    Completion must already be persisted for this account, destination and
    torrent with both cloud object IDs. Unknown/malformed evidence fails closed.
    """
    if not hasattr(row, 'keys') or not {
            'provider', 'state', 'source_hash', 'account', 'destination', 'payload'} <= set(row.keys()):
        return False
    if row['provider'] != '115' or row['state'] not in ('mapping', 'checking', 'ready'):
        return False
    if (not isinstance(row['account'], str) or not 1 <= len(row['account']) <= 256
            or not isinstance(row['source_hash'], str)
            or not re.fullmatch('[0-9a-f]{40}', row['source_hash'])):
        return False
    try:
        scope_path(row['destination'])
        payload = row['payload'] if isinstance(row['payload'], dict) else json.loads(row['payload'])
    except (TypeError, ValueError):
        return False
    observation = payload.get('provider_observation') if isinstance(payload, dict) else None
    if not isinstance(observation, dict) or set(observation) != {
            'account', 'destination', 'source_info_hash', 'state', 'file_id', 'parent_id'}:
        return False
    return (not payload.get('_removed_from_cloud') and observation['state'] == 'finished'
            and observation['account'] == row['account']
            and observation['destination'] == row['destination']
            and observation['source_info_hash'] == row['source_hash']
            and all(isinstance(observation[key], str) and observation[key].strip()
                    for key in ('file_id', 'parent_id')))


def _check_selection(request, selection):
    required = {'file', 'title', 'release_title', 'anime', 'request_id', 'metadata_sha256', 'work_identity'}
    if not isinstance(selection, dict) or set(selection) not in (required, required | {'metadata_backend'}):
        raise ValueError('Invalid source-selection evidence')
    if 'metadata_backend' in selection:
        from .metadata_cache import SELECTED_BACKEND
        file = selection.get('file')
        if (selection['metadata_backend'] != SELECTED_BACKEND or not isinstance(file, dict)
                or type(file.get('id')) is not int or file['id'] < 1):
            raise ValueError('Unknown selected file table backend')
    work = selection['work_identity']
    if not isinstance(work, dict):
        raise ValueError('Invalid source work identity')
    if 'following' in work:
        from .episode_sequence import following
        episode = TV_EPISODE.fullmatch(request['media_id'])
        if (not episode or work.get('provider') != 'tmdb' or work.get('kind') != 'tv' or type(work.get('id')) is not int
                or work.get('id') != int(episode[1])):
            raise ValueError('Episode order belongs to another work')
        following(int(episode[2]), int(episode[3]), work)
    if 'release_number' in work or 'sequence_sha256' in work:
        if ('following' not in work or type(work.get('release_number')) is not int
                or not 1 <= work['release_number'] <= 6000
                or not isinstance(work.get('sequence_sha256'), str)
                or not re.fullmatch('[0-9a-f]{64}', work['sequence_sha256'])):
            raise ValueError('Invalid numbered release order')
    encode(selection)


def verified_pack_origin(db, task_id, media_id, version_key):
    """Return only the accepted source behind this exact ledger target."""
    from .preparation_pack import pack_origin
    try:
        return pack_origin(db, task_id, media_id, version_key)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def check_mapping(row, item, target, evidence):
    """Check once before registering, then against live rows at publication."""
    required = {'source_info_hash', 'cloud_root_id', 'cloud_file_id', 'cloud_path',
                'torrent_path', 'torrent_file_id', 'bytes'}
    if (not isinstance(evidence, dict) or set(evidence) != required
            or type(evidence['torrent_file_id']) is not int or evidence['torrent_file_id'] < 0):
        raise ValueError('Exact BT/cloud file evidence required')
    relative = evidence['torrent_path']
    if (not isinstance(relative, str) or not relative or '\\' in relative or '\x00' in relative
            or PurePosixPath(relative).is_absolute() or any(p in ('', '.', '..') for p in relative.split('/'))):
        raise ValueError('Canonical torrent path required')
    if (not finished_task(row) or item['account'] != row['account'] or item['provider'] != row['provider']
            or any(item[key] != target[key] for key in ('account', 'provider', 'media_id', 'version_key'))
            or target['destination'] != row['destination'] or target['bytes_required'] != row['reserved_bytes']
            or target['source_info_hash'] != row['source_hash'] or evidence['source_info_hash'] != row['source_hash']
            or evidence['cloud_root_id'] != row['payload']['provider_observation']['file_id']
            or evidence['cloud_file_id'] != item['file_id'] or evidence['cloud_path'] != item['cloud_path']
            or evidence['bytes'] != item['bytes'] or not isinstance(item['cloud_path'], str)
            or not item['cloud_path'].startswith(row['destination'] + '/')):
        raise ValueError('File evidence does not belong to this cloud task')
    selection = target.get('_selection')
    if selection is not None and selection.get('file') != dict(
            id=evidence['torrent_file_id'], path=relative, length=evidence['bytes']):
        raise ValueError('Published evidence differs from the selected torrent file')


class PreparationQueue:
    def __init__(self, ledger, *, account=None, destination=None):
        from .preparation_pack import install
        self.ledger = ledger
        self.db = ledger.db
        self.now = ledger.now
        self.account, self.destination = account, destination
        install(ledger)

    def status(self, task):
        row = self.db.execute('SELECT * FROM tasks WHERE id=? AND provider!=?', (task, 'legacy')).fetchone()
        if row is None:
            raise KeyError(task)
        return self._decode_task(row, self.now())

    @staticmethod
    def _decode_task(row, now):
        result = dict(row)
        result['payload'] = json.loads(result['payload'])
        if in_manual_window(result['payload'], now):
            result['priority'] = PRIORITY['manual']
        return result

    def _check_member(self, row, task, request, selection):
        # Harvest and advance have no permission to submit. Even if the hash
        # was later selected again, the old task must still own this table.
        if (row is None or row['id'] != task or not finished_task(row)
                or row['account'] != request['account'] or row['destination'] != request['destination']
                or row['source_hash'] != request['source_info_hash'] or selection is None):
            raise ValueError('Completed source task changed')
        file = selection['file']
        if not self.db.execute('''SELECT 1 FROM preparation_targets WHERE task=?
                AND json_extract(payload,'$._selection.metadata_sha256')=? LIMIT 1''',
                (task, selection['metadata_sha256'])).fetchone():
            raise ValueError('Unrelated torrent file table')
        if self.db.execute('''SELECT 1 FROM preparation_targets WHERE task=?
                AND (media_id,version_key)!=(?,?) AND (media_id=? OR
                json_extract(payload,'$._selection.file.id')=? OR json_extract(payload,'$._selection.file.path')=?)
                LIMIT 1''', (task, request['media_id'], request['version_key'],
                             request['media_id'], file['id'], file['path'])).fetchone():
            raise ValueError('Ambiguous file or episode in the completed task')

    def _unbound_magnet(self, row):
        return (json.loads(row['payload']).get('_manual_magnet') is True
                and not self.db.execute('SELECT 1 FROM preparation_targets WHERE task=?', (row['id'],)).fetchone())

    def can_reopen_magnet(self, row, click):
        """A fresh click can replace a removed cloud-only job, never a BT mapping."""
        payload = json.loads(row['payload'])
        original = payload.get('_magnet_request')
        return (row['state'] == 'suppressed' and payload.get('_removed_from_cloud') is True
                and self._unbound_magnet(row) and original and click and original != click
                and not self.db.execute('''SELECT 1 FROM tasks WHERE provider='115' AND account=? AND destination=?
                    AND source_hash=? AND json_extract(payload,'$._magnet_request')=?''',
                    (self.account, self.destination, row['source_hash'], click)).fetchone())

    def _release_retired_key(self, row, request, selection):
        # Keep the old task ID inert and its files playable. The new click
        # must acquire its own cloud observation and qualify each file.
        digest, click = selection['metadata_sha256'], selection['request_id']
        if (row['reserved_bytes'] != request['bytes_required'] and not self._unbound_magnet(row)
                or json.loads(row['payload']).get('_magnet_request') == click
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                or not isinstance(click, str) or not re.fullmatch('[0-9a-f]{32}', click)
                or self.db.execute('''SELECT 1 FROM preparation_targets WHERE task=?
                    AND json_extract(payload,'$._selection.request_id')=? LIMIT 1''', (row['id'], click)).fetchone()):
            raise ValueError('Fresh selection of the same torrent required')
        if self.db.execute('''SELECT 1 FROM tasks t JOIN prepared_bindings b ON b.task=t.id
                LEFT JOIN preparation_targets p USING(task,media_id,version_key)
                WHERE t.provider='115' AND t.account=? AND t.destination=? AND t.source_hash=?
                AND json_extract(p.payload,'$._selection.metadata_sha256') IS NOT ? LIMIT 1''',
                (request['account'], request['destination'], request['source_info_hash'], digest)).fetchone():
            raise ValueError('Retained task file table changed')
        self.db.execute("UPDATE tasks SET state='suppressed',dedup_key='removed:' || id WHERE id=?", (row['id'],))

    def request(self, request, selection=None, *, existing_task=None, origin_id=None, target_rank=None):
        request = checked_request(request)
        if ((self.account is not None and request['account'] != self.account)
                or (self.destination is not None and request['destination'] != self.destination)):
            raise ValueError('Request outside active preparation scope')
        if target_rank is None:
            target_rank = max(0, PRIORITY[request['purpose']])
        if type(target_rank) is not int or not 0 <= target_rank <= IDLE_TARGET:
            raise ValueError('Invalid target rank')
        if origin_id is not None and (existing_task is None or not isinstance(origin_id, str)
                                     or not re.fullmatch('[0-9a-f]{32}', origin_id)):
            raise ValueError('Invalid pack origin')
        # A click temporarily promotes one file. The stored rank belongs to
        # the transfer, including any other episodes sharing the same hash.
        rank = BACKGROUND_TRANSFER if request['purpose'] == 'manual' else PRIORITY[request['purpose']]
        payload = dict(request)
        if selection is not None:
            # Service-private output from verified_intents; never accepted as
            # a ready/verified flag through the IPC request schema.
            _check_selection(request, selection)
            payload['_selection'] = selection
        key = transfer_key(request['account'], request['destination'], request['source_info_hash'])
        with self.ledger.transaction():
            row = self.db.execute('SELECT * FROM tasks WHERE dedup_key=?', (key,)).fetchone()
            if existing_task is not None:
                self._check_member(row, existing_task, request, selection)
            if (row and row['state'] in ('ready', 'suppressed') and existing_task is None and target_rank == 0
                    and request['purpose'] == 'manual' and selection is not None
                    and json.loads(row['payload']).get('_removed_from_cloud') is True):
                self._release_retired_key(row, request, selection)
                row = None
            if row is not None:
                if row['reserved_bytes'] != request['bytes_required']:
                    # A feed size is a capacity estimate, never source proof.
                    # Only the first independently proved BT table may replace it.
                    if selection is None or not self._unbound_magnet(row):
                        raise ValueError('Same torrent changed size; reconcile metadata first')
                    self.db.execute('UPDATE tasks SET reserved_bytes=? WHERE id=?',
                                    (request['bytes_required'], row['id']))
                if row['state'] == 'suppressed' or json.loads(row['payload']).get('_removed_from_cloud'):
                    raise ValueError('Cleaned resource requires an explicit user re-prepare')
                task, existing = row['id'], True
                if target_rank < IDLE_TARGET:
                    self.db.execute('UPDATE tasks SET priority=MIN(priority,?) WHERE id=?',
                                    (rank, task))
            else:
                if self.db.execute("SELECT COUNT(*) FROM tasks WHERE provider!='legacy' AND state NOT IN ('ready','failed','suppressed')").fetchone()[0] >= 256:
                    raise ValueError('Bounded task queue is full')
                task, existing = uuid4().hex, False
                self.db.execute('''INSERT INTO tasks(id,source_hash,payload,state,reserved_bytes,updated,
                    provider,account,destination,dedup_key,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                    (task, request['source_info_hash'], encode(request), 'queued', request['bytes_required'],
                     self.now(), request['provider'], request['account'], request['destination'], key, rank))
                self.ledger._audit('preparation_requested', None, {'task': task, 'dedup_key': key})
            inserted = self.db.execute('INSERT OR IGNORE INTO preparation_targets VALUES(?,?,?,?)',
                                       (task, request['media_id'], request['version_key'], encode(payload))).rowcount
            fresh_selection = selection is not None
            repeated_click = False
            if not inserted and selection is not None:
                old_payload = json.loads(self.db.execute('SELECT payload FROM preparation_targets WHERE task=? AND media_id=? AND version_key=?',
                    (task, request['media_id'], request['version_key'])).fetchone()[0])
                old = old_payload.get('_selection')
                fresh_selection = not old or old.get('request_id') != selection['request_id']
                repeated_click = not fresh_selection and old_payload['purpose'] == 'manual'
                if old and (any(old.get(key) != selection.get(key) for key in ('file', 'metadata_sha256', 'release_title'))
                            or ('metadata_backend' in old and old['metadata_backend'] != selection.get('metadata_backend'))):
                    raise ValueError('Prepared target metadata changed; reconcile before replacing')
                active = json.loads(row['payload'])
                if (old and request['purpose'] != 'manual' and in_manual_window(active, self.now())
                        and active.get('_manual_target') == [request['media_id'], request['version_key']]):
                    return dict(task_id=task, state=row['state'], existing=True)
                self.db.execute('UPDATE preparation_targets SET payload=? WHERE task=? AND media_id=? AND version_key=?',
                    (encode(payload), task, request['media_id'], request['version_key']))
                from bobbi_core.prepared_qualification import qualification_target
                if (qualification_target(old_payload) != qualification_target(payload)
                        and self.db.execute('SELECT 1 FROM prepared_bindings WHERE task=? AND media_id=? AND version_key=? LIMIT 1',
                            (task, request['media_id'], request['version_key'])).fetchone()):
                    # The token includes accepted target evidence. Notify the
                    # existing generation-driven publisher in this same owner
                    # transaction; never bypass rejection of the old token.
                    generation = self.generation() + 1
                    self.db.execute("INSERT INTO settings VALUES('prepared_generation',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                    (str(generation),))
                    self.ledger._audit('prepared_target_changed', None, {'task': task, 'generation': generation})
            # The origin is separate from selection.request_id, which follows
            # the latest intake. A rolling window must retain its original
            # manual receipt, including the precise MatriX file-ID namespace.
            if selection is not None:
                self.db.execute('''INSERT INTO preparation_target_schedule
                    (task,media_id,version_key,origin_id,priority) VALUES(?,?,?,?,?)
                    ON CONFLICT(task,media_id,version_key) DO UPDATE SET
                    origin_id=excluded.origin_id,priority=excluded.priority''',
                    (task, request['media_id'], request['version_key'], origin_id, target_rank))
            new_target = inserted and existing and row['state'] == 'ready'
            if existing and (new_target or (inserted and row['state'] == 'mapping')):
                # A completed transfer reopened solely for distant episodes
                # must yield to foreground and near-term work on other tasks.
                idle = new_target and target_rank == IDLE_TARGET
                self.db.execute('''UPDATE tasks SET state='mapping',next_poll=0,
                    priority=CASE WHEN ? THEN ? ELSE priority END WHERE id=?''', (idle, IDLE_TARGET, task))
            if (request['purpose'] == 'manual' and existing_task is None
                    and not repeated_click
                    and (not existing or new_target or row['state'] not in TERMINAL)
                    and not self.db.execute('''SELECT 1 FROM prepared_bindings
                        WHERE task=? AND media_id=? AND version_key=? LIMIT 1''',
                        (task, request['media_id'], request['version_key'])).fetchone()):
                # Wake this file only. A refreshed pack can carry the original
                # manual purpose, but is never a new click.
                now = self.now()
                active = json.loads(row['payload']) if existing else dict(request)
                if existing and row['state'] == 'mapping' and fresh_selection and target_rank == 0:
                    self.db.execute('''UPDATE preparation_target_schedule SET retry_at=0
                        WHERE task=? AND media_id=? AND version_key=?''',
                        (task, request['media_id'], request['version_key']))
                    self.db.execute('UPDATE tasks SET next_poll=0 WHERE id=?', (task,))
                active['_manual_until'] = now + MANUAL_WINDOW
                active['_manual_target'] = [request['media_id'], request['version_key']]
                poll_at = now if existing and row['state'] == 'mapping' else now + 1
                self.db.execute('''UPDATE tasks SET payload=?,next_poll=CASE
                    WHEN state IN ('submitted','downloading','mapping') AND next_poll<=updated+?
                    THEN MIN(next_poll,?) ELSE next_poll END WHERE id=?''',
                    (encode(active), DOWNLOAD_POLL, poll_at, task))
        return {'task_id': task, 'state': self.status(task)['state'], 'existing': existing}

    def retire_offline(self, account, destination, source_hash, files):
        # A deleted remote job must not poll forever as 'uncertain' and
        # reserve a download slot. Never infer a deletion from a missing row.
        if type(files) is not bool:
            raise ValueError('Explicit file deletion flag required')
        if ((self.account is not None and self.account != account)
                or (self.destination is not None and self.destination != destination)):
            return
        with self.ledger.transaction():
            if self.account == account and self.destination == destination:
                # A click already queued before this acknowledgement must not
                # open a fresh task when its metadata reply arrives late.
                self.db.execute('''UPDATE preparation_intents SET state='failed',result=?,updated=?
                    WHERE state IN ('queued','validating') AND json_extract(payload,'$.selected.source_info_hash')=?''',
                    (encode(dict(stage='publication', reason='source_removed')), self.now(), source_hash))
            # Task-only deletion can leave published files on several retired
            # generations. A later file deletion must also revoke those grants.
            rows = self.db.execute('''SELECT id,state,payload FROM tasks t WHERE provider='115'
                AND account=? AND destination=? AND source_hash=? AND (state!='suppressed'
                    OR (? AND json_extract(payload,'$._removed_from_cloud')=1
                        AND EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=t.id)))''',
                (account, destination, source_hash, files)).fetchall()
            for task, state, raw in rows:
                payload = dict(json.loads(raw), _removed_from_cloud=True)
                # A retained file remains playable after task-only deletion.
                # Revoke further harvesting even for a previously ready pack.
                target = 'ready' if state == 'ready' and not files else 'suppressed'
                self.db.execute("UPDATE tasks SET state=?,updated=?,payload=? WHERE id=?",
                                (target, self.now(), encode(payload), task))
                if files:
                    self.db.execute('DELETE FROM prepared_bindings WHERE task=?', (task,))
                self.ledger._audit('preparation_task_removed', None, {'task': task, 'files': files})
            if files and rows:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('prepared_generation',?)",
                                (str(self.generation() + 1),))

    def begin_submission(self, task, total, free, *, magnet=None, click=None):
        # Persist the uncertainty boundary BEFORE calling AddOfflineFiles.
        with self.ledger.transaction():
            if magnet is not None:
                # Only an explicitly selected public magnet can start without
                # a file table. This is a transfer, never a prepared binding.
                source, size = magnet
                scope_path(self.destination)
                key = transfer_key(self.account, self.destination, source)
                old = self.db.execute('SELECT * FROM tasks WHERE dedup_key=?', (key,)).fetchone()
                if (not self.account
                        or not re.fullmatch('[0-9a-f]{40}', source) or type(size) is not int or not 0 < size < 2**63
                        or old and not self.can_reopen_magnet(old, click)
                        or self.db.execute("SELECT COUNT(*) FROM tasks WHERE provider!='legacy' AND state NOT IN ('ready','failed','suppressed')").fetchone()[0] >= 256):
                    return False
                provider, account = '115', self.account
            else:
                row = self.status(task)
                if row['state'] not in ('queued', 'space_blocked'):
                    raise ValueError('Cannot resubmit a possibly submitted task')
                provider, account, size = row['provider'], row['account'], row['reserved_bytes']
            active = self.db.execute("SELECT provider,account,destination,source_hash,state,payload FROM tasks WHERE state IN ('reserved','submitting','submitted','uncertain','downloading','mapping','checking')").fetchall()
            if sum(not finished_task(item) for item in active) >= 2:
                return False
            if type(total) is not int or type(free) is not int or not 0 <= free <= total or total <= 0:
                raise ValueError('Fresh provider capacity required')
            reserved = self.db.execute("SELECT COALESCE(SUM(reserved_bytes),0) FROM tasks WHERE provider=? AND account=? AND state IN ('submitting','submitted','uncertain','downloading','mapping','checking')",
                                       (provider, account)).fetchone()[0]
            if free < required_free_bytes(total, reserved, size):
                if magnet is None:
                    self.db.execute("UPDATE tasks SET state='space_blocked',updated=? WHERE id=?", (self.now(), task))
                return False
            if magnet is not None:
                if old:
                    self.db.execute("UPDATE tasks SET dedup_key='removed:' || id WHERE id=?", (old['id'],))
                payload = encode(dict(_manual_magnet=True, _magnet_request=click,
                                      _previous_removed=old['id'] if old else None,
                                      _manual_until=self.now() + MANUAL_WINDOW))
                self.db.execute('''INSERT INTO tasks(id,source_hash,payload,state,reserved_bytes,updated,
                    provider,account,destination,dedup_key,priority,attempts) VALUES(?,?,?,'submitting',?,?,'115',?,?,?,?,1)''',
                    (task, source, payload, size, self.now(), self.account, self.destination, key, BACKGROUND_TRANSFER))
            else:
                self.db.execute("UPDATE tasks SET state='submitting',updated=?,attempts=attempts+1 WHERE id=?", (self.now(), task))
            self.ledger._audit('preparation_submit_intent', None, {'task': task})
        return True

    def withdraw_unsent_magnet(self, task):
        # The IO worker refused the grant before entering add_offline.
        # Never release an ambiguous or already submitted transfer.
        with self.ledger.transaction():
            row = self.status(task)
            if row['state'] != 'submitting' or not row['payload'].get('_manual_magnet'):
                raise ValueError('Not an unsent manual transfer')
            if not self.db.execute('SELECT 1 FROM preparation_targets WHERE task=?', (task,)).fetchone():
                self.db.execute('DELETE FROM tasks WHERE id=?', (task,))
                previous = row['payload'].get('_previous_removed')
                if previous:
                    self.db.execute("UPDATE tasks SET dedup_key=? WHERE id=? AND dedup_key='removed:' || id",
                                    (row['dedup_key'], previous))
            else:
                row['payload'].pop('_manual_magnet')
                self.db.execute("UPDATE tasks SET state='queued',payload=?,updated=? WHERE id=?",
                                (encode(row['payload']), self.now(), task))
            self.ledger._audit('preparation_not_sent', None, {'task': task})

    def submitted(self, task, accepted):
        with self.ledger.transaction():
            row = self.status(task)
            if row['state'] != 'submitting':
                raise ValueError('Late/duplicate submission result')
            state = 'submitted' if accepted is True else 'uncertain'
            now = self.now()
            delay = 1 if accepted is True and in_manual_window(row['payload'], now, 1) else 5
            self.db.execute('UPDATE tasks SET state=?,updated=?,next_poll=? WHERE id=?', (state, now, now + delay, task))
            self.ledger._audit('preparation_' + state, None, {'task': task})

    def recover(self):
        with self.ledger.transaction():
            scope = (self.account, self.account, self.destination, self.destination)
            self.db.execute('''UPDATE tasks SET state='uncertain',next_poll=?,updated=? WHERE state='submitting'
                AND (? IS NULL OR account=?) AND (? IS NULL OR destination=?)''', (self.now(), self.now(), *scope))
            self.db.execute('''UPDATE tasks SET state='mapping',next_poll=? WHERE state='checking'
                AND (? IS NULL OR account=?) AND (? IS NULL OR destination=?)''', (self.now(), *scope))

    def observe(self, task, observation, *, progress_percent=None, total_bytes=None, existing=False):
        # Provider responses enter only through the service's reviewed decoder.
        allowed = {'account', 'destination', 'source_info_hash', 'state', 'file_id', 'parent_id'}
        if set(observation) != allowed or observation['state'] not in ('missing', 'downloading', 'finished', 'failed', 'unknown'):
            raise ValueError('Unrecognized provider observation')
        with self.ledger.transaction():
            row = self.status(task)
            queued = row['state'] in ('queued', 'space_blocked')
            if existing and (not lookup_existing(row['payload']) or observation['state'] == 'missing'):
                raise ValueError('No matching existing transfer')
            if row['state'] in TERMINAL or queued != existing:
                raise ValueError('Unsolicited/stale provider observation')
            for key, column in (('account', 'account'), ('destination', 'destination'), ('source_info_hash', 'source_hash')):
                if observation[key] != row[column]:
                    raise ValueError('Observation belongs to another account/source')
            state = {'missing': 'uncertain', 'unknown': 'uncertain', 'downloading': 'downloading',
                     'finished': 'mapping', 'failed': 'failed'}[observation['state']]
            if state == 'mapping' and (not observation['file_id'] or not observation['parent_id']):
                state = 'uncertain'  # A name/size is not a cloud object identity.
            payload = dict(row['payload'], provider_observation=observation)
            if existing:
                payload['_existing_task'] = True
            now = self.now()
            # Keep telemetry separate from the exact completion-evidence schema.
            payload.pop('_download', None)
            delay = 60 if state == 'uncertain' else DOWNLOAD_POLL
            if state == 'downloading':
                if in_manual_window(payload, now, 2):
                    delay = 2
                if _valid_percent(progress_percent):
                    payload['_download'] = _download_sample(row, now, progress_percent, total_bytes)
            if state == 'mapping' and (existing or payload.get('purpose') == 'manual' or in_manual_window(payload, now)):
                delay = 0  # An existing transfer or foreground selection can qualify immediately.
            if (state == 'mapping' and payload.get('_manual_magnet')
                    and not self.db.execute('SELECT 1 FROM preparation_targets WHERE task=?', (task,)).fetchone()):
                # Transfer complete. There is no prepared video to publish.
                state = 'ready'
            self.db.execute('UPDATE tasks SET state=?,payload=?,next_poll=?,updated=? WHERE id=?',
                            (state, encode(payload), now + delay, now, task))
            self.ledger._audit('preparation_observed', None, {'task': task, 'state': state})
        return state

    def manual_delay(self):
        """Keep the owner's idle backoff from postponing the next foreground poll."""
        now = self.now()
        poll = self.db.execute('''SELECT MIN(next_poll) FROM tasks
            WHERE provider='115' AND state IN ('queued','space_blocked','submitting',
                'submitted','uncertain','downloading','mapping')
            AND (? IS NULL OR account=?) AND (? IS NULL OR destination=?)
            AND json_extract(payload,'$._manual_until')>?
            AND json_extract(payload,'$._manual_until')<=?''', (self.account, self.account,
                self.destination, self.destination, now, now + MANUAL_WINDOW)).fetchone()[0]
        return None if poll is None else max(0, poll - now)

    def due(self, playing=False, limit=16):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError('Bounded task page required')
        # Rank before paging. The latest click temporarily outranks current/next,
        # then the persisted priority resumes even across an owner restart.
        now = self.now()
        rows = self.db.execute('''SELECT * FROM tasks WHERE provider!='legacy'
            AND (? IS NULL OR account=?) AND (? IS NULL OR destination=?)
            AND state NOT IN ('ready','failed','suppressed') AND next_poll<=? AND (?=0 OR priority<=?)
            AND (state!='mapping' OR EXISTS (
                SELECT 1 FROM preparation_targets p LEFT JOIN preparation_target_schedule s
                  USING(task,media_id,version_key)
                WHERE p.task=tasks.id AND COALESCE(s.retry_at,0) BETWEEN 0 AND ?
                  AND (?=0 OR COALESCE(s.priority,0)<? OR
                      (json_extract(tasks.payload,'$._manual_until')>? AND json_extract(tasks.payload,'$._manual_until')<=?
                       AND p.media_id=json_extract(tasks.payload,'$._manual_target[0]')
                       AND p.version_key=json_extract(tasks.payload,'$._manual_target[1]')))
                  AND NOT EXISTS (SELECT 1 FROM prepared_bindings b
                      WHERE b.task=p.task AND b.media_id=p.media_id AND b.version_key=p.version_key)))
            ORDER BY CASE WHEN json_extract(payload,'$._manual_until')>?
                AND json_extract(payload,'$._manual_until')<=? THEN json_extract(payload,'$._manual_until') END DESC,
                priority,updated,id LIMIT ?''',
            (self.account, self.account, self.destination, self.destination,
             now, int(bool(playing)), BACKGROUND_TRANSFER, now, int(bool(playing)), IDLE_TARGET,
             now, now + MANUAL_WINDOW, now, now + MANUAL_WINDOW, limit)).fetchall()
        return [self._decode_task(row, now) for row in rows]

    def publish(self, task, resource, evidence):
        with self.ledger.transaction():
            row, item = self.status(task), self.ledger.get(resource)
            if item['state'] != 'ready':
                raise ValueError('Only qualified media can be published')
            target = self.db.execute('SELECT payload FROM preparation_targets WHERE task=? AND media_id=? AND version_key=?',
                                     (task, item['media_id'], item['version_key'])).fetchone()
            if not target:
                raise ValueError('Unrequested media or release')
            check_mapping(row, item, json.loads(target['payload']), evidence)
            previous = self.db.execute('SELECT evidence FROM prepared_bindings WHERE task=? AND resource=?', (task, resource)).fetchone()
            if previous:
                if previous[0] != encode(evidence):
                    raise ValueError('Published binding changed')
                return self.generation()
            # Transfer only this requalified file from a retired task, in
            # the same transaction as publication. Unrelated episodes stay.
            self.db.execute('''DELETE FROM prepared_bindings WHERE resource=? AND media_id=? AND version_key=?
                AND task IN (SELECT id FROM tasks WHERE provider='115' AND account=? AND destination=?
                    AND source_hash=? AND state='suppressed' AND json_extract(payload,'$._removed_from_cloud')=1)''',
                (resource, item['media_id'], item['version_key'], row['account'], row['destination'], row['source_hash']))
            self.db.execute('INSERT INTO prepared_bindings VALUES(?,?,?,?,?)',
                            (task, resource, item['media_id'], item['version_key'], encode(evidence)))
            generation = self.generation() + 1
            self.db.execute("INSERT INTO settings VALUES('prepared_generation',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(generation),))
            # A pack may have more requested episodes; each remains independently
            # unresolved until it has its own qualified binding.
            missing = self.db.execute('''SELECT COUNT(*) FROM preparation_targets t WHERE task=?
                AND NOT EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=t.task
                AND b.media_id=t.media_id AND b.version_key=t.version_key)''', (task,)).fetchone()[0]
            self.db.execute('UPDATE tasks SET state=?,updated=? WHERE id=?', ('mapping' if missing else 'ready', self.now(), task))
            self.ledger._audit('prepared_published', resource, {'task': task, 'generation': generation})
        return generation

    def generation(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='prepared_generation'").fetchone()
        return int(row[0]) if row else 0

    def resolve(self, account, media_id, version_key):
        rows = self.db.execute('''SELECT b.resource FROM prepared_bindings b JOIN tasks t ON t.id=b.task
            WHERE t.account=? AND b.media_id=? AND b.version_key=? ORDER BY b.resource LIMIT 2''',
                               (account, media_id, version_key)).fetchall()
        candidates = [self.ledger.get(row[0]) for row in rows]
        candidates = [item for item in candidates if item['state'] == 'ready' and not item['suppressed']]
        return candidates[0] if len(candidates) == 1 else None
