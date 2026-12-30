"""Read additional episodes from an admitted, completed 115 transfer.

The ledger owner schedules small pages. Its existing IO lane verifies the
source again and proposes exact targets. Neither a job nor its cursor can
create a transfer, grant cleanup rights or publish a cloud file.
"""
import hashlib
import json
from pathlib import PurePosixPath
import re

from .ledger import encode
from .ledger_extension import install_extension
from .metadata_cache import BACKEND, SELECTED_BACKEND, file_table_digest
from .preparation import IDLE_TARGET, TV_EPISODE, check_mapping, checked_request, finished_task, in_manual_window
from .source_intent import VIDEO_SUFFIXES, checked_body


_SCHEMA = {
    'preparation_target_schedule': '''CREATE TABLE preparation_target_schedule(
        task TEXT REFERENCES tasks(id), media_id TEXT NOT NULL, version_key TEXT NOT NULL,
        origin_id TEXT, priority INTEGER NOT NULL, retry_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(task,media_id,version_key),
        FOREIGN KEY(task,media_id,version_key) REFERENCES preparation_targets(task,media_id,version_key)
            ON DELETE CASCADE)''',
    'preparation_pack_jobs': '''CREATE TABLE preparation_pack_jobs(
        task TEXT PRIMARY KEY REFERENCES tasks(id), media_id TEXT NOT NULL, version_key TEXT NOT NULL,
        request_id TEXT NOT NULL, position INTEGER NOT NULL, retry_at REAL NOT NULL,
        attempts INTEGER NOT NULL, updated REAL NOT NULL)''',
}
_WINDOW = -1
_BATCH = 4
_PAGE = 64
_PLAYBACK_RETRY = 60


def install(ledger):
    install_extension(ledger, 'extension:preparation-pack:schema', 1, _SCHEMA)


def _media_id(identifier, season, episode):
    return 'tmdb:tv:{}:s{}:e{}'.format(identifier, season, episode)


def _target(db, task, media_id, version_key):
    row = db.execute('''SELECT p.payload,s.origin_id FROM preparation_targets p
        LEFT JOIN preparation_target_schedule s USING(task,media_id,version_key)
        WHERE p.task=? AND p.media_id=? AND p.version_key=?''',
        (task['id'], media_id, version_key)).fetchone()
    if not row:
        raise ValueError('Missing pack member')
    value = json.loads(row['payload'])
    selected = value.pop('_selection')
    request = checked_request(value)
    match = TV_EPISODE.fullmatch(media_id)
    work, file = selected['work_identity'], selected['file']
    if (not match or request['media_id'] != media_id or request['version_key'] != version_key
            or request['source_info_hash'] != task['source_hash']
            or request['account'] != task['account'] or request['destination'] != task['destination']
            or request['bytes_required'] != task['reserved_bytes']
            or work.get('provider') != 'tmdb' or work.get('kind') != 'tv' or work.get('id') != int(match[1])
            or not re.fullmatch('[0-9a-f]{64}', selected['metadata_sha256'])
            or type(file.get('id')) is not int or file['id'] < 1
            or type(file.get('length')) is not int or file['length'] <= 0 or not file.get('path')):
        raise ValueError('Inconsistent pack member')
    return request, selected, row['origin_id']


def _receipt(db, task, identifier):
    row = db.execute("SELECT payload,result FROM preparation_intents WHERE id=? AND state='accepted'",
                     (identifier,)).fetchone()
    if not row:
        raise ValueError('Unacknowledged pack source')
    body = json.loads(row['payload'])
    media, selected, source = checked_body(body)
    admitted = json.loads(row['result'])['tasks']
    if (body['request_id'] != identifier or body['purpose'] not in ('manual', 'current')
            or source != task['source_hash'] or media['kind'] != 'tv' or not isinstance(admitted, list)
            or not 1 <= len(admitted) <= (1 if body['purpose'] == 'manual' else 3)):
        raise ValueError('Unexpected pack receipt')
    anchor = _media_id(media['tmdb_id'], media['season'], media['episode'])
    keys = [item['version_key'] for item in admitted
            if item['task_id'] == task['id'] and item['media_id'] == anchor]
    if len(keys) != 1:
        raise ValueError('Missing or ambiguous pack receipt')
    request, proof, _ = _target(db, task, anchor, keys[0])
    if (proof['file'] != dict(id=selected['torrent_file_id'], path=selected['torrent_path'],
                              length=selected['torrent_file_bytes'])
            or proof['title'] != media['title'] or proof['anime'] != media['anime']):
        raise ValueError('Original pack selection changed')
    return body, request, proof, admitted


def pack_origin(db, task_id, media_id, version_key):
    """Recover the original pack label, even after current/next re-admission."""
    task = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
    if not task or not finished_task(task):
        return None
    _, selected, origin = _target(db, task, media_id, version_key)
    body, _, anchor, admitted = _receipt(db, task, origin or selected['request_id'])
    if not origin and not any(item['task_id'] == task_id and item['media_id'] == media_id
                              and item['version_key'] == version_key for item in admitted):
        return None  # Old rows have no derived membership record.
    if (selected['metadata_sha256'] != anchor['metadata_sha256']
            or selected['work_identity']['id'] != body['media']['tmdb_id']
            or selected['title'] != anchor['title'] or selected['anime'] != anchor['anime']
            or (selected.get('metadata_backend') and body['purpose'] != 'manual')):
        return None
    return body


def bound_metadata(cache, source, context, recover, retained=None):
    """Load only the original ordered table. Missing metadata permits get, never add."""
    digest, manual = context['metadata_sha256'], context['manual']
    backend = context.get('metadata_backend')
    if backend is not None and (backend != SELECTED_BACKEND or manual is not True):
        raise ValueError('Untrusted selected backend')
    if retained is not None:
        value = retained
    elif backend is not None:
        value = cache.load(source, backend=backend)
    else:
        value = cache.load_selected(source, digest, manual=manual)
    live = value is None
    if live:
        if recover is None:
            return None, False  # Never reactivate a cold torrent for a playing-file hint.
        value = recover(source, selected=manual)
    actual = value.get('backend', BACKEND)
    if (value['hash'] != source or file_table_digest(value['file_stats']) != digest
            or (backend and actual != backend)
            or (actual != BACKEND and not (actual == SELECTED_BACKEND and manual is True))):
        raise ValueError('Registered torrent table changed')
    return value, live


class PackHarvest:
    """One page at a time on Session's existing single-owner IO lane."""

    def __init__(self, queue, provider, catalog, selector, cache, recover, lease, playback):
        self.queue, self.db = queue, queue.db
        self.provider, self.catalog, self.selector = provider, catalog, selector
        self.cache, self.recover, self.lease = cache, recover, lease
        self.playback, self.last_playback = playback, None
        self.playback_retry, self.playback_failures = None, 0
        self.pending = None
        self.retained = None
        # Also closes a crash between acknowledging an intent and scheduling
        # its pack. Older ledgers have the same receipts but no job rows.
        self._resume()

    def _resume(self):
        queue = self.queue
        with queue.ledger.transaction():
            self.db.execute('''INSERT INTO preparation_pack_jobs
                SELECT t.id,p.media_id,p.version_key,i.id,?,0,0,i.updated
                FROM tasks t JOIN preparation_targets p ON p.task=t.id
                JOIN preparation_intents i ON i.id=CASE WHEN json_valid(p.payload)
                  THEN json_extract(p.payload,'$._selection.request_id') END
                WHERE t.provider='115' AND t.state NOT IN ('failed','suppressed')
                  AND t.account=? AND t.destination=? AND i.state='accepted'
                  AND p.media_id LIKE 'tmdb:tv:%' AND json_valid(p.payload)
                  AND json_valid(t.payload) AND (json_type(t.payload,'$._manual_target') IS NULL
                    OR (p.media_id=json_extract(t.payload,'$._manual_target[0]')
                        AND p.version_key=json_extract(t.payload,'$._manual_target[1]')))
                  AND json_extract(p.payload,'$.purpose') IN ('manual','current')
                  AND t.reserved_bytes>json_extract(p.payload,'$._selection.file.length')
                ORDER BY i.updated DESC,i.rowid DESC
                ON CONFLICT(task) DO UPDATE SET media_id=excluded.media_id,version_key=excluded.version_key,
                    request_id=excluded.request_id,position=excluded.position,retry_at=0,attempts=0,updated=excluded.updated
                WHERE preparation_pack_jobs.updated<excluded.updated''',
                (_WINDOW, queue.account, queue.destination))
            # Legacy current + 2 receipts already carry the verified window
            # in order. Only use its ordinal to schedule the exact same keys.
            self.db.execute('''INSERT OR IGNORE INTO preparation_target_schedule
                (task,media_id,version_key,priority)
                SELECT p.task,p.media_id,p.version_key,a.key
                FROM preparation_pack_jobs j JOIN tasks t ON t.id=j.task
                JOIN preparation_intents i ON i.id=j.request_id
                JOIN json_each(CASE WHEN json_valid(i.result) THEN i.result ELSE '{}' END,'$.tasks') a
                JOIN preparation_targets p ON p.task=j.task
                    AND p.media_id=json_extract(a.value,'$.media_id')
                    AND p.version_key=json_extract(a.value,'$.version_key')
                WHERE t.account=? AND t.destination=? AND t.state NOT IN ('ready','failed','suppressed')
                    AND i.state='accepted' AND a.type='object' AND a.key IN (0,1,2)
                    AND json_extract(a.value,'$.task_id')=j.task''',
                (queue.account, queue.destination))

    def held_table(self, origin_id):
        """At most one live table when the disk LRU cannot evict any entry."""
        if self.retained and self.retained[0] == origin_id:
            return self.retained[1]

    def schedule(self, intent, accepted):
        """Never enlarge the admission receipt or open an additional task."""
        if intent['media']['kind'] != 'tv' or intent['purpose'] not in ('manual', 'current'):
            return
        first = accepted[0]
        task = first['task_id']
        row = self.queue.status(task)
        if intent['purpose'] != 'manual' and in_manual_window(row['payload'], self.queue.now()):
            # An older automatic validation can finish after a click. Keep
            # the explicit anchor and its window until its own first probe.
            return
        if row['reserved_bytes'] <= intent['selected']['torrent_file_bytes']:
            return
        _, proof, _ = _target(self.db, row, first['media_id'], first['version_key'])
        window = proof['work_identity'].get('following')
        admitted = [item['media_id'] for item in accepted[1:] if item['task_id'] == task]
        # An automatic intent can already have proved both neighbours. Don't
        # poll the provider or repeat the same selection before qualifying them.
        covered = window is not None and admitted == [_media_id(intent['media']['tmdb_id'], *p) for p in window]
        with self.queue.ledger.transaction():
            self.db.execute('''INSERT OR REPLACE INTO preparation_pack_jobs
                VALUES(?,?,?,?,?,0,0,?)''', (task, first['media_id'], first['version_key'],
                    intent['request_id'], 0 if covered else _WINDOW, self.queue.now()))
            # Old windows are idle work once a real new selection has moved
            # the anchor. Per-file retry deadlines and origins stay intact.
            self.db.execute('''UPDATE preparation_target_schedule SET priority=?
                WHERE task=? AND priority!=? AND NOT EXISTS(SELECT 1 FROM prepared_bindings b
                    WHERE b.task=preparation_target_schedule.task
                    AND b.media_id=preparation_target_schedule.media_id
                    AND b.version_key=preparation_target_schedule.version_key)''',
                (IDLE_TARGET, task, IDLE_TARGET))
            for rank, item in enumerate(accepted):
                self.db.execute('''UPDATE preparation_target_schedule SET priority=?
                    WHERE task=? AND media_id=? AND version_key=? AND priority!=?''',
                    (rank, task, item['media_id'], item['version_key'], rank))

    def _snapshot(self, job):
        task = self.queue.status(job['task'])
        if (not finished_task(task) or task['account'] != self.queue.account
                or task['destination'] != self.queue.destination):
            raise ValueError('No active completed transfer')
        body, anchor, proof, _ = _receipt(self.db, task, job['request_id'])
        if (anchor['media_id'] != job['media_id'] or anchor['version_key'] != job['version_key']
                or proof['request_id'] != job['request_id']):
            raise ValueError('Stale harvest anchor')
        origin = pack_origin(self.db, job['task'], job['media_id'], job['version_key'])
        if not origin:
            raise ValueError('Unproved pack origin')
        body['media']['release_title'] = origin['media']['release_title']
        progress = task['payload'].get('_pack_page')
        stamp = (progress.get('stamp') if isinstance(progress, dict)
                 and progress.get('request_id') == job['request_id'] else None)
        return dict(body=body, anchor=anchor, proof=proof, origin_id=origin['request_id'], stamp=stamp,
                    manual=origin['purpose'] == 'manual', observation=task['payload']['provider_observation'])

    def _covered(self, task, table):
        """Skip only comparable proofs, never a stale or foreign episode label."""
        rows = self.db.execute('''SELECT p.media_id,
            json_extract(p.payload,'$._selection.work_identity.following'),
            json_extract(p.payload,'$._selection.work_identity.sequence_sha256'),
            (s.priority<? OR EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=p.task
                    AND b.media_id=p.media_id AND b.version_key=p.version_key))
            FROM preparation_targets p LEFT JOIN preparation_target_schedule s USING(task,media_id,version_key)
            WHERE p.task=? AND json_valid(p.payload) AND json_extract(p.payload,'$._selection.metadata_sha256')=?
            LIMIT 4096''', (IDLE_TARGET, task, table))
        return {media: (window, digest, active) for media, window, digest, active in rows}

    def _playing_member(self, resource):
        """A rolling priority inside this pack, independent of opt-in discovery."""
        from .episode_sequence import following
        bindings = self.db.execute('''SELECT b.task,b.media_id,b.version_key,b.evidence FROM prepared_bindings b
            JOIN tasks t ON t.id=b.task WHERE b.resource=? AND t.provider='115' AND t.account=?
            AND t.destination=? AND t.state IN ('mapping','ready') LIMIT 2''',
            (resource, self.queue.account, self.queue.destination)).fetchall()
        if len(bindings) != 1:
            return None
        row = bindings[0]
        key, media_id, version = row['task'], row['media_id'], row['version_key']
        pair = TV_EPISODE.fullmatch(media_id)
        if not pair:
            return None
        task, item = self.queue.status(key), self.queue.ledger.get(resource)
        now = self.queue.now()
        if (not finished_task(task) or in_manual_window(task['payload'], now)
                or item['state'] != 'ready' or item['suppressed'] or not item['identity_verified']):
            return None
        job = self.db.execute('''SELECT * FROM preparation_pack_jobs WHERE task=? AND media_id=?
                AND version_key=? AND retry_at>=0''', (key, media_id, version)).fetchone()
        if job and job['position'] == _WINDOW and not job['attempts']:
            # Let the admission take its first turn. The same playback sample
            # may still be current when that attempt needs a second look.
            return dict(retry_at=now + _PLAYBACK_RETRY)
        if job and job['attempts'] and job['retry_at'] > now:
            return dict(retry_at=job['retry_at'])
        anchor, proof, _ = _target(self.db, task, media_id, version)
        check_mapping(task, item, dict(anchor, _selection=proof), json.loads(row['evidence']))
        origin = pack_origin(self.db, key, media_id, version)
        work = proof['work_identity']
        if not origin:
            return None
        season, episode = int(pair[2]), int(pair[3])
        # An absent page proves neither an arithmetic successor nor an end.
        # Only a fresh service catalogue can fill in that missing evidence.
        order = following(season, episode, work) if 'following' in work else None
        if job and (order is None or job['attempts']) and 0 <= now - job['updated'] < _PLAYBACK_RETRY:
            # Truncated pages and interrupted reads can both leave the idle
            # cursor immediately eligible. Don't repeat them on every sample.
            return dict(retry_at=job['updated'] + _PLAYBACK_RETRY)
        window = [_media_id(int(pair[1]), *coord) for coord in order or ()]
        known = {candidate for candidate in window if self.db.execute('''SELECT 1 FROM preparation_targets p
                LEFT JOIN preparation_target_schedule s USING(task,media_id,version_key)
                WHERE p.task=? AND p.media_id=? AND (s.priority<? OR EXISTS(
                    SELECT 1 FROM prepared_bindings b WHERE b.task=p.task AND b.media_id=p.media_id
                    AND b.version_key=p.version_key)) LIMIT 1''',
                (key, candidate, IDLE_TARGET)).fetchone()}
        if order is not None and len(known) == len(window):
            return None
        # Re-prove this member against the original table and release label.
        # The original receipt stays immutable and no new intent is submitted.
        file = proof['file']
        body = dict(origin, media=dict(origin['media'], season=season, episode=episode),
            selected=dict(source_info_hash=task['source_hash'], torrent_file_id=file['id'],
                          torrent_path=file['path'], torrent_file_bytes=file['length']))
        anchor['purpose'] = origin['purpose']
        state = dict(body=body, anchor=anchor, proof=proof, origin_id=origin['request_id'], known=known,
                     manual=origin['purpose'] == 'manual', observation=task['payload']['provider_observation'])
        if job and job['position'] == _WINDOW and job['request_id'] == proof['request_id']:
            return dict(job=dict(job), snapshot=state, resume=True)
        return dict(job=dict(task=key, position=_WINDOW), snapshot=state)

    def next_action(self, playing, *, window=True):
        if self.pending is not None or (playing and not window):
            return None
        active = self.playback() if playing else None
        due = self.playback_retry is not None and self.playback_retry <= self.queue.now()
        if window and active and (active != self.last_playback or due):
            if active != self.last_playback:
                self.playback_failures = 0
            self.last_playback = active
            self.playback_retry = None
            try:
                rolling = self._playing_member(active[1])
            except (KeyError, ValueError, TypeError, AttributeError):
                rolling = None
            if rolling and 'retry_at' in rolling:
                self.playback_retry = rolling['retry_at']
            elif rolling:
                self.pending = dict(rolling, playback=active)
                return self.pending
        # Keep generic retries idle-only. During playback, only the exact
        # protected member above can resume its due neighbour check.
        row = self.db.execute('''SELECT j.* FROM preparation_pack_jobs j JOIN tasks t ON t.id=j.task
            WHERE j.retry_at BETWEEN 0 AND ? AND (j.position=?)=? AND (?=0 OR j.attempts=0)
              AND t.account=? AND t.destination=? AND t.provider='115'
              AND json_valid(t.payload)
              AND (t.state='ready' OR (t.state='mapping' AND (
                (json_extract(t.payload,'$._qualification_cursor[0]')=j.media_id
                 AND json_extract(t.payload,'$._qualification_cursor[1]')=j.version_key)
                OR EXISTS(SELECT 1 FROM preparation_target_schedule s WHERE s.task=j.task
                    AND s.media_id=j.media_id AND s.version_key=j.version_key AND s.retry_at<>0)
                OR EXISTS(SELECT 1 FROM prepared_bindings b WHERE b.task=j.task
                    AND b.media_id=j.media_id AND b.version_key=j.version_key))))
            ORDER BY j.updated DESC,j.task LIMIT 1''',
            (self.queue.now(), _WINDOW, int(window), int(bool(playing)),
             self.queue.account, self.queue.destination)).fetchone()
        if not row:
            return None
        job = dict(row)
        try:
            snapshot = self._snapshot(job)
        except (KeyError, ValueError, TypeError, AttributeError):
            self._save(job, job['position'], -1, job['attempts'])
            return None
        self.pending = dict(job=job, snapshot=snapshot,
                            covered=self._covered(job['task'], snapshot['proof']['metadata_sha256']))
        return self.pending

    def _check_cloud(self, state):
        self.lease.check()
        request = state['anchor']
        observed, source = state['observation'], request['source_info_hash']
        if self.provider.account_scope() != request['account']:
            raise ValueError('Cloud account changed')
        rows = [r for r in self.provider.offline_tasks(request['destination']) if r.get('info_hash') == source]
        if (len(rows) != 1 or rows[0].get('status') != 2 or
                any(rows[0].get(k) != observed[k] for k in ('file_id', 'parent_id'))):
            raise ValueError('Cloud task no longer matches the selected transfer')
        self.lease.check()

    def perform(self, plan):
        """IO thread. Check the original account, task and exact ordered table."""
        from .episode_sequence import catalog_coordinates, catalog_episode, catalog_following, sequence_digest
        from .metadata_transport import MetadataError
        from .source_intent import iter_pack_intents
        self.lease.check()
        state, position = plan['snapshot'], plan['job']['position']
        body, request, proof = state['body'], state['anchor'], state['proof']
        def recover(source, *, selected):
            self._check_cloud(state)  # Never reactivate a missing or replaced task.
            return self.recover(source, selected=selected)
        metadata, live = bound_metadata(self.cache, request['source_info_hash'], dict(proof, manual=state['manual']),
                                        None if 'playback' in plan else recover, self.held_table(state['origin_id']))
        if metadata is None:
            return None
        if not any(f['id'] != proof['file']['id'] and f['length'] > 0
                   and PurePosixPath(f['path']).suffix.lower() in VIDEO_SUFFIXES for f in metadata['file_stats']):
            return dict(targets=[], position=0, done=True, stamp='single')
        media = body['media']
        unavailable = dict(targets=[], position=position, done=True, pending=True)
        try:
            catalog = self.catalog.lookup(media)
        except (OSError, ValueError, MetadataError):
            return unavailable
        self.lease.check()
        pair = media['season'], media['episode']
        if not catalog_episode(catalog, *pair):
            return unavailable
        ordered = catalog_following(catalog, *pair)
        window = [tuple(p) for p in ordered or ()]
        coordinates = catalog_coordinates(catalog)
        digest = sequence_digest(catalog)
        # The offset is meaningful only for this ordered, dated set. A page
        # returning after a timeout can move episodes into or out of the
        # two-element window, even when the total number of files is unchanged.
        stamp = hashlib.sha256(encode([coordinates, ordered, digest]).encode()).hexdigest()
        pending = catalog.get('episode_sequence_pending',
                              ordered is None and pair[0] > 0 and not any(s == 0 for s, _ in coordinates))
        if 'playback' not in plan and position != _WINDOW:
            changed = (state['stamp'] != stamp if state['stamp'] else
                       position > 0 or proof['work_identity'].get('following') != ordered)
            if changed:
                position = _WINDOW
        remaining = [p for p in coordinates if p != pair and p not in window]
        if position == _WINDOW:
            batch, end = window, 0
        else:
            # Most catalogue coordinates can be absent from a small pack. A
            # bounded scan does not imply one provider request per missing file.
            batch, end = remaining[position:position + _PAGE], position + _PAGE
        wanted = {}
        for i, coordinate in enumerate(batch, 1):
            media_id = _media_id(media['tmdb_id'], *coordinate)
            previous = plan.get('covered', {}).get(media_id)
            if previous and (position != _WINDOW or previous[2]):
                following = catalog_following(catalog, *coordinate)
                if previous[:2] == (encode(following) if following is not None else None, digest):
                    continue
            if media_id not in state.get('known', ()):
                wanted[media_id] = i
        if not wanted and position != _WINDOW:
            return dict(targets=[], position=end, done=end >= len(remaining), pending=pending, stamp=stamp)
        skip = {_media_id(media['tmdb_id'], *p) for p in coordinates} - wanted.keys()
        proposals = iter_pack_intents(body, metadata, request['account'], request['destination'],
                                     self.selector, catalog, skip_media_ids=skip, include_current=True)
        current, verified = next(proposals)
        if (current != request or any(proof[key] != verified[key]
                                      for key in ('file', 'release_title', 'metadata_sha256'))):
            raise ValueError('Pack anchor failed fresh re-selection')
        if live:
            self.lease.commit(lambda: self.cache.store(metadata))
        targets = []
        if 'playback' in plan:
            previous = proof['work_identity'].get('following')
            current_order = verified['work_identity'].get('following')
            if previous is not None and previous != current_order:
                raise ValueError('Playing episode order changed')
            if previous is None and current_order is not None:
                targets.append((current, verified, 0))
        elif position == _WINDOW:
            # Old ready rows have no order proof. Refresh only a changed proof
            # on the exact same file, never replace or relabel another version.
            if any(proof['work_identity'].get(key) != verified['work_identity'].get(key)
                   for key in ('following', 'sequence_sha256', 'release_number')):
                targets.append((current, verified, 0))
        for candidate, selected in proposals:
            self.lease.check()
            offset = wanted.pop(candidate['media_id'], None)
            if offset is not None:
                targets.append((candidate, selected, offset if position == _WINDOW else IDLE_TARGET))
                if position != _WINDOW and len(targets) >= _BATCH:
                    end = position + offset
                    break
        if targets and not live:
            self._check_cloud(state)
        if metadata.get('backend') == SELECTED_BACKEND:
            for _, selection, _ in targets:
                selection['metadata_backend'] = SELECTED_BACKEND
        self.lease.check()
        return dict(targets=targets, position=end, done=end >= len(remaining), pending=pending,
                    stamp=stamp, window=position == _WINDOW)

    def _save(self, job, position, retry_at, attempts, stamp=None):
        with self.queue.ledger.transaction():
            updated = self.db.execute('''UPDATE preparation_pack_jobs SET position=?,retry_at=?,attempts=?
                WHERE task=? AND request_id=? AND position=?''',
                (position, retry_at, attempts, job['task'], job['request_id'], job['position'])).rowcount
            if updated and stamp:
                self.db.execute("""UPDATE tasks SET payload=json_set(payload,'$._pack_page',json(?)) WHERE id=?""",
                    (encode(dict(request_id=job['request_id'], stamp=stamp)), job['task']))

    def failed(self, plan, *, interrupted=False):
        if plan != self.pending:
            return
        self.pending = None
        if 'playback' in plan:
            self.playback_failures += 1
            if self.playback_failures < 3:
                self.playback_retry = self.queue.now() + self.playback_failures * _PLAYBACK_RETRY
            return  # Never advance or consume the durable idle cursor here.
        job = plan['job']
        attempts = job['attempts'] + 1
        retry_at = self.queue.now() + 60 * attempts if attempts < 3 else -1
        if interrupted:
            retry_at = 0  # Re-enter at idle, never reactivate torrents during playback.
        self._save(job, job['position'], retry_at, attempts)

    def complete(self, plan, result, playing):
        if plan != self.pending:
            return False
        job, state = plan['job'], plan['snapshot']
        if result is None or (playing and job['position'] != _WINDOW):
            self.pending = None  # Resume this page only when idle again.
            return False
        if 'playback' in plan:
            active = plan['playback']
            current = self._playing_member(active[1]) if playing and self.playback() == active else None
            valid = current and dict(current, playback=active) == plan
        else:
            row = self.db.execute('SELECT * FROM preparation_pack_jobs WHERE task=?', (job['task'],)).fetchone()
            valid = row and dict(row) == job and self._snapshot(job) == state
        if not valid:
            if 'playback' in plan:
                self.last_playback = None
            self.pending = None
            return False
        if 'playback' in plan and result.get('pending') and not result['targets']:
            self.failed(plan)
            return False
        for request, selection, rank in result['targets']:
            try:
                if rank or 'playback' in plan:
                    # Earlier admissions (including the rolling window) own
                    # their own request and version. Don't retarget those rows.
                    previous = self.db.execute('''SELECT payload FROM preparation_targets
                        WHERE task=? AND media_id=?''', (job['task'], request['media_id'])).fetchone()
                    if previous:
                        old = json.loads(previous[0])
                        if (old['version_key'] != request['version_key']
                                or old['_selection']['file'] != selection['file']
                                or old['_selection']['metadata_sha256'] != selection['metadata_sha256']):
                            continue
                        selection['request_id'] = old['_selection']['request_id']
                        request = dict(request, purpose=old['purpose'])
                self.queue.request(request, selection, existing_task=job['task'],
                                   origin_id=state['origin_id'], target_rank=rank)
            except (KeyError, ValueError, TypeError):
                continue  # A conflicting member cannot displace or block another.
        if 'playback' not in plan or plan.get('resume'):
            attempts = 0
            delay = 0 if result.get('window') or result['targets'] else 1
            retry = -1 if result['done'] else self.queue.now() + delay
            if result['done'] and result.get('pending'):
                # An incomplete catalogue is not a permanent no-more-files
                # receipt. Recheck only the missing evidence, at most hourly
                # after the first few attempts, including across restarts.
                attempts = min(7, job['attempts'] + 1)
                retry = self.queue.now() + min(3600, 60 * 2 ** (attempts - 1))
            stamp = result.get('stamp')
            self._save(job, result['position'], retry, attempts, stamp if stamp != state.get('stamp') else None)
        self.pending = None
        return True
