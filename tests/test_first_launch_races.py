import ast
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import threading
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'


def test_widget_profile_mkdir_is_atomic_and_idempotent(tmp_path):
    tree = ast.parse((PLUGIN / 'lib/db/cached.py').read_text(encoding='utf-8'))
    top_level_mkdirs = [node for node in tree.body if isinstance(node, ast.Expr)
                        and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                        and node.value.func.attr == 'makedirs']
    assert top_level_mkdirs == [], 'cached.py must not perform os.makedirs at import time'
    mkdir_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Attribute) and node.func.attr == 'makedirs']
    assert len(mkdir_calls) >= 1
    for call in mkdir_calls:
        assert any(k.arg == 'exist_ok' and isinstance(k.value, ast.Constant) and k.value.value is True
                   for k in call.keywords)
    resolver = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == '_resolve_addon_data')
    directory = str(tmp_path / 'first/profile')
    namespace = {
        'PY3': True,
        '_DEFAULT_ADDON_ID': 'plugin.video.bobbi',
        'os': os,
        'translatePath': lambda value: value,
        'xbmcaddon': type('AddonMod', (), {
            'Addon': staticmethod(lambda _id=None: type('A', (), {
                'getAddonInfo': lambda self, key: directory,
            })()),
        })(),
    }
    exec(compile(ast.Module(body=[resolver], type_ignores=[]), '<actual-cache-startup>', 'exec'), namespace)
    barrier = threading.Barrier(16)
    def start(_):
        barrier.wait(timeout=5)
        assert namespace['_resolve_addon_data'](create=True) == directory
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(start, range(16)))
    assert Path(directory).is_dir()


def test_optional_trakt_secrets_have_valid_empty_defaults():
    root = ET.parse(PLUGIN / 'resources/settings.xml')
    for name in ('trakt_client','trakt_secret'):
        node = root.find(".//setting[@id='%s']" % name)
        assert not node.find('default').text
        assert node.findtext('constraints/allowempty') == 'true'


def test_no_unguarded_makedirs_remain_in_plugin():
    for path in (PLUGIN / 'lib').rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8-sig'))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'makedirs':
                assert any(k.arg == 'exist_ok' and isinstance(k.value, ast.Constant) and k.value.value is True
                           for k in node.keywords), str(path)
