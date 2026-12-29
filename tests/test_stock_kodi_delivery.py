"""Stock Kodi delivery checks run against ZIP bytes, never a Kodi installation."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
from zipfile import ZipFile, ZipInfo

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import check_stock_kodi as gate
import vendor_official_addons as vendors


ADDON = 'plugin.video.bobbi'
META = b'<addon id="plugin.video.bobbi" version="1.0.0"/>'
FILES = {'addon.xml': META, 'code.py': b'print("fixture")\n'}


def package(files, *, addon=ADDON):
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        for name, value in files.items():
            archive.writestr(name if isinstance(name, ZipInfo) else addon + '/' + name, value)
    return stream.getvalue()


def repository(root, *, files=FILES, source_check=False):
    payload = package(files)
    path = root / ADDON / (ADDON + '-1.0.0.zip')
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    row = dict(id=ADDON, version='1.0.0', file=path.relative_to(root).as_posix(),
               bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    manifest = dict(version='fixture', components=[row])
    if source_check:
        manifest.update(channel='source-check', installable=False)
    (root / 'manifest.json').write_text(json.dumps(manifest))
    inventory = {ADDON: {k: hashlib.sha256(v).hexdigest() for k, v in files.items() if isinstance(k, str)}}
    return path, manifest, inventory


def test_verification_never_writes_into_an_application_or_a_user_profile(tmp_path):
    path, _, inventory = repository(tmp_path)
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result = gate.check_repository(tmp_path, source_check=False, inventory=inventory)
    assert result == {'components': 1, 'source_check': False, 'host_modified': False}
    assert before == {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    for folder in ('system', 'portable_data', 'userdata'):
        (tmp_path / folder).mkdir()
        with pytest.raises(ValueError, match='host or profile'):
            gate.check_repository(tmp_path, source_check=False, inventory=inventory)
        (tmp_path / folder).rmdir()
    assert path.read_bytes() == before[path] and not (tmp_path / 'addons').exists()


@pytest.mark.parametrize('source_check', [True, False])
def test_ci_artifacts_and_installable_repositories_are_not_interchangeable(tmp_path, source_check):
    _, _, inventory = repository(tmp_path, source_check=source_check)
    assert gate.check_repository(tmp_path, source_check=source_check, inventory=inventory)['components'] == 1
    with pytest.raises(ValueError):
        gate.check_repository(tmp_path, source_check=not source_check, inventory=inventory)


@pytest.mark.parametrize('damage', ['../outside.zip', 'C:/outside.zip', 'duplicate-id', 'bad-hash',
                                    'archive-grew', 'wrong-layout', 'false-size', 'changed-id'])
def test_missing_stale_and_redirected_packages_fail_closed(tmp_path, damage):
    path, manifest, inventory = repository(tmp_path)
    row = manifest['components'][0]
    if damage == 'duplicate-id':
        manifest['components'].append(row)
    elif damage == 'bad-hash':
        row['sha256'] = '0' * 64
    elif damage == 'archive-grew':
        path.write_bytes(path.read_bytes() + b'changed')
    elif damage == 'wrong-layout':
        inventory[ADDON].pop('code.py')
    elif damage == 'false-size':
        row['bytes'] = True
    elif damage == 'changed-id':
        row['id'] = 'kodi'
    else:
        row['file'] = damage
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        gate.check_repository(tmp_path, source_check=False, inventory=inventory)
    assert not (tmp_path / 'addons').exists()


@pytest.mark.parametrize(('name', 'value'), [
    ('Code.py', b'case alias'), ('../outside.py', b''), ('dir//a.py', b''), ('unsafe\\alias.py', b''),
    ('popup.py', b"getCondVisibility('System.HasModalDialog')"),
    ('Timers.xml', b'<start>!System.HasModalDialog</start>'),
    ('probe.py', b'rpc("Player.BobiState", {})'), ('command.xml', b'Player.OnBobiWindow'),
    ('setup.py', b'request("System.BobiAndroid")'),
    ('system/addon-manifest.xml', b'<addons/>'), ('userdata/guisettings.xml', b'<settings/>'),
    ('bin/kodi.bin', b'payload'), ('host/kodi.exe', b'payload'), ('lib/arm64-v8a/libkodi.so', b'payload'),
    ('resources/libbobbi_liquid_glass.so', b'wrong path'), ('lib/host.patch', b'diff'),
    ('bootloader.conf', b'arg'), ('resources/host.apk', b'apk'), ('upstream.zip', b'zip'),
    ('disguised.png', b'\x7fELF'), ('hidden.xml', b'MZ\x90\x00'), ('host.py', b'PK\x03\x04'),
    ('install.py', b"open('/usr/lib/kodi/kodi.bin', 'wb')"), ('install.xml', b'mount --bind other /usr/lib/kodi'),
    ('install.py', b"Path('/flash/config.ini').write_text('arg')"),
    ('entry.py', b"unit = 'BindReadOnlyPaths=/tmp/kodi.bin:/usr/lib/kodi/kodi.bin'"),
    ('entry.py', b"unit = 'ExecStart=/usr/bin/python3 /x/launch.py'"),
    ('entry.py', b"env = 'LD_PRELOAD=/tmp/other.so'"), ('payload.txt', b'\x7fELF'),
    ('entry.py', b"os.environ['LD_PRELOAD'] = '/tmp/overlay.so'"),
    ('entry.py', b"os.putenv('LD_PRELOAD', '/tmp/overlay.so')"),
    ('payload.py', b'diff --git a/xbmc/test.cpp b/xbmc/test.cpp'),
])
def test_member_checks_survive_even_if_the_outer_inventory_was_refreshed(tmp_path, name, value):
    _, _, inventory = repository(tmp_path, files={**FILES, name: value})
    with pytest.raises(ValueError):
        gate.check_repository(tmp_path, source_check=False, inventory=inventory)


@pytest.mark.parametrize('mode', [0o120777, 0o100755, 0o060000])
def test_component_cannot_install_links_devices_or_executable_programs(mode):
    item = ZipInfo(ADDON + '/entry.py')
    item.external_attr = mode << 16
    with ZipFile(BytesIO(package({**FILES, item: b'data'}))) as archive:
        with pytest.raises(ValueError, match='Unsafe'):
            gate.check_component(archive, ADDON, '1.0.0')


@pytest.mark.parametrize('meta', [b'<addon id="kodi" version="1.0.0"/>',
                                  b'<addon id="plugin.video.bobbi" version="9.0.0"/>'])
def test_wrong_identity_or_version_is_rejected(meta):
    with ZipFile(BytesIO(package({'addon.xml': meta}))) as archive:
        with pytest.raises(ValueError, match='metadata'):
            gate.check_component(archive, ADDON, '1.0.0')


@pytest.mark.parametrize('point,attrs', [
    ('xbmc.python.module', 'library="/system/imports"'),
    ('xbmc.service', 'library="../startup.py"'),
    ('xbmc.python.script', 'library="special://xbmc/system/patch.py"'),
    ('xbmc.python.script', 'library_linux="libnative.so"'),
    ('xbmc.subtitle.module', 'library="special://xbmc/system/patch.py"'),
    ('xbmc.subtitle.module', 'library="missing.py"'),
    ('xbmc.python.subtitles', 'library="code.py"'),
    ('xbmc.playercorefactory', 'library="libkodi.so"'),
])
def test_no_host_or_native_entrypoint_declared_in_metadata(point, attrs):
    meta = f'<addon id="{ADDON}" version="1.0.0"><extension point="{point}" {attrs}/></addon>'
    with ZipFile(BytesIO(package({**FILES, 'addon.xml': meta}))) as archive:
        with pytest.raises(ValueError):
            gate.check_component(archive, ADDON, '1.0.0')


def test_stock_subtitle_service_uses_the_checked_local_script():
    name = 'script.bobbi.opensubtitles'
    path = ROOT / 'addons' / name
    import xml.etree.ElementTree as ET
    meta = ET.parse(path / 'addon.xml').getroot()
    assert meta.find("./extension[@point='xbmc.subtitle.module']").get('library') == 'script.py'
    files = {filename: (path / filename).read_bytes() for filename in ('addon.xml', 'script.py')}
    with ZipFile(BytesIO(package(files, addon=name))) as archive:
        gate.check_component(archive, name, meta.get('version'))


def test_only_the_reviewed_armhf_renderer_and_language_archive_are_accepted():
    for name in (gate.RENDERER, gate.LANGUAGE):
        payload = (ROOT / 'addons' / name).read_bytes()
        gate._payload(name, payload)
        with pytest.raises(ValueError):
            gate._payload(name, payload[:-1] + bytes([payload[-1] ^ 1]))
    boot = (ROOT / 'addons' / gate.GLASS_BOOT).read_bytes()
    gate._payload(gate.GLASS_BOOT, boot)
    with pytest.raises(ValueError, match='injection'):
        gate._payload(gate.GLASS_BOOT, boot + b'\nLD_PRELOAD=other.so')


def test_current_checkout_delivers_a_kodi_zip_without_host_sources_or_an_ssh_dependency():
    import xml.etree.ElementTree as ET
    meta = ET.parse(ROOT / 'addons/script.bobbi.start/addon.xml').getroot()
    assert meta.find("./extension[@point='xbmc.python.script']").get('library') == 'default.py'
    assert {node.get('addon') for node in meta.findall('./requires/import')} == {'xbmc.python', 'script.module.pycryptodome'}
    # An upgraded checkout may retain empty directories and ignored bytecode.
    assert not [path for path in (ROOT / 'native').rglob('*') if path.is_file()
                and not (path.suffix == '.pyc' and '__pycache__' in path.parts)]
    for name in ('ce_native_update.py', 'configure_windows_acceptance.py', 'restore_native_client.py'):
        assert not (ROOT / 'tools' / name).exists()
    for base in ('addons', 'third_party/addons'):
        for root in (ROOT / base).glob('*/addon.xml'):
            for path in root.parent.rglob('*'):
                if (not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc'
                        or path.name == 'tmdb-project.json'):
                    continue
                gate._payload(path.relative_to(ROOT / base).as_posix(), path.read_bytes())


def test_ci_preserves_mesa_helper_http_and_stock_zip_checks():
    workflow = (ROOT / '.github/workflows/verify.yml').read_text(encoding='utf-8')
    assert 'python -B tools/ci.py' in workflow
    runner = (ROOT / 'tools/ci.py').read_text(encoding='utf-8')
    for command in ('tools/check_stock_kodi.py', '--source-check', 'tools/check_repository.py',
                    'tests/private_baseline', 'tests/preparation_regression', 'android/tests'):
        assert command in runner
    for command in ('ui/liquid_glass/test_resume.sh', 'tools/check_http_runtime_matrix.py'):
        assert command in workflow
    assert 'run_ci_gate.py' not in workflow and 'native/tests/' not in workflow


def test_official_omega_import_respects_the_current_lock_and_preserves_local_edits(tmp_path):
    addon = 'script.module.routing'
    version = '0.2.3+matrix.1'
    files = {'addon.xml': f'<addon id="{addon}" version="{version}"/>'.encode(), 'lib/module.py': b'pass'}
    data = package(files, addon=addon)
    name = addon + '-' + version + '.zip'
    (tmp_path / name).write_bytes(data)
    record = dict(version=version, archive_url=vendors.MIRROR + addon + '/' + name,
                  archive_sha256=hashlib.sha256(data).hexdigest(), archive_bytes=len(data),
                  files={key: hashlib.sha256(value).hexdigest() for key, value in files.items()})
    destination = tmp_path / 'vendors'
    assert vendors.restore(addon, record, destination, archives=tmp_path) == 2
    assert vendors.restore(addon, record, destination, archives=tmp_path) == 0
    edited = destination / addon / 'lib/module.py'
    edited.write_bytes(b'edit')
    with pytest.raises(ValueError, match='vendor edit'):
        vendors.restore(addon, record, destination, archives=tmp_path)
    assert edited.read_bytes() == b'edit'
    (tmp_path / name).write_bytes(b'changed')
    with pytest.raises(ValueError, match='differs from lock'):
        vendors.restore(addon, record, destination, archives=tmp_path)
