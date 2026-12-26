"""The entry ZIP must run on a blank stock profile with no installed script.module packages."""
import ast
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from bobbi_platform.ce_install_ui import _ENTRY_BOOTSTRAP_FILES

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('android', [True, False])
def test_isolated_stock_entry_has_all_local_control_dependencies(tmp_path, android):
    build = ast.parse((ROOT / 'tools/build_ce_entry.py').read_text(encoding='utf-8'))
    inventory = next(ast.literal_eval(node.value) for node in build.body
                     if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == 'BOOTSTRAP')
    assert inventory == _ENTRY_BOOTSTRAP_FILES and 'direct_http.py' in inventory
    entry = tmp_path / 'addons/script.bobbi.start'
    target = entry / 'bootstrap/bobbi_platform'
    target.mkdir(parents=True)
    shutil.copyfile(ROOT / 'addons/script.bobbi.start/default.py', entry / 'default.py')
    for name in inventory:
        shutil.copyfile(ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform' / name, target / name)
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
