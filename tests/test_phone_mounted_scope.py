"""Offline review and receipt isolation use the production TV scope adapter."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_platform import catalog_ui
from bobbi_platform.libraries import Registry, vfs_source
from test_ce2097_phone_management import phone
from test_scan_source_ports import cd2, scan, movie


@pytest.fixture
def mounted(phone, cd2, monkeypatch):
    service, source, _, _ = cd2
    scan(cd2)
    expected = service.dispatch('catalog_mount_scope', dict(source_id=source.id))
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        phone.module.PhoneManagement(expected, phone.manager.origin, scopes={'catalog_read'})
    state = SimpleNamespace(expected=expected, calls=[])
    def rpc(action, body, **kwargs):
        state.calls.append((action, deepcopy(body)))
        return service.dispatch(action, body)
    monkeypatch.setattr(catalog_ui, 'call', rpc)
    return state


def invoke(state, action, args):
    return catalog_ui._call(action, state.expected, **args)


def test_tv_mounted_adapter_queries_edits_and_reads_same_receipt_while_offline(mounted, cd2):
    service, source, _, mounts = cd2
    file_id = movie(cd2)['entity_id']
    mounts.clear()
    result = invoke(mounted, 'catalog_query', dict(query={}, limit=32))
    assert result['items'] and all(row['availability'] == 'source_unavailable' for row in result['items'])
    item = invoke(mounted, 'catalog_item', dict(file_id=file_id))
    assert item['file']['id'] == file_id and 'file_ref' not in item
    command = dict(file_id=file_id, expected_revision=item['revision'], action='confirm',
        mapping=dict(kind='movie', title='Reviewed movie', tmdb_id=123, season=None, episode=None, version=None))
    assert invoke(mounted, 'catalog_preview', dict(commands=[command]))['items'][0]['status'] == 'ready'
    assert invoke(mounted, 'catalog_apply', dict(commands=[command], request_id='d'*32))['items'][0]['status'] == 'applied'
    receipt = invoke(mounted, 'catalog_receipt', dict(request_id='d'*32))
    assert receipt['status'] == 'found' and receipt['items'][0]['status'] == 'applied'
    assert invoke(mounted, 'catalog_item', dict(file_id=file_id))['mapping']['title'] == 'Reviewed movie'
    for action, body in mounted.calls:
        assert action != 'pan_status' and 'expected' not in body
        if action != 'catalog_mount_scope':
            assert body['source_id'] == source.id and body['namespace'] == mounted.expected['namespace']


def test_mounted_file_and_receipt_ids_from_another_registered_source_do_not_grant_access(mounted, cd2):
    service, _, media, _ = cd2
    foreign_root = media / 'Other source'
    foreign_root.mkdir()
    (foreign_root / 'Private.mkv').write_bytes(b'synthetic fixture')
    foreign = vfs_source('Other source', foreign_root.as_posix())
    registry = Registry(service.root / 'libraries.sqlite3')
    registry.save(foreign)
    registry.close()
    service.dispatch('catalog_mount_scan', dict(source_id=foreign.id))
    service.worker.join(5)
    assert not service.worker.is_alive()
    scope = service.dispatch('catalog_mount_scope', dict(source_id=foreign.id))
    row = service.dispatch('catalog_mount_query', dict(source_id=foreign.id, query={'view': 'files'}))['items'][0]
    command = dict(file_id=row['entity_id'], expected_revision=0, action='ignore', mapping=None)
    with pytest.raises(ValueError, match='CATALOG_FILE_NOT_FOUND'):
        invoke(mounted, 'catalog_item', dict(file_id=row['entity_id']))
    assert invoke(mounted, 'catalog_preview', dict(commands=[command]))['items'][0]['status'] == 'failed'
    result = invoke(mounted, 'catalog_apply', dict(commands=[command], request_id='e'*32))
    assert result['items'][0]['status'] == 'failed'
    assert service.index.item(scope, row['entity_id'])['revision'] == 0
    service.dispatch('catalog_mount_apply', dict(source_id=foreign.id, namespace=scope['namespace'],
        request_id='f'*32, commands=[command]))
    assert invoke(mounted, 'catalog_receipt', dict(request_id='f'*32)) == dict(status='missing', items=[])


@pytest.mark.parametrize('change', ['removed', 'rebound'])
def test_registered_scope_change_revokes_old_mounted_route(mounted, cd2, change):
    service, source, media, _ = cd2
    registry = Registry(service.root / 'libraries.sqlite3')
    try:
        if change == 'removed':
            registry.remove(source.id)
        else:
            registry.save(vfs_source('New root', (media / 'new-root').as_posix(), source_id=source.id))
    finally:
        registry.close()
    mounted.calls.clear()
    with pytest.raises(ValueError):
        invoke(mounted, 'catalog_query', {'query': {}})
    assert [action for action, _ in mounted.calls] == ['catalog_mount_query']


def test_tv_review_scope_adapter_keeps_namespace_on_every_call(monkeypatch):
    from bobbi_platform import catalog_ui
    expected = dict(reference_kind='mounted_path', source_id='a'*32, namespace='b'*64, generation='')
    calls = []
    monkeypatch.setattr(catalog_ui, 'call', lambda action,body,**kw:calls.append((action,body)))
    catalog_ui._call('catalog_preview', expected, commands=[])
    catalog_ui._call('catalog_jobs', expected, offset=0, limit=5)
    assert [action for action,_ in calls] == ['catalog_mount_preview', 'catalog_mount_jobs']
    assert all(body['source_id'] == expected['source_id'] and body['namespace'] == expected['namespace']
               and 'expected' not in body for _,body in calls)
