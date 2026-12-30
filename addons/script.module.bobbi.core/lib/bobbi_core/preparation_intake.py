"""Durable IPC intake. Only source intent and status are exposed, never proof."""
import json
import re

from bobbi_core.ledger import encode
from bobbi_core.preparation import checked_request, download_status
from bobbi_core.prepared_qualification import binding_token
from bobbi_core.source_intent import checked_body


class Intake:
    def __init__(self, ledger):
        self.ledger, self.db, self.now = ledger, ledger.db, ledger.now
        with ledger.transaction():
            # Validation only reads metadata; unlike cloud submission it is safe
            # to repeat after a crash. Cloud submission intents live separately.
            self.db.execute("UPDATE preparation_intents SET state='queued' WHERE state='validating'")

    def accept(self, body):
        return self._accept(body, {})

    def _accept(self, body, pending):
        checked_body(body)
        if not isinstance(body, dict) or set(body) != {'request_id', 'media', 'selected', 'purpose'}:
            raise ValueError('Source intent required, not verification evidence')
        identifier = body['request_id']
        if not isinstance(identifier, str) or not re.fullmatch('[0-9a-f]{32}', identifier):
            raise ValueError('Request identity required')
        payload = encode(body)
        if len(payload.encode('utf-8')) > 16384:
            raise ValueError('Intent exceeds IPC budget')
        with self.ledger.transaction():
            row = self.db.execute('SELECT payload,state,result FROM preparation_intents WHERE id=?', (identifier,)).fetchone()
            if row:
                if row['payload'] != payload or (row['state'] in ('queued', 'validating')
                                                 and row['result'] != encode(pending)):
                    raise ValueError('Same request identity cannot select another source')
            else:
                if self.db.execute("SELECT COUNT(*) FROM preparation_intents WHERE state IN ('queued','validating')").fetchone()[0] >= 64:
                    raise ValueError('Intent queue is full')
                self.db.execute('INSERT INTO preparation_intents VALUES(?,?,?,?,?)',
                                (identifier, payload, 'queued', self.now(), encode(pending)))
        return self.status(identifier)

    def status(self, identifier, *, previous=False):
        row = self.db.execute('SELECT state,result,payload FROM preparation_intents WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise KeyError(identifier)
        # Validation pins belong to the service, never to a status reader.
        result = {} if row[0] in ('queued', 'validating') else json.loads(row[1])
        if row[0] == 'accepted':
            body = json.loads(row[2])
            if body['purpose'] == 'manual':
                # The admission receipt is immutable. Report the live state of
                # this task so the waiting picker can stop on terminal failure.
                for task in result['tasks']:
                    current = self.db.execute('''SELECT t.state,t.payload,t.updated,t.next_poll,s.retry_at
                        FROM tasks t LEFT JOIN preparation_target_schedule s
                        ON s.task=t.id AND s.media_id=? AND s.version_key=? WHERE t.id=?''',
                        (task.get('media_id'), task.get('version_key'), task['task_id'])).fetchone()
                    # Finish only this wait. Other episodes keep the original transfer.
                    if not current or (current['state'] == 'mapping' and (current['retry_at'] or 0) < 0):
                        task['state'] = 'failed'
                    else:
                        task['state'] = current['state']
                        task.update(download_status(current, self.now()))
                return dict(request_id=identifier, state=row[0], result=result)
            from .next_source import project
            proof = project(self.db, body, result, previous=previous)
            if proof is not None:
                result['source_proof'] = proof
        return dict(request_id=identifier, state=row[0], result=result)

    def accept_advance(self, message):
        """Reconstruct current selection from ledger proof, not client paths."""
        body, pin = self._advance(message)
        return self._accept(body, {'_advance': pin})

    def _advance(self, message):
        from bobbi_core.preparation import finished_task, verified_pack_origin
        required = {'request_id', 'resource_id', 'media_id', 'version_key', 'source_info_hash', 'qualification'}
        if (not isinstance(message, dict) or set(message) != required
                or not isinstance(message['request_id'], str) or not re.fullmatch('[0-9a-f]{32}', message['request_id'])
                or not isinstance(message['resource_id'], str) or not re.fullmatch('[0-9a-f]{64}', message['resource_id'])
                or not isinstance(message['source_info_hash'], str) or not re.fullmatch('[0-9a-f]{40}', message['source_info_hash'])):
            raise ValueError('Exact prepared-current context required')
        try:
            item = self.ledger.get(message['resource_id'])
        except KeyError:
            raise ValueError('Prepared current episode is missing') from None
        if (item['resource_id'] != message['resource_id'] or item['state'] != 'ready'
                or item['suppressed'] or item['kind'] != 'video'
                or item['provider'] != '115' or not item['identity_verified'] or item['media_id'] != message['media_id']
                or item['version_key'] != message['version_key']):
            raise ValueError('Prepared current episode is no longer eligible')
        match = re.fullmatch(r'tmdb:tv:([1-9]\d*):s(0|[1-9]\d*):e([1-9]\d*)', item['media_id'])
        if match is None:
            raise ValueError('Exact TV episode required for advance')
        rows = self.db.execute('''SELECT p.payload,b.task,b.media_id,b.version_key,b.evidence,
            t.provider,t.account,t.destination,t.source_hash,t.state,t.reserved_bytes,t.payload AS task_payload
            FROM prepared_bindings b JOIN tasks t ON t.id=b.task
            JOIN preparation_targets p ON p.task=b.task AND p.media_id=b.media_id AND p.version_key=b.version_key
            WHERE b.resource=? AND t.account=? AND t.source_hash=? LIMIT 2''',
            (item['resource_id'], item['account'], message['source_info_hash'])).fetchall()
        if len(rows) != 1:
            raise ValueError('Missing or ambiguous prepared source provenance')
        row = rows[0]
        token = binding_token(item, message['source_info_hash'], rows)
        if message['qualification'] != token:
            raise ValueError('Playing file was requalified')
        task = dict(row, payload=json.loads(row['task_payload']))
        request = json.loads(row['payload'])
        selected = request.pop('_selection')
        checked_request(request)
        if (not finished_task(task)
                or task['payload']['provider_observation']['file_id'] != json.loads(row['evidence']).get('cloud_root_id')
                or not item['cloud_path'].startswith(row['destination'] + '/')
                or request['source_info_hash'] != row['source_hash'] or request['bytes_required'] != row['reserved_bytes']
                or any(request[key] != row[key] for key in ('provider', 'account', 'destination', 'media_id', 'version_key'))
                or not re.fullmatch('[0-9a-f]{64}', selected.get('metadata_sha256', ''))):
            raise ValueError('Prepared source task changed')
        file = selected['file']
        body = dict(request_id=message['request_id'], purpose='current',
            media=dict(tmdb_id=int(match[1]), kind='tv', season=int(match[2]), episode=int(match[3]),
                       anime=selected['anime'], title=selected['title'], release_title=selected['release_title']),
            selected=dict(source_info_hash=message['source_info_hash'], torrent_file_id=file['id'],
                          torrent_path=file['path'], torrent_file_bytes=file['length']))
        # A displayed filename can lose season or release scope. Only the
        # original receipt or its proved pack membership can restore it.
        original = verified_pack_origin(self.db, row['task'], row['media_id'], row['version_key'])
        if original:
            body['media']['release_title'] = original['media']['release_title']
        context = dict(task_id=row['task'], account=row['account'], destination=row['destination'],
                       media_id=row['media_id'], version_key=row['version_key'],
                       metadata_sha256=selected['metadata_sha256'], origin_id=original['request_id'] if original else None,
                       manual=bool(original and original['purpose'] == 'manual'))
        if 'metadata_backend' in selected:
            context['metadata_backend'] = selected['metadata_backend']
        return body, dict(resource_id=item['resource_id'], qualification=token, context=context)

    def advance_context(self, intent):
        """Revalidate on the owner before metadata IO and again before commit."""
        row = self.db.execute('SELECT payload,state,result FROM preparation_intents WHERE id=?',
                              (intent['request_id'],)).fetchone()
        if row is None or row['state'] != 'validating' or row['payload'] != encode(intent):
            raise ValueError('Stale preparation validation')
        pending = json.loads(row['result'])
        if pending == {}:
            return None
        if not isinstance(pending, dict) or set(pending) != {'_advance'}:
            raise ValueError('Invalid preparation context')
        pin = pending['_advance']
        context = pin['context']
        body, current = self._advance(dict(request_id=intent['request_id'], resource_id=pin['resource_id'],
            source_info_hash=intent['selected']['source_info_hash'], media_id=context['media_id'],
            version_key=context['version_key'], qualification=pin['qualification']))
        if body != intent or current != pin:
            raise ValueError('Prepared source changed during validation')
        return context

    def pending(self, *, manual_only=False):
        return self.db.execute('''SELECT 1 FROM preparation_intents WHERE state='queued'
            AND (?=0 OR json_extract(payload,'$.purpose')='manual') LIMIT 1''', (manual_only,)).fetchone() is not None

    def take(self):
        with self.ledger.transaction():
            row = self.db.execute('''SELECT id,payload FROM preparation_intents WHERE state='queued'
                ORDER BY (json_extract(payload,'$.purpose')='manual') DESC,updated,rowid LIMIT 1''').fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE preparation_intents SET state='validating',updated=? WHERE id=?", (self.now(), row[0]))
        return json.loads(row[1])

    def finish(self, identifier, result, succeeded):
        state = 'accepted' if succeeded else 'failed'
        with self.ledger.transaction():
            changed = self.db.execute("UPDATE preparation_intents SET state=?,result=?,updated=? WHERE id=? AND state='validating'",
                                      (state, encode(result), self.now(), identifier)).rowcount
            if changed:
                self.ledger._audit('source_intent_' + state, None, {'request_id': identifier, 'result': result})
        return bool(changed)
