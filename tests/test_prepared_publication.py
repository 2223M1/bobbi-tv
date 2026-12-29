"""The SQLite owner stages both files before fencing their publication."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from bobbi_core import prepared_index
from bobbi_core.prepared_qualification import qualification_token
from test_ce2035_preparation_metadata import intent, offline_session


@pytest.fixture
def publisher(offline_session):
    session = offline_session[0]
    session.readiness.next_check = 0
    assert session.readiness.begin()
    session.readiness.complete(account=session.config['account'])
    session.next_work = session.protection_lane.due = float('inf')
    return session


def test_tick_fences_only_the_ordered_renames(publisher, monkeypatch):
    session, events = publisher, []
    session.queue.db.execute("INSERT OR REPLACE INTO settings VALUES('subtitle_generation','7')")
    accounts = session.lease.accounts
    run, project = accounts.run_if_current, prepared_index.document

    def commit(scope, operation):
        events.append('enter')
        result = run(scope, operation)
        events.append('exit')
        return result

    def document(*args):
        events.append('document')
        return project(*args)

    def replace(src, dst):
        events.append(Path(dst).name)
        os.replace(src, dst)

    # Exercise the POSIX directory flush on Windows test hosts too.
    directory = object()

    def sync(fd):
        if fd is directory:
            events.append('directory')
        else:
            events.append('file')
            os.fsync(fd)

    monkeypatch.setattr(accounts, 'run_if_current', commit)
    monkeypatch.setattr(prepared_index, 'document', document)
    monkeypatch.setattr(prepared_index, 'os', SimpleNamespace(name='posix', fdopen=os.fdopen,
        fsync=sync, replace=replace, open=lambda *_: directory, O_RDONLY=os.O_RDONLY, close=lambda _: None))
    session.tick()
    path = session.snapshot_path
    assert events == ['document', 'file', 'file', 'enter', path.name, path.name + '.generation', 'exit', 'directory']
    scope = session.lease.scope
    assert prepared_index.load(path, account_current=accounts.is_current)['account_scope'] == scope
    assert prepared_index.read_generation(path) == f"{session.config['account']}:0:sub:7:epoch:{scope['epoch']}"
    events.clear()
    session.next_publish = 0
    session.tick()
    assert not events


@pytest.mark.parametrize('failure', ['logout', 'profile', 'stamp_sync'])
def test_interrupted_staging_preserves_last_pair_and_cleans_temporaries(publisher, monkeypatch, failure):
    session = publisher
    session.tick()
    path = session.snapshot_path
    previous = {p: p.read_bytes() for p in path.parent.glob(path.name + '*')}
    assert len(previous) == 2
    published = session.generation, session.subtitle_revision, session._published_changes
    session.queue.db.execute("INSERT OR REPLACE INTO settings VALUES('prepared_generation','2')")
    session.next_publish = 0
    lease = session.lease
    calls = []

    def sync(fd):
        os.fsync(fd)
        calls.append(fd)
        if len(calls) == 2:
            if failure == 'stamp_sync':
                raise OSError('stamp flush failed')
            if failure == 'logout':
                lease.accounts.logout(lease.scope)

    if failure == 'profile':
        run = lease.accounts.run_if_current

        def invalidate_while_waiting(scope, operation):
            lease.current = lambda: False
            return run(scope, operation)

        monkeypatch.setattr(lease.accounts, 'run_if_current', invalidate_while_waiting)
    monkeypatch.setattr(prepared_index, 'os', SimpleNamespace(fdopen=os.fdopen, fsync=sync, replace=os.replace))
    with pytest.raises(OSError if failure == 'stamp_sync' else RuntimeError,
                       match='stamp flush failed' if failure == 'stamp_sync' else 'ACCOUNT_REVOKED'):
        session.tick()
    assert len(calls) == 2
    assert {p: p.read_bytes() for p in path.parent.glob(path.name + '*')} == previous
    assert (session.generation, session.subtitle_revision, session._published_changes) == published


def test_failed_stamp_rename_does_not_advance_the_generation_and_can_retry(publisher, monkeypatch):
    session = publisher
    session.tick()
    path = session.snapshot_path
    old_stamp = prepared_index.read_generation(path)
    session.queue.db.execute("INSERT OR REPLACE INTO settings VALUES('prepared_generation','2')")
    session.next_publish = 0
    replace = os.replace

    def fail_stamp(src, dst):
        if Path(dst) != path:
            raise OSError('stamp rename failed')
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail_stamp)
        with pytest.raises(OSError, match='stamp rename failed'):
            session.tick()
    assert session.generation == 0 and prepared_index.read_generation(path) == old_stamp
    assert len(list(path.parent.glob(path.name + '*'))) == 2
    session.next_publish = 0
    session.tick()
    assert prepared_index.load(path, account_current=session.lease.accounts.is_current)['generation'] == 2
    assert prepared_index.read_generation(path) == f"{session.config['account']}:2:epoch:{session.lease.scope['epoch']}"


def test_single_and_shared_bindings_match_the_resolver_proof(publisher):
    queue, account = publisher.queue, publisher.config['account']
    (request, selection), = publisher._validate(intent())
    task = queue.request(request, selection)['task_id']
    assert queue.begin_submission(task, 100000, 90000)
    queue.submitted(task, True)
    digest = request['source_info_hash']
    queue.observe(task, dict(account=account, destination=request['destination'], source_info_hash=digest,
        state='finished', file_id='root', parent_id='dest'))
    file = selection['file']

    def projection():
        trace = []
        queue.db.set_trace_callback(trace.append)
        try:
            return prepared_index.document(queue, account), len(trace)
        finally:
            queue.db.set_trace_callback(None)

    _, empty_count = projection()
    for n in range(5):
        identity = 'file-' + str(n)
        path = request['destination'] + '/' + identity + '.mkv'
        resource = queue.ledger.register(dict(provider='115', account=account, file_id=identity, cloud_path=path,
            bytes=file['length'], kind='video', media_id=request['media_id'], version_key=request['version_key']),
            managed=True, identity_verified=True)
        queue.ledger.mark_ready(resource, dict(file_id=identity, bytes=file['length'], version_key=request['version_key'],
            source_binding=True, read_bytes=500, probe_sha256='d' * 64, duration=1400, video_codec='hevc'))
        queue.publish(task, resource, dict(source_info_hash=digest, cloud_root_id='root', cloud_file_id=identity,
            cloud_path=path, torrent_path=file['path'], torrent_file_id=file['id'], bytes=file['length']))
    value, populated_count = projection()
    assert populated_count == empty_count
    sources = value['titles'][0]['sources']
    assert len(sources) == 5
    for source in sources:
        item = queue.ledger.get(source['key'])
        assert source['prepared_qualification'] == qualification_token(queue, item, digest)

    # A second task may share this file. Both tokens must cover both bindings,
    # including a task preceding the original in canonical order.
    db = queue.db

    def share(key):
        db.execute("""INSERT INTO tasks(id,source_hash,payload,state,reserved_bytes,updated,
            provider,account,destination,dedup_key)
            SELECT ?,source_hash,payload,state,reserved_bytes,updated,provider,account,destination,?
            FROM tasks WHERE id=?""", (key, key, task))
        db.execute("""INSERT INTO preparation_targets SELECT ?,media_id,version_key,payload
            FROM preparation_targets WHERE task=?""", (key, task))
        db.execute("""INSERT INTO prepared_bindings SELECT ?,resource,media_id,version_key,evidence
            FROM prepared_bindings WHERE task=? AND resource=?""", (key, task, resource))

    share('000')
    value, shared_count = projection()
    assert shared_count == empty_count
    shared = [s for s in value['titles'][0]['sources'] if s['key'] == resource]
    proof = qualification_token(queue, queue.ledger.get(resource), digest)
    assert [s['prepared_qualification'] for s in shared] == [proof, proof]
    db.execute("UPDATE preparation_targets SET payload='{}' WHERE task='000'")
    with pytest.raises(ValueError, match='Verified source file selection'):
        projection()
    for n in range(15):
        share(f'other-{n}')
    with pytest.raises(ValueError, match='excessive exact source bindings'):
        projection()
