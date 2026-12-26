"""Every Kodi interpreter sees only the subtitle directory of its captured profile."""
import importlib.util
import os
from pathlib import Path
import sys
import types

import pytest

from bobbi_core import runtime_paths as paths


def test_subtitle_path_stays_in_profile_even_with_old_installer_metadata(tmp_path):
    (tmp_path / 'runtime-paths.json').write_text('{"subtitle_abi":"outdated","root":"other"}')
    assert paths.configure(tmp_path) == str(tmp_path / 'subtitle-browser')
    assert os.fspath(paths.ProfilePath('subtitle-browser', profile=tmp_path)) == str(tmp_path / 'subtitle-browser')
    assert os.fspath(paths.ProfilePath('assrt-token', profile=tmp_path)) == str(tmp_path / 'assrt-token')
    assert not (tmp_path / 'other').exists()


def test_fresh_interpreter_does_not_consult_a_later_kodi_profile(tmp_path, monkeypatch):
    paths.configure(tmp_path)
    spec = importlib.util.spec_from_file_location('fresh_paths', Path(paths.__file__))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', types.SimpleNamespace(translatePath=lambda _: pytest.fail('late profile')))
    assert os.fspath(fresh.ProfilePath('subtitle-browser', profile=tmp_path)) == str(tmp_path / 'subtitle-browser')


@pytest.mark.parametrize('name', ['', '..', '../A', 'a/b', '\\absolute', '.', None])
def test_profile_components_cannot_escape_the_captured_root(tmp_path, name):
    with pytest.raises(ValueError):
        paths.ProfilePath(name, profile=tmp_path)


def test_reject_relative_profile_before_directory_creation():
    with pytest.raises(ValueError):
        paths.configure('relative')


def test_revocation_before_or_during_creation_is_terminal(tmp_path):
    for index in (0, 1):
        root = tmp_path / str(index)
        calls = iter([True] * index + [False])
        with pytest.raises(ValueError, match='PROFILE_CHANGED'):
            paths.configure(root, current=lambda: next(calls))
        if not index:
            assert not root.exists()


def test_symlink_substitution_blocks_read_or_write(tmp_path, monkeypatch):
    path = paths.ProfilePath('subtitle-browser', profile=tmp_path)
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda value: value == tmp_path or original(value))
    with pytest.raises(ValueError):
        str(path)
    with pytest.raises(ValueError):
        paths.configure(tmp_path)
