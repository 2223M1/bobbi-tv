"""Personal-catalog edits use the real server authority and SQLite registry."""
from contextlib import nullcontext
from types import SimpleNamespace
import pytest
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_service import PanService
from bobbi_platform.server_accounts import Accounts


def test_server_directory_edit_uses_current_account_and_survives_reopen(tmp_path):
    saved = Accounts(tmp_path)
    def account(label):
        client = lambda key, values: SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext()),
            verify=lambda: ('fixture-server', label))
        return saved.register('emby', label, 'http://127.0.0.1:8096', 'fixture-'+label, client_factory=client)
    a = account('one')
    pans = PanService(tmp_path, AccountManager(tmp_path/'115.json'), servers=saved)
    catalog = CatalogService(tmp_path, pans)
    try:
        def call(op, expected, **kwargs):
            return catalog.dispatch(op, dict(expected=expected, **kwargs))
        sid = call('catalog_add', a, name='Movies', parent='folder:3')['source_id']
        assert [r['id'] for r in call('catalog_sources', a)['items']] == [sid]
        b = account('two')
        assert call('catalog_sources', b)['items'] == []
        with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
            call('catalog_remove', a, source_id=sid)
        with pytest.raises(ValueError, match='CATALOG_ACCOUNT_MISMATCH'):
            call('catalog_remove', b, source_id=sid)
        store = Registry(saved.path)
        try:
            assert store.directory(sid)['account_id'] == a['account_id']
            rev = store.source_snapshot(a['source_id'])[1]
        finally:
            store.close()
        current = saved.activate_emby(a['source_id'], rev, b)
        assert call('catalog_remove', current, source_id=sid) == {'removed': True}
        assert call('catalog_sources', current)['items'] == []
    finally:
        catalog.close()
        pans.close()


def test_directory_helpers_never_commit_on_behalf_of_enclosing_transaction(tmp_path):
    store = Registry(tmp_path/'libraries.sqlite3')
    scope = dict(provider='emby', account_id='emby:'+'1'*64)
    try:
        saved = store.save_directory('kept', scope, 'folder:a')['id']
        with pytest.raises(RuntimeError):
            with store.db:
                store.db.execute('BEGIN IMMEDIATE')
                store.remove_directory(saved)
                store.save_directory('discarded', scope, 'folder:b')
                raise RuntimeError('aborted before outer commit')
        assert [r['id'] for r in store.directories()] == [saved]
    finally:
        store.close()


def test_job_read_during_scan_reservation_rechecks_account_before_delivery(tmp_path, monkeypatch):
    accounts = Accounts(tmp_path)
    def register(name):
        client = lambda *_: SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext()),
                                            verify=lambda: ('test-server', name))
        return accounts.register('emby', name, 'http://127.0.0.1:8096', 'fixture-'+name, client_factory=client)
    a = register('one')
    pans = PanService(tmp_path, AccountManager(tmp_path/'115.json'), servers=accounts)
    catalog = CatalogService(tmp_path, pans)
    writer = Registry(accounts.path)
    try:
        with writer.db:
            writer.db.execute('BEGIN IMMEDIATE')
            assert catalog.dispatch('catalog_jobs', dict(expected=a)) == dict(items=[], next_offset=None)
        query = catalog.index.jobs
        def switch_during_read(expected, **args):
            result = query(expected, **args)
            register('two')
            return result
        monkeypatch.setattr(catalog.index, 'jobs', switch_during_read)
        with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
            catalog.dispatch('catalog_jobs', dict(expected=a))
    finally:
        writer.close()
        catalog.close()
        pans.close()
