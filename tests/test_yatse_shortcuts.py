"""Preserve the stock command list and the public Built-In file format."""
import importlib.util
import json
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
