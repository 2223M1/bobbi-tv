"""Only a qualified per-file service binding can project a continuation window."""
import json

import pytest

from bobbi_core.prepared_index import document, load, publish
from test_cinema_prepared_index_resolve import prepared


@pytest.mark.parametrize('order', [[], [[1, 2]], [[1, 2], [2, 1]], [[0, 1], [0, 2]]])
def test_qualified_episode_order_roundtrips_without_exporting_service_work(prepared, order):
    q, _, folder = prepared
    old = document(q, 'account')['titles'][0]['sources'][0]
    assert 'following' not in old
    request = json.loads(q.db.execute('SELECT payload FROM preparation_targets').fetchone()[0])
    selected = request.pop('_selection')
    selected['work_identity'].update(id=1, kind='tv', following=order, release_number=9, sequence_sha256='b' * 64)
    q.request(request, selected)
    path = folder / 'qualified.json'
    publish(q, path, 'account')
    projected = load(path)['titles'][0]['sources'][0]
    assert projected['following'] == order and projected['video_context'] == old['video_context']
    assert projected['prepared_qualification'] != old['prepared_qualification']
    assert not {'work_identity', 'release_number', 'sequence_sha256', '_selection'} & set(projected)


@pytest.mark.parametrize('damage', ['missing_token', 'missing_video', 'gap', 'boolean', 'excess', 'null'])
def test_invalid_snapshot_order_never_reenables_legacy_arithmetic(prepared, damage):
    q, _, folder = prepared
    value = document(q, 'account')
    entry = value['titles'][0]['sources'][0]
    entry['following'] = {'gap': [[1, 3]], 'boolean': [[False, 1]], 'null': None,
                          'excess': [[1, 2], [1, 3], [1, 4]]}.get(damage, [[2, 1]])
    if damage == 'missing_token':
        entry.pop('prepared_qualification')
    elif damage == 'missing_video':
        entry.pop('video_context')
    path = folder / 'bad-order.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    with pytest.raises(ValueError):
        load(path)


def test_work_order_cannot_transfer_to_another_show(prepared):
    q, _, _ = prepared
    payload = json.loads(q.db.execute('SELECT payload FROM preparation_targets').fetchone()[0])
    payload['_selection']['work_identity'].update(id=2, kind='tv', following=[[2, 1]])
    q.db.execute('UPDATE preparation_targets SET payload=?', (json.dumps(payload),))
    with pytest.raises(ValueError):
        document(q, 'account')
