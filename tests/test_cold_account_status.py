"""Real local account status reads must not initialize the shared server registry."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep

import pytest

from bobbi_platform.host import Host
from bobbi_platform.runtime import bind_call
from bobbi_platform.pan_accounts import ALL_NAMES
from bobbi_platform.libraries import Registry
from bobbi_platform.server_accounts import Accounts
from bobbi_platform import pan_ui
from bobbi_platform.pan_service import PanService
from test_server_scope_poll import server_source


@pytest.mark.parametrize('empty_file', [False, True])
def test_parallel_first_status_returns_all_providers_without_writing(tmp_path, empty_file):
    database = tmp_path / 'libraries.sqlite3'
    if empty_file:
        database.touch()
    host = Host(tmp_path)
    host.start()
    try:
        req = bind_call(tmp_path / 'runtime.json')
        start = Barrier(3)
        def status(_):
            start.wait(5)
            return req('pan_status', {}, 5)['providers']
        with ThreadPoolExecutor(3) as workers:
            replies = list(workers.map(status, range(3)))
        assert replies[0] == replies[1] == replies[2]
        assert {r['provider'] for r in replies[0]} == set(ALL_NAMES)
        assert all(r['account']['authenticated'] is False for r in replies[0])
        assert database.exists() == empty_file
        if empty_file:
            assert database.read_bytes() == b''
    finally:
        host.close()


def test_temporarily_missing_observed_registry_does_not_signal_logout(tmp_path):
    accounts = Accounts(tmp_path)
    store = Registry(accounts.path)
    try:
        store.save(server_source())
    finally:
        store.close()
    original = accounts.display_scopes()['emby']
    assert original['authenticated']
    changes = []
    accounts.subscribe(lambda old, new: changes.append((old, new)))
    saved = accounts.path.rename(tmp_path / 'saved.sqlite3')
    with pytest.raises(OSError):
        accounts.display_scopes()
    saved.rename(accounts.path)
    assert accounts.display_scopes()['emby'] == original and not changes


def test_foreground_cloud_list_accepts_a_cold_loopback_reply(tmp_path, monkeypatch):
    original = PanService.status
    def cold(service):
        sleep(1.15)  # The old 1 s UI budget expired before a healthy cold response.
        return original(service)
    monkeypatch.setattr(PanService, 'status', cold)
    host = Host(tmp_path)
    host.start()
    try:
        monkeypatch.setattr(pan_ui, 'call', bind_call(tmp_path / 'runtime.json'))
        rows = pan_ui._status()
        assert len(rows) == 10 and not any(r['account']['authenticated'] for r in rows)
        assert not (tmp_path / 'libraries.sqlite3').exists()
    finally:
        host.close()
