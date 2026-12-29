"""Reopening a retained 115 pack must not restore any old task authority."""
import json

import pytest

from bobbi_core import prepared_index
from bobbi_core.preparation import PreparationQueue
from bobbi_core.preparation_host import _RETIRE_OFFLINE
from bobbi_core.prepared_continuity import episode_step
from bobbi_core.prepared_resolver import PreparedResolver
from test_same_pack_preparation import ACCOUNT, DESTINATION, edition, rig


def retire(rig, mapping):
    task, source, _, body = rig.select()
    if mapping:
        rig.tick()
        assert rig.service.owner[0] == 'worker'
        rig.service.future.result(timeout=5)
        assert rig.queue.status(task)['state'] == 'mapping'
    else:
        rig.drain()
        assert rig.queue.status(task)['state'] == 'ready'
    retained = rig.published()
    rig.service.dispatch(_RETIRE_OFFLINE, (source, False))
    rig.drain()
    rig.restart()
    rig.now += 3600
    rig.playing = False
    rig.drain()
    assert rig.published() == retained and not rig.cloud.adds
    assert rig.service.dispatch('prepare_selected', body)['state'] == 'accepted'
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
    rig.playing = True
    return task, source, retained


def reselect(rig, episode):
    click = dict(edition('kamigami', episode)[0], request_id='e' * 32)
    assert rig.service.dispatch('prepare_selected', click)['state'] == 'queued'
    rig.drain()
    result = rig.service.intake.status(click['request_id'])
    assert result['state'] == 'accepted'
    return result['result']['tasks'][0]['task_id']


@pytest.mark.parametrize('mapping', [True, False])
def test_reselect_distant_episode_then_delete_all_retained_generations(rig, mapping):
    old, source, kept = retire(rig, mapping)
    assert reselect(rig, 8) != old
    assert all(item in rig.published() for item in kept)
    assert any(item['episode'] == 8 for item in rig.published())
    assert not rig.cloud.adds and not rig.reports
    # Keep the old episode unvisited by the new harvest. Its old binding
    # must still be revoked by this second, file-inclusive acknowledgement.
    item = kept[0]
    resolver = PreparedResolver(rig.queue, ACCOUNT, rig.cloud)
    request = dict(request_id='1' * 32, verification_id='2' * 32, account=ACCOUNT, source_info_hash=source,
                   generation=rig.queue.generation(), qualification=item['prepared_qualification'],
                   media_id=item['video_context']['media_id'], resource_id=item['key'])
    pending = resolver.plan(request)
    rig.service.dispatch(_RETIRE_OFFLINE, (source, True))
    assert resolver.finish(pending, True)['state'] == 'unavailable'
    assert rig.queue.generation() == request['generation'] + 1
    rig.restart()
    rig.playing = False
    rig.drain()
    assert not rig.published() and rig.count() == 0 and not rig.cloud.adds
    resolver = PreparedResolver(rig.queue, ACCOUNT, rig.cloud)
    with pytest.raises(ValueError):
        resolver.plan(request)


@pytest.mark.parametrize('mapping', [True, False])
def test_requalifying_same_cloud_file_replaces_one_binding_and_preserves_continuity(rig, mapping):
    old, source, kept = retire(rig, mapping)
    new = reselect(rig, 1)
    assert new != old and not rig.cloud.adds
    anchor, = [item for item in rig.published() if item['key'] == kept[0]['key']]
    assert [r[0] for r in rig.db.execute('SELECT task FROM prepared_bindings WHERE resource=?',
                                        (anchor['key'],))] == [new]
    current = dict(mode='tv', selection_policy='exact', _account=rig.scope, ids=dict(tmdb_id=34121),
                   tv_data=dict(season=1, episode=1), prepared_source_info_hash=source,
                   prepared_version_key=anchor['prepared_version_key'], prepared_resource_id=anchor['key'],
                   video_context=anchor['video_context'])
    index = prepared_index.load(rig.service.snapshot_path, account_current=rig.accounts.is_current)
    step = episode_step(current, index)
    assert step.cloud and step.target == (1, 2)


def test_failed_requalification_keeps_original_file_and_cross_scope_retire_is_ignored(rig):
    task, source, kept = retire(rig, True)
    rig.cloud.blocked.add(kept[0]['prepared_file_id'])
    assert reselect(rig, 1) != task
    for account, destination, digest in [('x', DESTINATION, source), (ACCOUNT, '/115open/other', source),
                                         (ACCOUNT, DESTINATION, 'd' * 40)]:
        rig.queue.retire_offline(account, destination, digest, True)
    assert kept[0] in rig.published()
    assert rig.db.execute('SELECT task FROM prepared_bindings WHERE resource=?', (kept[0]['key'],)).fetchone()[0] == task
    assert not rig.cloud.adds


def test_background_and_unverified_requests_cannot_reopen_a_retained_task(rig):
    task, _, kept = retire(rig, False)
    payload = json.loads(rig.db.execute('SELECT payload FROM preparation_targets WHERE task=? AND media_id=?',
                                       (task, kept[0]['video_context']['media_id'])).fetchone()[0])
    previous = payload.pop('_selection')
    selection = dict(previous, request_id='f' * 32)
    for purpose in ('current', 'next', 'recommendation'):
        with pytest.raises(ValueError):
            rig.queue.request(dict(payload, purpose=purpose), selection)
    with pytest.raises(ValueError):
        rig.queue.request(dict(payload, purpose='manual'))
    with pytest.raises(ValueError):
        rig.queue.request(dict(payload, purpose='manual'), previous)
    with pytest.raises(ValueError):
        rig.queue.request(dict(payload, purpose='manual'), selection, target_rank=1)
    with pytest.raises(ValueError):
        rig.queue.request(dict(payload, purpose='manual'), dict(selection, metadata_sha256='0' * 64))
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
    assert not rig.queue.due() and not rig.cloud.adds and rig.published() == kept


@pytest.mark.parametrize('account,destination', [('other', DESTINATION), (ACCOUNT, '/115open/other')])
def test_retirement_cannot_reach_another_scope_in_the_same_ledger(rig, account, destination):
    _, source, kept = retire(rig, True)
    other = PreparationQueue(rig.queue.ledger, account=account, destination=destination)
    task = other.request(dict(provider='115', account=account, destination=destination, source_info_hash=source,
                              media_id='tmdb:tv:34121:s1:e1', version_key='fixture', bytes_required=1000,
                              purpose='current'))['task_id']
    rig.queue.retire_offline(account, destination, source, True)
    assert other.status(task)['state'] == 'queued'
    assert rig.published() == kept
    rig.service.dispatch(_RETIRE_OFFLINE, (source, True))
    rig.drain()
    assert not rig.published() and other.status(task)['state'] == 'queued'
