"""Picker-owned reads against the real account, preparation and admission boundaries."""
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

import pytest

from bobbi_core.magnet_file import resolve_file
from bobbi_core.preparation_host import ScopedProvider
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_http import OFFLINE_115
from test_cold_magnet_115 import TOTAL, card, choose, cold
from test_pan_115_personal import drive
from test_portable_picker import picker
from test_selected_115_preparation import ACCOUNT, DEST, HASH, RID, scene


def _start(scene):
    scene.select()
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=scene.player.session.current.generation, release_bytes=0)
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    return intent


def _tick(scene):
    magnet = scene.service.magnet
    action = magnet.take()
    assert action
    magnet.complete(action, magnet.perform(action))


@pytest.mark.parametrize('case', ['success', 'partial', 'stale', 'quota', 'wrong_page', 'bad_code', 'invalid_id', 'busy'])
def test_native_tasks_are_one_bounded_private_page(drive, case):
    row = dict(info_hash=HASH.upper(), file_id='123', wp_path_id=456, status=2,
               url='private:fixture', pick_code='hidden', name='secret')
    reply = dict(count=2, page=1, page_size=1000, tasks=[row, dict(row, info_hash='not-bt')], state=True)
    if case == 'partial':
        reply.update(count=3)
    if case == 'quota':
        reply.update(count=1001)
    if case == 'wrong_page':
        reply.update(page=2)
    if case == 'bad_code':
        reply.update(errcode=5)
    if case == 'invalid_id':
        row.update(file_id=True)
    if case == 'busy':
        row.update(status=1, display_percent=24.5)
    scope = drive.legacy.snapshot()
    def read(url, query):
        assert url == OFFLINE_115 and query == dict(ac='task_lists', page=1, page_size=1000)
        drive.wire.operation.consume_request()
        if case == 'stale':
            drive.legacy.logout(scope)
        return reply
    drive.wire.request = read
    if case == 'success':
        assert drive.pans.magnet_tasks(scope) == [dict(status=2, info_hash=HASH, file_id='123', parent_id='456')]
    elif case == 'invalid_id':
        assert drive.pans.magnet_tasks(scope) == [dict(status=None, info_hash=HASH)]
    elif case == 'busy':
        assert drive.pans.magnet_tasks(scope) == [dict(status=1, info_hash=HASH, progress_percent=24.5)]
    else:
        with pytest.raises(PanError):
            drive.pans.magnet_tasks(scope)
    assert not drive.pans.offline_tickets


@pytest.mark.parametrize('status', [None, 0, 1, 3])
def test_account_task_blocks_an_add_even_when_the_configured_folder_has_no_match(scene, cold, picker, status):
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                            selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    cold.jobs.clear()
    cold.provider.magnet_tasks = lambda: [dict(info_hash=HASH, status=status)]
    cold.provider.space = lambda _: pytest.fail('known task must not approach submission')
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    _tick(scene)
    assert scene.client.magnet(intent, status=True)['state'] == ('pending' if status in (0, 1) else 'unavailable')
    assert not cold.sent and not scene.service.worker.followup


def test_prefetch_joins_independent_io_without_grant_and_consumes_only_a_live_match(scene, cold):
    native, catalog = Event(), Event()
    calls = []
    def tasks():
        calls.append('native')
        native.set()
        assert catalog.wait(2)
        return deepcopy(cold.jobs)
    cold.provider.magnet_tasks = tasks
    cold.provider.offline_tasks = lambda *_: pytest.fail('CD2 full list on a native hit')
    def warm(media):
        assert media == scene.intent['media']
        catalog.set()
        assert native.wait(2)
    scene.service.catalog.prefetch = warm
    for first in (True, False):
        response = scene.client.call('magnet_prefetch', dict(media=scene.intent['media']))
        assert response['state'] == 'accepted' and HASH not in str(response)
        assert response['queued'] is first
    _tick(scene)
    magnet = scene.service.magnet
    assert calls == ['native'] and magnet.take() is None and not magnet.intent and not magnet._grant
    assert not cold.sent and not scene.service.queue.due()
    intent = _start(scene)
    _tick(scene)
    assert calls == ['native', 'native'] and not cold.sent
    assert scene.client.magnet(intent, status=True)['state'] == 'ready'
    assert not magnet._snapshot and not scene.service.queue.due()


@pytest.mark.parametrize('case', ['retired', 'expired', 'other_episode', 'other_hash', 'no_hit', 'duplicate'])
def test_preview_is_never_a_negative_or_retargetable_receipt(scene, cold, case):
    preview = dict(scene.intent['media'])
    if case == 'other_episode':
        preview['episode'] += 1
    rows = [dict(cold.ready, info_hash='d' * 40)] if case == 'other_hash' else deepcopy(cold.jobs)
    if case == 'no_hit':
        rows.clear()
    if case == 'duplicate':
        rows.append(dict(cold.ready, status=1))
    cold.provider.magnet_tasks = lambda: rows
    scene.client.call('magnet_prefetch', dict(media=preview))
    _tick(scene)
    magnet = scene.service.magnet
    if case == 'retired':
        magnet.retire(HASH)
    if case == 'expired':
        cold.clock.now += 31
    _start(scene)
    assert magnet.take()[2] is None
    assert not cold.sent


@pytest.mark.parametrize('case', ['unauthorized', 'timeout', 'busy', 'absent', 'duplicate', 'changed', 'removed'])
def test_native_task_lookup_uses_the_existing_lease_and_never_creates_a_write(scene, cold, case):
    native, listed = [], []
    def read(scope):
        assert scope == scene.scope
        native.append(True)
        if case == 'unauthorized':
            raise PanError('PAN_115_OFFLINE_UNAUTHORIZED')
        if case == 'timeout':
            raise TimeoutError()
        if case == 'busy':
            raise PanError('PAN_OPERATION_BUSY')
        if case == 'duplicate':
            return [dict(cold.ready), dict(cold.ready, status=None)]
        if case == 'absent':
            return []
        return deepcopy(cold.jobs)
    cold.provider.provider_identity = lambda: dict(account_id=scene.scope['account_id'], legacy_scope=ACCOUNT)
    cold.provider.offline_tasks = lambda path: listed.append(path) or deepcopy(cold.jobs)
    scene.service.worker.provider = ScopedProvider(cold.provider, scene.service.lease, ACCOUNT, read)
    intent = _start(scene)
    _tick(scene)
    receipt = lambda: scene.client.magnet(intent, status=True)
    if case in ('duplicate', 'unauthorized'):
        assert receipt()['state'] == ('unavailable' if case == 'duplicate' else 'login_required')
        assert len(native) == 1 and not listed
    elif case in ('changed', 'removed'):
        cold.jobs[:] = [dict(cold.ready, file_id='changed')] if case == 'changed' else []
        with pytest.raises(ValueError, match='MAGNET_TASK_CHANGED'):
            _tick(scene)
    else:
        assert listed == [DEST]
        _tick(scene)
        assert receipt()['state'] == 'ready'
    assert not cold.sent


@pytest.mark.parametrize('case', ['unchanged', 'competing', 'bad_branch', 'replaced'])
def test_secondary_directories_are_visited_once_and_still_veto_playback(scene, cold, case):
    root, reads = DEST + '/Series', []
    item = cold.files[0]
    for n in range(5):
        name = 'extra-' + str(n)
        path = root + '/' + name
        cold.files.append(dict(directory=True, path=path, file_id=name, name=name))
        cold.folders[path] = []
    def inspect(*_):
        if case == 'competing':
            cold.folders[path].append(dict(item, path=path + '/' + item['name'], file_id='copy'))
        if case == 'bad_branch':
            cold.folders[path].append(dict(item, path=path + '/' + item['name'], forbidden=True))
        if case == 'replaced':
            cold.files[0]['file_id'] = 'other'
        return True
    cold.qualifier.inspect_video = inspect
    cold.provider.identified_files = lambda parent: reads.append(parent) or deepcopy(cold.folders[parent])
    media = scene.intent['media']
    def resolve():
        return resolve_file(cold.provider, DEST, cold.ready, media, scene.service.catalog.lookup(media),
                            cold.qualifier, lambda: False)
    if case == 'unchanged':
        assert resolve()['filename'] == item['name']
        assert reads.count(root) == 2
        assert all(reads.count(root + '/extra-' + str(n)) == 1 for n in range(5))
    else:
        with pytest.raises(ValueError):
            resolve()


@pytest.mark.parametrize('case', ['ready', 'changed_task', 'changed_file', 'cancelled'])
def test_directory_and_task_recheck_overlap_but_neither_alone_authorizes_delivery(scene, cold, case):
    probed, reading, listing, closed, stop = [Event() for _ in range(5)]
    def tasks():
        assert probed.is_set()
        reading.set()
        assert listing.wait(2)
        return [dict(cold.ready, parent_id='changed')] if case == 'changed_task' else cold.jobs
    def files(parent):
        if probed.is_set():
            listing.set()
            assert reading.wait(2)
            if case == 'changed_file':
                cold.files[0]['file_id'] = 'other'
            if case == 'cancelled':
                stop.set()
        return deepcopy(cold.folders[parent])
    cold.provider.identified_files = files
    cold.provider.magnet_peer = lambda: SimpleNamespace(magnet_tasks=tasks, session=SimpleNamespace(close=closed.set))
    cold.qualifier.inspect_video = lambda *_: probed.set() or True
    media = scene.intent['media']
    def resolve():
        return resolve_file(cold.provider, DEST, cold.ready, media, scene.service.catalog.lookup(media),
                            cold.qualifier, stop.is_set)
    if case == 'ready':
        assert resolve()['filename'] == cold.files[0]['name']
    else:
        with pytest.raises(ValueError):
            resolve()
    assert closed.is_set()
