"""Wave 4 verification: zero-IO lazy stores, decoupled PickleDatabase, and ui_properties."""
from datetime import timedelta
import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'
CORE = ROOT / 'addons/script.module.bobbi.core/lib'
PLATFORM = ROOT / 'addons/script.module.bobbi.platform/lib'


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_zero_io_import_of_cached_kodi_utils_and_general_utils():
    """Importing cached, kodi.utils, and general.utils performs zero IO."""
    script = '''
import os, pickle, sqlite3, sys
from types import ModuleType, SimpleNamespace

calls = []

def _fail(name):
    def _boom(*args, **kwargs):
        calls.append((name, args, kwargs))
        raise AssertionError(f"Unexpected import-time IO: {name}({args!r}, {kwargs!r})")
    return _boom

os.makedirs = _fail("os.makedirs")
sqlite3.connect = _fail("sqlite3.connect")
pickle.load = _fail("pickle.load")

xbmc = ModuleType("xbmc")
xbmc.LOGDEBUG = 0
xbmc.LOGINFO = 1
xbmc.LOGWARNING = 2
xbmc.LOGERROR = 3
xbmc.PLAYLIST_VIDEO = 1
xbmc.PlayList = _fail("xbmc.PlayList")
xbmc.getCondVisibility = lambda expr: False
xbmc.getSupportedMedia = lambda kind: ".mkv|.mp4"
xbmc.log = lambda *a, **kw: None

xbmcaddon = ModuleType("xbmcaddon")
class _Addon:
    def __init__(self, addon_id=None):
        self.addon_id = addon_id or "plugin.video.bobbi"
    def getAddonInfo(self, key):
        return {
            "id": self.addon_id,
            "path": "/fake/addon",
            "profile": "special://profile/addon_data/plugin.video.bobbi",
            "icon": "/fake/icon.png",
            "version": "1.0.0",
            "name": "Bobbi",
        }.get(key, "")
    def getSetting(self, key):
        return ""
xbmcaddon.Addon = _fail("xbmcaddon.Addon")

xbmcgui = ModuleType("xbmcgui")
class _Window:
    def __init__(self, *a, **kw): pass
    def getProperty(self, k): return ""
    def setProperty(self, k, v): pass
    def clearProperty(self, k): pass
class _WindowXML(_Window): pass
class _WindowXMLDialog(_Window): pass
class _Dialog: pass
class _DialogProgress: pass
class _DialogProgressBG: pass
class _ListItem:
    def __init__(self, *a, **kw): pass
xbmcgui.Window = _Window
xbmcgui.WindowXML = _WindowXML
xbmcgui.WindowXMLDialog = _WindowXMLDialog
xbmcgui.Dialog = _Dialog
xbmcgui.DialogProgress = _DialogProgress
xbmcgui.DialogProgressBG = _DialogProgressBG
xbmcgui.ListItem = _ListItem

xbmcplugin = ModuleType("xbmcplugin")
xbmcplugin.addDirectoryItem = lambda *a, **kw: True
xbmcplugin.addDirectoryItems = lambda *a, **kw: True
xbmcplugin.endOfDirectory = lambda *a, **kw: None
xbmcplugin.setContent = lambda *a, **kw: None
xbmcplugin.setPluginCategory = lambda *a, **kw: None
xbmcplugin.setResolvedUrl = lambda *a, **kw: None

xbmcvfs = ModuleType("xbmcvfs")
xbmcvfs.translatePath = _fail("xbmcvfs.translatePath")
xbmcvfs.mkdirs = _fail("xbmcvfs.mkdirs")
xbmcvfs.delete = _fail("xbmcvfs.delete")
xbmcvfs.listdir = _fail("xbmcvfs.listdir")
xbmcvfs.File = _fail("xbmcvfs.File")

for name, mod in (
    ("xbmc", xbmc), ("xbmcaddon", xbmcaddon), ("xbmcgui", xbmcgui),
    ("xbmcplugin", xbmcplugin), ("xbmcvfs", xbmcvfs),
):
    sys.modules[name] = mod

sys.path[:0] = sys.argv[1:4]

import lib.db.cached as cached
import lib.utils.kodi.utils as kodi_utils
import lib.utils.general.utils as general_utils

assert calls == [], f"Import triggered IO: {calls}"
assert cached.cache.is_initialized is False
assert general_utils.pickle_db.is_initialized is False
assert "lib.api.trakt.base_cache" not in sys.modules

# Closing/resetting uninitialized proxies must also do zero IO.
cached.cache.close()
general_utils.pickle_db.reset()
assert calls == [], f"Close/reset on uninitialized proxy triggered IO: {calls}"
'''
    result = subprocess.run(
        [sys.executable, '-I', '-c', script, str(PLUGIN), str(CORE), str(PLATFORM)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_profile_bound_cache_proxy_lazy_init_profile_switch_and_close(tmp_path, monkeypatch):
    active = {'profile': 'A'}
    properties = {}

    class Window:
        def __init__(self, _id):
            pass

        def getProperty(self, key):
            return properties.get(key, '')

        def setProperty(self, key, value):
            properties[key] = value

        def clearProperty(self, key):
            properties.pop(key, None)

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=Window))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(
        Addon=lambda addon_id=None: SimpleNamespace(
            getAddonInfo=lambda key: {
                'id': addon_id or 'plugin.video.bobbi',
                'profile': f"special://profile/{active['profile']}/plugin.video.bobbi",
            }.get(key, '')
        )
    ))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda p: str(tmp_path / active['profile'] / 'plugin.video.bobbi')
    ))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.logging', SimpleNamespace(kodilog=lambda *a, **kw: None))
    if str(CORE) not in sys.path:
        monkeypatch.syspath_prepend(str(CORE))

    cached = _load('wave4_cached_subject', 'addons/plugin.video.bobbi/lib/db/cached.py')
    proxy = cached.cache
    try:
        assert proxy.is_initialized is False
        assert not (tmp_path / 'A').exists()
        assert cached.ADDON_DATA == str(tmp_path / 'A' / 'plugin.video.bobbi')
        assert not (tmp_path / 'A').exists(), 'Reading ADDON_DATA should not create dirs eagerly'
        assert cached.ADDON_ID == 'plugin.video.bobbi'

        # First write creates profile A directory and opens profile A database.
        proxy.set('greeting', 'hello-a', timedelta(hours=1))
        assert proxy.is_initialized is True
        assert proxy.get('greeting') == 'hello-a'
        conn_a = proxy.db._conn
        ns_a = proxy.memory._database
        assert Path(proxy.bound_path).parent == tmp_path / 'A' / 'plugin.video.bobbi'

        # Switching active Kodi profile closes A automatically and binds cleanly to B.
        active['profile'] = 'B'
        assert proxy.get('greeting') is None
        with pytest.raises(sqlite3.ProgrammingError):
            conn_a.execute('SELECT 1')
        assert proxy.memory._database != ns_a
        proxy.set('greeting', 'hello-b', timedelta(hours=1))
        assert proxy.get('greeting') == 'hello-b'
        conn_b = proxy.db._conn

        # Explicit close revokes backend immediately; reused interpreter can re-open cleanly.
        proxy.close()
        assert proxy.is_initialized is False
        with pytest.raises(sqlite3.ProgrammingError):
            conn_b.execute('SELECT 1')
        assert proxy.get('greeting') == 'hello-b'
        assert proxy.is_initialized is True

        # Monkeypatching methods directly on the proxy instance still works.
        monkeypatch.setattr(proxy, 'get', lambda key: f'patched:{key}')
        assert proxy.get('x') == 'patched:x'
    finally:
        proxy.close()


def test_bobbi_entry_cleans_up_loaded_stores_without_importing_unused_ones(tmp_path, monkeypatch):
    import runpy

    monkeypatch.setitem(sys.modules, 'lib.boot_gate', SimpleNamespace(ready=lambda: True))
    monkeypatch.setitem(sys.modules, 'lib.router', SimpleNamespace(addon_router=lambda **kw: None))

    # 1. Fast route that never imports cached or general.utils leaves them unimported.
    saved_cached = sys.modules.pop('lib.db.cached', None)
    saved_general = sys.modules.pop('lib.utils.general.utils', None)
    try:
        runpy.run_path(str(PLUGIN / 'bobbi.py'))
        assert 'lib.db.cached' not in sys.modules
        assert 'lib.utils.general.utils' not in sys.modules

        # 2. Route that touches cache, RuntimeCache, and pickle_db cleans them all in finally.
        events = []

        class FakeRuntimeCache:
            _cleared = False

            @classmethod
            def clear(cls):
                cls._cleared = True
                events.append('runtime_clear')

        fake_cache = SimpleNamespace(close=lambda: events.append('cache_close'))
        fake_pickle = SimpleNamespace(reset=lambda: events.append('pickle_reset'))
        sys.modules['lib.db.cached'] = SimpleNamespace(cache=fake_cache, RuntimeCache=FakeRuntimeCache)
        monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', SimpleNamespace(pickle_db=fake_pickle))

        def failing_router(**kw):
            raise RuntimeError('route boom')

        monkeypatch.setitem(sys.modules, 'lib.router', SimpleNamespace(addon_router=failing_router))
        with pytest.raises(RuntimeError, match='route boom'):
            runpy.run_path(str(PLUGIN / 'bobbi.py'))
        assert events == ['cache_close', 'runtime_clear', 'pickle_reset']
    finally:
        if saved_cached is not None:
            sys.modules['lib.db.cached'] = saved_cached
        else:
            sys.modules.pop('lib.db.cached', None)
        if saved_general is not None:
            sys.modules['lib.utils.general.utils'] = saved_general
        else:
            sys.modules.pop('lib.utils.general.utils', None)


def test_pickle_db_is_domain_agnostic_and_generic_companions_work(tmp_path, monkeypatch):
    source = (PLUGIN / 'lib/db/pickle_db.py').read_text(encoding='utf-8')
    for forbidden in ('playback_start', 'FILE_HISTORY_FACTS', 'file_ref'):
        assert forbidden not in source, f'pickle_db.py must stay domain-agnostic; found {forbidden!r}'

    storage = _load('wave4_pickle_subject', 'addons/plugin.video.bobbi/lib/db/pickle_db.py')
    db = storage.PickleDatabase(profile_root=tmp_path)
    db.register_companion('custom:rows', 'custom:meta')
    assert db.set_item('custom:rows', 'item1', {'v': 1})
    assert db.set_item('custom:meta', 'item1', {'extra': 'ok'})
    assert db.delete_item('custom:rows', 'item1')
    assert db.get_item('custom:meta', 'item1') is None

    assert db.set_item('custom:rows', 'item2', {'v': 2})
    assert db.set_item('custom:meta', 'item2', {'extra': 'ok'})
    assert db.set_key('custom:rows', {})
    assert db.get_key('custom:meta') is None


def test_lazy_pickle_database_zero_io_init_profile_switch_and_companions(tmp_path, monkeypatch):
    active = {'profile': 'A'}
    translated = []

    def translate(value):
        translated.append(value)
        return str(tmp_path / active['profile'])

    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=translate,
        mkdirs=lambda p: Path(p).mkdir(parents=True, exist_ok=True),
    ))
    storage = _load('wave4_lazy_pickle_subject', 'addons/plugin.video.bobbi/lib/db/pickle_db.py')
    lazy = storage.LazyPickleDatabase()
    assert lazy.is_initialized is False
    assert translated == []

    # Registering companion before init performs zero IO and replays on bind.
    lazy.register_companion('ns:parent', 'ns:child')
    assert lazy.is_initialized is False
    assert translated == []

    assert lazy.set_item('ns:parent', 'k1', {'n': 1})
    assert lazy.set_item('ns:child', 'k1', {'m': 1})
    assert lazy.is_initialized is True
    assert lazy.delete_item('ns:parent', 'k1')
    assert lazy.get_item('ns:child', 'k1') is None

    # Switching profile while clean binds to B without leaking A.
    assert lazy.set_item('jt:lib', 'A-title', {'title': 'A-title'})
    active['profile'] = 'B'
    assert lazy.get_item('jt:lib', 'A-title') is None
    assert lazy.set_item('jt:lib', 'B-title', {'title': 'B-title'})
    assert storage.PickleDatabase(profile_root=tmp_path / 'A').get_item('jt:lib', 'A-title') == {'title': 'A-title'}
    assert storage.PickleDatabase(profile_root=tmp_path / 'B').get_item('jt:lib', 'B-title') == {'title': 'B-title'}

    # reset() releases clean handle; preserves handle with pending staged writes.
    lazy.reset()
    assert lazy.is_initialized is False
    lazy.set_item('jt:lib', 'pending', {'title': 'pending'}, commit=False)
    assert lazy.has_pending() is True
    lazy.reset()
    assert lazy.is_initialized is True
    assert lazy.commit() is True
    lazy.reset()
    assert lazy.is_initialized is False


def test_ui_properties_imports_without_kodi_platform_or_plugin():
    script = '''
import importlib.abc, sys
class DenyEnvironment(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        assert fullname.split('.')[0] not in {
            'bobbi_platform', 'lib', 'xbmc', 'xbmcaddon', 'xbmcvfs', 'xbmcgui', 'sqlite3'
        }, fullname
sys.meta_path.insert(0, DenyEnvironment())
sys.path.insert(0, sys.argv[1])
from bobbi_core.ui_properties import (
    GlassProperties, RailProperties, PlaybackProperties, SettingsProperties,
    NavigationProperties, ServiceProperties, HomePropertyStore, lookup,
    is_transient_playback, all_keys, keys_in_domain, REGISTRY,
)
assert GlassProperties.DRAW_MODE == "Bobbi.Glass.DrawMode"
assert RailProperties.revision_key("home") == "Bobbi.Rail.Revision.home"
assert SettingsProperties.setting_key("tmdb_key") == "bobbi.setting.tmdb_key"
assert SettingsProperties.view_key("view.movies") == "bobbi.view.movies"
assert lookup("Bobbi.Glass.State").domain == "glass"
assert lookup("Bobbi.Rail.Revision.resume").is_prefix is True
assert lookup("bobbi.setting.language").domain == "settings"
assert is_transient_playback(PlaybackProperties.ACTIVE_SESSION) is True
assert is_transient_playback("ordinary_key") is False
assert len(REGISTRY) == len(all_keys())
assert len(keys_in_domain("glass")) == 6
assert lookup(GlassProperties.REQUESTED).domain == "glass"

class MemWin:
    def __init__(self): self.d = {}
    def getProperty(self, k): return self.d.get(k, "")
    def setProperty(self, k, v): self.d[k] = v
    def clearProperty(self, k): self.d.pop(k, None)

store = HomePropertyStore(MemWin())
store.set_bool(ServiceProperties.PAUSE_SERVICES, True)
assert store.get_bool(ServiceProperties.PAUSE_SERVICES) is True
store.set_json(SettingsProperties.SNAPSHOT, {"a": "1"})
assert store.get_json(SettingsProperties.SNAPSHOT) == {"a": "1"}
store.clear_many((ServiceProperties.PAUSE_SERVICES, SettingsProperties.SNAPSHOT))
assert store.get(ServiceProperties.PAUSE_SERVICES) == ""
assert store.get_json(SettingsProperties.SNAPSHOT, default={}) == {}
'''
    result = subprocess.run(
        [sys.executable, '-I', '-c', script, str(CORE)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_ui_properties_matches_kodi_utils_contracts():
    import ast
    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    from bobbi_core.ui_properties import PlaybackProperties, SettingsProperties

    kodi_src = (PLUGIN / 'lib/utils/kodi/utils.py').read_text(encoding='utf-8')
    tree = ast.parse(kodi_src)
    assign = next(
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == 'TRANSIENT_PLAYBACK_PROPERTIES' for t in node.targets)
    )
    scope = {}
    exec(compile(ast.Module(body=[assign], type_ignores=[]), '<kodi-transient>', 'exec'), scope)
    assert scope['TRANSIENT_PLAYBACK_PROPERTIES'] == PlaybackProperties.TRANSIENT
    assert SettingsProperties.SNAPSHOT == 'bobbi.settings'
    assert SettingsProperties.setting_key('foo') == 'bobbi.setting.foo'
    assert SettingsProperties.view_key('view.movies') == 'bobbi.view.movies'


def test_history_failed_save_survives_switch_without_sharing_data(tmp_path, monkeypatch):
    profile = [tmp_path / 'A']
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda _: str(profile[0]),
        mkdirs=lambda p: Path(p).mkdir(parents=True, exist_ok=True),
    ))
    storage = _load('history_switch', 'addons/plugin.video.bobbi/lib/db/pickle_db.py')
    db = storage.LazyPickleDatabase()
    with monkeypatch.context() as failure:
        def unavailable(*args):
            raise OSError("full")
        failure.setattr(storage, '_atomic_save', unavailable)
        assert db.set_item('jt:lib', 'from A', 1) is False
    db.reset()
    profile[0] = tmp_path / 'B'
    assert db.get_key('jt:lib') == {}
    assert db.set_item('jt:lib', 'from B', 2)
    assert storage.PickleDatabase(profile[0]).get_key('jt:lib') == {'from B': 2}
    db.reset()
    profile[0] = tmp_path / 'A'
    assert db.get_key('jt:lib') == {'from A': 1}
    assert db.commit() is True
    assert storage.PickleDatabase(profile[0]).get_key('jt:lib') == {'from A': 1}


def test_history_does_not_retranslate_the_database_during_open(tmp_path, monkeypatch):
    paths = iter([tmp_path / 'A', tmp_path / 'B'])
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda _: str(next(paths, tmp_path / 'B')),
        mkdirs=lambda p: Path(p).mkdir(parents=True, exist_ok=True),
    ))
    storage = _load('history_change_on_open', 'addons/plugin.video.bobbi/lib/db/pickle_db.py')
    db = storage.LazyPickleDatabase()
    try:
        db.set_item('jt:lib', 'from A', 1)
    except ValueError as error:
        assert str(error) == 'PROFILE_CHANGED'
    assert storage.PickleDatabase(tmp_path / 'B').get_key('jt:lib') == {}
    assert db.get_key('jt:lib') == {}
