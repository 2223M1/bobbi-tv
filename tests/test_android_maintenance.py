"""The entry ZIP must run on a blank stock profile with no installed script.module packages."""
from pathlib import Path
import shutil
from zipfile import ZipFile
import subprocess
import sys

import pytest

from bobbi_platform.ce_install_ui import _ENTRY_BOOTSTRAP_FILES

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))


@pytest.mark.parametrize('android', [True, False])
@pytest.mark.parametrize('prior_installer', [False, True])
def test_isolated_stock_entry_has_all_local_control_dependencies(tmp_path, android, prior_installer):
    from build_ce_entry import BOOTSTRAP as inventory
    assert inventory == _ENTRY_BOOTSTRAP_FILES and 'direct_http.py' in inventory
    entry = tmp_path / 'addons/script.bobbi.start'
    target = entry / 'bootstrap/bobbi_platform'
    target.mkdir(parents=True)
    platform = ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform'
    if prior_installer:
        # The CE2255 writer copies the entire entry and this exact fixed list.
        # It cannot discover a new platform import during an online upgrade.
        from build_release import archive, files
        legacy = ('__init__ bootstrap_i18n ce_installer ce_install_ui android_ui ce_storage ce_recovery '
                  'offline_updates catalog_compatibility optimization updates upstream_addons signatures '
                  'paths kodi playback capabilities runtime instance_lock online_updates online_transport '
                  'online_partial online_components')
        originals = {name + '.py' for name in legacy.split()} | {'release_trust.json'}
        source = ROOT / 'addons/script.bobbi.start'
        archive(source, files(source), tmp_path / 'entry.zip')
        with ZipFile(tmp_path / 'entry.zip') as entry_zip:
            entry_zip.extractall(entry.parent)
        for name in originals:
            shutil.copyfile(platform / name, target / name)
        assert {p.name for p in target.iterdir()} == set(inventory)
        assert all((target / name).read_bytes() == (platform / name).read_bytes() for name in inventory)
    else:
        shutil.copyfile(ROOT / 'addons/script.bobbi.start/default.py', entry / 'default.py')
        for name in inventory:
            shutil.copyfile(platform / name, target / name)
    script = r'''
import importlib, runpy, socket, sys, types
from pathlib import Path
root = Path(sys.argv[1])
android = sys.argv[2] == 'True'
entry = root / 'addons/script.bobbi.start'
def forbidden(*args, **kwargs):
    raise AssertionError('Unexpected network, APK, dialog or external dependency')
def addon(name):
    assert name == 'script.bobbi.start'
    return types.SimpleNamespace(getAddonInfo=lambda key: str(entry))
def translate(name):
    for prefix, folder in [('special://home/', root), ('special://masterprofile/', root / 'userdata'),
                           ('special://profile/', root / 'userdata')]:
        if name.startswith(prefix):
            return str(folder / name[len(prefix):])
    raise AssertionError(name)
socket.create_connection = forbidden
sys.modules['xbmcaddon'] = types.SimpleNamespace(Addon=addon)
sys.modules['xbmc'] = types.SimpleNamespace(Monitor=object, LOGERROR=3, LOGWARNING=2,
    getCondVisibility=lambda flag: android and flag == 'System.Platform.Android',
    executeJSONRPC=forbidden, executebuiltin=forbidden, log=forbidden)
sys.modules['xbmcgui'] = types.SimpleNamespace(Dialog=forbidden)
sys.modules['xbmcvfs'] = types.SimpleNamespace(translatePath=translate, exists=forbidden)
sys.argv = [str(entry / 'default.py'), 'auto']
runpy.run_path(sys.argv[0], run_name='__main__')
from bobbi_platform import ce_install_ui as ui, runtime, direct_http
for name in ui._ENTRY_BOOTSTRAP_FILES:
    if name.endswith('.py') and name != '__init__.py':
        module = importlib.import_module('bobbi_platform.' + name[:-3])
        assert Path(module.__file__).resolve().parent == entry / 'bootstrap/bobbi_platform'
assert 'bobbi_core' not in sys.modules
assert not (root / 'addons/script.module.bobbi.platform').exists()
assert not list(root.rglob('installation.json'))
print('stock entry complete')
'''
    child = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', script, str(tmp_path.resolve()), str(android)],
                           timeout=15, capture_output=True, text=True)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == 'stock entry complete'


def test_bootstrap_rejects_different_bytes_from_the_two_signed_components(tmp_path):
    from bobbi_platform.ce_entry import _extract_expected_entry_tree, ENTRY_EXTENSIONS
    from bobbi_platform.updates import UpdateError
    from build_release import archive, files
    start = ROOT / 'addons/script.bobbi.start'
    platform = ROOT / 'addons/script.module.bobbi.platform'
    archive(start, files(start), tmp_path / 'start.zip')
    start_bytes = (tmp_path / 'start.zip').read_bytes()
    from xml.etree import ElementTree
    addon = dict(id=start.name, version=ElementTree.parse(start/'addon.xml').getroot().get('version'))

    def assemble(corrupt=None):
        target = tmp_path / 'platform.zip'
        with ZipFile(target, 'w') as bundle:
            for name in _ENTRY_BOOTSTRAP_FILES:
                path = platform / 'lib/bobbi_platform' / name
                data = b'wrong' if name == corrupt else path.read_bytes()
                bundle.writestr(platform.name + '/lib/bobbi_platform/' + name, data)
        return _extract_expected_entry_tree(start_bytes, addon, target.read_bytes(), dict(id=platform.name))

    correct = assemble()
    assert all(('bootstrap','bobbi_platform',name) in correct for name in ENTRY_EXTENSIONS)
    for name in ENTRY_EXTENSIONS:
        with pytest.raises(UpdateError, match='ENTRY_BOOTSTRAP_INCOMPLETE'):
            assemble(name)


@pytest.mark.parametrize('reader,version,has_reader,allowed', [
    ('sound_theme.py', '0.2.181', False, True), ('sound_theme.py', '0.2.181', True, False),
    ('sound_theme.py', '0.2.182', False, False), ('subtitle_defaults.py', '0.2.202', False, True),
    ('subtitle_defaults.py', '0.2.202', True, False), ('subtitle_defaults.py', '0.2.203', False, False)])
def test_only_matching_old_launchers_may_omit_a_reader(tmp_path, reader, version, has_reader, allowed):
    from bobbi_platform.ce_entry import _extract_expected_entry_tree
    from bobbi_platform.updates import UpdateError
    entry, platform = 'script.bobbi.start', 'script.module.bobbi.platform'
    with ZipFile(tmp_path / 'launcher.zip', 'w') as target:
        target.writestr(entry + '/addon.xml', b'')
        target.writestr(entry + '/default.py', b'')
        if has_reader:
            target.writestr(entry + '/bootstrap/bobbi_platform/' + reader, b'reader')
    with ZipFile(tmp_path / 'platform.zip', 'w') as target:
        for name in _ENTRY_BOOTSTRAP_FILES:
            if name != reader:
                target.writestr(platform + '/lib/bobbi_platform/' + name, b'old')
    def assemble():
        return _extract_expected_entry_tree((tmp_path / 'launcher.zip').read_bytes(), dict(id=entry, version=version),
                                            (tmp_path / 'platform.zip').read_bytes(), dict(id=platform))
    if allowed:
        assert ('bootstrap', 'bobbi_platform', reader) not in assemble()
    else:
        with pytest.raises(UpdateError, match='ENTRY_BOOTSTRAP_INCOMPLETE'):
            assemble()
