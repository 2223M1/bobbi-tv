"""Exercise source switching through the public registry and host operations."""
from contextlib import closing, nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bobbi_core.library_contract import LibraryError
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.libraries import Registry, Source
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_service import PanService
from bobbi_platform.playback_accounts import PlaybackAccounts
from bobbi_platform.server_accounts import Accounts


def register(accounts, provider, user):
    return accounts.register(provider, user, 'http://127.0.0.1:8096', 'test-' + user,
                             client_factory=lambda *_: SimpleNamespace(
                                 session=SimpleNamespace(budget=lambda _: nullcontext()),
                                 verify=lambda: ('srv', user)))


@pytest.mark.parametrize('provider,other', [('jellyfin', 'emby'), ('emby', 'jellyfin')])
def test_server_switch_is_per_provider_not_per_credential(tmp_path, provider, other):
    accounts = Accounts(tmp_path)
    first = register(accounts, provider, 'a')
    unchanged = register(accounts, other, 'a')
    second = register(accounts, provider, 'b')
    legacy = AccountManager(tmp_path / 'legacy.json')
    pans = PanService(tmp_path, legacy, servers=accounts)
    active = PlaybackAccounts(legacy, lambda: pans, registry_root=tmp_path)
    try:
        assert not accounts.is_current(first) and accounts.is_current(unchanged)
        assert active.is_current(first)
        assert not active.is_current(dict(first, provider=other))
        with pytest.raises(LibraryError):
            register(accounts, provider, 'a')
        with closing(Registry(accounts.path)) as store:
            before, revision = store.source_snapshot(first['source_id'])
            request = dict(source_id=before.id, generation=revision, expected=second)
            with pytest.raises(PanError):
                pans.dispatch('pan_server_activate', dict(request, generation=first['generation']))
            with pytest.raises(PanError):
                pans.dispatch('pan_server_activate', dict(request, expected=unchanged))
            current = pans.dispatch('pan_server_activate', request)
            assert current['source_id'] == before.id
            assert current['generation'] not in (revision, first['generation'])
            assert store.server_binding(other)[0].id == unchanged['source_id']
            assert active.is_current(second)
            with pytest.raises(PanError):
                pans.dispatch('pan_server_activate', request)
            store.save(replace(before, password='changed'))
            assert not active.is_current(first)
            assert not active.is_current(current)
            store.remove(before.id)
            assert not accounts.snapshot(provider)['authenticated']
            assert accounts.is_current(unchanged)
    finally:
        pans.close()


def test_cancel_before_open_during_another_writer_does_not_revive_the_selection(tmp_path):
    import sqlite3
    accounts = Accounts(tmp_path)
    user = register(accounts, 'jellyfin', 'a')
    with closing(PanService(tmp_path, AccountManager(tmp_path / 'legacy.json'), servers=accounts)) as pans:
        with closing(sqlite3.connect(accounts.path)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            assert pans.close_stream(user, '1'*32) == dict(cancelled=True)
            writer.rollback()
        assert '1'*32 in pans.cancelled_streams
        assert not pans.streams


def test_remove_and_recreate_during_switch_cannot_adopt_replacement(tmp_path):
    accounts = Accounts(tmp_path)
    first = register(accounts, 'jellyfin', 'a')
    second = register(accounts, 'jellyfin', 'b')
    with closing(Registry(accounts.path)) as store:
        original, rev = store.source_snapshot(first['source_id'])

        def race(save):
            store.remove(original.id)
            store.save(original, activate_server=store.server_binding('jellyfin')[1])
            return save()

        with pytest.raises(LibraryError, match='CATALOG_AUTHORITY_CHANGED'):
            accounts.activate_server(original.id, rev, second, publish=race)
        assert not accounts.is_session_current(first)


def test_paired_plex_playback_survives_a_browse_switch_without_trusting_old_settings(tmp_path):
    accounts = Accounts(tmp_path)
    playback = PlaybackAccounts(None, lambda: pytest.fail('paired sessions never need legacy settings'),
                                registry_root=tmp_path)
    a = Source('a' * 32, 'PMS A', 'media_server', 'http://127.0.0.1:32400', password='test-token',
               metadata=dict(schema=2, provider='plex', server_id='machine', user_id='a'))
    b = replace(a, id='b' * 32, name='PMS B', password='different', metadata=dict(a.metadata, user_id='b'))
    with closing(Registry(accounts.path)) as store:
        store.save(a, activate_server=store.server_binding('plex')[1])
        admitted = accounts.snapshot('plex')
        store.save(b, activate_server=store.server_binding('plex')[1])
        assert not accounts.is_current(admitted) and playback.is_current(admitted)
        store.save(replace(a, password='replacement'))
        assert not playback.is_current(admitted)
