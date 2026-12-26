"""Build disposable companion archives. Never installs an APK or reads signing credentials."""
from io import BytesIO
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import android_helper_package as helper
import verify_android_apk as verify


def apk_fixture(tmp_path, monkeypatch, extra=None, *, damage=None):
    expected = {abi: (b'\x7fELF' + abi.encode()) for abi in ('arm64-v8a', 'armeabi-v7a')}
    items = {abi: {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()} for abi, data in expected.items()}
    lock = {'engine': {'commit': 'fixture', 'binaries': items}}
    monkeypatch.setattr(verify, 'FONTS', {})
    _, repository = helper.repository_archive(ROOT)
    output = tmp_path / 'helper.apk'
    with ZipFile(output, 'w') as archive:
        archive.writestr('AndroidManifest.xml', b'manifest')
        archive.writestr('classes.dex', b'dex\n')
        archive.writestr('assets/engine-provenance.json', json.dumps({'commit': 'fixture'}))
        archive.writestr('assets/repository.bobbi.zip', b'wrong' if damage == 'repo' else repository)
        for abi, data in expected.items():
            if damage == 'missing' and abi == 'arm64-v8a':
                continue
            archive.writestr(f'lib/{abi}/libbobbi_torrserver.so', b'wrong' if damage == 'engine' else data)
        for name, body in (extra or {}).items():
            archive.writestr(name, body)
    return output, lock


def test_standalone_arm_helper_keeps_both_verified_torrent_engines(tmp_path, monkeypatch):
    path, lock = apk_fixture(tmp_path, monkeypatch)
    assert verify.check_contents(path, lock) == ['arm64-v8a', 'armeabi-v7a']
    name, raw = helper.repository_archive(ROOT)
    assert name.startswith('repository.bobbi-')
    with ZipFile(BytesIO(raw)) as archive:
        assert 'repository.bobbi/addon.xml' in archive.namelist()
        assert all(entry.endswith(('.xml', '.po')) for entry in archive.namelist())


@pytest.mark.parametrize('damage', ['missing', 'engine', 'repo'])
def test_native_engine_and_repository_are_pinned(tmp_path, monkeypatch, damage):
    path, lock = apk_fixture(tmp_path, monkeypatch, damage=damage)
    with pytest.raises(ValueError):
        verify.check_contents(path, lock)


@pytest.mark.parametrize('name,body', [
    ('lib/arm64-v8a/libkodi.so', b'library'), ('assets/kodi/system/addon-manifest.xml', b'data'),
    ('assets/host.bin', b'\x7fELF'), ('assets/install.apk', b'zip'), ('assets/host.zip', b'zip'),
    ('assets/extra.dat', b'PK\x03\x04'), ('assets/KODI.BIN', b'program'),
    ('assets/../program', b'traversal'), ('assets/installer.patch', b'patch'),
])
def test_companion_rejects_custom_kodi_payloads(tmp_path, monkeypatch, name, body):
    path, lock = apk_fixture(tmp_path, monkeypatch, {name: body})
    with pytest.raises(ValueError):
        verify.check_contents(path, lock)


def test_android_bootstrap_does_not_silently_choose_a_different_repository_zip(tmp_path):
    name, raw = helper.repository_archive(ROOT)
    repo = tmp_path / 'repository/stable'
    directory = repo / 'repository.bobbi'
    directory.mkdir(parents=True)
    (repo / 'addons.xml').write_bytes((ROOT / 'repository/stable/addons.xml').read_bytes())
    (directory / name).write_bytes(raw)
    (directory / (name + '.sha256')).write_text(hashlib.sha256(raw).hexdigest())
    (directory / 'repository.bobbi-999.0.0.zip').write_bytes(b'not published')
    assert helper.repository_archive(tmp_path) == (name, raw)
    (directory / name).write_bytes(b'changed')
    with pytest.raises(ValueError, match='checksum'):
        helper.repository_archive(tmp_path)
