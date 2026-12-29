"""Same-release subtitle work on the existing preparation lane and ledger.

Only existing cloud files and registered torrent tables are read. An existing
torrent may reactivate while recovering its table. No add, subtitle search,
cloud submission, video reading, Kodi control or guessed filename mapping.
"""
from copy import deepcopy
import json
from pathlib import PurePosixPath
import time

from bobbi_core.cloud_mapping import map_torrent_file
from bobbi_core.ledger import encode
from bobbi_core.ledger_extension import install_extension
from bobbi_core.metadata_cache import BACKEND, SELECTED_BACKEND, file_table_digest, normalized
from bobbi_core.media_probe import http_range_reader
from bobbi_core.subtitle_binding import digest, prepared_video
from bobbi_core.subtitle_pack import select, timing
from bobbi_core.torrent_subtitles import MATCHER_POLICY
from bobbi_core.subtitle_cues import CONTENT_POLICY

SCHEMA_KEY = 'extension:subtitle-preparation:schema'
DDL = {'subtitle_preparation': '''CREATE TABLE subtitle_preparation(
    resource TEXT PRIMARY KEY REFERENCES resources(id), video_key TEXT NOT NULL,
    state TEXT NOT NULL, attempts INTEGER NOT NULL, next_attempt REAL NOT NULL,
    detail TEXT NOT NULL)'''}


class SubtitlePreparation:
    def __init__(self, queue, store, metadata_cache, matcher, provider, qualifier, cancelled=lambda: False,
                 *, exporter=None, recover_metadata=None):
        self.queue, self.store, self.cache, self.matcher = queue, store, metadata_cache, matcher
        self.provider, self.qualifier, self.cancelled = provider, qualifier, cancelled
        self.exporter = exporter
        self.recover_metadata = recover_metadata
        self.pending = None
        install_extension(queue.ledger, SCHEMA_KEY, 1, DDL)

    def metadata_pins(self, *, fonts=False):
        """Snapshot dependencies on the owner. IO must never query the ledger."""
        db = self.queue.db
        sources = {r[0] for r in db.execute("""SELECT source_hash FROM tasks
            WHERE provider='115' AND state NOT IN ('ready','failed','suppressed')
            UNION SELECT json_extract(payload,'$.selected.source_info_hash') FROM preparation_intents
            WHERE state IN ('queued','validating')""")}
        sources.update(r[0] for r in db.execute("""SELECT t.source_hash FROM prepared_bindings b
            JOIN tasks t ON t.id=b.task LEFT JOIN subtitle_preparation s ON s.resource=b.resource
            WHERE t.state='ready' AND (s.resource IS NULL OR s.state IN ('RETRY','EXPORT_RETRY','METADATA_UNAVAILABLE')
                OR EXISTS (SELECT 1 FROM leases WHERE resource=b.resource AND expires>?))""",
            (self.queue.now(),)))
        if fonts:
            sources.update(r[0] for r in db.execute("""SELECT t.source_hash FROM prepared_bindings b
                JOIN tasks t ON t.id=b.task JOIN subtitle_preparation s ON s.resource=b.resource
                LEFT JOIN subtitle_font_preparation f ON f.binding=json_extract(s.detail,'$.binding_key')
                WHERE t.state='ready' AND s.state IN ('CANDIDATE_NOT_READY','READY_NOT_VISUAL_PROOF','STYLE_REVIEW_REQUIRED')
                AND (f.binding IS NULL OR f.state IN ('RETRY','DEFERRED_IMPORT')
                     OR (s.state='CANDIDATE_NOT_READY' AND f.state IN ('FONT_INPUTS_BOUND','FONT_INPUTS_INCOMPLETE')
                         AND f.next_attempt>=0))"""))
        return sources

    def _resume_metadata(self):
        """An exact re-admission also wakes exhausted work. No periodic rescan."""
        sources = self.cache.take_available()
        if not sources or not self.queue.db.execute(
                "SELECT 1 FROM subtitle_preparation WHERE state='METADATA_UNAVAILABLE' LIMIT 1").fetchone():
            return
        marks = ','.join('?' for _ in sources)
        with self.queue.ledger.transaction():
            self.queue.db.execute("""UPDATE subtitle_preparation SET next_attempt=0
                WHERE state='METADATA_UNAVAILABLE' AND resource IN (
                    SELECT b.resource FROM prepared_bindings b JOIN tasks t ON t.id=b.task
                    WHERE t.source_hash IN (""" + marks + '))', tuple(sources))

    def _target(self, rid, row):
        target = self.queue.db.execute('''SELECT p.payload FROM prepared_bindings b
            JOIN preparation_targets p ON p.task=b.task AND p.media_id=b.media_id AND p.version_key=b.version_key
            WHERE b.resource=? AND b.task=?''', (rid, row['id'])).fetchone()
        if not target or row['state'] in ('failed', 'suppressed'):
            raise ValueError('Missing active subtitle target')
        request = json.loads(target[0])
        if (request['source_info_hash'] != row['source_hash'] or request['account'] != row['account']
                or request['destination'] != row['destination']):
            raise ValueError('Release target changed')
        manual = request['purpose'] == 'manual'
        backend = request['_selection'].get('metadata_backend')
        if backend is not None and backend != SELECTED_BACKEND:
            raise ValueError('Unknown selected file table')
        if not manual and backend == SELECTED_BACKEND:
            from .preparation import verified_pack_origin
            origin = verified_pack_origin(self.queue.db, row['id'], request['media_id'], request['version_key'])
            if not origin or origin['purpose'] != 'manual':
                raise ValueError('Unproved selected file table')
            manual = True
        return digest(request['_selection']['metadata_sha256']), manual, backend

    def _manual_revision(self, key):
        return self.queue.db.execute('''SELECT 1 FROM subtitle_current c JOIN subtitle_revisions r ON r.seq=c.revision
            WHERE c.video_key=? AND json_extract(r.payload,'$.manual_intent')!=0 LIMIT 1''', (key,)).fetchone()

    def _record(self, rid, key, state, attempts, detail, delay=0):
        with self.queue.ledger.transaction():
            self._record_in_transaction(rid, key, state, attempts, detail, delay)

    def _record_in_transaction(self, rid, key, state, attempts, detail, delay=0):
        """Join the owner's transaction; never silently autocommit readiness."""
        if not self.queue.db.in_transaction:
            raise RuntimeError('Subtitle readiness requires an owned transaction')
        self.queue.db.execute('INSERT INTO subtitle_preparation VALUES(?,?,?,?,?,?) '
            'ON CONFLICT(resource) DO UPDATE SET video_key=excluded.video_key,state=excluded.state,'
            'attempts=excluded.attempts,next_attempt=excluded.next_attempt,detail=excluded.detail',
            (rid, key, state, attempts, self.queue.now() + delay if delay is not None else -1, encode(detail)))
        self.queue.ledger._audit('subtitle_preparation', rid, dict(state=state, attempts=attempts, **detail))

    def next_action(self):
        if self.pending is not None or self.cancelled():
            return None
        self._resume_metadata()
        migration = self._migration_action()
        if migration is not None:
            self.pending = deepcopy(migration)
            return migration
        old = self.queue.db.execute('''SELECT b.resource,b.task,s.attempts,s.state,s.detail FROM prepared_bindings b
            LEFT JOIN subtitle_preparation s ON b.resource=s.resource
            WHERE s.resource IS NULL OR (((s.state IN ('RETRY','METADATA_UNAVAILABLE') AND s.next_attempt BETWEEN 0 AND ?)
                    OR (s.state='NO_EXACT_SIDECAR' AND (COALESCE(json_extract(s.detail,'$.matcher_policy'),'legacy')!=?
                        OR json_extract(s.detail,'$.metadata_sha256') IS NULL))
                    OR (s.state='READ_UNAVAILABLE' AND json_extract(s.detail,'$.reason')='ValueError'
                        AND COALESCE(json_extract(s.detail,'$.content_policy'),'legacy')!=?))
                    AND NOT EXISTS (SELECT 1 FROM subtitle_current c
                        JOIN subtitle_revisions r ON r.seq=c.revision
                        WHERE c.video_key=s.video_key AND json_extract(r.payload,'$.manual_intent')!=0))
            ORDER BY b.rowid LIMIT 1''', (self.queue.now(), MATCHER_POLICY, CONTENT_POLICY)).fetchone()
        if not old:
            return None

        rid, task = old['resource'], old['task']
        row = self.queue.status(task)
        if not old['state'] and self.queue.db.execute('SELECT COUNT(*) FROM subtitle_preparation').fetchone()[0] >= 8192:
            return None
        # A prior local negative is not a failed network read. Revisit it once
        # per matcher policy on the existing idle lane, without clearing caches
        # or rewriting successful/manual subtitle records.
        attempts = (old['attempts'] if old['state'] in ('RETRY', 'METADATA_UNAVAILABLE') else 0) + 1
        try:
            video = prepared_video(self.queue, rid, row['source_hash'])
            if not old['state'] and self._manual_revision(video['key']):
                # A manual binding can arrive before the first automatic job.
                self._record(rid, video['key'], 'MANUAL_SELECTION', 0, {})
                return None
            table, manual, backend = self._target(rid, row)
            if backend:
                # Matching path/size/ID rows do not authorize substituting a
                # differently named release from the other backend's cache.
                meta = self.cache.load(row['source_hash'], backend=backend)
                if meta and file_table_digest(meta['file_stats']) != table:
                    raise ValueError('Selected subtitle file table changed')
            else:
                meta = self.cache.load_selected(row['source_hash'], table, manual=manual)
            if meta is None:
                # A missing table cannot establish either membership or absence.
                # Keep a separate retry budget from the subtitle byte reads.
                count = json.loads(old['detail']).get('metadata_attempts', 0) if old['state'] == 'METADATA_UNAVAILABLE' else 0
                if self.recover_metadata is None or count >= 3:
                    self._record(rid, video['key'], 'METADATA_UNAVAILABLE', attempts - 1,
                        dict(reason='METADATA_CACHE_MISS', metadata_attempts=count), delay=None)
                    return None
                self.pending = dict(kind='metadata_recovery', resource=rid, task=task, video=video,
                    account=row['account'], destination=row['destination'], table=table, manual=manual, backend=backend,
                    attempts=attempts - 1, metadata_attempts=count + 1)
                return self.pending
            selection = select(video, meta, self.matcher)
            if selection is None:
                self._record(rid, video['key'], 'NO_EXACT_SIDECAR', attempts,
                             dict(reason='NO_UNIQUE_RELEASE_CHINESE_FILE', matcher_policy=MATCHER_POLICY,
                                  metadata_sha256=table))
                return None
            item = self.queue.ledger.get(rid)
            self.pending = deepcopy(dict(resource=rid, task=task, video=video, selection=selection,
                account=row['account'], destination=row['destination'],
                observation=row['payload']['provider_observation'], duration=item['qualification']['duration'],
                attempts=attempts))
            return self.pending
        except (OSError, ValueError, KeyError, TypeError):
            self._record(rid, '', 'REJECTED_IDENTITY', attempts, dict(reason='SOURCE_CONTEXT_UNAVAILABLE'))
            return None

    def _migration_action(self):
        """Revalidate one old immutable object on the idle IO lane, never IPC.

        Existing media/file mappings stay intact. No cloud work or timing
        analysis is needed to remove the former timing/font admission gate.
        """
        row = self.queue.db.execute('''SELECT s.resource,s.attempts,r.payload,r.seq,b.task
            FROM subtitle_preparation s JOIN subtitle_current c ON c.video_key=s.video_key
            JOIN subtitle_revisions r ON r.seq=c.revision
            JOIN prepared_bindings b ON b.resource=s.resource
            WHERE (json_extract(r.payload,'$.schema')=1 OR s.state='EXPORT_RETRY')
              AND json_extract(r.payload,'$.manual_intent')=0
              AND s.state NOT IN ('READ_UNAVAILABLE','REJECTED_IDENTITY')
              AND (s.state NOT IN ('RETRY','EXPORT_RETRY') OR s.next_attempt<=?)
              AND NOT EXISTS (SELECT 1 FROM subtitle_current m JOIN subtitle_revisions v ON m.revision=v.seq
                  WHERE m.video_key=c.video_key AND json_extract(v.payload,'$.manual_intent')!=0)
            ORDER BY r.seq LIMIT 1''', (self.queue.now(),)).fetchone()
        if row is None:
            return None
        record = json.loads(row['payload'])
        return dict(kind='content_policy_migration', resource=row['resource'],
                    task=row['task'], video=record['video'], record=record,
                    revision=row['seq'], attempts=row['attempts'] + 1)

    def perform(self, plan):
        """Shared IO lane; original video bytes are never fetched here."""
        stage = 'context'
        try:
            if plan.get('kind') == 'metadata_recovery':
                stage = 'metadata'
                if self.cancelled():
                    return dict(state='RETRY', reason='CANCELLED')
                source = plan['video']['selected']['source_info_hash']
                if self.cache.all_pinned(source):
                    return dict(state='METADATA_CACHE_PINNED')
                value = self.recover_metadata(source, selected=plan['manual'])
                return dict(state='METADATA', metadata=value)
            if plan.get('kind') == 'content_policy_migration':
                if self.cancelled():
                    return dict(state='RETRY', reason='CANCELLED')
                record = plan['record']
                self.store._release_proof(plan['video'], record['timing'])
                return dict(state='CANDIDATE', raw=self.store._read(record), timing=record['timing'])
            if self.cancelled() or self.provider.account_scope() != plan['account']:
                return dict(state='RETRY', reason='ACCOUNT_OR_CANCELLED')
            stage = 'cloud_task'
            rows = [r for r in self.provider.offline_tasks(plan['destination'])
                    if r['info_hash'] == plan['video']['selected']['source_info_hash']]
            old = plan['observation']
            if (len(rows) != 1 or rows[0]['status'] != 2 or old['state'] != 'finished'
                    or any(rows[0][key] != old[key] for key in ('file_id', 'parent_id'))):
                return dict(state='RETRY', reason='CLOUD_TASK_CHANGED')
            stage = 'video_mapping'
            video = map_torrent_file(self.provider, plan['destination'], rows[0], plan['selection']['video_file'])
            stage = 'subtitle_mapping'
            item = map_torrent_file(self.provider, plan['destination'], rows[0], plan['selection']['subtitle_file'])
            if self.cancelled():
                return dict(state='RETRY', reason='CANCELLED')
            stage = 'subtitle_read'
            url = self.qualifier.download_url(self.provider, item)
            reader = http_range_reader(self.provider.session, url, item['bytes'])(0, item['bytes'] - 1)
            raw, started = bytearray(), time.monotonic()
            try:
                for chunk in reader:
                    if self.cancelled() or time.monotonic() - started >= 5 or len(raw) + len(chunk) > item['bytes']:
                        return dict(state='RETRY', reason='SUBTITLE_READ_BUDGET')
                    raw.extend(chunk)
            finally:
                reader.close()
            if len(raw) != item['bytes'] or self.provider.account_scope() != plan['account']:
                return dict(state='RETRY', reason='INCOMPLETE_OR_ACCOUNT_CHANGED')
            raw = bytes(raw)
            stage = 'subtitle_content'
            proof = timing(plan['video'], raw, plan['selection'], plan['duration'])
            return dict(state='CANDIDATE', raw=raw, timing=proof,
                        cloud=dict(file_id=item['file_id'], path=item['path'], bytes=item['bytes'],
                                   video_file_id=video['file_id'], video_path=video['path'], video_bytes=video['bytes']))
        except Exception as error:
            return dict(state='RETRY', reason=type(error).__name__, stage=stage)

    def _complete_metadata(self, plan, result):
        rid, video = plan['resource'], plan['video']
        selected, key = video['selected'], video['key']
        source = selected['source_info_hash']
        try:
            row = self.queue.status(plan['task'])
            if (self.cancelled() or row['account'] != plan['account'] or row['destination'] != plan['destination']
                    or self._target(rid, row) != (plan['table'], plan['manual'], plan['backend'])
                    or prepared_video(self.queue, rid, source) != video):
                return False
        except (KeyError, TypeError, ValueError):
            return False
        reason = 'REGISTERED_METADATA_UNAVAILABLE'
        count = plan['metadata_attempts']
        if result.get('state') == 'METADATA_CACHE_PINNED':
            # No IO was attempted and no read retry was consumed.
            self._record(rid, key, 'METADATA_UNAVAILABLE', plan['attempts'],
                         dict(reason='METADATA_CACHE_PINNED', metadata_attempts=count - 1), delay=60)
            return True
        if result.get('state') == 'METADATA':
            try:
                metadata = result['metadata']
                value, _ = normalized(metadata)
                backend = metadata.get('backend', BACKEND)
                expected = dict(id=selected['torrent_file_id'], path=selected['torrent_path'],
                                length=selected['torrent_file_bytes'])
                if (value['hash'] != source or expected not in value['file_stats']
                        or file_table_digest(value['file_stats']) != plan['table']
                        or (plan['backend'] is not None and backend != plan['backend'])
                        or (backend != BACKEND and not (plan['manual'] and backend == SELECTED_BACKEND))):
                    raise ValueError('Registered file table differs from the accepted selection')
                if self.cache.store(metadata):
                    return True  # Re-enter ordinary selection and cloud mapping on the next idle pass.
                reason = 'METADATA_CACHE_PINNED'
            except OSError:
                reason = 'METADATA_CACHE_UNAVAILABLE'
            except (ValueError, KeyError, TypeError, AttributeError):
                reason = 'REGISTERED_METADATA_CHANGED'
        delay = 60 * count if count < 3 and reason != 'REGISTERED_METADATA_CHANGED' else None
        self._record(rid, key, 'METADATA_UNAVAILABLE', plan['attempts'],
                     dict(reason=reason, metadata_attempts=count), delay=delay)
        return True

    def complete(self, plan, result):
        if self.pending != plan:
            return False
        self.pending = None
        rid, key, attempts = plan['resource'], plan['video']['key'], plan['attempts']
        if self._manual_revision(key):
            return True  # An older read cannot supersede a manual choice.
        if plan.get('kind') == 'metadata_recovery':
            return self._complete_metadata(plan, result)
        if plan.get('kind') == 'content_policy_migration':
            revision = self.queue.db.execute('SELECT revision FROM subtitle_current WHERE binding_key=?',
                                            (plan['record']['key'],)).fetchone()
            if revision is None or revision['revision'] != plan['revision']:
                return True  # Even a failed old read cannot supersede manual work.
        if result.get('state') != 'CANDIDATE':
            self._record(rid, key, 'RETRY' if attempts < 3 else 'READ_UNAVAILABLE', attempts,
                         dict(reason=result.get('reason', 'WORKER_REJECTED'),
                              stage=result.get('stage', 'context'), content_policy=CONTENT_POLICY), delay=60)
            return True
        try:
            current = prepared_video(self.queue, rid, plan['video']['selected']['source_info_hash'])
        except (ValueError, KeyError, TypeError):
            self._record(rid, key, 'REJECTED_IDENTITY', attempts, dict(reason='VIDEO_NO_LONGER_QUALIFIED'))
            return True
        if plan.get('kind') == 'content_policy_migration':
            old = plan['record']
            if current != plan['video']:
                self._record(rid, key, 'REJECTED_IDENTITY', attempts, dict(reason='VIDEO_CHANGED_DURING_READ'))
                return True
            record = self.store.put(current, result['raw'], old['extension'], old['language'],
                old['full_dialogue'], old['forced'], old['origin'], timing=result['timing'],
                font_result=old.get('font_result'), manual_intent=old['manual_intent'])
            detail = dict(binding_key=record['key'], subtitle_sha256=record['subtitle_sha256'],
                          policy='content-only-v2')
            self._publish(rid, key, record, attempts, detail)
            return True
        item = self.queue.ledger.get(rid)
        if (current != plan['video'] or any(item[a] != result['cloud'][b] for a, b in
                [('file_id', 'video_file_id'), ('cloud_path', 'video_path'), ('bytes', 'video_bytes')])):
            self._record(rid, key, 'REJECTED_IDENTITY', attempts, dict(reason='VIDEO_CHANGED_DURING_READ'))
            return True
        extension = PurePosixPath(plan['selection']['subtitle_file']['path']).suffix.casefold()
        record = self.store.put(current, result['raw'], extension, 'zh', True, False,
            dict(kind='same_release_pack', id='torrent:' + str(plan['selection']['subtitle_file']['id'])),
            timing=result['timing'])
        detail = dict(binding_key=record['key'], subtitle_sha256=record['subtitle_sha256'], cloud=result['cloud'])
        self._publish(rid, key, record, attempts, detail)
        return True

    def _publish(self, rid, key, record, attempts, detail):
        """Retry a failed local export from immutable bytes, not from the cloud."""
        if record['state'] == 'READY_NOT_VISUAL_PROOF':
            try:
                if self.exporter is None:
                    raise ValueError('SUBTITLE_EXPORTER_REQUIRED')
                detail['native_file'] = self.exporter(self.store, record)
            except (OSError, ValueError) as error:
                self._record(rid, key, 'EXPORT_RETRY' if attempts < 3 else 'READ_UNAVAILABLE',
                             attempts, dict(detail, reason=type(error).__name__), delay=60)
                return
        self._record(rid, key, record['state'], attempts, detail)
