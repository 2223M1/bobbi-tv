"""Real server scopes and SQLite reader locks, without Kodi or remote IO."""
from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

from bobbi_core.library_contract import Source
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_service import PanService
from bobbi_platform.runtime import Runtime, bind_call


@pytest.fixture
def scene(tmp_path):
    source = Source('a' * 32, 'Local fixture', 'media_server', 'http://127.0.0.1:8096',
        password='fixture-only', metadata=dict(schema=1, provider='emby',
            server_id='fixture-server', user_id='fixture-user'))
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        store.save(source)
    pans = PanService(tmp_path, AccountManager(tmp_path / '115-os_linux.json'))
    expected = pans.accounts.snapshot('emby')
    service = CatalogService(tmp_path, pans)
    try:
        yield pans, service, expected, source
    finally:
        service.close()


def test_catalog_read_succeeds_while_another_registry_reader_is_open(scene):
    pans, service, expected, _ = scene
    with closing(sqlite3.connect(pans.servers.path)) as reader:
        reader.execute('BEGIN')
        reader.execute('SELECT record FROM sources').fetchall()
        assert reader.in_transaction
        assert service.dispatch('catalog_sources', dict(expected=expected)) == dict(items=[])
        assert pans.accounts.snapshot('emby') == expected
        assert reader.in_transaction


def test_catalog_read_still_rejects_changed_credentials_before_publishing(scene):
    pans, _, expected, source = scene
    with closing(Registry(pans.servers.path)) as store:
        store.save(replace(source, password='replacement-fixture-only'))
    published = []
    with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
        pans.accounts.run_if_current(expected, lambda: published.append(True))
    assert published == []


def test_read_callback_holds_registry_snapshot_against_credential_commit(scene):
    pans, _, expected, source = scene
    with closing(Registry(pans.servers.path, timeout=0)) as writer:
        def observe():
            with pytest.raises(ValueError, match='STORAGE_UNAVAILABLE'):
                writer.save(replace(source, password='replacement-fixture-only'))
            return 'same-source'
        assert pans.accounts.run_if_current(expected, observe) == 'same-source'
        assert pans.accounts.snapshot('emby') == expected


def test_locked_registry_is_retryable_through_runtime_and_recovers_same_scope(scene, tmp_path):
    pans, _, expected, _ = scene
    runtime = Runtime(lambda _action, _body: pans.accounts.run_if_current(expected, lambda: 'allowed'),
                      tmp_path / 'scope-runtime.json')
    runtime.start()
    try:
        invoke = bind_call(runtime.path)
        with closing(sqlite3.connect(pans.servers.path)) as holder:
            holder.execute('BEGIN EXCLUSIVE')
            with pytest.raises(OSError, match='Local service temporarily unavailable'):
                invoke('pan_status', {})
            holder.rollback()
        assert invoke('pan_status', {}) == 'allowed'
        assert pans.accounts.snapshot('emby') == expected
    finally:
        runtime.close()


def test_network_guard_observes_account_removal_at_commit(scene):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    pans, _, expected, source = scene
    entered = Event()
    def check():
        entered.set()
        return pans._require_operation_current(expected)
    with closing(sqlite3.connect(pans.servers.path)) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute('BEGIN EXCLUSIVE')
        writer.execute('DELETE FROM sources WHERE id=?', (source.id,))
        pending = pool.submit(check)
        assert entered.wait(1)
        try:
            # The worker must not grant the previous identity or give up while an edit commits.
            from concurrent.futures import TimeoutError
            with pytest.raises(TimeoutError):
                pending.result(timeout=.015)
        finally:
            writer.commit()
        with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
            pending.result(timeout=1)


def test_network_guard_stays_unavailable_while_writer_holds_registry(scene):
    pans, _, expected, _ = scene
    with closing(sqlite3.connect(pans.servers.path)) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        with pytest.raises(OSError):
            pans._require_operation_current(expected)
        writer.rollback()
    assert pans._require_operation_current(expected) == expected
