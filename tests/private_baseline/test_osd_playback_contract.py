"""Stock OSD packaging and independent script entry checks."""
import builtins
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import zipfile

import pytest

from test_ce_general_installer import environment, signing

ROOT = Path(__file__).resolve().parents[2]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'
BOBBI = ROOT / 'addons/plugin.video.bobbi'
SCRIPTS = ROOT / 'third_party/addons/script.skinvariables/resources/lib'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.fixture(scope='module')
def packaged_osd(tmp_path_factory):
    """Use the release archiver on the complete real addon, not a hand-built ZIP."""
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(ROOT / 'tools'))
        builder = load('osd_delivery_release_builder', ROOT / 'tools/build_release.py')
        inventory = builder.files(BOBBI)
        path = tmp_path_factory.mktemp('owned-osd-package') / 'plugin.video.bobbi.zip'
        builder.archive(BOBBI, inventory, path)
    return SimpleNamespace(path=path, inventory=inventory,
        version=ET.parse(BOBBI / 'addon.xml').getroot().get('version'))


def test_real_release_zip_contains_owned_osd_and_matches_reviewed_inventory(packaged_osd):
    reviewed = json.loads((ROOT / 'release/source-inventory.json').read_text(encoding='utf-8'))
    assert packaged_osd.inventory == reviewed['components']['plugin.video.bobbi']
    with zipfile.ZipFile(packaged_osd.path) as archive:
        assert set(archive.namelist()) == {'plugin.video.bobbi/' + name for name in packaged_osd.inventory}
        for name in ('osd.py', 'lib/services/osd_playback.py', 'lib/services/standard_osd.py', 'lib/services/osd_tracks.py', 'lib/services/osd_session.py', 'lib/router.py', 'addon.xml'):
            raw = archive.read('plugin.video.bobbi/' + name)
            assert hashlib.sha256(raw).hexdigest() == packaged_osd.inventory[name]
        addon = ET.fromstring(archive.read('plugin.video.bobbi/addon.xml'))
        assert addon.find("extension[@point='xbmc.python.script']").get('library') == 'osd.py'
        imports = {node.get('addon') for node in addon.findall('requires/import')}
        assert {'script.module.bobbi.core', 'script.module.bobbi.platform'} <= imports
        assert 'script.skinvariables' not in imports and 'script.module.jurialmunkey' not in imports


@pytest.mark.parametrize('upstream_version', ['original', '99.0.0'])
def test_signed_install_preserves_upstream_and_installed_owned_osd_still_runs(
        environment, signing, packaged_osd, monkeypatch, upstream_version):
    """Use real ZIP, installer and dependency handling with a simulated Kodi host."""
    import test_ce_general_installer as installer_tests
    from bobbi_platform.ce_install_ui import KodiHost
    from bobbi_platform.upstream_addons import UPSTREAM_COMPONENTS

    env = environment
    for name in UPSTREAM_COMPONENTS:
        shutil.copy2(ROOT / 'third_party/addons' / name / 'addon.xml', env.addons / name / 'addon.xml')
    vendor = env.addons / 'script.skinvariables'
    shutil.copytree(ROOT / 'third_party/addons/script.skinvariables', vendor, dirs_exist_ok=True)
    if upstream_version != 'original':
        manifest = ET.parse(vendor / 'addon.xml')
        manifest.getroot().set('version', upstream_version)
        manifest.write(vendor / 'addon.xml', encoding='utf-8')
    version_before = ET.parse(vendor / 'addon.xml').getroot().get('version')

    def vendor_hashes():
        return {path.relative_to(vendor).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in vendor.rglob('*') if path.is_file()}

    before = vendor_hashes()
    assert 'resources/lib/bobbi_playback.py' not in before
    assert 'bobbi_osd' not in (vendor / 'resources/lib/script.py').read_text(encoding='utf-8')
    dependency_host = KodiHost.__new__(KodiHost)

    def details(name):
        if name == 'script.module.pycryptodome':
            return dict(version='3.4.3', enabled=True)
        path = env.addons / name / 'addon.xml'
        return dict(version=ET.parse(path).getroot().get('version'), enabled=True) if path.exists() else None

    dependency_host.details = details
    dependency_host.xbmc = SimpleNamespace(executebuiltin=lambda *args: pytest.fail('Existing upstream must be preserved'))

    def dependencies(stage):
        env.calls.append('dependencies')
        dependency_host.dependencies(stage)

    env.host.dependencies = dependencies
    original_archive = installer_tests.archive
    monkeypatch.setattr(installer_tests, 'archive', lambda name, version:
        packaged_osd.path.read_bytes() if name == 'plugin.video.bobbi' else original_archive(name, version))
    owned_versions = {p.parent.name: ET.parse(p).getroot().get('version') for p in (ROOT / 'addons').glob('*/addon.xml')}
    bundle = installer_tests.package(env.root / 'owned-osd-signed.zip', signing, version=packaged_osd.version, versions=owned_versions)
    env.installer.apply(bundle)
    assert env.calls == ['dependencies', 'quiesce', 'refresh', 'verify', 'activate']
    assert vendor_hashes() == before
    assert details('script.skinvariables')['version'] == version_before
    assert (vendor / 'origin').read_text() == 'original-kodi-repository'

    installed = env.addons / 'plugin.video.bobbi'
    for name in ('osd.py', 'lib/services/osd_playback.py', 'lib/services/standard_osd.py', 'lib/services/osd_tracks.py', 'lib/services/osd_session.py', 'lib/router.py', 'addon.xml'):
        assert hashlib.sha256((installed / name).read_bytes()).hexdigest() == packaged_osd.inventory[name]
    original_import = builtins.__import__

    def no_vendor_import(name, *args, **kwargs):
        if name.startswith(('jurialmunkey', 'resources.lib')):
            raise AssertionError('Installed owned OSD imported a vendor helper: ' + name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', no_vendor_import)
    installed_osd = load('installed_owned_osd', installed / 'lib/services/osd_playback.py')
    seen = []
    monkeypatch.setattr(installed_osd, 'run', lambda **params: seen.append(params))
    monkeypatch.setattr(installed_osd, '_notice', seen.append)
    monkeypatch.syspath_prepend(str(installed))
    monkeypatch.setitem(sys.modules, 'lib.services.osd_playback', installed_osd)
    boot_gate = load('installed_owned_osd_boot_gate', installed / 'lib/boot_gate.py')
    monkeypatch.setitem(sys.modules, 'lib.boot_gate', boot_gate)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda path: str(env.work / 'installation.json')))
    assert boot_gate.ready()
    entry = load('installed_owned_osd_entry', installed / 'osd.py')
    entry.main(['bobbi_osd=audio_delay'])
    entry.main(['bobbi_osd=audio_delay', 'bobbi_osd=stop'])
    entry.main(['bobbi_osd=apply', 'token=untrusted'])
    assert seen == [{'bobbi_osd': 'audio_delay'}, 'rejected', 'rejected']
    assert vendor_hashes() == before
    monkeypatch.setattr(boot_gate, 'ready', lambda: False)
    entry.main(['bobbi_osd=stop'])
    assert len(seen) == 3


def test_owned_script_declares_runtime_dependencies_and_vendor_is_not_bobbi_owner():
    addon = ET.parse(BOBBI / 'addon.xml').getroot()
    imports = {node.get('addon') for node in addon.findall('requires/import')}
    assert {'script.module.bobbi.core', 'script.module.bobbi.platform'} <= imports
    assert addon.find("extension[@point='xbmc.python.script']").get('library') == 'osd.py'
    vendor = ET.parse(SCRIPTS.parent.parent / 'addon.xml').getroot()
    vendor_imports = {node.get('addon') for node in vendor.findall('requires/import')}
    assert not {'script.module.bobbi.core', 'script.module.bobbi.platform'} & vendor_imports
    assert "'bobbi_osd':" not in (SCRIPTS / 'script.py').read_text()
    assert not (SCRIPTS / 'bobbi_playback.py').exists()
    assert 'bobbi_playback' not in (SCRIPTS / 'lists/playerstreams.py').read_text()
    assert 'bobbi_playback' not in (SCRIPTS / 'method.py').read_text()
