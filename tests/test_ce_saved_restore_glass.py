"""Saved-generation restore cleanly reverts proven self-owned 86 glass drop-ins."""
import base64
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import types
import zipfile

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.platform/lib'))
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))

from bobbi_platform import ce_glass_units as units
from bobbi_platform import ce_glass_boot as boot
from bobbi_platform import ce_glass_host as glass_host
from bobbi_platform import ce_installer
from bobbi_platform import glass_settings as gs
from bobbi_platform.ce_install_ui import _ENTRY_BOOTSTRAP_FILES
from bobbi_platform.ce_installer import Installer, MANAGED
from bobbi_platform.upstream_addons import FULL_COMPONENTS, UPSTREAM_COMPONENTS
from test_ce_general_installer import ACTIVE_UPSTREAMS, archive as base_archive

CE2209_COMMIT = 'f1d3ee6c0c39374300f5d97d0c8ee7605f121716'
CE2209_GUARD_HASH = units.PRE_RESUME_HASH
CE2284_COMMIT = 'a8cd43568361ec78a65159538e7a43311de3f106'


def _git_show_bytes(commit: str, relpath: str) -> bytes:
    return subprocess.check_output(['git', 'show', f'{commit}:{relpath}'], cwd=ROOT)


@pytest.fixture(scope='module')
def ce2209_sources():
    boot_bytes = _git_show_bytes(
        CE2209_COMMIT,
        'addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py',
    )
    settings_src = _git_show_bytes(
        CE2209_COMMIT,
        'addons/script.module.bobbi.platform/lib/bobbi_platform/glass_settings.py',
    ).decode('utf-8')
    assert hashlib.sha256(boot_bytes).hexdigest() == CE2209_GUARD_HASH
    return SimpleNamespace(boot_bytes=boot_bytes, settings_src=settings_src)


@pytest.fixture(scope='module')
def signing():
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    numbers = key.public_key().public_numbers()
    return key, dict(
        schema=1,
        components=sorted(FULL_COMPONENTS),
        key=dict(algorithm='RSA3072-SHA256', e=65537, n=format(numbers.n, 'x')),
    )


def _platform_archive(version: str, glass_boot_bytes: bytes) -> bytes:
    plat_src = ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform'
    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as out:
        out.writestr(
            'script.module.bobbi.platform/addon.xml',
            f'<addon id="script.module.bobbi.platform" version="{version}"/>',
        )
        out.writestr('script.module.bobbi.platform/code.py', f'VALUE = "{version}"\n')
        for fname in _ENTRY_BOOTSTRAP_FILES:
            out.writestr(
                f'script.module.bobbi.platform/lib/bobbi_platform/{fname}',
                (plat_src / fname).read_bytes(),
            )
        out.writestr(
            'script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py',
            glass_boot_bytes,
        )
    return buf.getvalue()


def _build_package(path: Path, signing, sequence: int, version: str, glass_boot_bytes: bytes) -> Path:
    items, content = [], {}
    for name in sorted(FULL_COMPONENTS):
        raw = (
            _platform_archive(version, glass_boot_bytes)
            if name == 'script.module.bobbi.platform'
            else base_archive(name, version)
        )
        filename = f'{name}/{name}-{version}.zip'
        content[filename] = raw
        items.append(
            dict(
                id=name,
                version=version,
                file=filename,
                size=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
            )
        )
    raw_manifest = json.dumps(
        dict(
            schema=2,
            channel='private-stable',
            profile='coreelec',
            sequence=sequence,
            components=items,
        ),
        sort_keys=True,
    ).encode()
    signature = base64.b64encode(signing[0].sign(raw_manifest, padding.PKCS1v15(), hashes.SHA256()))
    with zipfile.ZipFile(path, 'w') as target:
        target.writestr('release.json', raw_manifest)
        target.writestr('release.sig', signature)
        for name, data in content.items():
            target.writestr(name, data)
    return path


def _make_ce_storage_env(tmp_path: Path, signing):
    storage = tmp_path / 'storage'
    kodi = storage / '.kodi'
    addons = kodi / 'addons'
    work = kodi / 'userdata/addon_data/script.bobbi.start'
    calls, reload_calls = [], []
    vector = set()

    def activate(versions):
        calls.append('activate')
        vector.update(versions)

    def restore(skin, enabled):
        calls.append(('restore', skin))
        vector.clear()
        vector.update(enabled)

    def systemctl_runner(cmd):
        reload_calls.append(tuple(cmd))
        return True

    host = SimpleNamespace(
        dependencies=lambda stage: calls.append('dependencies'),
        skin=lambda: 'skin.bobbi.cinema',
        enabled=lambda: sorted(vector),
        quiesce=lambda: calls.append('quiesce'),
        refresh=lambda: calls.append('refresh'),
        verify=lambda versions: calls.append('verify'),
        activate=activate,
        restore=restore,
        systemctl_runner=systemctl_runner,
    )
    installer = Installer(addons, work, host, signing[1])
    user = kodi / 'userdata/addon_data/plugin.video.bobbi'
    user.mkdir(parents=True, exist_ok=True)
    (user / 'watching').write_text('user-history', encoding='utf-8')
    skin_settings = kodi / 'userdata/addon_data/skin.bobbi.cinema/settings.xml'
    skin_settings.parent.mkdir(parents=True, exist_ok=True)
    skin_settings.write_text(
        '<settings><setting id="BobbiLiquidGlassEnabled">true</setting></settings>',
        encoding='utf-8',
    )
    for name in UPSTREAM_COMPONENTS:
        dep = addons / name
        dep.mkdir(parents=True, exist_ok=True)
        (dep / 'origin').write_text('original-kodi-repository', encoding='utf-8')
    return SimpleNamespace(
        storage=storage,
        kodi=kodi,
        addons=addons,
        work=work,
        user=user,
        skin_settings=skin_settings,
        installer=installer,
        host=host,
        calls=calls,
        reload_calls=reload_calls,
        drop_86=storage / ce_installer._GLASS_DROP_REL,
        drop_dir=storage / '.config/system.d/kodi.service.d',
    )


def _stage_verified_native_60(storage: Path) -> tuple[Path, bytes]:
    gen_dir = storage / '.local/share/bobbi-native/gen-r10'
    gen_dir.mkdir(parents=True, exist_ok=True)
    kodi_bytes = b'fake-kodi-r10'
    launch_bytes = b"#!/usr/bin/python3\nimport os\nos.execv('/usr/lib/kodi/kodi.sh', ['kodi.sh'])\n"
    (gen_dir / 'kodi.bin').write_bytes(kodi_bytes)
    (gen_dir / 'launch.py').write_bytes(launch_bytes)
    drop_60 = storage / '.config/system.d/kodi.service.d/60-am6b-subtitle284.conf'
    drop_60.parent.mkdir(parents=True, exist_ok=True)
    conf_bytes = (
        '[Service]\n'
        'BindReadOnlyPaths=/storage/.local/share/bobbi-native/gen-r10/kodi.bin:/usr/lib/kodi/kodi.bin\n'
        'ExecStart=\n'
        'ExecStart=/usr/bin/python3 /storage/.local/share/bobbi-native/gen-r10/launch.py --standalone -fs $KODI_ARGS $KODI_DEBUG\n'
    ).encode('ascii')
    drop_60.write_bytes(conf_bytes)
    receipt = {
        'state': 'applied',
        'new_conf_sha256': hashlib.sha256(conf_bytes).hexdigest(),
        'new_sha256': hashlib.sha256(kodi_bytes).hexdigest(),
    }
    (gen_dir / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')
    return drop_60, conf_bytes


def _load_ce2209_glass_settings(ce2209_sources, storage: Path, ce2209_boot_path: Path):
    old_mod = types.ModuleType('bobbi_platform.glass_settings_ce2209')
    old_mod.__package__ = 'bobbi_platform'
    exec(compile(ce2209_sources.settings_src, 'ce2209/glass_settings.py', 'exec'), old_mod.__dict__)
    old_mod.coreelec = lambda: True
    old_mod.boot = SimpleNamespace(
        __file__=str(ce2209_boot_path),
        sha=boot.sha,
        RUNTIME=boot.RUNTIME,
        PACKAGED_FILE=boot.PACKAGED_FILE,
        OPT_IN_SEQUENCES=tuple(range(2026102180, 2026102186)),
        ZIP_JUKU_CONVERGENCE=2026102185,
        _release=boot._release,
        opted_in=boot.opted_in,
        verified_module=boot.verified_module,
    )
    old_mod.HostOptics.storage = storage
    return old_mod


def test_installer_known_glass_hashes_and_isolated_bootstrap_import(tmp_path):
    assert gs.GUARD_HASH not in gs.OLD_UNITS
    assert not units.OPT_IN & units.STOCK
    for digest, unit in [(gs.GUARD_HASH, gs.UNIT), *gs.OLD_UNITS.items()]:
        kind = 'stock' if digest in units.STOCK else 'opt_in'
        assert units.recognize(unit, None) == (digest, kind)
        assert units.recognize(unit + b'# local change', None) is None
    other = b'boot from a newer installed release'
    digest = hashlib.sha256(other).hexdigest()
    newer = units.unit_bytes(digest, 'opt_in')
    assert units.recognize(newer, None) is None
    assert units.recognize(newer, other) == (digest, 'opt_in')
    assert units.recognize(units.unit_bytes(digest, 'stock'), other) is None

    # Verify ce_installer imports cleanly inside script.bobbi.start/bootstrap
    # without glass_settings.py, ce_glass_boot.py, or ce_glass_host.py present.
    bootstrap = tmp_path / 'bootstrap/bobbi_platform'
    bootstrap.mkdir(parents=True)
    plat_src = ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform'
    for fname in _ENTRY_BOOTSTRAP_FILES:
        (bootstrap / fname).write_bytes((plat_src / fname).read_bytes())
    assert not (bootstrap / 'glass_settings.py').exists()
    assert not (bootstrap / 'ce_glass_boot.py').exists()
    script = (
        'import sys; sys.path.insert(0, sys.argv[1]); '
        'from bobbi_platform.ce_installer import Installer, ce_glass_units; '
        'assert len(ce_glass_units.OPT_IN) >= 5; '
        'assert "bobbi_platform.glass_settings" not in sys.modules'
    )
    subprocess.run([sys.executable, '-I', '-B', '-c', script, str(tmp_path / 'bootstrap')], check=True)


@pytest.mark.parametrize('active_kind', ['current', 'ce2240'])
def test_saved_restore_to_ce2209_reverts_owned_86_and_allows_old_ui_reenable(
    tmp_path, signing, ce2209_sources, monkeypatch, active_kind
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    ce2240_boot_bytes = _git_show_bytes(
        'a76a0104c6fd1dec963be03829626b315b8eee10',
        'addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py',
    )
    assert hashlib.sha256(ce2240_boot_bytes).hexdigest() == units.CE2240_HASH

    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    # Enable Liquid Glass with the active generation's exact 86 drop-in + snapshot.
    if active_kind == 'current':
        active_hash, active_boot_bytes = gs.GUARD_HASH, current_boot_bytes
        active_unit = gs.UNIT
    else:
        active_hash, active_boot_bytes = units.CE2240_HASH, ce2240_boot_bytes
        active_unit = gs.OLD_UNITS[units.CE2240_HASH]

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(active_unit)
    active_snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / active_hash / 'ce_glass_boot.py'
    active_snapshot.parent.mkdir(parents=True, exist_ok=True)
    active_snapshot.write_bytes(active_boot_bytes)

    # Negative baseline before saved restore: CE2209 UI classifies future 86 as FOREIGN_86.
    old_mod = _load_ce2209_glass_settings(ce2209_sources, env.storage, env.addons / ce_installer._GLASS_BOOT_REL)
    old_host = old_mod.HostOptics(True)
    old_host.systemctl_runner = lambda cmd: True
    before = old_host.inspect_dropins()
    assert before['available'] is False
    assert before['status'] == 'FOREIGN_CONFLICT'
    assert '86-bobbi-opt-in-glass.conf:FOREIGN_86' in before['conflicts']

    # Execute complete saved-generation restore to CE2209.
    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(ce2209_point['name'])

    state = env.installer._read()
    assert state['phase'] == 'complete'
    assert state['sequence'] == 2026102209
    assert state['high_watermark'] == 2026102241
    # Journal proof must remain compatible with CE2209's actual _release() tree whitelist.
    proof = json.loads((env.work / state['tx'] / 'complete.json').read_text(encoding='utf-8'))
    assert not (set(proof['trees']) - {'stage', 'backup', 'validator', 'abandoned'})
    ce2209_boot_mod = types.ModuleType('bobbi_platform.ce_glass_boot_ce2209')
    exec(compile(ce2209_sources.boot_bytes, 'ce2209/ce_glass_boot.py', 'exec'), ce2209_boot_mod.__dict__)
    assert (
        ce2209_boot_mod._release(
            env.storage / '.local/share/bobbi-private-updates/state.json',
            env.work / 'installation.json',
        )
        == state
    )

    # Proven self-owned 86 drop-in & verified snapshot are cleanly reverted.
    assert not env.drop_86.exists()
    assert not active_snapshot.exists()
    assert ('systemctl', 'daemon-reload') in env.reload_calls

    # User data and the viewer's appearance choice must survive.
    assert (env.user / 'watching').read_text(encoding='utf-8') == 'user-history'
    assert boot.opted_in(env.kodi / 'userdata') is True

    # Restored CE2209 UI now sees a clean verified host and can re-enable Liquid Glass!
    restored_old_host = old_mod.HostOptics(True)
    reloads = []
    restored_old_host.systemctl_runner = lambda cmd: reloads.append(tuple(cmd)) or True
    after = restored_old_host.inspect_dropins()
    assert after['available'] is True
    assert after['status'] == 'CLEAN'
    assert after['conflicts'] == []

    monkeypatch.setattr(restored_old_host, 'available', lambda: True)
    receipt = restored_old_host.enable()
    assert receipt['stage'] == 'confirmed'
    assert env.drop_86.read_bytes() == old_mod.UNIT
    ce2209_snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / CE2209_GUARD_HASH / 'ce_glass_boot.py'
    assert hashlib.sha256(ce2209_snapshot.read_bytes()).hexdigest() == CE2209_GUARD_HASH
    assert not (env.drop_dir / '60-am6b-subtitle284.conf').exists()
    assert ('systemctl', 'daemon-reload') in reloads


@pytest.mark.parametrize('fault_case', ['verify_fail', 'activate_fail_recover', 'activate_fail_rollback'])
def test_interrupted_saved_restore_before_revert_recovers_or_rolls_back_safely(
    tmp_path, signing, ce2209_sources, fault_case
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)

    if fault_case == 'verify_fail':
        env.host.verify = lambda versions: (_ for _ in ()).throw(RuntimeError('verify failed'))
        with pytest.raises(RuntimeError, match='verify failed'):
            env.installer.restore_saved(ce2209_point['name'])
        assert env.installer._read()['phase'] == 'restored'
        assert 'version="2.0.0"' in (env.addons / 'plugin.video.bobbi/addon.xml').read_text(encoding='utf-8')
        assert env.drop_86.read_bytes() == gs.UNIT
        assert snapshot.read_bytes() == current_boot_bytes
        return

    real_activate = env.host.activate
    env.host.activate = lambda versions: (_ for _ in ()).throw(RuntimeError('activate rpc down'))
    with pytest.raises(RuntimeError, match='activate rpc down'):
        env.installer.restore_saved(ce2209_point['name'])
    assert env.installer._read()['phase'] == 'activation_pending'
    assert env.drop_86.read_bytes() == gs.UNIT
    assert snapshot.read_bytes() == current_boot_bytes

    env.host.activate = real_activate
    if fault_case == 'activate_fail_recover':
        assert env.installer.recover() is True
        assert env.installer._read()['phase'] == 'complete'
        assert not env.drop_86.exists()
        assert not snapshot.exists()
    else:
        env.installer.rollback()
        assert env.installer._read()['phase'] == 'restored'
        assert 'version="2.0.0"' in (env.addons / 'plugin.video.bobbi/addon.xml').read_text(encoding='utf-8')
        assert env.drop_86.read_bytes() == gs.UNIT
        assert snapshot.read_bytes() == current_boot_bytes


@pytest.mark.parametrize('resolution', ['recover', 'rollback'])
def test_crash_after_86_unlink_before_complete_write_is_recoverable(
    tmp_path, signing, ce2209_sources, monkeypatch, resolution
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    real_write = env.installer._write
    failed_once = [False]

    def crash_on_complete(state):
        if state.get('phase') == 'complete' and not failed_once[0]:
            failed_once[0] = True
            raise RuntimeError('power loss before complete write')
        return real_write(state)

    monkeypatch.setattr(env.installer, '_write', crash_on_complete)
    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    with pytest.raises(RuntimeError, match='power loss before complete write'):
        env.installer.restore_saved(ce2209_point['name'])

    # Drop-in was already removed (safe classic boot), snapshot still preserved, journal pending.
    assert env.installer._read()['phase'] == 'activation_pending'
    assert not env.drop_86.exists()
    assert snapshot.read_bytes() == current_boot_bytes

    if resolution == 'recover':
        assert env.installer.recover() is True
        assert env.installer._read()['phase'] == 'complete'
        assert not env.drop_86.exists()
        assert not snapshot.exists()
    else:
        env.installer.rollback()
        assert env.installer._read()['phase'] == 'restored'
        assert 'version="2.0.0"' in (env.addons / 'plugin.video.bobbi/addon.xml').read_text(encoding='utf-8')
        assert env.drop_86.read_bytes() == gs.UNIT
        assert snapshot.read_bytes() == current_boot_bytes


def test_rollback_after_complete_saved_restore_restores_original_86_unless_replaced(
    tmp_path, signing, ce2209_sources
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(ce2209_point['name'])
    assert not env.drop_86.exists()
    assert not snapshot.exists()

    # Rolling back from CE2209 to CE2241 restores CE2241's verified 86 unit & snapshot
    # (journal remains phase='restored', preserving safe one-step rollback classic boot).
    env.installer.rollback()
    assert env.installer._read()['phase'] == 'restored'
    assert env.drop_86.read_bytes() == gs.UNIT
    assert snapshot.read_bytes() == current_boot_bytes

    # If the user re-enabled CE2209's own 86 unit before rolling back, rollback
    # must never overwrite the existing 86 unit on disk.
    env.installer.restore_saved(ce2209_point['name'])
    assert not env.drop_86.exists()
    ce2209_unit = gs.OLD_UNITS[CE2209_GUARD_HASH]
    env.drop_86.write_bytes(ce2209_unit)
    env.installer.rollback()
    assert env.installer._read()['phase'] == 'restored'
    assert env.drop_86.read_bytes() == ce2209_unit


@pytest.mark.parametrize(
    'foreign_86',
    [
        b'[Service]\nEnvironment=LD_PRELOAD=/opt/third_party.so\n',
        units.unit_bytes('f' * 64, 'opt_in'),
        gs.UNIT + b'# local admin override\n',
    ],
)
def test_foreign_86_and_third_party_dropins_and_60_are_never_modified(
    tmp_path, signing, ce2209_sources, foreign_86
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    drop_60, conf_60 = _stage_verified_native_60(env.storage)
    drop_85 = env.drop_dir / '85-bobbi-r19-glass.conf'
    conf_85 = b'[Service]\nExecStartPre=/usr/bin/python3 /opt/custom85.py\n'
    drop_85.write_bytes(conf_85)
    drop_90 = env.drop_dir / '90-third-party.conf'
    conf_90 = b'[Service]\nEnvironment=LD_PRELOAD=/usr/local/lib/custom.so\n'
    drop_90.write_bytes(conf_90)
    env.drop_86.write_bytes(foreign_86)

    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(ce2209_point['name'])

    state = env.installer._read()
    assert state['phase'] == 'complete'
    assert 'glass_opt_in' not in state
    assert env.drop_86.read_bytes() == foreign_86
    assert drop_60.read_bytes() == conf_60
    assert drop_85.read_bytes() == conf_85
    assert drop_90.read_bytes() == conf_90
    assert env.reload_calls == []


def test_late_external_replacement_of_86_is_never_deleted(tmp_path, signing, ce2209_sources):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    # Tampered snapshot with wrong content must also never be deleted.
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(b'# externally modified snapshot\n')

    admin_unit = b'[Service]\nEnvironment=LD_PRELOAD=/opt/admin_late.so\n'
    real_activate = env.host.activate

    def activate_with_late_admin_edit(versions):
        real_activate(versions)
        env.drop_86.write_bytes(admin_unit)

    env.host.activate = activate_with_late_admin_edit
    ce2209_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(ce2209_point['name'])

    assert env.installer._read()['phase'] == 'complete'
    assert env.drop_86.read_bytes() == admin_unit
    assert snapshot.read_bytes() == b'# externally modified snapshot\n'
    assert env.reload_calls == []


def test_normal_upgrade_and_same_guard_restore_keep_owned_86(tmp_path, signing, ce2209_sources):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_1 = _build_package(tmp_path / 'g1.zip', signing, 2026102241, '1.0.0', current_boot_bytes)
    pkg_2 = _build_package(tmp_path / 'g2.zip', signing, 2026102242, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_1)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    # Normal forward upgrade never reverts owned 86.
    env.installer.apply(pkg_2)
    assert env.drop_86.read_bytes() == gs.UNIT
    assert snapshot.read_bytes() == current_boot_bytes

    # Restoring a saved generation whose guard hash already matches 86 keeps it intact.
    g1_point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102241)
    env.installer.restore_saved(g1_point['name'])
    assert env.drop_86.read_bytes() == gs.UNIT
    assert snapshot.read_bytes() == current_boot_bytes


@pytest.fixture
def glass_upgrade(tmp_path, signing, monkeypatch):
    from threading import Event
    from bobbi_platform import host, runtime

    env = _make_ce_storage_env(tmp_path, signing)
    old = _git_show_bytes(CE2284_COMMIT, 'addons/' + ce_installer._GLASS_BOOT_REL.as_posix())
    assert hashlib.sha256(old).hexdigest() == units.CE2284_HASH
    env.installer.apply(_build_package(tmp_path / 'old.zip', signing, 2026102284, '1.0.0', old))
    env.old = gs.OLD_UNITS[units.CE2284_HASH]
    env.drop_dir.mkdir(parents=True)
    env.drop_86.write_bytes(env.old)
    prior = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / units.CE2284_HASH / 'ce_glass_boot.py'
    prior.parent.mkdir(parents=True)
    prior.write_bytes(old)
    env.candidate = _build_package(tmp_path / 'next.zip', signing, 2026102290, '2.0.0',
                                   (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes())
    env.receipt = env.storage / glass_host.RECEIPT_REL
    monkeypatch.setattr(gs, 'coreelec', lambda: True)
    monkeypatch.setattr(gs, '_is_master_profile', lambda: True)
    monkeypatch.setattr(gs.HostOptics, 'storage', env.storage)
    monkeypatch.setattr(gs.HostOptics, 'systemctl_runner', staticmethod(env.host.systemctl_runner))
    monkeypatch.setattr(gs.HostOptics, 'available', lambda self: self.inspect_dropins()['available']
                        and boot._release(env.storage / 'none', env.work / 'installation.json') is not None)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace())
    service = host.Host.__new__(host.Host)
    service.accounts, service.stopping = object(), Event()
    service.profile_revoked, service.profile_current = False, lambda: True
    service.can_quiesce = lambda: True
    listener = runtime.Runtime(service.dispatch, tmp_path / 'runtime.json')
    monkeypatch.setattr(runtime, 'profile', lambda name: tmp_path / name)
    listener.start()
    try:
        yield env
    finally:
        listener.close()


@pytest.mark.parametrize('mode', ['offline', 'online', 'auto', 'recover', 'ce2284'])
def test_upgrade_publishes_the_new_guard_before_returning_to_kodi(glass_upgrade, mode, tmp_path, monkeypatch):
    from bobbi_platform import ce_install_ui as ui
    e = glass_upgrade
    if mode == 'recover':
        activate = e.host.activate
        def interrupt(_):
            raise RuntimeError('interrupted')
        e.host.activate = interrupt
        with pytest.raises(RuntimeError, match='interrupted'):
            e.installer.apply(e.candidate)
        assert e.installer._read()['phase'] == 'activation_pending'
        assert e.drop_86.read_bytes() == e.old and not e.reload_calls
        e.host.activate = activate
        assert ui.recover_interactive(e.installer, None, host=e.host)
    elif mode == 'ce2284':
        # Keep the old Python package alive across entry replacement, just
        # as Kodi does for an update started by the installed launcher.
        prefix = 'addons/script.module.bobbi.platform/lib/bobbi_platform/'
        raw = subprocess.check_output(['git', 'archive', '--format=zip', CE2284_COMMIT, '--', prefix], cwd=ROOT)
        frozen = tmp_path / 'launcher2284'
        frozen.mkdir()
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            for name in _ENTRY_BOOTSTRAP_FILES:
                if prefix + name not in archive.namelist():
                    continue
                (frozen / name).write_bytes(archive.read(prefix + name))
        monkeypatch.syspath_prepend(str(tmp_path))
        from launcher2284 import ce_install_ui as old, ce_glass_units as old_units
        launcher = old.Installer(e.addons, e.work, e.host, e.installer.trust)
        old._install_selected(launcher, e.host, e.candidate, 'auto')
        assert old_units.UNIT == e.drop_86.read_bytes() == e.old
        assert gs.refresh_owned(current=lambda: True) is True  # New service's first Cinema visit.
    else:
        ui._install_selected(e.installer, e.host, e.candidate, mode)
    assert e.drop_86.read_bytes() == gs.UNIT
    digest, kind = units.recognize(e.drop_86.read_bytes(), None)
    snapshot = e.storage / ce_installer._GLASS_OPTIN_DIR_REL / digest / 'ce_glass_boot.py'
    assert kind == 'opt_in' and boot.sha(snapshot) == units.GUARD_HASH
    assert snapshot.read_bytes() == (e.addons / ce_installer._GLASS_BOOT_REL).read_bytes()
    receipt = json.loads(e.receipt.read_bytes())
    assert receipt['stage'] == 'confirmed' and receipt['daemon_reloaded'] is True
    assert e.reload_calls == [('systemctl', 'daemon-reload')]


@pytest.mark.parametrize('reload_ok', [True, False])
def test_direct_rollback_after_guard_migration_keeps_older_appearance_usable(glass_upgrade, reload_ok):
    e = glass_upgrade
    e.installer.apply(e.candidate)
    gs.HostOptics(True).enable()
    assert e.drop_86.read_bytes() == gs.UNIT
    e.host.systemctl_runner = lambda cmd: reload_ok
    e.installer.rollback()
    state = e.installer._read()
    assert state['phase'] == 'restored' and state['sequence'] == 2026102284
    assert state['high_watermark'] == 2026102290 and boot.opted_in(e.kodi / 'userdata')
    assert not e.drop_86.exists() and (e.storage / gs.SNAPSHOT).exists() != reload_ok
    if not reload_ok:
        assert state['glass_opt_in']['outcome'] == 'reload_pending'
        e.host.systemctl_runner = lambda cmd: True
        assert e.installer.recover() and not (e.storage / gs.SNAPSHOT).exists()
    assert not e.installer.recover()
    assert (e.user / 'watching').read_text() == 'user-history'


# ---------------------------------------------------------------------------
# REL-01: Conservative guard snapshot retirement & bounded reload confirmation
# ---------------------------------------------------------------------------

def test_rel01_late_admin_comment_keeping_same_guard_retains_unit_and_snapshot(
    tmp_path, signing, ce2209_sources
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    external_unit = gs.UNIT + b'# local admin override added while restore is pending\n'
    real_activate = env.host.activate

    def edit_after_plan(versions):
        real_activate(versions)
        env.drop_86.write_bytes(external_unit)

    env.host.activate = edit_after_plan
    point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(point['name'])

    state = env.installer._read()
    assert state['phase'] == 'complete'
    assert state['glass_opt_in']['outcome'] == 'preserved_external'
    assert state['glass_opt_in']['removed_by_tx'] is False
    assert env.drop_86.read_bytes() == external_unit
    assert snapshot.exists() and snapshot.read_bytes() == current_boot_bytes
    assert env.reload_calls == []


def test_rel01_external_change_during_activation_pending_retains_snapshot_on_recover(
    tmp_path, signing, ce2209_sources
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    real_activate = env.host.activate
    env.host.activate = lambda versions: (_ for _ in ()).throw(RuntimeError('activation rpc down'))
    point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    with pytest.raises(RuntimeError, match='activation rpc down'):
        env.installer.restore_saved(point['name'])
    assert env.installer._read()['phase'] == 'activation_pending'
    assert snapshot.exists()

    env.host.activate = real_activate
    external_unit = gs.UNIT + b'# administrator changed pending unit\n'
    env.drop_86.write_bytes(external_unit)

    assert env.installer.recover() is True
    state = env.installer._read()
    assert state['phase'] == 'complete'
    assert state['glass_opt_in']['outcome'] == 'preserved_external'
    assert env.drop_86.read_bytes() == external_unit
    assert snapshot.exists() and snapshot.read_bytes() == current_boot_bytes
    assert env.reload_calls == []


@pytest.mark.parametrize('failure_mode', ['returns_false', 'raises_runtime', 'raises_timeout'])
def test_rel01_daemon_reload_failure_retains_snapshot_and_recovers_idempotently(
    tmp_path, signing, ce2209_sources, failure_mode
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    def failing_reload(cmd):
        env.reload_calls.append(tuple(cmd))
        if failure_mode == 'raises_runtime':
            raise RuntimeError('systemd dbus busy')
        if failure_mode == 'raises_timeout':
            raise TimeoutError('systemctl timed out')
        return False

    env.host.systemctl_runner = failing_reload
    point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(point['name'])

    # Program restore finishes, owned 86 unlinked, but reload is UNCONFIRMED -> snapshot MUST remain!
    state = env.installer._read()
    assert state['phase'] == 'complete'
    assert not env.drop_86.exists()
    assert state['glass_opt_in']['removed_by_tx'] is True
    assert state['glass_opt_in']['reload_confirmed'] is False
    assert state['glass_opt_in']['outcome'] == 'reload_pending'
    assert snapshot.exists() and snapshot.read_bytes() == current_boot_bytes
    assert len(env.reload_calls) == 1

    # Re-entering recover while reload still fails performs ONE bounded retry and retains snapshot
    assert env.installer.recover() is False
    assert len(env.reload_calls) == 2
    assert snapshot.exists()
    assert env.installer._read()['glass_opt_in']['outcome'] == 'reload_pending'

    # Once systemd reload succeeds, recover() confirms reload and cleans up snapshot once
    env.host.systemctl_runner = lambda cmd: env.reload_calls.append(tuple(cmd)) or True
    assert env.installer.recover() is True
    assert len(env.reload_calls) == 3
    final_state = env.installer._read()
    assert final_state['glass_opt_in']['reload_confirmed'] is True
    assert final_state['glass_opt_in']['outcome'] == 'reverted'
    assert final_state['glass_opt_in'].get('snapshot_cleaned') is True
    assert not snapshot.exists()

    # Subsequent recover() is strictly idempotent (zero extra reload calls)
    assert env.installer.recover() is False
    assert len(env.reload_calls) == 3


def test_rel01_new_external_86_before_pending_reload_confirm_preserves_both(
    tmp_path, signing, ce2209_sources
):
    env = _make_ce_storage_env(tmp_path, signing)
    current_boot_bytes = (ROOT / 'addons' / ce_installer._GLASS_BOOT_REL).read_bytes()
    pkg_old = _build_package(tmp_path / 'ce2209.zip', signing, 2026102209, '1.0.0', ce2209_sources.boot_bytes)
    pkg_new = _build_package(tmp_path / 'ce2241.zip', signing, 2026102241, '2.0.0', current_boot_bytes)
    env.installer.apply(pkg_old)
    env.installer.apply(pkg_new)

    env.drop_86.parent.mkdir(parents=True, exist_ok=True)
    env.drop_86.write_bytes(gs.UNIT)
    snapshot = env.storage / ce_installer._GLASS_OPTIN_DIR_REL / gs.GUARD_HASH / 'ce_glass_boot.py'
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(current_boot_bytes)

    env.host.systemctl_runner = lambda cmd: env.reload_calls.append(tuple(cmd)) or False
    point = next(p for p in env.installer.saved_generations()['points'] if p['sequence'] == 2026102209)
    env.installer.restore_saved(point['name'])
    assert env.installer._read()['glass_opt_in']['outcome'] == 'reload_pending'
    assert snapshot.exists()

    # Admin installs a new custom 86 before pending reload confirmation
    admin_custom = gs.UNIT + b'# recreated by admin\n'
    env.drop_86.write_bytes(admin_custom)
    env.host.systemctl_runner = lambda cmd: env.reload_calls.append(tuple(cmd)) or True
    before_calls = len(env.reload_calls)
    assert env.installer.recover() is True
    assert len(env.reload_calls) == before_calls
    assert env.drop_86.read_bytes() == admin_custom
    assert snapshot.exists() and snapshot.read_bytes() == current_boot_bytes
    assert env.installer._read()['glass_opt_in']['outcome'] == 'preserved_external'
