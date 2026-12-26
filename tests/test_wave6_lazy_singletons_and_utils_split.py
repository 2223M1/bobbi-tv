"""Wave 6 verification: H1 lazy singletons, general.utils split, H2 focus_anchor, emby_rail boot resilience."""
import importlib.util
import json
from pathlib import Path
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


def test_h1_all_four_retired_singletons_and_general_utils_do_zero_io_or_kodi_calls_at_import():
    """Importing cached, kodi.utils, base_cache, tmdb_init, torrserver_init, and general.utils is zero-IO."""
    script = '''
import os, pickle, sqlite3, sys
from types import ModuleType, SimpleNamespace

calls = []

def _fail(name):
    def _boom(*args, **kwargs):
        calls.append((name, args, kwargs))
        raise AssertionError(f"Unexpected import-time call: {name}({args!r}, {kwargs!r})")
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
xbmc.getCondVisibility = _fail("xbmc.getCondVisibility")
xbmc.getSupportedMedia = lambda kind: ".mkv|.mp4"
xbmc.log = lambda *a, **kw: None

xbmcaddon = ModuleType("xbmcaddon")
xbmcaddon.Addon = _fail("xbmcaddon.Addon")

xbmcgui = ModuleType("xbmcgui")
class _Window:
    def __init__(self, *a, **kw): pass
    def getProperty(self, k): return ""
    def setProperty(self, k, v): pass
    def clearProperty(self, k): pass
class _WindowXML(_Window): pass
class _WindowXMLDialog(_Window): pass
class _ListItem:
    def __init__(self, *a, **kw): pass
xbmcgui.Window = _Window
xbmcgui.WindowXML = _WindowXML
xbmcgui.WindowXMLDialog = _WindowXMLDialog
xbmcgui.Dialog = _fail("xbmcgui.Dialog")
xbmcgui.DialogProgress = _fail("xbmcgui.DialogProgress")
xbmcgui.DialogProgressBG = _fail("xbmcgui.DialogProgressBG")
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

import lib.utils.kodi.utils as kodi_utils
import lib.api.trakt.base_cache as base_cache
import lib.utils.tmdb_init as tmdb_init
import lib.utils.torrent.torrserver_init as torrserver_init
import lib.utils.general.utils as general_utils

assert calls == [], f"Import triggered eager IO/Kodi call: {calls}"
assert "lib.db.cached" not in sys.modules
assert general_utils.pickle_db.is_initialized is False

# Heavy submodules and libraries must stay unloaded until explicitly used.
for forbidden in (
    "bobbi_platform.artwork",
    "bobbi_core.image_cache",
    "lib.utils.general.processors",
    "lib.utils.general.media_helpers",
    "lib.utils.general.history_helpers",
    "lib.utils.general.ui_helpers",
    "lib.gui.qr_progress_dialog",
    "lib.api.tmdbv3api.tmdb",
    "lib.api.jacktorr.jacktorr",
    "xml.etree.ElementTree",
    "zipfile",
    "concurrent.futures",
):
    assert forbidden not in sys.modules, f"Heavy module eagerly imported: {forbidden}"
'''
    result = subprocess.run(
        [sys.executable, '-I', '-c', script, str(PLUGIN), str(CORE), str(PLATFORM)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_general_utils_is_lean_facade_under_600_lines_with_full_lazy_reexports():
    utils_path = PLUGIN / 'lib/utils/general/utils.py'
    line_count = len(utils_path.read_text(encoding='utf-8').splitlines())
    assert line_count < 600, f'Expected lean facade < 600 lines, got {line_count}'

    script = '''
import sys
from types import ModuleType, SimpleNamespace

xbmc = ModuleType("xbmc")
xbmc.LOGDEBUG, xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.LOGERROR, xbmc.PLAYLIST_VIDEO = 0, 1, 2, 3, 1
xbmc.PlayList = lambda k: SimpleNamespace()
xbmc.getCondVisibility = lambda e: False
xbmc.getSupportedMedia = lambda k: ".mkv|.mp4"
xbmc.log = lambda *a, **kw: None
xbmcaddon = ModuleType("xbmcaddon")
class _Addon:
    def __init__(self, i=None): pass
    def getAddonInfo(self, k): return {"id": "plugin.video.bobbi", "path": "/a", "profile": "/tmp/p"}.get(k, "")
    def getSetting(self, k): return ""
xbmcaddon.Addon = _Addon
xbmcgui = ModuleType("xbmcgui")
class _W:
    def __init__(self, *a, **kw): pass
    def getProperty(self, k): return ""
    def setProperty(self, k, v): pass
    def clearProperty(self, k): pass
xbmcgui.Window = xbmcgui.WindowXML = xbmcgui.WindowXMLDialog = _W
xbmcgui.Dialog = xbmcgui.DialogProgress = xbmcgui.DialogProgressBG = _W
xbmcgui.ListItem = _W
xbmcplugin = ModuleType("xbmcplugin")
xbmcplugin.addDirectoryItem = xbmcplugin.addDirectoryItems = xbmcplugin.endOfDirectory = lambda *a, **kw: None
xbmcplugin.setContent = xbmcplugin.setPluginCategory = xbmcplugin.setResolvedUrl = lambda *a, **kw: None
xbmcvfs = ModuleType("xbmcvfs")
xbmcvfs.translatePath = lambda p: "/tmp/bobbi"
xbmcvfs.mkdirs = xbmcvfs.delete = xbmcvfs.listdir = lambda *a: None
xbmcvfs.File = _W
for n, m in (("xbmc", xbmc), ("xbmcaddon", xbmcaddon), ("xbmcgui", xbmcgui),
             ("xbmcplugin", xbmcplugin), ("xbmcvfs", xbmcvfs)):
    sys.modules[n] = m
sys.path[:0] = sys.argv[1:4]

import lib.utils.general.utils as u

# Verify lazy exports across all 3 domain submodules and core constants
for name in (
    "DebridType", "SearchVariant", "Players", "Anime", "Animation", "Cartoons",
    "torrent_clients", "torrent_indexers", "USER_AGENT_HEADER", "TMDB_IMAGE_SIZES",
    "make_listing", "set_watched_file", "set_watched_title", "add_next_button",
    "set_pluging_category", "set_content_type", "clear_all_cache", "clear_stremio_cache",
    "get_image_size", "set_media_infoTag", "extract_cast", "build_media_metadata", "get_fanart_details",
    "clear_continue_watching_history", "add_to_library", "get_cached_results", "clear_tmdb_cache",
    "DialogListener", "is_debrid_activated", "execute_thread_pool", "execute_thread_pool_collection",
    "pre_process", "post_process", "filter_debrid_episode", "format_season_episode",
    "safe_json_loads", "normalize_tv_data", "get_random_color", "is_url", "is_video",
):
    assert hasattr(u, name), f"Missing export: {name}"

assert u.format_season_episode(1, 2) == "S01E02"
assert u.safe_json_loads('{"a": 1}') == {"a": 1}
assert u.normalize_tv_data({"name": "A%26B", "season": "2", "episode": "bad"}) == {"name": "A&B", "season": 2}
'''
    result = subprocess.run(
        [sys.executable, '-I', '-c', script, str(PLUGIN), str(CORE), str(PLATFORM)],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_trakt_base_cache_and_torrserver_init_follow_profile_and_settings_dynamically(tmp_path, monkeypatch):
    active = {'profile': 'A', 'host': '127.0.0.1', 'port': '8090', 'has_jacktorr': False}

    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.syspath_prepend(str(CORE))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3, PLAYLIST_VIDEO=1,
        PlayList=lambda k: SimpleNamespace(items=[], clear=lambda: None),
        getCondVisibility=lambda expr: active['has_jacktorr'],
        log=lambda *a, **kw: None,
    ))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(
        Addon=lambda addon_id=None: SimpleNamespace(
            getAddonInfo=lambda key: {
                'id': addon_id or 'plugin.video.bobbi',
                'path': str(PLUGIN),
                'profile': f"special://profile/{active['profile']}/plugin.video.bobbi",
                'name': 'Bobbi',
                'icon': 'icon.png',
                'version': '1.0',
            }.get(key, ''),
            getSetting=lambda key: {
                'service_host': active['host'],
                'service_port': active['port'],
                'service_login': '',
                'service_password': '',
                'ssl_connection': 'false',
            }.get(key, ''),
        )
    ))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda _id: SimpleNamespace(
            getProperty=lambda k: '', setProperty=lambda k, v: None, clearProperty=lambda k: None
        ),
        Dialog=lambda: SimpleNamespace(notification=lambda *a, **kw: None),
        DialogProgress=lambda: SimpleNamespace(close=lambda: None),
        ListItem=lambda *a, **kw: SimpleNamespace(),
    ))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        addDirectoryItems=lambda *a, **kw: None, endOfDirectory=lambda *a, **kw: None,
        setResolvedUrl=lambda *a, **kw: None,
    ))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        File=open, delete=lambda p: None, listdir=lambda p: ([], []),
        translatePath=lambda p: str(tmp_path / active['profile'] / 'plugin.video.bobbi') if p.startswith('special://') else p,
    ))
    monkeypatch.setitem(sys.modules, 'lib.db.cached', SimpleNamespace(
        cache=SimpleNamespace(get=lambda k: None, set=lambda *a: None, delete=lambda k: None)
    ))

    kodi_utils = _load('wave6_kodi_utils', 'addons/plugin.video.bobbi/lib/utils/kodi/utils.py')
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', kodi_utils)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi', SimpleNamespace(utils=kodi_utils))

    base_cache = _load('wave6_base_cache', 'addons/plugin.video.bobbi/lib/api/trakt/base_cache.py')
    assert Path(base_cache.trakt_db).parent == tmp_path / 'A' / 'plugin.video.bobbi' / 'databases'
    active['profile'] = 'B'
    assert Path(base_cache.trakt_db).parent == tmp_path / 'B' / 'plugin.video.bobbi' / 'databases'
    assert Path(base_cache.database_locations['lists_db']).parent == tmp_path / 'B' / 'plugin.video.bobbi' / 'databases'

    # TorrServer lazy config-keyed accessor
    created = []
    monkeypatch.setitem(sys.modules, 'lib.api.jacktorr.jacktorr', SimpleNamespace(
        TorrServer=lambda *args: created.append(args) or SimpleNamespace(args=args)
    ))
    monkeypatch.setitem(sys.modules, 'lib.utils.general.utils', SimpleNamespace(
        get_service_host=lambda: active['host'],
        get_port=lambda: active['port'],
        get_username=lambda: '',
        get_password=lambda: '',
        ssl_enabled=lambda: False,
    ))
    ts_init = _load('wave6_torrserver_init', 'addons/plugin.video.bobbi/lib/utils/torrent/torrserver_init.py')
    assert ts_init.get_torrserver_api() is None
    assert created == []
    active['has_jacktorr'] = True
    first = ts_init.get_torrserver_api()
    assert first is not None and ts_init.get_torrserver_api() is first
    assert len(created) == 1
    active['port'] = '8091'
    second = ts_init.get_torrserver_api()
    assert second is not first and len(created) == 2
    active['has_jacktorr'] = False
    assert ts_init.get_torrserver_api() is None


def test_focus_anchor_derives_account_rails_from_home_rails_meta_and_scopes_emby_bumps(monkeypatch):
    from test_focus_anchor import Accounts

    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.syspath_prepend(str(CORE))
    monkeypatch.syspath_prepend(str(PLATFORM))
    focus = _load('wave6_focus_anchor', 'addons/plugin.video.bobbi/lib/cinema/focus_anchor.py')
    from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT, HOME_RAIL_KEYS
    from bobbi_core.ui_properties import RailProperties

    account_rails, general_rails, emby_rails = focus._derive_account_rails()
    assert set(account_rails).issubset(set(HOME_RAIL_KEYS))
    assert emby_rails == tuple(k for k in HOME_RAIL_KEYS if 'action=emby_rail' in HOME_RAIL_CONTENT.get(k, ''))
    assert emby_rails == ('emby_recent',)
    assert 'continue_watching' in general_rails and 'personal_library' in general_rails

    props = {}
    window = SimpleNamespace(
        getProperty=lambda key: props.get(key, ''),
        setProperty=lambda key, value: props.update({key: value}),
    )
    legacy = Accounts({'115': dict(account_id='115:' + 'a' * 64, epoch=1, authenticated=True)}, legacy=True)
    pans = Accounts({'quark': dict(provider='quark', account_id='quark:' + 'b' * 64, epoch=1, authenticated=True)})
    host = SimpleNamespace(accounts=legacy, pans=SimpleNamespace(accounts=pans))
    controller = focus.HomeRailLifecycle(host, window)
    controller.tick()

    # Non-Emby account startup bumps personal_library & continue_watching, NOT emby_resume/emby_recent!
    assert props[RailProperties.revision_key('continue_watching')] == '1'
    assert props[RailProperties.revision_key('personal_library')] == '1'
    assert RailProperties.revision_key('emby_resume') not in props
    assert RailProperties.revision_key('emby_recent') not in props

    # All supported servers refresh the joint history and the one recent row.
    pans.change('emby', account_id='emby:' + 'c' * 64, epoch=1, authenticated=True)
    controller.tick()
    assert RailProperties.revision_key('emby_resume') not in props
    assert props[RailProperties.revision_key('continue_watching')] == '2'
    assert props[RailProperties.revision_key('emby_recent')] == '1'
    controller.close()


def test_emby_home_rail_survives_boot_runtime_token_rotation_when_revision_matches(tmp_path):
    from bobbi_core.library_contract import Source
    from bobbi_platform import emby_directory_fence as fence_mod
    from bobbi_platform.emby_home_cache import HomeCache

    root = tmp_path / 'platform'
    plugin_root = tmp_path / 'plugin'
    root.mkdir()
    plugin_root.mkdir()
    (root / 'runtime.json').write_text(json.dumps({'port': 12345, 'token': 'a' * 64}), encoding='utf-8')

    props = {'Bobbi.Rail.Revision.emby_resume': '1'}
    window = SimpleNamespace(getProperty=lambda k: props.get(k, ''), setProperty=props.__setitem__)
    binding = SimpleNamespace(
        root=lambda addon='script.module.bobbi.platform': root if addon == 'script.module.bobbi.platform' else plugin_root,
        is_current=lambda: True,
    )
    source = Source(
        'a' * 32, 'Local Emby', 'media_server', 'https://emby.example.test',
        password='secret', metadata={'schema': 1, 'provider': 'emby', 'server_id': 'srv', 'user_id': 'u1'},
    )
    store = SimpleNamespace(
        emby_binding=lambda: (source, 'bind-1'),
        sources=lambda *, kind: [source] if kind == source.kind else [],
        source_snapshot=lambda sid: (source, 'rev-1'),
        close=lambda: None,
    )
    submitted, ended = [], []

    class Listing:
        has_handle = True
        def is_aborted(self): return False
        def make_cancel_probe(self, stopped, clock): return lambda *, boundary=False: False
        def set_content(self, c): pass
        def submit_items(self, rows): submitted.extend(rows); return True
        def end_directory(self, *, succeeded, cache_to_disc): ended.append((succeeded, cache_to_disc))

    def cache_factory(b, rail, rev, browse_binding, sources):
        cache = HomeCache(b, window, rail, rev, browse_binding, sources)
        # Simulate Host.start() rotating runtime.json during Kodi boot right after HomeCache.__init__!
        (root / 'runtime.json').write_text(json.dumps({'port': 12345, 'token': 'b' * 64}), encoding='utf-8')
        return cache

    fence = fence_mod.EmbyHomeRailFence(
        listing=Listing(),
        binding_factory=lambda: binding,
        registry_opener=lambda r: (store, False, False),
        cache_factory=cache_factory,
        origin_fetcher=lambda *a, **kw: [{'Id': 'm1', 'Type': 'Movie', 'Name': 'Demo'}],
        card_renderer=lambda *a, **kw: (('plugin://item', object(), False), 'movie'),
        content_type_fn=lambda types: 'movies',
        clock=lambda: 100.0,
        observer=None,
    )
    outcome = fence.execute({'action': 'emby_rail', 'section': 'resume', 'rail': 'emby_resume', 'revision': '1'})
    assert outcome == 'ok'
    assert len(submitted) == 1
    assert ended == [(True, False)]
