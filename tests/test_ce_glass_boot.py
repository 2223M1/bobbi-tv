import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('glass_boot', ROOT/'addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py')
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def test_packaged_real_renderer_identity_and_private_snapshot(tmp_path):
    src = ROOT/'addons'/guard.PACKAGED_FILE
    data = src.read_bytes()
    assert data[:6] == b'\x7fELF\x01\x01' and int.from_bytes(data[18:20], 'little') == 40
    assert hashlib.sha256(data).hexdigest() == guard.PACKAGED_RENDERER
    assert guard.REFINED_RENDERER == 'd09f0df617dd7be20ccb6250c920a1c1d8433aac68ccac123a53ae176d99f330'
    source = tmp_path/'candidate.so'
    runtime = tmp_path/'private'
    runtime.mkdir()
    source.write_bytes(data)
    dest = guard.runtime_copy(source, runtime)
    source.write_bytes(b'unapproved replacement')
    assert dest.read_bytes() == data
    assert guard.runtime_copy(source, runtime) is None
    dest.chmod(0o600)


@pytest.mark.parametrize('case,allowed', [
    ('user-only', True), ('older-maintenance', True), ('equal', True),
    ('tie-differs', False), ('newer-unknown', False), ('rollback', False),
    ('pending', False), ('activation', False), ('host-pending', False), ('no-proof', True),
    ('wrong-proof', True), ('wrong-tx', True), ('bad-tree', True), ('bad-vector', False),
    ('low-watermark', False), ('boolean-schema', False), ('mixed-files', False),
    ('changed-layout', True), ('changed-material', False), ('wrong-kodi', False), ('wrong-renderer', False),
    ('changes-during-hash', False),
    ('stock-zip', True), ('stock-without-journal', False), ('stock-rollback', False),
])
def test_normal_zip_has_its_own_completed_generation(tmp_path, monkeypatch, case, allowed):
    from test_r3_glass_migration_and_qualify import (
        stage_post_2185_install, populate_qualified_lib_dir, populate_qualified_proc,
        build_synthetic_elf32, build_arm_attributes,
    )
    seq = 2026102256
    addons, state, journal = stage_post_2185_install(tmp_path / 'storage', sequence=seq)
    user = json.loads(journal.read_text())
    proof = journal.parent / user['tx'] / 'complete.json'
    completion = json.loads(proof.read_text())
    versions = user['versions']
    exe = tmp_path / 'kodi.bin'
    exe.write_bytes(build_synthetic_elf32(e_type=2, arm_attrs=build_arm_attributes()))
    libraries = populate_qualified_lib_dir(tmp_path / 'lib')
    proc = populate_qualified_proc(tmp_path / 'proc')
    if case in ('older-maintenance', 'newer-unknown', 'equal', 'tie-differs'):
        previous = {'older-maintenance': seq-1, 'newer-unknown': seq+1}.get(case, seq)
        stored = dict(versions)
        if case == 'tie-differs':
            stored['skin.bobbi.cinema'] = '99'
        state.write_text(json.dumps(dict(sequence=previous, versions=stored)))
    if case in ('rollback', 'stock-rollback'):
        user['phase'] = 'restored'
    if case == 'pending':
        user['phase'] = 'switching'
    if case == 'activation':
        user['phase'] = 'activation_pending'
    if case == 'host-pending':
        user['host_pending'] = 'restore'
    if case == 'wrong-proof':
        completion['sequence'] -= 1
    if case == 'wrong-tx':
        completion['tx'] = '2' * 32
    if case == 'bad-tree':
        completion['trees'] = {'../other': 'x'}
    if case == 'bad-vector':
        user['items'] *= 2
    if case == 'low-watermark':
        user['high_watermark'] -= 1
    if case == 'boolean-schema':
        user['schema'] = True
    journal.write_text(json.dumps(user))
    if case == 'no-proof':
        proof.unlink()
    else:
        proof.write_text(json.dumps(completion))
    lib = addons / guard.PACKAGED_FILE
    if case == 'mixed-files':
        (addons / 'skin.bobbi.cinema/addon.xml').write_text('<addon id="skin.bobbi.cinema" version="99"/>')
    if case == 'changed-layout':
        (addons / 'skin.bobbi.cinema/1080p/Variables.xml').write_text('<drift/>')
    if case == 'changed-material':
        manifest = json.loads((addons / guard.GLASS_ASSETS_FILE).read_text())
        binary = next(path for path in manifest['materials'] if not path.endswith('.xml'))
        (addons / binary).write_bytes(b'changed')
    if case == 'wrong-kodi':
        exe.write_bytes(b'not an ELF')
    if case == 'wrong-renderer':
        lib.write_bytes(b'unknown')
    if case == 'stock-without-journal':
        journal.unlink()
        state.write_text(json.dumps(user))
    if case == 'changes-during-hash':
        digest = guard.sha
        def change(path):
            if path == lib:
                journal.write_text(json.dumps(dict(user, phase='restoring')))
            return digest(path)
        monkeypatch.setattr(guard, 'sha', change)
    # Only the committed installation journal is authoritative for loading;
    # complete.json is a cleanup receipt and must not be consumed here.
    record = guard._record

    def read_record(path, *args):
        assert path != proof
        return record(path, *args)

    monkeypatch.setattr(guard, '_record', read_record)
    result = guard.verified_module(state, addons, exe, lib, installation=journal,
                                   lib_dirs=(libraries,), proc_root=proc)
    assert (result == lib) is allowed


@pytest.mark.parametrize('sequence', [2026102156, 2026102175, 2026102180, 2026102185])
def test_pre_manifest_receipts_never_select_a_legacy_renderer(tmp_path, sequence):
    from test_r3_glass_migration_and_qualify import stage_post_2185_install
    addons, state, journal = stage_post_2185_install(tmp_path, sequence=sequence)
    assert guard.verified_module(state, addons, tmp_path / 'kodi.bin', installation=journal) is None
