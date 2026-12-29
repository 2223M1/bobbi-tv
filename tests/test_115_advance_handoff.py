"""A single registered handoff across the playback owner, service and next resolver."""
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event, Lock
from time import monotonic

import pytest

from bobbi_core.preparation_host import PreparationHost
from bobbi_core.prepared_transport import verified_playback
from bobbi_platform.host import Host
from test_same_pack_preparation import ACCOUNT, DESTINATION, edition, rig
from test_standard_product import handoff, product


def test_original_manual_receipt_and_continuation_use_distinct_qualified_requests(rig, product, request):
    from lib.services.standard_playback import resolve_selected
    from lib.utils.player.bt_continuity import _service_proof

    manual, table, videos, rig.catalog = edition('kamigami', 13)
    source, selected = table['hash'], manual['request_id']
    rig.metadata[source] = table
    rig.cloud.add(table)
    session = rig.service
    session.resolve_lane.resolver.provider = rig.cloud
    session.resolve_lane.resolver.address = lambda *_: 'http://127.0.0.1:19798/verified'
    # Pump both real owner queues from this thread so the test owns SQLite.
    # Neither the host HTTP server nor a second lease is started.
    service = PreparationHost.__new__(PreparationHost)
    service.stop, service.wake, service.calls, service.lock = Event(), Event(), Queue(), Lock()
    service.accounts, service.lease, service.state = rig.accounts, session.lease, 'RUNNING'
    service.current = lambda: rig.current
    host = Host(rig.root / 'bridge', plugin_root=rig.root, profile_current=service.current)
    request.addfinalizer(host.runtime.close)
    host.accounts = rig.accounts
    host.bind_preparation(service)
    actor = product.actor
    actor.host, actor.session.accounts = host, rig.accounts
    host.bind_owner(actor.dispatch)

    def pump(done):
        deadline = monotonic() + 5
        while not done() and monotonic() < deadline:
            host.tick()
            service._requests(session, session.lease)
            rig.tick()
            service.wake.wait(.005)
            service.wake.clear()
        assert done()

    def call(operation, *args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(operation, *args, **kwargs)
            pump(result.done)
            return result.result()

    actor.dispatch(dict(operation='select', request_id=selected, account=rig.scope, offline_115=True))
    assert actor.dispatch(dict(operation='torrent_reserve', request_id=selected, selection_identity='bt:' + source))
    client = actor.prepared_session
    assert call(client.call, 'prepare_selected', manual)['state'] == 'queued'
    rig.until(lambda: rig.count() >= 1)
    rig.drain()
    entry, = [row for row in rig.published() if (row['season'], row['episode']) == (1, 13)]
    data = dict(request_id=selected, mode='tv', selection_policy='exact', _account=rig.scope,
                title=manual['media']['title'], ids={'tmdb_id': 34121}, tv_data={'season': 1, 'episode': 13},
                prepared_resource_id=entry['key'], prepared_version_key=entry['prepared_version_key'],
                prepared_source_info_hash=source, _continuation_request_id='0' * 32)
    resolved = call(resolve_selected, data, lambda: False, session=client)
    product.state.total = 1500.
    handoff(product, resolved)
    row = actor.session.current
    assert verified_playback(row) and not actor.prepare_worker
    actor.player.onAVStarted()
    for elapsed in (.1, 1.25):
        product.clock[0] += elapsed
        product.state.position += elapsed
        actor.tick()
    assert actor.prepare_worker
    pump(lambda: not actor.prepare_worker.is_alive())
    rig.drain()
    advance = row['advance_request_id']
    assert advance not in (selected, '0' * 32)
    assert len(session.intake.status(selected)['result']['tasks']) == 1
    assert session.intake.status(advance)['state'] == 'accepted'

    proofs = []
    def load(current, cancelled):
        proofs.append((current, _service_proof(current, cancelled, client)))
    actor.session.next_loader = load
    product.state.position = 1400.
    product.clock[0] += 10
    actor.tick()
    pump(lambda: not actor.session.worker.is_alive())
    (checked, proof), = proofs
    assert checked['request_id'] == selected
    assert proof['request_id'] == checked['_continuation_request_id'] == advance
    assert proof['anchor']['media_id'] == 'tmdb:tv:34121:s1:e13'
    assert proof['next']['video_context']['media_id'] == 'tmdb:tv:34121:s0:e1'
    assert proof['next']['video_context']['selected']['torrent_file_id'] == videos[13]['id'] == 42
    assert not rig.cloud.adds and not rig.reports and len(product.state.opened) == 1


@pytest.mark.parametrize('late', ['delete', 'changed_binding', 'wrong_origin', 'withdrawn'])
def test_completed_metadata_never_reopens_a_changed_transfer(rig, late):
    task, source, _, manual = rig.select('dbd', 12)
    rig.drain()
    session = rig.service
    entry, = [row for row in rig.published() if (row['season'], row['episode']) == (1, 13)]
    message = dict(request_id='1' * 32, resource_id=entry['key'], media_id='tmdb:tv:34121:s1:e13',
        version_key=entry['prepared_version_key'], source_info_hash=source, qualification=entry['prepared_qualification'])
    assert session.dispatch('advance', message)['state'] == 'queued'
    rig.until(lambda: session.owner and session.owner[0] == 'intent')
    assert session.future.result(timeout=5)
    if late == 'delete':
        rig.queue.retire_offline(ACCOUNT, DESTINATION, source, True)
    elif late == 'changed_binding':
        rig.db.execute("UPDATE prepared_bindings SET evidence=json_set(evidence,'$.cloud_file_id','other') WHERE resource=?",
                       (entry['key'],))
    elif late == 'wrong_origin':
        rig.db.execute("UPDATE preparation_intents SET state='failed' WHERE id=?", (manual['request_id'],))
    else:
        rig.db.execute("UPDATE tasks SET state='suppressed' WHERE id=?", (task,))
    rig.tick()
    assert session.intake.status(message['request_id'])['state'] == 'failed'
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 3
    assert not rig.cloud.adds
