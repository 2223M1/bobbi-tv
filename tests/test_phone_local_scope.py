"""Local review through the TV adapter. Web transfers cannot acquire file authority."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_platform.libraries import Registry, vfs_source
from test_ce2097_phone_management import phone
from bobbi_platform import catalog_ui
from test_local_catalog_source import local, scan


@pytest.fixture
def granted(phone, local, monkeypatch):
    service, source, _, _ = local
    assert scan(local)['state'] == 'completed'
    expected = service.dispatch('catalog_local_scope', dict(source_id=source.id))
    state = SimpleNamespace(module=phone.module, expected=expected, calls=[])
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        phone.module.PhoneManagement(expected, phone.manager.origin, scopes={'catalog_read'})
    def rpc(action, body, **kwargs):
        state.calls.append((action, deepcopy(body)))
        return service.dispatch(action, body)
    monkeypatch.setattr(catalog_ui, 'call', rpc)
    return state


def invoke(grant, action, args):
    return catalog_ui._call(action, grant.expected, **args)


def test_tv_reads_edits_and_recovers_original_review_receipt(granted, local):
    rows = invoke(granted, 'catalog_query', dict(query={'view': 'files'}))['items']
    assert len(rows) == 2
    command = dict(file_id=rows[0]['entity_id'], expected_revision=0, action='ignore', mapping=None)
    assert invoke(granted, 'catalog_preview', dict(commands=[command]))['items'][0]['status'] == 'ready'
    assert invoke(granted, 'catalog_apply', dict(commands=[command], request_id='d'*32))['items'][0]['status'] == 'applied'
    assert invoke(granted, 'catalog_receipt', dict(request_id='d'*32))['status'] == 'found'
    assert all(action.startswith('catalog_local_') for action, _ in granted.calls)


@pytest.mark.parametrize('change', ['removed', 'rebound'])
def test_local_registered_scope_change_revokes_prior_tv_route(granted, local, change):
    service, source, media, _ = local
    registry = Registry(service.root / 'libraries.sqlite3')
    try:
        if change == 'removed':
            registry.remove(source.id)
        else:
            registry.save(vfs_source('New root', (media / 'new-root').as_posix(), source_id=source.id))
    finally:
        registry.close()
    granted.calls.clear()
    with pytest.raises(ValueError):
        invoke(granted, 'catalog_query', {'query': {}})
    assert [name for name, _ in granted.calls] == ['catalog_local_query']
