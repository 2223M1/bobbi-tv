"""Foreground selections share the durable 115 queue with playback and discovery."""
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from bobbi_core.preparation import MANUAL_WINDOW
from bobbi_core.preparation_worker import PreparationWorker
from test_ce2035_preparation_metadata import intent, offline_session
from test_selected_115_preparation import ACCOUNT, DEST, HASH, scene


def test_click_leads_the_page_then_releases_priority_and_can_promote_the_same_task(scene):
    queue = scene.service.queue
    (request, selection), = scene.service._validate(scene.intent)
    # A full page of current work must not hide the new click.
    for n in range(17):
        queue.request(dict(request, purpose='current', source_info_hash=f'{n:040x}'), selection)
    task = queue.request(request, selection)['task_id']
    assert queue.status(task)['priority'] <= 0
    statements = []
    queue.db.set_trace_callback(statements.append)
    page = queue.due(playing=True, limit=16)
    queue.db.set_trace_callback(None)
    assert len(page) == 16 and page[0]['id'] == task
    assert page == [queue.status(item['id']) for item in page]
    assert len(statements) == 1
    assert queue.due(playing=False, limit=1)[0]['id'] == task
    assert queue.begin_submission(task, 1000000, 900000)
    queue.submitted(task, True)
    scene.clock[0] += MANUAL_WINDOW
    assert queue.due(playing=True, limit=1)[0]['id'] != task
    queue.observe(task, dict(account=ACCOUNT, destination=DEST, source_info_hash=HASH,
                            state='downloading', file_id='', parent_id=''))
    assert queue.status(task)['next_poll'] == scene.clock[0] + 15
    again = queue.request(request, dict(selection, request_id='f' * 32))
    assert again == dict(task_id=task, existing=True, state='downloading')
    scene.clock[0] += 1
    worker = PreparationWorker(queue, None, lambda *_: None)
    action = worker.next_action(playing=True)
    assert action.task == task and action.kind == 'poll'
    assert queue.status(task)['attempts'] == 1


@pytest.mark.parametrize('failure', ['full', 'timeout'])
def test_foreground_owner_delay_is_recoverable_io_not_rejection(failure):
    from queue import Queue
    from threading import Event
    from bobbi_core.preparation_host import PreparationHost
    host = PreparationHost.__new__(PreparationHost)
    host.current = lambda: True
    host.accounts = SimpleNamespace(require_current=lambda _: None)
    host.stop, host.wake, host.calls = Event(), Event(), Queue(maxsize=1)
    if failure == 'full':
        host.calls.put(object())
    with pytest.raises(OSError):
        host.request('status', {'request_id':'b'*32}, ACCOUNT)
    assert host.calls.qsize() == 1


@pytest.mark.parametrize('state', ['downloading', 'finished', 'expired'])
def test_click_qualifies_its_own_episode_first_in_a_shared_pack(scene, state):
    service, queue = scene.service, scene.service.queue
    targets = service._validate(dict(scene.intent, purpose='current'))
    first, _ = targets[0]
    third, chosen = targets[2]
    for request, selection in targets:
        task = queue.request(request, selection)['task_id']
    assert queue.begin_submission(task, 1000000, 900000)
    queue.submitted(task, True)
    finished = dict(account=ACCOUNT, destination=DEST, source_info_hash=HASH,
                    state='finished', file_id='root', parent_id='dest')
    if state == 'finished':
        queue.observe(task, finished)
    again = queue.request(dict(third, purpose='manual'), dict(chosen, request_id='f' * 32))
    assert again['existing'] and again['task_id'] == task
    if state != 'finished':
        queue.observe(task, finished)
    if state == 'expired':
        scene.clock[0] += MANUAL_WINDOW
    worker = PreparationWorker(queue, None, lambda *_: None)
    action = worker.next_action(playing=True)
    if state == 'expired':
        assert action.request['targets'][0]['media_id'] == first['media_id']
        return
    assert action.kind == 'qualify' and action.request['targets'][0]['_selection']['file'] == chosen['file']
    # A failed attempt must neither spin on this episode nor erase normal backoff.
    worker.complete(action, dict(ok=True, qualified=None))
    assert worker.next_action(playing=True) is None
    assert queue.manual_delay() is None
    scene.clock[0] += 60
    resumed = PreparationWorker(queue, None, lambda *_: None).next_action(playing=True)
    assert resumed.request['targets'][0]['media_id'] == first['media_id']
    assert queue.status(task)['attempts'] == 1


@pytest.mark.parametrize('code', ['REQUEST_BUDGET', 'MP4_BOX_LIMIT'])
def test_structural_limit_ends_the_manual_wait_without_failing_the_shared_task(scene, code):
    service, queue = scene.service, scene.service.queue
    scene.select()
    assert scene.client.call('prepare_selected', scene.intent)['state'] == 'queued'
    intent = service.intake.take()
    service._complete('intent', intent, service._validate(intent))
    def status():
        reply = scene.client.call('status', dict(request_id=intent['request_id']))
        return reply['result']['tasks'][0]
    task = status()['task_id']
    assert queue.begin_submission(task, 1000000, 900000)
    queue.submitted(task, True)
    queue.observe(task, dict(account=ACCOUNT, destination=DEST, source_info_hash=HASH,
                            state='finished', file_id='root', parent_id='dest'))
    assert status()['state'] == 'mapping'
    worker = PreparationWorker(queue, None, lambda *_: None)
    action = worker.next_action(playing=True)
    assert worker.complete(action, dict(ok=False, error='ProbeError', code=code))
    assert status()['state'] == 'failed'
    assert queue.status(task)['state'] == 'mapping'
    assert not queue.due()


def test_new_episode_in_a_ready_pack_reuses_the_completed_transfer(scene):
    queue = scene.service.queue
    (first, selection), (second, chosen), _ = scene.service._validate(dict(scene.intent, purpose='current'))
    task = queue.request(first, selection)['task_id']
    assert queue.begin_submission(task, 1000000, 900000)
    queue.submitted(task, True)
    queue.observe(task, dict(account=ACCOUNT, destination=DEST, source_info_hash=HASH,
                            state='finished', file_id='root', parent_id='dest'))
    file = selection['file']
    path = DEST + '/' + file['path']
    cloud = dict(provider='115', account=ACCOUNT, file_id='video', cloud_path=path, kind='video',
                 media_id=first['media_id'], version_key=first['version_key'], bytes=file['length'])
    resource = queue.ledger.register(cloud, managed=True, identity_verified=True)
    queue.ledger.mark_ready(resource, dict(file_id='video', bytes=file['length'], source_binding=True,
        version_key=first['version_key'], duration=1800, video_codec='hevc', read_bytes=512, probe_sha256='b' * 64))
    queue.publish(task, resource, dict(source_info_hash=HASH, cloud_root_id='root', cloud_file_id='video',
        cloud_path=path, torrent_path=file['path'], torrent_file_id=file['id'], bytes=file['length']))
    assert queue.status(task)['state'] == 'ready'
    again = queue.request(dict(second, purpose='manual'), chosen)
    assert again == dict(task_id=task, state='mapping', existing=True)
    assert queue.manual_delay() == 0
    worker = PreparationWorker(queue, None, lambda *_: None)
    action = worker.next_action(playing=True)
    assert action.kind == 'qualify' and action.request['targets'][0]['_selection'] == chosen
    assert queue.status(task)['attempts'] == 1


@pytest.fixture
def playing_session(offline_session):
    session = offline_session[0]
    session.readiness.next_check = 0
    assert session.readiness.begin()
    session.readiness.complete(account=session.config['account'])
    # Complete each IO step deterministically. tick() still consumes the actual
    # result, persists it and selects the next step on the real SQLite owner.
    def submit(kind, value, operation, *args):
        session.future, session.owner = Future(), (kind, value)
        session.future.set_result(operation(*args))
    session._submit = submit
    return session


def test_host_starts_the_manual_transfer_before_earlier_automatic_work_while_playing(playing_session):
    session = playing_session
    automatic = intent()
    clicked = dict(intent('f' * 32), purpose='manual')
    session.dispatch('prepare', automatic)
    session.dispatch('prepare_selected', clicked)
    provider = SimpleNamespace(account_scope=lambda: session.config['account'],
        offline_tasks=lambda _: [], space=lambda _: dict(total=1000000, free=900000),
        add_offline=lambda *_: dict(status='ACCEPTED_NOT_VERIFIED'))
    session.worker = PreparationWorker(session.queue, provider, lambda *_: None)
    session.tick()
    assert session.playing and session.owner == ('intent', clicked)
    for kind in ('capacity', 'submit'):
        session.tick()
        assert session.owner[0] == 'worker' and session.owner[1].kind == kind
    session.tick()
    assert session.owner == ('intent', automatic)
    task, = session.intake.status(clicked['request_id'])['result']['tasks']
    assert task['state'] == 'submitted'


def test_existing_remote_download_survives_idle_backoff_and_reselection(playing_session, monkeypatch):
    from bobbi_core import preparation_host
    session = playing_session
    now = [100.]
    session.queue.now = lambda: now[0]
    monkeypatch.setattr(preparation_host, 'time', SimpleNamespace(monotonic=session.queue.now))
    session.direct_queue.next_action = lambda: None
    calls = []

    def offline_tasks(path):
        calls.append((now[0], path))
        return [dict(info_hash='b' * 40, status=1, progress_percent=10, bytes=1000)]

    provider = SimpleNamespace(account_scope=lambda: session.config['account'], offline_tasks=offline_tasks)
    session.worker = PreparationWorker(session.queue, provider, lambda *_: None)
    task_ids = set()
    for rid in ('a' * 32, 'b' * 32):
        session.dispatch('prepare_selected', dict(intent(rid), purpose='manual'))
        for _ in range(3):
            session.tick()
        task, = session.intake.status(rid)['result']['tasks']
        assert task['state'] == 'downloading'
        task_ids.add(task['task_id'])
        session._idle_backoff = 10.
        now[0] += 1
        session.tick()
        assert session.next_work <= now[0] + 1
        now[0] += 1
        session.tick()
        session.tick()
    assert len(task_ids) == 1
    row = session.queue.status(task_ids.pop())
    assert row['attempts'] == 0 and row['payload']['_existing_task']
    assert calls == [(t, session.config['destination']) for t in (100, 102, 103)]
