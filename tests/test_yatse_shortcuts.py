"""Preserve the stock command list and the public Built-In file format."""
import importlib.util
import json
import re
import sys
from types import SimpleNamespace
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import pytest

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
        assert len(files) == len(shortcuts.SHORTCUTS) + 4
        assert all('/' not in n and '\\' not in n for n in files)
        ids, actions = set(), []
        for index, name in enumerate(files, 1):
            item = json.loads(archive.read(name))
            assert item['source'] == 'Yatse' and item['version'] == '5'
            row = item['data']
            assert row['type'] == 3 and row['source'] == 'xbmcleia'
            assert row['display_order'] == index
            assert all(row[k] == '' for k in ('host_unique_Id', 'remote_button', 'param2', 'param3', 'param4', 'param5'))
            command = row['param1']
            assert command in instructions and len(command.encode('utf8')) < 256
            assert command.startswith(('Action(', 'RunPlugin(plugin://plugin.video.bobbi/?',
                                       'RunScript(script.bobbi.', 'ActivateWindow('))
            actions.append(command)
            ids.add(UUID(row['unique_Id']))
        assert len(ids) == len(files)
        assert actions == [r[2] for r in shortcuts.SHORTCUTS] + [
            'Action(Up)', 'Action(Down)', 'Action(Left)', 'Action(Right)']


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
