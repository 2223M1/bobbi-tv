"""Registered playback through the owner, service, preview and EOF handoff."""
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event, Lock
from time import monotonic
from types import SimpleNamespace

import pytest

from bobbi_core.preparation_host import PreparationHost
from bobbi_core.prepared_transport import verified_playback
from bobbi_platform.host import Host
from test_same_pack_preparation import ACCOUNT, DESTINATION, edition, rig
from test_standard_product import handoff, product


# CE2277 DBD playback, relative (sample time, video time) in ms.
# The box runs at 23.976 fps but exposes the same time on consecutive reads.
STOCK_CLOCK = (
    (0, 0), (102, 0), (197, 201), (293, 201), (394, 401), (495, 401), (611, 602), (726, 602),
    (839, 802), (951, 1002), (1078, 1002), (1190, 1206), (1304, 1206), (1425, 1406), (1540, 1406),
    (1652, 1606), (1774, 1808), (1875, 1808), (1973, 2009), (2096, 2009), (2216, 2209), (2327, 2209),
    (2427, 2409), (2547, 2409), (2665, 2610), (2781, 2811), (2879, 2811),
)


@pytest.mark.parametrize('mounted,pending', [(False, False), (True, False), (False, True)])
def test_original_manual_receipt_and_continuation_use_distinct_qualified_requests(
        rig, product, request, monkeypatch, mounted, pending):
    from lib.services.standard_playback import resolve_selected
    from lib.utils.player import bt_continuity, continuity
    monkeypatch.setattr(continuity, 'specials_visible', lambda: True)

    episode = 1 if pending else 13
    manual, table, videos, rig.catalog = edition('dbd' if pending else 'kamigami', episode)
    if pending:
        from bobbi_core.episode_sequence import build_sequence
        from test_episode_sequence import numbered_edition
        details, _ = numbered_edition()
        rig.catalog.update(episode_sequence=build_sequence(details, {}), episode_sequence_pending=True)
    source, selected = table['hash'], manual['request_id']
    rig.metadata[source] = table
    rig.cloud.add(table)
    session = rig.service
    session.resolve_lane.resolver.provider = rig.cloud
    issued = []

    def address(_, file):
        issued.append(file['file_id'])
        return 'http://127.0.0.1:19798/verified/' + str(len(issued))

    def protected():
        return {r[0] for r in rig.db.execute('SELECT request FROM prepared_playback_protection')}

    session.resolve_lane.resolver.address = None if mounted else address
    # Pump both real owner queues from this thread so the test owns SQLite.
    # Neither the host HTTP server nor a second lease is started.
    service = PreparationHost.__new__(PreparationHost)
    service.stop, service.wake, service.calls, service.lock = Event(), Event(), Queue(), Lock()
    service.accounts, service.lease, service.state = rig.accounts, session.lease, 'RUNNING'
    service.current = lambda: rig.current
    monkeypatch.setattr('bobbi_platform.host.Runtime', lambda *_: SimpleNamespace(close=lambda: None))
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
    entry, = [row for row in rig.published() if (row['season'], row['episode']) == (1, episode)]
    if pending:
        assert 'following' not in entry
    data = dict(request_id=selected, mode='tv', selection_policy='exact', _account=rig.scope,
                title=manual['media']['title'], ids={'tmdb_id': 34121}, tv_data={'season': 1, 'episode': episode},
                prepared_resource_id=entry['key'], prepared_version_key=entry['prepared_version_key'],
                prepared_source_info_hash=source, _continuation_request_id='0' * 32)
    resolved = call(resolve_selected, data, lambda: False, session=client)
    product.state.total = 1500.
    handoff(product, resolved)
    row = actor.session.current
    assert verified_playback(row) and not actor.prepare_worker
    actor.player.onAVStarted()
    started = product.clock[0]
    for elapsed, position in STOCK_CLOCK:
        product.clock[0] = started + elapsed / 1000
        product.state.position = position / 1000
        actor.tick()
        if elapsed <= 1078:  # The 1078 ms reading still repeats the previous position.
            assert not actor.prepare_worker
        elif elapsed == 1190:
            assert actor.prepare_worker
        if actor.prepare_worker and actor.prepare_worker.is_alive():
            pump(lambda: not actor.prepare_worker.is_alive())
    assert actor.prepare_worker
    rig.drain()
    advance = row.preparation.advance_request
    assert advance not in (selected, '0' * 32)
    assert len(session.intake.status(selected)['result']['tasks']) == 1
    assert session.intake.status(advance)['state'] == 'accepted'
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_intents').fetchone()[0] == 2

    proofs = []
    read = bt_continuity._service_proof

    def observe(current, intent, cancelled, session):
        proof = read(current, intent, cancelled, session)
        proofs.append((current, intent, proof))
        return proof

    monkeypatch.setattr(bt_continuity, '_service_proof', observe)
    product.state.position = 1400.
    product.clock[0] += 10
    actor.tick()
    pump(lambda: not actor.session.worker.is_alive())
    actor.tick()
    (checked, intent, proof), = proofs
    assert checked['request_id'] == selected
    assert proof['request_id'] == intent.advance_request == advance
    assert proof['anchor']['media_id'] == f'tmdb:tv:34121:s1:e{episode}'
    following = 'tmdb:tv:34121:s1:e2' if pending else 'tmdb:tv:34121:s0:e1'
    assert proof['next']['video_context']['media_id'] == following
    file_id = videos[episode]['id']
    assert proof['next']['video_context']['selected']['torrent_file_id'] == file_id == (7 if pending else 42)
    assert not rig.cloud.adds and not rig.reports and len(product.state.opened) == 1
    # Automatic preparation is active. A preview still owns no playback lease.
    preview = actor.session.current.next_episode.candidate
    assert row.next_episode.proof.recheck and preview['video_context'] == proof['next']['video_context']
    assert not preview.get('direct_playback_handoff') and not row.next_episode.proof.verified
    assert actor.session.next_summary()['reason_code'] == 'FINAL_CHECK_REQUIRED'
    assert protected() == {selected}
    assert issued == ([] if mounted else [entry['prepared_file_id']])

    product.state.position = 1499.
    product.clock[0] += 99
    actor.tick()
    product.state.playing = False
    actor.player.onPlayBackEnded()
    actor.tick()
    pump(lambda: not actor.session.worker.is_alive())
    product.clock[0] += .3
    actor.tick()
    child = actor.session.current
    assert len(product.state.opened) == 2 and child.state == 'submitted' and verified_playback(child)
    assert child.data['video_context'] == preview['video_context']
    assert child.request_id != preview['request_id'] and protected() == {selected, child.request_id}
    assert issued == ([] if mounted else [entry['prepared_file_id'], source + '-' + str(file_id)])
    product.state.url, product.state.item = product.state.opened[-1]
    product.state.playing, product.state.position = True, .5
    actor.player.onAVStarted()
    actor.tick()
    assert child.state == 'playing' and actor.session.current.next_episode.auto_count == 1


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
