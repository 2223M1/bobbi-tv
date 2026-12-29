import hashlib
import json
import os
import sys
from contextlib import nullcontext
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
    assert settings['ReaderReadAHead'] == 50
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


@pytest.fixture
def legacy(engine_dir, monkeypatch):
    native.install()
    old = dict(native.SETTINGS['BitTorr'], CacheSize=67108864, ReaderReadAHead=95, ConnectionsLimit=25)
    before = json.dumps({'BitTorr': old}).encode()
    state = SimpleNamespace(root=engine_dir, path=engine_dir / 'settings.json', before=before,
        backup=engine_dir / native._BACKUP_147, busy=False, ready=False, starts=[], current=True)
    state.path.write_bytes(before)
    def check():
        if not state.current:
            raise ValueError('PROFILE_CHANGED')
    monkeypatch.setattr(native, 'ProfileBinding', lambda: SimpleNamespace(root=lambda: engine_dir.parent,
        is_current=lambda: state.current, require_current=check))
    def ready():
        if not state.ready:
            raise native.TorrServerError('LOCAL_HTTP_UNAVAILABLE')
    def bind(address):
        assert address == ('127.0.0.1', 8090)
        if state.busy:
            raise OSError('busy')
    monkeypatch.setattr(native, 'TorrServerClient', lambda pairing: SimpleNamespace(ready=ready))
    monkeypatch.setattr(native, 'socket', SimpleNamespace(socket=lambda: nullcontext(SimpleNamespace(bind=bind))))
    monkeypatch.setattr(native.subprocess, 'Popen', lambda *a, **kw: state.starts.append(state.path.read_bytes()))
    return state


def test_cold_start_upgrades_original_147_once_and_preserves_rollback(legacy):
    native.Engine().tick()
    expected = json.dumps(native.SETTINGS).encode()
    assert legacy.starts == [expected]
    assert json.loads(expected)['BitTorr']['ReaderReadAHead'] == 50
    assert legacy.backup.read_bytes() == legacy.before and legacy.path.read_bytes() == expected
    assert not (legacy.root / 'config.db').exists()
    legacy.path.write_bytes(legacy.backup.read_bytes())
    native.Engine().tick()
    assert legacy.starts == [expected, legacy.before] and legacy.backup.read_bytes() == legacy.before


@pytest.mark.parametrize('variant', ['changed', 'previous-128', 'other', 'duplicate', 'wrong-type', 'account',
                                     'pairing', 'version', 'hardlink', 'backup'])
def test_cold_start_does_not_infer_old_defaults_from_cache_size_alone(legacy, variant, monkeypatch):
    if variant == 'changed':
        legacy.path.write_bytes(legacy.before.replace(b'"PreloadCache": 50', b'"PreloadCache": 49'))
    elif variant == 'previous-128':
        previous = dict(native.SETTINGS['BitTorr'], ReaderReadAHead=80)
        legacy.path.write_bytes(json.dumps({'BitTorr': previous}).encode())
    elif variant == 'other':
        legacy.path.write_bytes(legacy.before[:-1] + b', "Other": {}}')
    elif variant == 'duplicate':
        legacy.path.write_bytes(legacy.before.replace(b'"CacheSize":', b'"CacheSize": 1, "CacheSize":'))
    elif variant == 'wrong-type':
        legacy.path.write_bytes(legacy.before.replace(b'"RetrackersMode": 0', b'"RetrackersMode": false'))
    elif variant == 'account':
        (legacy.root / 'accs.db').write_bytes(b'{}')
    elif variant == 'pairing':
        (legacy.root.parent / 'helper-pairing.json').unlink()
    elif variant == 'version':
        (legacy.root / ('TorrServer-' + native.VERSION + '-arm7')).rename(legacy.root / 'TorrServer-other-arm7')
        monkeypatch.setattr(native, 'VERSION', 'other')
    elif variant == 'hardlink':
        os.link(legacy.path, legacy.root / 'shared')
    elif variant == 'backup':
        legacy.backup.write_bytes(b'earlier')
    original = legacy.path.read_bytes()
    native.Engine().tick()
    assert legacy.path.read_bytes() == original
    if variant == 'backup':
        assert legacy.backup.read_bytes() == b'earlier'
    else:
        assert not legacy.backup.exists()


@pytest.mark.parametrize('state', ['ready', 'busy', 'db_lock', 'wrong_binary', 'disabled'])
def test_running_or_unowned_engine_never_migrates_or_restarts(legacy, state, monkeypatch):
    if state == 'ready':
        legacy.ready = True
    elif state == 'busy':
        legacy.busy = True
    elif state == 'db_lock':
        (legacy.root / 'config.db').write_bytes(b'unchanged')
        def locked(fd, flags):
            raise BlockingIOError('locked')
        monkeypatch.setitem(sys.modules, 'fcntl', SimpleNamespace(flock=locked, LOCK_EX=2, LOCK_NB=4))
        monkeypatch.setattr(native, 'os', SimpleNamespace(**{**vars(os), 'name': 'posix'}))
    elif state == 'wrong_binary':
        (legacy.root / ('TorrServer-' + native.VERSION + '-arm7')).write_bytes(b'different')
    else:
        (legacy.root / 'enabled').unlink()
    if state in ('busy', 'db_lock', 'wrong_binary'):
        with pytest.raises((OSError, ValueError)):
            native.Engine().tick()
    else:
        native.Engine().tick()
    assert not legacy.starts and legacy.path.read_bytes() == legacy.before and not legacy.backup.exists()


@pytest.mark.parametrize('race', ['settings', 'account', 'cancel', 'profile', 'disk', 'binary'])
def test_cold_start_rechecks_after_durable_backup(legacy, monkeypatch, race):
    replace = native.ProfileFile.replace
    stop = []
    def wrapped(file, *args):
        if file.path == legacy.backup and race == 'disk':
            raise OSError('full')
        replace(file, *args)
        if file.path != legacy.backup:
            return
        if race == 'settings':
            legacy.path.write_bytes(b'{"BitTorr":{"CacheSize":12}}')
        elif race == 'account':
            (legacy.root / 'accs.db').write_bytes(b'{}')
        elif race == 'binary':
            (legacy.root / ('TorrServer-' + native.VERSION + '-arm7')).write_bytes(b'other')
        elif race == 'profile':
            legacy.current = False
        else:
            stop.append(True)
    monkeypatch.setattr(native.ProfileFile, 'replace', wrapped)
    if race == 'profile':
        with pytest.raises(ValueError, match='PROFILE_CHANGED'):
            native.Engine().tick()
    else:
        native.Engine().tick(cancelled=lambda: bool(stop))
    assert legacy.path.read_bytes() == (b'{"BitTorr":{"CacheSize":12}}' if race == 'settings' else legacy.before)
    if race == 'disk':
        assert not legacy.backup.exists() and legacy.starts == [legacy.before]
    else:
        assert legacy.backup.read_bytes() == legacy.before
    if race in ('cancel', 'profile', 'binary'):
        assert not legacy.starts
