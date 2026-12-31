"""Kodi action-item contract, not a simulated directory cancellation as success."""
import ast
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from test_library_plugin import plugin
from bobbi_platform.libraries import Registry, Source


def assert_action(row):
    _, item, folder = row
    assert folder is False
    assert item.properties['IsPlayable'] == 'false'
    assert item.lookup is False
    assert item.art['icon'] == 'DefaultFolder.png'
    assert not hasattr(item, 'info')  # Not a zero-byte video or a playable action.


def test_root_management_is_an_action_and_personal_drives_are_browsable(plugin):
    plugin.module.execute(17, {})
    assert_action(plugin.rows[0])
    assert plugin.rows[2][2] is True
    assert plugin.rows[2][1].properties['Bobbi.Library.Open'] == plugin.rows[2][0]
    assert plugin.rows[1][2] is True  # NAS is still a real directory.
    assert plugin.rows[3][2] is True  # Indexed library is still a directory.


def test_personal_cloud_hint_reaches_tv_tiles_without_claiming_provider_playback(plugin):
    from xml.etree import ElementTree as ET
    plugin.module.execute(17, {})
    row = next(item for _, item, _ in plugin.rows if item.properties.get('Bobbi.Library.Kind') == 'native_pan')
    assert row.label2 == row.properties['Bobbi.Library.Location']
    assert 'CD2' in row.label2 and '直连' not in row.label2
    skin = Path(plugin.module.__file__).resolve().parents[1] / 'skin.bobbi.cinema/1080p'
    hints = ET.parse(skin / 'Includes_Home.xml').find("variable[@name='LibraryTileHint']").findall('value')
    location = next(i for i, hint in enumerate(hints) if hint.text == '$VAR[BobbiLibraryLocation]')
    assert 'Bobbi.Library.Kind' not in hints[location].get('condition')
    assert all('直连' not in (hint.text or '') for hint in hints)


@pytest.mark.parametrize('result', [None, True])
def test_native_files_action_returns_without_directory_failure_or_player_control(plugin, monkeypatch, result):
    calls = []
    def choose(dialog):
        calls.append(dialog)
        return result
    monkeypatch.setitem(sys.modules, 'bobbi_platform.pan_ui', SimpleNamespace(choose_files=choose))
    plugin.module.execute(-1, {'action': 'native_files'})
    assert len(calls) == 1
    assert plugin.ended == [] and plugin.rows == [] and plugin.resolved == []
    assert plugin.calls == [] and plugin.closed == 0


def test_manage_action_uses_existing_setup_without_directory_failure(plugin):
    plugin.module.execute(-1, {'action': 'manage'})
    assert plugin.calls == [('builtin', 'RunScript(script.bobbi.setup,libraries)')]
    assert not plugin.ended and not plugin.rows and not plugin.resolved


def test_modal_action_exception_is_not_a_fake_successful_listing(plugin, monkeypatch):
    def failed(dialog):
        raise OSError('synthetic host failure')
    monkeypatch.setitem(sys.modules, 'bobbi_platform.pan_ui', SimpleNamespace(choose_files=failed))
    with pytest.raises(OSError):
        plugin.module.execute(-1, {'action': 'native_files'})
    assert not plugin.ended and not plugin.resolved and not plugin.rows


def test_script_action_entry_reports_error_without_ending_invalid_directory_handle(plugin, monkeypatch):
    def failed(dialog):
        raise OSError('synthetic host failure')
    monkeypatch.setitem(sys.modules, 'bobbi_platform.pan_ui', SimpleNamespace(choose_files=failed))
    monkeypatch.setattr(plugin.module.xbmc, 'log', lambda *args: None, raising=False)
    monkeypatch.setattr(plugin.module.xbmc, 'LOGWARNING', 2, raising=False)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi.library/', '-1', '?action=native_files'])
    parsed = ast.parse(Path(plugin.module.__file__).read_text(encoding='utf-8'))
    entry = parsed.body[-1]
    assert isinstance(entry, ast.If) and '__name__' in ast.unparse(entry.test)
    namespace = dict(plugin.module.__dict__, __name__='__main__')
    exec(compile(ast.Module(body=[entry], type_ignores=[]), plugin.module.__file__, 'exec'), namespace)
    assert len(plugin.calls) == 1 and plugin.calls[0][0] == 'dialog'
    assert not plugin.ended and not plugin.resolved and not plugin.rows


def test_remote_unavailable_directory_finishes_without_tv_confirmation(plugin, monkeypatch):
    monkeypatch.setattr(plugin.module.xbmc, 'log', lambda *args: None, raising=False)
    monkeypatch.setattr(plugin.module.xbmc, 'LOGWARNING', 2, raising=False)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi.library/', '17', '?action=browse&source=' + 'f' * 32])
    parsed = ast.parse(Path(plugin.module.__file__).read_text(encoding='utf-8'))
    namespace = dict(plugin.module.__dict__, __name__='__main__')
    exec(compile(ast.Module(body=[parsed.body[-1]], type_ignores=[]), plugin.module.__file__, 'exec'), namespace)
    assert not plugin.calls and not plugin.resolved and not plugin.rows
    assert plugin.ended == [((17,), {'succeeded': False, 'cacheToDisc': False})]


@pytest.mark.parametrize('provider', ['emby', 'jellyfin', 'plex'])
def test_server_folders_use_the_directory_owner_and_close_the_registry(plugin, monkeypatch, provider):
    source = Source('a' * 32, 'Fixture server', 'media_server', 'http://127.0.0.1:8096',
                    password='fixture-token', metadata=dict(schema=2 if provider == 'plex' else 1, provider=provider,
                        user_id='fixture-user', server_id='fixture-server'))
    store = Registry(plugin.path)
    store.save(source)
    store.close()
    plugin.module.execute(17, {})
    row = next(row for row in plugin.rows if row[1].label == source.name)
    assert row[2] and row[1].properties['Bobbi.Library.Open'] == row[0]
    params = dict(parse_qsl(urlsplit(row[0]).query))
    assert set(params) == {'action', 'source', 'profile', 'revision'}
    assert len(params['revision']) == len(params['profile']) == 64
    assert 'fixture-token' not in row[0] and 'fixture-user' not in row[0]
    calls = []
    def browse(handle, params, store, item, *, binding, previous):
        calls.append((handle, store.get(params['source']), binding.is_current()))
        plugin.module.xbmcplugin.endOfDirectory(handle, succeeded=True, cacheToDisc=False)
    monkeypatch.setitem(sys.modules, 'bobbi_platform.emby_dynamic', SimpleNamespace(execute=browse))
    plugin.ended.clear()
    plugin.rows.clear()
    plugin.module._dispatch(18, dict(params, visit='f'*32))
    assert calls == [(18, source, True)] and plugin.closed == 2
    assert plugin.ended == [((18,), {'succeeded': True, 'cacheToDisc': False})]
    assert not plugin.calls and not plugin.resolved


def test_legacy_plex_binding_still_opens_its_explicit_login_action(plugin, monkeypatch):
    source = Source('a' * 32, 'Legacy Plex', 'media_server', 'http://127.0.0.1:32400',
                    metadata=dict(schema=1, provider='plex', user_id='old', server_id='pms'))
    store = Registry(plugin.path)
    store.save(source)
    store.close()
    plugin.module.execute(17, {'kind': 'media_server'})
    row = next(row for row in plugin.rows if row[1].label == source.name)
    assert_action(row)
    calls = []
    monkeypatch.setitem(sys.modules, 'bobbi_platform.server_ui', SimpleNamespace(
        browse=lambda dialog, chosen: calls.append(chosen)))
    plugin.ended.clear()
    plugin.rows.clear()
    plugin.module.execute(-1, dict(parse_qsl(urlsplit(row[0]).query)))
    assert calls == [source] and plugin.closed == 2
    assert not plugin.ended and not plugin.rows and not plugin.resolved


def test_old_saved_management_folder_still_completes_its_existing_directory_handle(plugin):
    plugin.module.execute(17, {'action': 'manage'})
    assert plugin.ended == [((17,), {'succeeded': False, 'cacheToDisc': False})]
    assert not plugin.resolved


def test_server_directory_never_combines_credentials_and_metadata_of_two_logins(tmp_path, monkeypatch):
    from dataclasses import replace
    from contextlib import closing
    path = tmp_path / 'libraries.sqlite3'
    first = Source('1' * 32, 'Jellyfin', 'media_server', 'http://127.0.0.1:8096', password='temporary',
                   metadata=dict(schema=1, provider='jellyfin', user_id='a', server_id='srv'))
    with closing(Registry(path)) as reader, closing(Registry(path)) as writer:
        reader.db.execute('PRAGMA journal_mode=WAL')
        writer.save(first, activate_server=writer.server_binding('jellyfin')[1])
        before = writer.server_binding('jellyfin')
        changed = replace(first, password='updated')
        original = reader._read
        rotated = False

        def decode(raw):
            nonlocal rotated
            if not rotated:
                rotated = True
                writer.save(changed)
            return original(raw)
        monkeypatch.setattr(reader, '_read', decode)
        assert reader.server_binding('jellyfin') == before
        assert rotated and not reader.db.in_transaction
        assert reader.server_binding('jellyfin') != before
        reader.db.execute('BEGIN IMMEDIATE')
        reader.db.execute("INSERT INTO metadata VALUES('in-progress','1')")
        assert reader.server_directory() == ((changed, True),)
        assert reader.db.in_transaction
        reader.db.rollback()
        assert not writer.db.execute("SELECT * FROM metadata WHERE key='in-progress'").fetchall()


def test_saved_drive_folder_keeps_management_reachable_with_host_offline(plugin):
    plugin.module.execute(17, {'action': 'native_files'})
    assert plugin.ended == [((17,), {'succeeded': True, 'cacheToDisc': False})]
    assert_action(plugin.rows[-1])
    assert not plugin.calls and not plugin.resolved


@pytest.mark.parametrize('provider', ['emby', 'plex', 'jellyfin'])
@pytest.mark.parametrize('star,badge,status', [(False, '', ''), (True, '', ' · 已收藏'), (True, '当前浏览账号', ' · 当前浏览账号')])
def test_server_card_keeps_full_vfs_location_separate_from_short_caption(plugin, provider, star, badge, status):
    source = Source('f'*32, 'TV', 'media_server', 'http://192.0.2.3',
                    password='fixture', metadata={'provider': provider})
    _, card, folder = plugin.module._source_row(source, 'abc', 'scope', favourite=star, badge=badge)
    assert folder and card.properties['Bobbi.Library.Caption'] == provider.capitalize() + status
    assert '在线资料库' in card.properties['Bobbi.Library.Location'] == card.label2
    assert 'fixture' not in card.label2 and '192.0.2.' not in card.label2
