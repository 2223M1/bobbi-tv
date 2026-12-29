"""Durable next-release discovery, anchored only to admitted source evidence.

An additive versioned extension of the same resource ledger, not another truth
store. Older schema-2 consumers can ignore these tables without discarding them.
Discovery never calls providers or marks files ready. A proved result enters the
existing deduplicated preparation queue and must still pass cloud qualification.
"""
import hashlib
import json
import re
import shutil
import sqlite3
from uuid import uuid4

from bobbi_core.ledger import encode
from bobbi_core.next_release import episode_id, same_release, window_target
from bobbi_core.preparation import checked_request
from bobbi_core.source_intent import checked_body, checked_target_offset

EXTENSION = 'extension:next-discovery:schema'
TABLE = 'next_discovery_jobs'
MAX_JOBS = 512
MAX_ATTEMPTS = 24
MAX_CANCELLED_ATTEMPTS = 96


def install_extension(ledger):
    """One verified SQLite backup before the first additive DDL transaction."""
    db = ledger.db
    version = db.execute('SELECT value FROM settings WHERE key=?', (EXTENSION,)).fetchone()
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
    if version:
        if version[0] != '1' or not table:
            raise ValueError('Unknown/incomplete discovery extension; preserve database')
        expected = ('id', 'account', 'destination', 'media_id', 'version_key', 'payload', 'state',
                    'attempts', 'next_poll', 'updated', 'nonce', 'result')
        if tuple(row[1] for row in db.execute('PRAGMA table_info(next_discovery_jobs)')) != expected:
            raise ValueError('Discovery extension columns changed')
        return None
    if table:
        raise ValueError('Unversioned discovery table; do not overwrite')
    size = db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    if size > 128 * 1024 * 1024 or shutil.disk_usage(ledger.path.parent).free < size * 2 + 128 * 1024 * 1024:
        raise ValueError('Bounded discovery migration backup capacity gate')
    backup = ledger.path.with_name(ledger.path.name + '.pre-next-discovery-v1-' + uuid4().hex)
    saved = sqlite3.connect(str(backup))
    try:
        db.backup(saved)
        if saved.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Discovery extension backup integrity failed')
    finally:
        saved.close()
    with ledger.transaction():
        db.execute('''CREATE TABLE next_discovery_jobs(
            id TEXT PRIMARY KEY, account TEXT NOT NULL, destination TEXT NOT NULL,
            media_id TEXT NOT NULL, version_key TEXT NOT NULL, payload TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_poll REAL NOT NULL,
            updated REAL NOT NULL, nonce TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}',
            UNIQUE(account,destination,media_id,version_key))''')
        db.execute('CREATE INDEX next_discovery_due ON next_discovery_jobs(state,next_poll)')
        db.execute('INSERT INTO settings VALUES(?,?)', (EXTENSION, '1'))
        ledger._audit('next_discovery_extension_installed', None, {'version': 1, 'backup_name': backup.name})
    return backup


class DiscoveryQueue:
    def __init__(self, preparation):
        self.preparation = preparation
        self.ledger, self.db, self.now = preparation.ledger, preparation.db, preparation.now
        self.migration_backup = install_extension(self.ledger)
        with self.ledger.transaction():
            # No cloud submission occurs in discovery IO. Interrupted discovery
            # can run again; possibly submitted cloud tasks remain in their own
            # queue and are never reset by this recovery.
            self.db.execute("UPDATE next_discovery_jobs SET state='waiting',nonce='',next_poll=? WHERE state='running'", (self.now(),))

    def _present(self, task, scope, media_id, version, candidate_version=None):
        # Even a different variant in this exact pack closes the search. It
        # does not thereby become eligible for automatic continuation.
        return self.db.execute('''SELECT 1 FROM preparation_targets p JOIN tasks t ON t.id=p.task
            WHERE t.provider='115' AND t.account=? AND t.destination=? AND p.media_id=?
            AND (p.task=? OR p.version_key IN (?,?)) AND t.state NOT IN ('failed','suppressed') LIMIT 1''',
            (scope['account'], scope['destination'], media_id, task, version, candidate_version)).fetchone()

    def _current(self, payload, job):
        anchor = payload['anchor']
        if anchor['purpose'] != 'current':
            return False
        row = self.db.execute('''SELECT p.payload FROM preparation_targets p JOIN tasks t ON t.id=p.task
            WHERE t.id=? AND t.provider='115' AND t.account=? AND t.destination=? AND t.source_hash=?
            AND NOT COALESCE(json_extract(t.payload,'$._removed_from_cloud'),0)
            AND p.media_id=? AND p.version_key=? AND t.state NOT IN ('failed','suppressed')''',
            (payload['task'], job['account'], job['destination'], anchor['selected']['source_info_hash'],
             episode_id(anchor['media']), job['version_key'])).fetchone()
        admitted = json.loads(row[0]) if row else {}
        return admitted.get('purpose') == 'current' and admitted.get('_selection') == payload['selection']

    def schedule(self, task, media_id, version_key, target_offset=1):
        target_offset = checked_target_offset(target_offset)
        source = self.preparation.status(task)
        if source['state'] in ('failed', 'suppressed') or source['payload'].get('_removed_from_cloud'):
            raise ValueError('Ineligible current source task')
        row = self.db.execute('SELECT payload FROM preparation_targets WHERE task=? AND media_id=? AND version_key=?',
                              (task, media_id, version_key)).fetchone()
        if row is None:
            raise ValueError('Discovery requires an admitted preparation target')
        request = json.loads(row[0])
        selection = request.pop('_selection', None)
        checked_request(request)
        match = re.fullmatch(r'tmdb:tv:([1-9]\d*):s(0|[1-9]\d*):e([1-9]\d*)', media_id)
        if match is None or request['purpose'] != 'current' or not isinstance(selection, dict):
            raise ValueError('Discovery is not recursive or a recommendation scanner')
        if (request['media_id'] != media_id or request['version_key'] != version_key
                or request['source_info_hash'] != source['source_hash']
                or any(request[k] != source[k] for k in ('account', 'destination'))):
            raise ValueError('Current request no longer matches the admitted task')
        file = selection['file']
        anchor = dict(request_id=selection['request_id'], purpose=request['purpose'],
            media=dict(tmdb_id=int(match[1]), kind='tv', season=int(match[2]), episode=int(match[3]),
                anime=selection['anime'], title=selection['title'], release_title=selection['release_title']),
            selected=dict(source_info_hash=request['source_info_hash'], torrent_file_id=file['id'],
                          torrent_path=file['path'], torrent_file_bytes=file['length']))
        checked_body(anchor)
        target = window_target(anchor['media'], selection, target_offset)
        if target is None:
            return None
        next_media = episode_id(target)
        key = hashlib.sha256(encode([source['account'], source['destination'], next_media, version_key]).encode()).hexdigest()
        payload = dict(task=task, anchor=anchor, selection=selection, target_offset=target_offset)
        encoded = encode(payload)
        with self.ledger.transaction():
            old = self.db.execute('SELECT id,payload,state,result,updated FROM next_discovery_jobs WHERE id=?', (key,)).fetchone()
            if not old:
                if self._present(task, source, next_media, version_key):
                    return None
                if self.db.execute('SELECT COUNT(*) FROM next_discovery_jobs').fetchone()[0] >= MAX_JOBS:
                    raise ValueError('Discovery history capacity reached; preserve evidence')
                self.db.execute('''INSERT INTO next_discovery_jobs(id,account,destination,media_id,version_key,payload,state,next_poll,updated)
                    VALUES(?,?,?,?,?,?,'waiting',?,?)''',
                    (key, source['account'], source['destination'], next_media, version_key, encoded, self.now(), self.now()))
                self.ledger._audit('next_discovery_scheduled', None, {'job': key, 'task': task, 'media_id': next_media})
            elif old['state'] in ('waiting', 'running', 'cancelled'):
                previous_payload = json.loads(old['payload'])
                previous = previous_payload['anchor']
                same_anchor = (previous_payload['task'] == task and previous['selected'] == anchor['selected'] and
                               all(previous['media'][k] == anchor['media'][k]
                                   for k in ('tmdb_id', 'kind', 'season', 'episode')))
                if same_anchor:
                    if old['state'] == 'waiting' and old['payload'] != encoded:
                        # A replay of the same file has a new owner ticket.
                        # Never reset a running nonce or a provider backoff.
                        resume = json.loads(old['result']).get('reason') == 'CANCELLED'
                        self.db.execute('''UPDATE next_discovery_jobs SET payload=?,updated=?,
                            next_poll=CASE WHEN ? THEN ? ELSE next_poll END WHERE id=?''',
                            (encoded, self.now(), resume, self.now(), key))
                    return key
                if old['state'] == 'cancelled':
                    reason = json.loads(old['result']).get('reason')
                    # Older jobs retained the preceding defer result. Only the
                    # exact cancellation audit at this state boundary can
                    # recover their cause; an unexplained cancel stays closed.
                    cancelled_for_anchor = reason == 'CURRENT_SOURCE_INELIGIBLE' or self.db.execute(
                        "SELECT 1 FROM audit WHERE action='next_discovery_cancelled' AND at>=? AND detail=? LIMIT 1",
                        (old['updated'], encode({'job': key, 'reason': 'CURRENT_SOURCE_INELIGIBLE'}))).fetchone()
                    if not cancelled_for_anchor or self._present(task, source, next_media, version_key):
                        return key
                # A newly admitted current episode advances the same bounded
                # job, not a second search/transfer. Revoke any old IO nonce;
                # its late result cannot publish against this new anchor.
                self.db.execute("UPDATE next_discovery_jobs SET payload=?,state='waiting',attempts=0,nonce='',result='{}',next_poll=?,updated=? WHERE id=?",
                                (encoded, self.now(), self.now(), key))
                self.ledger._audit('next_discovery_reanchored', None, {'job': key, 'task': task, 'media_id': next_media})
        return key

    def get(self, key):
        row = self.db.execute('SELECT * FROM next_discovery_jobs WHERE id=?', (key,)).fetchone()
        if row is None: raise KeyError(key)
        result = dict(row)
        for field in ('payload', 'result'): result[field] = json.loads(result[field])
        return result

    def claim(self):
        if not self.db.execute(
                "SELECT 1 FROM next_discovery_jobs WHERE state='waiting' AND next_poll<=? LIMIT 1",
                (self.now(),)).fetchone():
            return None
        with self.ledger.transaction():
            if self.db.execute("SELECT 1 FROM next_discovery_jobs WHERE state='running'").fetchone():
                return None
            rows = self.db.execute("SELECT * FROM next_discovery_jobs WHERE state='waiting' AND next_poll<=? ORDER BY next_poll,id", (self.now(),)).fetchall()
            for row in rows:
                payload = json.loads(row['payload'])
                if not self._current(payload, row):
                    self.db.execute("UPDATE next_discovery_jobs SET state='cancelled',nonce='',result=?,updated=? WHERE id=?",
                                    (encode({'reason': 'CURRENT_SOURCE_INELIGIBLE'}), self.now(), row['id']))
                    self.ledger._audit('next_discovery_cancelled', None, {'job': row['id'], 'reason': 'CURRENT_SOURCE_INELIGIBLE'})
                    continue
                # A concurrently prepared next target closes the gap, even if
                # its cloud qualification is still pending. Do not submit a
                # competing torrent merely to win a timing race.
                if self._present(payload['task'], row, row['media_id'], row['version_key']):
                    self.db.execute("UPDATE next_discovery_jobs SET state='superseded',updated=? WHERE id=?", (self.now(), row['id']))
                    continue
                nonce = uuid4().hex
                self.db.execute("UPDATE next_discovery_jobs SET state='running',attempts=attempts+1,nonce=?,updated=? WHERE id=?", (nonce, self.now(), row['id']))
                return self.get(row['id'])
        return None

    def defer(self, key, nonce, reason):
        if not isinstance(reason, str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,63}', reason):
            raise ValueError('Fixed diagnostic code required, no provider text')
        with self.ledger.transaction():
            row = self.get(key)
            if row['state'] != 'running' or row['nonce'] != nonce:
                return False
            if reason == 'END_OF_SEQUENCE':
                self.db.execute("UPDATE next_discovery_jobs SET state='superseded',nonce='',updated=?,result=? WHERE id=?",
                                (self.now(), encode({'reason': reason}), key))
                return True
            exhausted = ((reason != 'CANCELLED' and row['attempts'] >= MAX_ATTEMPTS)
                         or row['attempts'] >= MAX_CANCELLED_ATTEMPTS)
            if exhausted:
                self.db.execute(
                    "UPDATE next_discovery_jobs SET state='exhausted',nonce='',updated=?,result=? WHERE id=?",
                    (self.now(), encode({'reason': reason, 'exhausted': True}), key))
                self.ledger._audit('next_discovery_exhausted', None,
                                   {'job': key, 'reason': reason, 'attempts': row['attempts']})
                return True
            delay = min(21600, 300 * 2 ** min(row['attempts'] - 1, 7))
            self.db.execute("UPDATE next_discovery_jobs SET state='waiting',nonce='',next_poll=?,updated=?,result=? WHERE id=?",
                (self.now() + delay, self.now(), encode({'reason': reason}), key))
            self.ledger._audit('next_discovery_deferred', None, {'job': key, 'reason': reason, 'delay': delay})
        return True

    def accept(self, key, nonce, request, selection):
        """Consume the service's verified_next result, never an IPC payload."""
        row = self.get(key)
        if row['state'] != 'running' or row['nonce'] != nonce:
            return None
        checked_request(request)
        payload = row['payload']
        anchor = payload['anchor']
        target = window_target(anchor['media'], payload['selection'], payload.get('target_offset', 1))
        if not target or row['media_id'] != episode_id(target):
            raise ValueError('Discovery target no longer matches its current-source anchor')
        if (request['purpose'] != 'next'
                or selection['request_id'] != anchor['request_id']
                or request['source_info_hash'] == anchor['selected']['source_info_hash']
                or not same_release(anchor, target, row['version_key'], request['version_key'], selection['file']['path'])
                or any(request[k] != row[k] for k in ('account', 'destination', 'media_id'))
                or not self._current(payload, row)):
            raise ValueError('Late discovery target no longer matches the admitted request')
        if self._present(payload['task'], row, row['media_id'], row['version_key'], request['version_key']):
            with self.ledger.transaction():
                self.db.execute("UPDATE next_discovery_jobs SET state='superseded',nonce='',updated=? WHERE id=? AND nonce=?",
                                (self.now(), key, nonce))
            return None
        # Not wrapped in our transaction: PreparationQueue owns its short DB
        # transaction. A crash between this call and the state update is safe:
        # the next claim finds the existing target; cloud submission isn't replayed.
        prepared = self.preparation.request(request, selection)
        with self.ledger.transaction():
            self.db.execute("UPDATE next_discovery_jobs SET state='prepared',nonce='',updated=?,result=? WHERE id=? AND nonce=?",
                (self.now(), encode({'state': 'PREPARATION_REQUESTED_NOT_READY', 'task_id': prepared['task_id']}), key, nonce))
            self.ledger._audit('next_discovery_preparation_requested', None, {'job': key, 'task_id': prepared['task_id']})
        return prepared
