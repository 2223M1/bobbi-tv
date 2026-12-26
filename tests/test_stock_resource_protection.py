"""Exercise Kodi item binding, exact prepared leases and a real SQLite ledger."""
from hashlib import sha256
import json
import pytest

from bobbi_core.ledger import Ledger
from bobbi_core.prepared_index import MOUNT_ROOT
from bobbi_core.prepared_protection import PreparedProtection
from test_standard_product import product, selected, handoff


@pytest.fixture(params=['mount', 'loopback'])
def prepared_item(product, request, tmp_path):
    clock = [10.]
    with Ledger(tmp_path / 'resources.sqlite', now=lambda: clock[0]) as ledger:
        file = dict(provider='115', account='fixture', file_id='cloud-file', bytes=1000,
                    cloud_path='/115open/inbox/Series/Series S01E01.mkv', kind='video',
                    media_id='tmdb:tv:1:s1:e1', version_key='b' * 64)
        resource = ledger.register(file, managed=True, identity_verified=True)
        ledger.mark_ready(resource, dict(file_id='cloud-file', bytes=1000, version_key='b'*64,
            source_binding=True, read_bytes=500, probe_sha256='d'*64, duration=1200, video_codec='hevc'))
        data = selected(product)
        address = 'http://127.0.0.1:8181/session-private' if request.param == 'loopback' else None
        data.update(prepared_resource_id=resource, url=address or MOUNT_ROOT + file['cloud_path'])
        guard = PreparedProtection(ledger)
        plan = dict(body=dict(request_id=data['request_id'], source_info_hash='a'*40), file=ledger.get(resource))
        guard.arm(plan, playback_url=address)
        yield data, clock, guard


def snapshot(product):
    return product.actor.dispatch({'operation': 'resource_snapshot'})


def expiry(guard):
    row = guard.ledger.db.execute('SELECT expires FROM leases WHERE purpose="playback"').fetchone()
    return row[0] if row else None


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
