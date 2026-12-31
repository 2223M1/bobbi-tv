"""Generated HTTP requests and stock script handoff. Android import is a separate check."""
import importlib.util
import json
import re
import sys
from types import SimpleNamespace
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import pytest

from device_rig import device

ROOT = Path(__file__).resolve().parents[1]


def test_offline_package_is_reproducible_scoped_and_contains_the_tv_commands(tmp_path):
    spec = importlib.util.spec_from_file_location('shortcuts', ROOT / 'tools/build_yatse_shortcuts.py')
    shortcuts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shortcuts)
    left, right = tmp_path / 'one.zip', tmp_path / 'two.zip'
    shortcuts.build(left)
    shortcuts.build(right)
    assert left.read_bytes() == right.read_bytes()
    with pytest.raises(FileExistsError):
        shortcuts.build(left)
    with ZipFile(left) as archive:
        assert archive.testzip() is None
        instructions = archive.read('使用说明.txt').decode('utf8')
        files = [n for n in archive.namelist() if n.endswith('.yac')]
        requests = [json.loads(line) for line in archive.read('kodi-http.jsonl').splitlines()]
        assert len(files) == len(requests) == 24 == len(shortcuts.COMMANDS) + 4
        assert all('/' not in n and '\\' not in n for n in files)
        ids, actions = set(), []
        for index, name in enumerate(files, 1):
            item = json.loads(archive.read(name))
            assert item['source'] == 'Yatse' and item['version'] == '5'
            row = item['data']
            assert row['type'] == 4 and row['source'] == 'xbmcleia'
            assert row['display_order'] == index
            assert all(row[k] == '' for k in ('host_unique_Id', 'remote_button', 'param3', 'param4', 'param5'))
            method, params = row['param1'], json.loads(row['param2'])
            assert requests[index-1] == dict(id=index, jsonrpc='2.0', method=method, params=params)
            assert method in instructions and row['param2'] in instructions
            assert not re.search(r'114[45]|111[56]|https?://|[Pp]assword|[Tt]oken', row['param2'])
            if method == 'GUI.ActivateWindow':
                assert params['window'] in ('videobookmarks', 'playerprocessinfo', 'shutdownmenu', 'videos', 'videoosd')
            elif method == 'Addons.ExecuteAddon':
                assert params['addonid'] in ('script.bobbi.setup', 'script.bobbi.opensubtitles')
            elif method == 'Input.ExecuteAction':
                assert params in (dict(action='subtitledelay'), dict(action='audiodelay'))
            else:
                assert method in ('Input.Up', 'Input.Down', 'Input.Left', 'Input.Right') and params == {}
            actions.append((method, row['param2']))
            ids.add(UUID(row['unique_Id']))
        assert len(ids) == len(files) == len(set(actions))
        assert [method for method, _ in actions[-4:]] == ['Input.Up', 'Input.Down', 'Input.Left', 'Input.Right']
        assert all(builtin in instructions for _, _, _, builtin in shortcuts.COMMANDS)


@pytest.mark.parametrize('key,panel,stock', [
    ('audio', 1145, 'OSDAudioSettings'), ('subtitles', 1144, 'OSDSubtitleSettings'),
    ('vs10', 1116, 'OSDVideoSettings'), ('speed', 1115, 'OSDVideoSettings')])
def test_only_local_playback_resolves_the_current_skins_window(device, key, panel, stock):
    device.run('remote', key)
    assert not device.commands
    device.playing = True
    for skin in ('skin.bobbi.cinema', 'skin.estuary', 'skin.bobbi.cinema'):
        device.skin = skin
        device.run('remote', key)
    assert device.commands == [f'ActivateWindow({n})' for n in (panel, stock, panel)]
    assert not device.writes and not device.settings_written


def test_script_never_executes_a_supplied_path_or_arbitrary_command(device):
    for args in ((), ('speed', 'extra'), ('remote', 'paste'), ('Shutdown()',), ('power_action',),
                 ('works,Shutdown()',), ('plugin://plugin.video.bobbi/',)):
        device.run('remote', *args)
    assert not device.commands and not device.dialog.events
    for key in ('search', 'paste', 'review'):
        device.run('remote', key)
    assert len(device.commands) == 3
    assert all(call.startswith('RunPlugin(plugin://plugin.video.bobbi/?') for call in device.commands)
    device.aborted = True
    device.run('remote', 'search')
    assert len(device.commands) == 3


@pytest.fixture
def remote(monkeypatch):
    path = ROOT/'addons/plugin.video.bobbi/lib/router.py'
    spec = importlib.util.spec_from_file_location('remote_router', path)
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    state = SimpleNamespace(commands=[],ended=[],screen=10000,abort=False)
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(
        Monitor=lambda:SimpleNamespace(abortRequested=lambda:state.abort),
        executebuiltin=state.commands.append))
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(getCurrentWindowId=lambda:state.screen))
    monkeypatch.setitem(sys.modules,'xbmcplugin',SimpleNamespace(
        endOfDirectory=lambda h,**kwargs:state.ended.append((h,kwargs))))
    def invoke(query, handle=-1):
        monkeypatch.setattr(sys,'argv',['plugin://plugin.video.bobbi/',str(handle),'?action=bobbi_remote_page&'+query])
        return router.addon_router(prepare_catalog=lambda:pytest.fail('Never load user views to decide a shortcut'))
    state.open=invoke
    return state


@pytest.mark.parametrize('section,page',[('works','personal_catalog&wall=1'),('watch','continue_watching_menu')])
def test_remote_pages_always_target_the_exact_top_level_and_keep_back(remote, section, page):
    from bobbi_platform.remote_setup import SHORTCUTS
    commands = {c for _,_,c in SHORTCUTS}
    assert 'ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)' in commands
    assert f'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section={section})' in commands
    target = re.escape('plugin://plugin.video.bobbi/?action='+page+'&visit=') + '[a-f0-9]{32}'
    for _ in range(2):
        assert remote.open('section='+section)
        assert re.fullmatch(r'ActivateWindow\(Videos,"'+target+r'",return\)',remote.commands[-1])
    assert remote.commands[0] != remote.commands[1]
    remote.screen=10025
    assert remote.open('section='+section)
    assert re.fullmatch(r'Container.Update\("'+target+r'"\)',remote.commands[-1])
    assert not remote.ended


def test_only_fixed_actions_from_an_active_remote_request_can_open_a_page(remote):
    for value in ('','section=play','section=works&url=path','section=watch&visit=0',
                  'section=works%29%2CShutdown%28%29'):
        assert not remote.open(value)
    assert not remote.open('section=works',handle=34)
    assert remote.ended==[(34,dict(succeeded=False,cacheToDisc=False))]
    remote.abort=True
    assert not remote.open('section=watch')
    assert remote.commands==[]


@pytest.mark.parametrize('stop', ['ok', 'changed', 'aborted', 'switched_on_submit'])
def test_files_get_directory_root_is_a_single_uncached_profile_bound_batch(tmp_path, monkeypatch, stop):
    from fake_kodi_host import FakeKodiHost
    folder = ROOT / 'addons/plugin.video.bobbi'
    monkeypatch.syspath_prepend(str(folder))
    from lib.router import addon_router, ROUTE_BY_ACTION

    state = FakeKodiHost(profile=tmp_path / 'a', master=tmp_path / 'a')
    batches, ends, categories, kinds = [], [], [], []

    class Config:
        def getAddonInfo(self, key):
            assert key == 'path'
            return str(folder)

        def getSetting(self, key):
            assert key.endswith('_enabled')
            if stop == 'changed':
                state.profile = tmp_path / 'b'
            return 'true' if key == 'jackgram_enabled' else 'false'

        def getLocalizedString(self, key):
            return 'label_' + str(key)

    def publish(handle, rows, size):
        assert handle == 4 and len(rows) == size
        batches.append(rows)
        if stop == 'switched_on_submit':
            state.profile = tmp_path / 'b'
        return True

    state.install(monkeypatch, addon=lambda _: Config(), vfs={},
                  kodi={'getInfoLabel': lambda _: '简体中文'},
                  plugin=dict(addDirectoryItems=publish,
                    endOfDirectory=lambda h, **opts: ends.append((h, opts)),
                    setPluginCategory=lambda h, value: categories.append(value),
                    setContent=lambda h, kind: kinds.append(kind)))
    state.aborted = stop == 'aborted'
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '4', ''])
    before = set(sys.modules)
    assert addon_router(prepare_catalog=lambda: pytest.fail('No UI mutations on Files.GetDirectory')) == (stop == 'ok')
    assert not {'lib.db.pickle_db', 'lib.utils.views.continue_watching', 'lib.nav.catalog_menus',
                'lib.clients.tmdb.tmdb'} & (set(sys.modules) - before)
    assert ends == [(4, {'succeeded': stop == 'ok', 'cacheToDisc': False})]
    assert not state.commands and not list(tmp_path.iterdir())
    if stop in ('changed', 'aborted'):
        assert not batches
        return
    assert kinds == ['videos'] and categories == ['label_90069']
    rows, = batches
    paths = [p for p, item, directory in rows if directory and item.title == item.label and item.offscreen]
    assert len(set(paths)) == len(rows)
    assert paths[:4] == ['plugin://plugin.video.bobbi/?action=continue_watching_menu',
                         'plugin://plugin.video.bobbi/?action=personal_catalog&wall=1',
                         'plugin://plugin.video.bobbi.library/', 'plugin://plugin.video.bobbi/?action=search_menu']
    assert all(Path(item.art['thumb']).is_file() for _, item, _ in rows)
    assert any('telegram_menu' in p for p in paths)
    assert all(path == paths[2] or path.partition('action=')[2].split('&')[0] in ROUTE_BY_ACTION for path in paths)


@pytest.mark.parametrize('direction', ['next', 'previous'])
@pytest.mark.parametrize('outcome', ['closed','active','other_visit','new_video','new_profile','covered','idle'])
def test_episode_command_uses_current_visit_only(monkeypatch, direction, outcome):
    from bobbi_core.ui_properties import OsdProperties as keys
    from bobbi_platform import remote_commands, standard_subtitle_ui, paths
    token = 'b' * 32
    active = [outcome == 'active']
    actions = []
    home = {keys.STOCK:'a'*32, keys.NEXT_SCOPE:token}
    def enter():
        active[0] = True
        scope = 'c'*32 if outcome == 'other_visit' else token
        home.update({keys.TRANSPORT_SCOPE:scope,keys.TAP_SCOPE:scope})
    if active[0]:
        enter()
    def execute(action):
        actions.append(action)
        if action == 'ActivateWindow(videoosd)':
            enter()
    def visible(name):
        return {'Window.IsActive(videoosd)':active[0], 'Player.HasVideo':outcome!='idle',
                'System.HasVisibleModalDialog':outcome=='covered'}.get(name,False)
    monitor = SimpleNamespace(abortRequested=lambda: False, waitForAbort=lambda _:True)
    kodi=SimpleNamespace(Monitor=lambda:monitor,getCondVisibility=visible,
        Player=lambda:SimpleNamespace(isPlayingVideo=lambda:True),
        getSkinDir=lambda:'skin.bobbi.cinema',executebuiltin=execute)
    monkeypatch.setitem(sys.modules,'xbmc',kodi)
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(getCurrentWindowDialogId=lambda:12901,
        Window=lambda _:SimpleNamespace(getProperty=lambda k:home.get(k,''))))
    monkeypatch.setattr(paths,'ProfileBinding',lambda:SimpleNamespace(is_current=lambda:outcome!='new_profile'))
    monkeypatch.setattr(standard_subtitle_ui,'request_id',lambda _: 'new' if outcome=='new_video' and active[0] else 'current')
    passed = outcome in ('active','closed')
    assert remote_commands.execute(direction+'_episode') is passed
    assert [c for c in actions if c.startswith('NotifyAll')] == (
        ['NotifyAll(bobbi.osd,BobbiTap.transport_%s.%s)' % (direction,token)] if passed else [])
    assert not any('PlayMedia' in c or 'PlayerControl' in c for c in actions)
