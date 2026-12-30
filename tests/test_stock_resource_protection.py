"""Exercise Kodi item binding, exact prepared leases and a real SQLite ledger."""
from hashlib import sha256
import json
import pytest

from bobbi_core.ledger import Ledger
from bobbi_core.prepared_index import MOUNT_ROOT
from bobbi_core.prepared_protection import PreparedProtection
from test_standard_product import product, selected, handoff


def ready_file(ledger, episode):
    file = dict(provider='115', account='fixture', file_id=f'cloud-file-{episode}', bytes=1000,
                cloud_path=f'/115open/inbox/Series/Series S01E{episode:02d}.mkv', kind='video',
                media_id=f'tmdb:tv:1:s1:e{episode}', version_key='b' * 64)
    resource = ledger.register(file, managed=True, identity_verified=True)
    ledger.mark_ready(resource, dict(file_id=file['file_id'], bytes=1000, version_key='b'*64,
        source_binding=True, read_bytes=500, probe_sha256='d'*64, duration=1200, video_codec='hevc'))
    return resource, MOUNT_ROOT + file['cloud_path']


@pytest.fixture(params=['mount', 'loopback'])
def prepared_item(product, request, tmp_path):
    clock = [10.]
    with Ledger(tmp_path / 'resources.sqlite', now=lambda: clock[0]) as ledger:
        resource, mounted = ready_file(ledger, 1)
        data = selected(product)
        address = 'http://127.0.0.1:8181/session-private' if request.param == 'loopback' else None
        data.update(prepared_resource_id=resource, url=address or mounted)
        guard = PreparedProtection(ledger)
        plan = dict(body=dict(request_id=data['request_id'], source_info_hash='a'*40), file=ledger.get(resource))
        guard.arm(plan, playback_url=address)
        yield data, clock, guard


def snapshot(product):
    return product.actor.dispatch({'operation': 'resource_snapshot'})


def expiry(guard):
    row = guard.ledger.db.execute('SELECT expires FROM leases WHERE purpose="playback"').fetchone()
    return row[0] if row else None


def replay(guard, data, n):
    request = f'{n:032x}'
    resource = data['prepared_resource_id']
    plan = dict(body=dict(request_id=request, source_info_hash='a' * 40), file=guard.ledger.get(resource))
    url = data['url'] + '-' + request if data['url'].startswith('http:') else None
    guard.arm(plan, playback_url=url)
    return dict(state='playing', request_id=request, resource_id=resource,
                url_sha256=sha256((url or data['url']).encode()).hexdigest())


def protected(guard):
    db = guard.ledger.db
    requests = {r[0] for r in db.execute('SELECT request FROM prepared_playback_protection')}
    leases = {r[0] for r in db.execute("SELECT owner FROM leases WHERE purpose='playback'")}
    assert {guard.owner(request) for request in requests} == leases
    return requests


def test_replays_replace_only_observed_requests_for_the_same_file(product, prepared_item):
    data, clock, guard = prepared_item
    handoff(product, data)
    seen = snapshot(product)
    assert guard.observe(seen)
    pending = replay(guard, data, 0)
    guard.observe(dict(pending, url_sha256='wrong'))
    guard.observe(pending, age=11)
    for n in range(1, 37):
        clock[0] += 2
        current = replay(guard, data, n)
        guard.observe(dict(current, url_sha256='wrong'))
        guard.observe(current, age=11)
        guard.observe({'state': 'idle'})
        assert protected(guard) == {seen['request_id'], pending['request_id'], current['request_id']}
        assert guard.observe(current)
        assert protected(guard) == {pending['request_id'], current['request_id']}
        assert guard.ledger.get(current['resource_id'])['active_lease']
        changes = guard.ledger.db.total_changes
        assert replay(guard, data, n) == current
        assert guard.observe(current)
        assert guard.ledger.db.total_changes == changes
        seen = current
    clock[0] = 101
    guard.observe({'state': 'idle'})
    assert protected(guard) == {seen['request_id']}
    assert expiry(guard) == 172


def test_reopened_ledger_needs_a_new_match_and_keeps_other_files_protected(product, prepared_item):
    data, clock, guard = prepared_item
    handoff(product, data)
    assert guard.observe(snapshot(product))
    clock[0] += 2
    resource, url = ready_file(guard.ledger, 2)
    other = replay(guard, dict(prepared_resource_id=resource, url=url), 2)
    with Ledger(guard.ledger.path, now=lambda: clock[0]) as ledger:
        reopened = PreparedProtection(ledger)
        assert ledger.playback_observation()['known'] is False
        assert reopened.observe(other)
        assert protected(reopened) == {data['request_id'], other['request_id']}
        assert ledger.get(data['prepared_resource_id'])['active_lease']
        assert ledger.get(resource)['active_lease']


def test_older_observation_cannot_shorten_protection_or_evict_pending_at_capacity(product, prepared_item):
    data, clock, guard = prepared_item
    handoff(product, data)
    pending = [replay(guard, data, n) for n in range(30)]
    clock[0] += 5
    newer = replay(guard, data, 30)
    with pytest.raises(ValueError, match='capacity reached'):
        replay(guard, data, 31)
    assert guard.observe(newer)
    assert guard.observe(snapshot(product))
    with pytest.raises(ValueError, match='capacity reached'):
        replay(guard, data, 31)
    assert protected(guard) == {data['request_id'], newer['request_id'], *(p['request_id'] for p in pending)}


def test_stock_snapshot_renews_only_the_observed_prepared_resource(product, prepared_item):
    data, clock, guard = prepared_item
    assert snapshot(product) == {'state': 'idle'}
    guard.observe(snapshot(product))
    assert expiry(guard) == 100
    handoff(product, data)
    clock[0] += 40
    seen = snapshot(product)
    assert seen == dict(state='playing', request_id=data['request_id'], resource_id=data['prepared_resource_id'],
                        url_sha256=sha256(data['url'].encode()).hexdigest())
    guard.observe(seen)
    assert guard.ledger.playback_observation() == dict(known=True, at=50)
    assert expiry(guard) == 140
    saved = guard.ledger.db.execute('SELECT payload FROM prepared_playback_protection').fetchone()[0]
    assert 'session-private' not in saved and data['url'] not in str(seen)
    assert json.loads(saved)['url_sha256'] == seen['url_sha256']
    clock[0] = 155
    guard.observe(dict(state='idle'))
    assert expiry(guard) is None


@pytest.mark.parametrize('field', ['request_id', 'url_sha256', 'resource_id', 'age', 'unknown'])
def test_unconfirmed_snapshot_can_neither_refresh_nor_unlock_recycling(product, prepared_item, field):
    data, clock, guard = prepared_item
    handoff(product, data)
    view = snapshot(product)
    clock[0] = 155
    guard.observe(None if field == 'unknown' else view if field == 'age' else dict(view, **{field: 'mismatch'}),
                  age=11 if field == 'age' else 0)
    assert expiry(guard) == 100
    assert not guard.ledger.playback_observation()['known']


@pytest.mark.parametrize('change', ['url', 'request', 'generation', 'loading', 'account'])
def test_takeover_does_not_authorize_cleanup_or_claim_another_item(product, prepared_item, change):
    data, _, guard = prepared_item
    item = handoff(product, data)
    if change == 'url':
        product.state.url += 'new'
    elif change == 'request':
        item.setProperty('bobbi.standard.request', 'b' * 32)
    elif change == 'generation':
        product.actor.bound_epoch += 1
    elif change == 'account':
        product.account['epoch'] += 1
    else:
        product.state.playing = False
    assert snapshot(product) == {'state': 'unknown'}
    with pytest.raises(ValueError):
        product.actor.dispatch(dict(operation='resource_snapshot', url=data['url']))
    assert expiry(guard) == 100
