import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from bobbi_platform import native_engine as native


@pytest.mark.parametrize('release', ['ID="coreelec"\n', 'NAME=CoreELEC\nID=coreelec\n'])
def test_detect_runtime_bitness_not_box_model(monkeypatch, release):
    monkeypatch.setattr(Path, 'read_text', lambda self: release)
    monkeypatch.setattr(native.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(native.platform, 'machine', lambda: 'aarch64')
    monkeypatch.setattr(native.ctypes, 'sizeof', lambda _: 4)
    assert native.architecture() == 'arm7'
    monkeypatch.setattr(native.ctypes, 'sizeof', lambda _: 8)
    assert native.architecture() == 'arm64'


def test_not_installed_means_no_subprocess(tmp_path, monkeypatch):
    monkeypatch.setattr(native, 'profile', lambda **kw: tmp_path / 'engine')
    monkeypatch.setattr(native.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not start'))
    engine = native.Engine()
    engine.tick()
    engine.close()
    assert engine.attempted is False


def test_close_only_owns_its_process():
    calls = []
    process = SimpleNamespace(poll=lambda: None, terminate=lambda: calls.append('terminate'),
        wait=lambda **kwargs: calls.append('wait'))
    engine = native.Engine()
    engine.process = process
    engine.close()
    assert calls == ['terminate', 'wait']


@pytest.fixture
def engine_dir(tmp_path, monkeypatch):
    root = tmp_path / 'engine'
    root.mkdir()
    binary = b'local fixture'
    (root / ('TorrServer-' + native.VERSION + '-arm7')).write_bytes(binary)
    monkeypatch.setattr(native, 'profile', lambda name: tmp_path / name)
    monkeypatch.setattr(native, 'architecture', lambda: 'arm7')
    monkeypatch.setitem(native.BINARIES, 'arm7', (len(binary), hashlib.sha256(binary).hexdigest()))
    monkeypatch.setattr(native, 'build_opener', lambda *a: pytest.fail('must not download'))
    return root


def test_install_sets_only_new_engine_defaults(engine_dir):
    native.install()
    settings = json.loads((engine_dir / 'settings.json').read_bytes())['BitTorr']
    assert settings['CacheSize'] == 128 * 1024 ** 2
    assert settings['ReaderReadAHead'] == 80
    assert settings['ConnectionsLimit'] == 48
    assert settings['RetrackersMode'] == 0
    assert settings['UseDisk'] is False and settings['DisableUPNP'] is True
    assert (engine_dir / 'enabled').read_text() == 'arm7'


def test_reinstall_keeps_existing_settings_byte_for_byte(engine_dir):
    path = engine_dir / 'settings.json'
    existing = (b'{"BitTorr": {"CacheSize": 16777216, "ReaderReadAHead": 5, '
                b'"ConnectionsLimit": 12, "RetrackersMode": 2}, "Other": {}}')
    path.write_bytes(existing)
    native.install()
    assert path.read_bytes() == existing
    assert not list(engine_dir.glob('.config-*'))


@pytest.mark.parametrize('existing', [b'incomplete', b'{}', b'{"BitTorr": null}'])
def test_unreadable_existing_settings_do_not_enable_upstream_defaults(engine_dir, existing):
    path = engine_dir / 'settings.json'
    path.write_bytes(existing)
    with pytest.raises(ValueError):
        native.install()
    assert path.read_bytes() == existing
    assert not (engine_dir / 'enabled').exists()
    assert not (engine_dir / 'accs.db').exists()


def test_reinstall_after_profile_switch_cannot_copy_credentials(engine_dir, monkeypatch):
    other = engine_dir.parent / 'other'
    monkeypatch.setattr(native, 'profile', lambda name: engine_dir if name == 'engine' else other / name)
    with pytest.raises(ValueError):
        native.install()
    assert not other.exists()
    assert not (engine_dir / 'enabled').exists() and not (engine_dir / 'accs.db').exists()
