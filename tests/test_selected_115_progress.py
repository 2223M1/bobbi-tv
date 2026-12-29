"""Manual selection through the real CD2 decoder, queue, status IPC and owner."""
import json
import struct
from types import SimpleNamespace

import pytest

from bobbi_core.cd2 import CD2, field, varint
from bobbi_core.preparation_worker import PreparationWorker
from test_selected_115_preparation import ACCOUNT, DEST, HASH, RID, scene


def percent(value):
    return varint(9 << 3 | 1) + struct.pack('<d', value)


def offline(progress=b'', *, status=1, size=100000, source=HASH):
    return field(1, field(1, 'private-name') + field(2, size) + field(3, 'private-url')
                 + field(4, status) + field(5, source) + field(6, 'cloud-id')
                 + field(8, 'parent-id') + progress + field(10, 8675309))


@pytest.fixture
def transfer(scene):
    s = scene
    s.select()
    assert s.client.call('prepare_selected', s.intent)['state'] == 'queued'
    intent = s.service.intake.take()
    s.service._complete('intent', intent, s.service._validate(intent))
    provider = CD2(base='http://127.0.0.1/')
    provider.account_scope = lambda: ACCOUNT
    provider.space = lambda _: dict(total=1000000, free=900000)
    calls = []
    reply = [b'']
    def rpc(method, payload):
        calls.append(method)
        if method == 'AddOfflineFiles':
            return [field(1, True)]
        assert method == 'ListOfflineFilesByPath' and payload == field(1, DEST)
        if isinstance(reply[0], Exception):
            raise reply[0]
        return reply
    provider.rpc = rpc
    worker = PreparationWorker(s.service.queue, provider, lambda *_: pytest.fail('unexpected qualification'))
    def status():
        task, = s.client.call('status', dict(request_id=RID))['result']['tasks']
        return task
    def run(kind, elapsed=0, response=b''):
        s.clock[0] += elapsed
        reply[0] = response
        action = worker.next_action()
        assert action.kind == kind and worker.next_action() is None
        result = worker.perform(action)
        assert worker.complete(action, result)
        return status()
    run('capacity')
    submitted = run('submit')
    assert submitted['state'] == 'submitted'
    assert 'progress_percent' not in submitted and 'download_bps' not in submitted
    assert worker.next_action() is None
    try:
        yield SimpleNamespace(poll=lambda elapsed, response: run('poll', elapsed, response), scene=s,
                              status=status, worker=worker, clock=s.clock, calls=calls,
                              queue=s.service.queue, task=submitted['task_id'])
    finally:
        provider.session.close()


def test_live_progress_uses_only_the_matched_cloud_task_and_existing_polls(transfer):
    t = transfer
    first = t.poll(1, offline(percent(98), source='a' * 40) + offline(percent(0.5)))
    assert first['state'] == 'downloading' and first['progress_percent'] == 0.5
    assert 'download_bps' not in first
    assert t.status() == first and t.worker.next_action() is None
    second = t.poll(5, offline(percent(10.5)))
    assert second['progress_percent'] == 10.5
    assert second['download_bps'] == 2000 and type(second['download_bps']) is int
    assert set(second) - set(first) == {'download_bps'}
    assert all(text not in json.dumps(second) for text in ('private', 'cloud-id', 'parent-id', '8675309'))
    assert t.status() == second
    # The first read checks for an existing cloud task before any write.
    assert t.calls == ['ListOfflineFilesByPath', 'AddOfflineFiles', 'ListOfflineFilesByPath', 'ListOfflineFilesByPath']
    assert t.poll(2, offline(percent(10.5)))['download_bps'] == 0
    assert t.poll(2, offline(percent(100)))['state'] == 'downloading'
    finished = t.poll(2, offline(percent(99), status=2))
    assert finished['state'] == 'mapping' and t.queue.generation() == 0
    assert 'download_bps' not in finished and 'progress_percent' not in finished
    assert t.worker.next_action().kind == 'qualify'


@pytest.mark.parametrize('wire', [
    b'', field(9, 25), field(9, struct.pack('<d', 25)), percent(0) + percent(40),
    percent(-0.1), percent(100.1), percent(float('inf')), percent(float('nan')),
])
def test_malformed_or_missing_progress_never_fabricates_metrics(transfer, wire):
    t = transfer
    assert t.poll(1, offline(percent(0)))['progress_percent'] == 0
    current = t.poll(2, offline(wire))
    assert current['state'] == 'downloading'
    assert 'download_bps' not in current and 'progress_percent' not in current
    assert 'download_bps' not in t.poll(2, offline(percent(25)))


@pytest.mark.parametrize('response', [
    offline(percent(10), size=0), offline(percent(10), size=90000), offline(percent(1)),
])
def test_rate_requires_matching_positive_size_and_nondecreasing_progress(transfer, response):
    transfer.poll(1, offline(percent(5)))
    task = transfer.poll(2, response)
    assert 'progress_percent' in task and 'download_bps' not in task


@pytest.mark.parametrize('response', [
    b'', offline(percent(40), source='a' * 40), offline(percent(40)) * 2, TimeoutError('private-url'),
])
def test_error_or_ambiguous_poll_drops_metrics_and_preserves_backoff(transfer, response):
    t = transfer
    t.poll(1, offline(percent(5)))
    assert t.poll(2, offline(percent(15)))['download_bps'] == 5000
    task = t.poll(2, response)
    assert 'download_bps' not in task and 'progress_percent' not in task
    t.clock[0] += 59
    assert t.worker.next_action() is None
    assert 'download_bps' not in t.poll(1, offline(percent(20)))
    assert t.calls.count('AddOfflineFiles') == 1


def test_only_the_first_hundred_seconds_use_the_foreground_cadence(transfer):
    t = transfer
    t.poll(1, offline(percent(10)))
    t.clock[0] += 1
    assert t.worker.next_action() is None
    t.poll(1, offline(percent(20)))
    t.clock[0] += 97
    stale = t.status()
    assert 'download_bps' not in stale and 'progress_percent' not in stale
    assert 'download_bps' not in t.poll(0, offline(percent(30)))
    t.clock[0] += 14
    assert t.worker.next_action() is None
    assert t.poll(1, offline(percent(45)))['download_bps'] == 1000


def test_reselection_after_expiry_resumes_polling_without_resubmission_or_retry_bypass(transfer):
    t = transfer
    s = t.scene
    def select_again(request):
        s.select(request=request)
        assert s.client.call('prepare_selected', dict(s.intent, request_id=request))['state'] == 'queued'
        intent = s.service.intake.take()
        s.service._complete('intent', intent, s.service._validate(intent))
        task, = s.client.call('status', dict(request_id=request))['result']['tasks']
        assert task['task_id'] == t.task and task['existing']
        return task
    t.poll(101, offline(percent(10)))
    assert select_again('a' * 32)['progress_percent'] == 10
    assert t.poll(1, offline(percent(20)))['download_bps'] == 10000
    t.poll(2, TimeoutError('private-url'))
    resumed = select_again('b' * 32)
    assert 'progress_percent' not in resumed and 'download_bps' not in resumed
    t.clock[0] += 59
    assert t.worker.next_action() is None
    assert 'download_bps' not in t.poll(1, offline(percent(30)))
    assert t.calls.count('AddOfflineFiles') == 1


@pytest.mark.parametrize('status', [0, 3, 4])
def test_inactive_states_have_no_metrics_even_when_cd2_includes_field_nine(transfer, status):
    transfer.poll(1, offline(percent(10)))
    task = transfer.poll(2, offline(percent(60), status=status))
    assert 'download_bps' not in task and 'progress_percent' not in task
