"""Regression tests for decomposing lib/api/trakt/trakt.py into trakt_lists and trakt_sync."""
import datetime
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "addons" / "plugin.video.bobbi"
CORE_ROOT = ROOT / "addons" / "script.module.bobbi.core" / "lib"
PLATFORM_ROOT = ROOT / "addons" / "script.module.bobbi.platform" / "lib"

for p in (PLUGIN_ROOT, CORE_ROOT, PLATFORM_ROOT):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)


def _install_trakt_stubs(monkeypatch):
    """Install minimal Kodi/cache stubs so trakt modules import cleanly in standalone tests."""
    stubs = {
        "xbmc": dict(
            LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3,
            PLAYLIST_VIDEO=1,
            log=lambda *a, **k: None,
            PlayList=lambda *a, **k: SimpleNamespace(),
            Monitor=lambda: SimpleNamespace(waitForAbort=lambda _s: False, abortRequested=lambda: False),
            getInfoLabel=lambda key="": "",
            getCondVisibility=lambda expr="": False,
            getLocalizedString=lambda key=0: str(key),
            getSupportedMedia=lambda *a, **k: "",
            executebuiltin=lambda *a, **k: None,
            sleep=lambda _ms: None,
        ),
        "xbmcaddon": dict(
            Addon=lambda *a, **k: SimpleNamespace(
                getAddonInfo=lambda key="": "0.1.166" if key == "version" else "Bobbi",
                getSetting=lambda key="": "",
                setSetting=lambda *a, **k: None,
                getLocalizedString=lambda key=0: str(key),
            ),
        ),
        "xbmcvfs": dict(
            translatePath=lambda p: p, exists=lambda p: False,
            mkdirs=lambda p: True, mkdir=lambda p: True,
            File=object, delete=lambda p: True, listdir=lambda p: ([], []),
        ),
        "xbmcgui": dict(
            ListItem=object,
            Window=lambda *a, **k: SimpleNamespace(
                getProperty=lambda key="": "", setProperty=lambda *a, **k: None,
                clearProperty=lambda *a, **k: None,
            ),
            WindowDialog=object,
            WindowXMLDialog=object,
            Dialog=lambda: SimpleNamespace(notification=lambda *a, **k: None),
            DialogProgress=object,
            DialogProgressBG=object,
        ),
        "xbmcplugin": dict(
            setPluginCategory=lambda *a, **k: None,
            setContent=lambda *a, **k: None,
            addDirectoryItem=lambda *a, **k: True,
            addDirectoryItems=lambda *a, **k: True,
            endOfDirectory=lambda *a, **k: None,
            setResolvedUrl=lambda *a, **k: None,
            addSortMethod=lambda *a, **k: None,
        ),
    }
    for name, attrs in stubs.items():
        if name not in sys.modules:
            mod = ModuleType(name)
            mod.__dict__.update(attrs)
            monkeypatch.setitem(sys.modules, name, mod)


def test_trakt_facade_size_and_exports_preserved(monkeypatch):
    _install_trakt_stubs(monkeypatch)
    trakt_path = PLUGIN_ROOT / "lib" / "api" / "trakt" / "trakt.py"
    lists_path = PLUGIN_ROOT / "lib" / "api" / "trakt" / "trakt_lists.py"
    sync_path = PLUGIN_ROOT / "lib" / "api" / "trakt" / "trakt_sync.py"
    assert lists_path.is_file()
    assert sync_path.is_file()
    assert len(trakt_path.read_text(encoding="utf-8").splitlines()) < 900

    from lib.api.trakt import trakt, trakt_lists, trakt_sync

    expected = (
        "TraktBase",
        "TraktAuthentication",
        "ProviderException",
        "TraktAPI",
        "_MediaLists",
        "TraktMovies",
        "TraktTV",
        "TraktAnime",
        "TraktCalendar",
        "TraktLists",
        "TraktScrobble",
        "TraktCache",
        "TraktSync",
    )
    for name in expected:
        assert hasattr(trakt, name), f"Missing export {name} on lib.api.trakt.trakt"
        assert name in dir(trakt)

    assert trakt.TraktMovies is trakt_lists.TraktMovies
    assert trakt.TraktTV is trakt_lists.TraktTV
    assert trakt.TraktAnime is trakt_lists.TraktAnime
    assert trakt.TraktCalendar is trakt_lists.TraktCalendar
    assert trakt.TraktLists is trakt_lists.TraktLists
    assert trakt.TraktScrobble is trakt_sync.TraktScrobble
    assert trakt.TraktCache is trakt_sync.TraktCache
    assert trakt.TraktSync is trakt_sync.TraktSync

    for cls in (
        trakt.TraktAuthentication,
        trakt.TraktMovies,
        trakt.TraktTV,
        trakt.TraktAnime,
        trakt.TraktCalendar,
        trakt.TraktLists,
        trakt.TraktScrobble,
        trakt.TraktCache,
        trakt.TraktSync,
    ):
        assert issubclass(cls, trakt.TraktBase)

    api = trakt.TraktAPI()
    assert isinstance(api.auth, trakt.TraktAuthentication)
    assert isinstance(api.movies, trakt.TraktMovies)
    assert isinstance(api.tv, trakt.TraktTV)
    assert isinstance(api.anime, trakt.TraktAnime)
    assert isinstance(api.lists, trakt.TraktLists)
    assert isinstance(api.scrobble, trakt.TraktScrobble)
    assert isinstance(api.sync, trakt.TraktSync)
    assert isinstance(api.cache, trakt.TraktCache)
    assert isinstance(api.calendar, trakt.TraktCalendar)


def test_trakt_submodules_import_in_any_order_without_cycles():
    for first_import in (
        "from lib.api.trakt.trakt import TraktAPI, TraktLists, TraktScrobble",
        "from lib.api.trakt.trakt_lists import TraktMovies, TraktTV, TraktLists",
        "from lib.api.trakt.trakt_sync import TraktScrobble, TraktCache, TraktSync",
    ):
        script = f"""
import sys
from types import ModuleType, SimpleNamespace
sys.path[:0] = sys.argv[1:4]
for name, attrs in (
    ('xbmc', dict(LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3, PLAYLIST_VIDEO=1,
                  log=lambda *a, **k: None, PlayList=lambda *a, **k: SimpleNamespace(),
                  getInfoLabel=lambda key='': '', getCondVisibility=lambda expr='': False,
                  getLocalizedString=lambda key=0: str(key), getSupportedMedia=lambda *a, **k: '',
                  executebuiltin=lambda *a, **k: None, sleep=lambda _ms: None)),
    ('xbmcaddon', dict(Addon=lambda *a, **k: SimpleNamespace(
        getAddonInfo=lambda key='': '0.1.166', getSetting=lambda key='': '',
        setSetting=lambda *a, **k: None, getLocalizedString=lambda key=0: str(key),
    ))),
    ('xbmcvfs', dict(translatePath=lambda p: p, exists=lambda p: False, mkdirs=lambda p: True,
                     mkdir=lambda p: True, File=object, delete=lambda p: True, listdir=lambda p: ([], []))),
    ('xbmcgui', dict(ListItem=object, Window=lambda *a, **k: SimpleNamespace(
        getProperty=lambda key='': '', setProperty=lambda *a, **k: None, clearProperty=lambda *a, **k: None),
        WindowDialog=object, WindowXMLDialog=object, Dialog=lambda: SimpleNamespace(notification=lambda *a, **k: None),
        DialogProgress=object, DialogProgressBG=object)),
    ('xbmcplugin', dict(setPluginCategory=lambda *a, **k: None, setContent=lambda *a, **k: None,
                        addDirectoryItem=lambda *a, **k: True, addDirectoryItems=lambda *a, **k: True,
                        endOfDirectory=lambda *a, **k: None, setResolvedUrl=lambda *a, **k: None,
                        addSortMethod=lambda *a, **k: None)),
):
    m = ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
{first_import}
from lib.api.trakt.trakt import TraktAPI
api = TraktAPI()
assert hasattr(api.lists, 'add_to_watchlist')
assert hasattr(api.lists, 'create_list')
assert hasattr(api.scrobble, 'playback_item')
"""
        res = subprocess.run(
            [sys.executable, "-I", "-c", script, str(PLUGIN_ROOT), str(CORE_ROOT), str(PLATFORM_ROOT)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert res.returncode == 0, f"{first_import} failed:\n{res.stderr}"


def test_trakt_monkeypatch_forwarding_and_pure_helpers(monkeypatch):
    _install_trakt_stubs(monkeypatch)
    from lib.api.trakt import trakt

    # 1. Monkeypatching facade helpers on lib.api.trakt.trakt propagates to trakt_lists & trakt_sync
    seen = []
    monkeypatch.setattr(trakt, "get_datetime", lambda **kw: SimpleNamespace(year=2026))
    monkeypatch.setattr(trakt, "lists_cache_object", lambda fn, key, params: seen.append((key, params)) or "ok")
    assert trakt.TraktAnime().trakt_anime_trending_recent(2, mode="tv") == "ok"
    assert seen[-1][0] == "trakt_anime_trending_recent_tv_2_pagination_v2"
    assert seen[-1][1]["params"]["years"] == "2025-2026"

    # 2. Pure helpers on TraktLists & TraktScrobble
    assert trakt.TraktLists._history_payload("movie", None, None, {"tmdb": "42"}) == {
        "movies": [{"ids": {"tmdb": 42}}]
    }
    assert trakt.TraktLists._history_payload("show", "2", "5", {"tmdb": "99"}) == {
        "shows": [{"ids": {"tmdb": 99}, "seasons": [{"number": 2, "episodes": [{"number": 5}]}]}]
    }
    assert trakt.TraktLists._ids_match({"tmdb": 123}, {"tmdb_id": "123"}) is True
    assert trakt.TraktLists().make_trakt_slug("  Sci-Fi & Noir!! ") == "sci-fi-noir-"

    item = trakt.TraktScrobble.playback_item({
        "id": 77,
        "type": "movie",
        "progress": 42.5,
        "paused_at": "2026-12-25T10:00:00Z",
        "movie": {"title": "Arrival", "ids": {"tmdb": 329865}, "overview": "First contact."},
    })
    assert item["query"] == "Arrival"
    assert item["ids"] == {"tmdb_id": 329865}
    assert item["trakt_playback_id"] == 77
    assert item["trakt_resume_progress"] == 42.5

    # 3. TraktTV up-next builder
    now_dt = datetime.datetime(2026, 12, 25, tzinfo=datetime.timezone.utc)
    entries = trakt.TraktTV._build_up_next_entries(
        watched_shows=[],
        progress_items=[{
            "show": {"title": "Severance", "ids": {"tmdb": 95396}},
            "episode": {"season": 1, "number": 3, "title": "In Perpetuity", "first_aired": "2022-02-25"},
            "progress": 55.0,
            "paused_at": "2026-12-24T20:00:00Z",
        }],
        fetcher=lambda *a: None,
        now_dt=now_dt,
        hidden_items=[],
    )
    assert len(entries) == 1
    assert entries[0]["type"] == "resume"
    assert entries[0]["episode"]["season"] == 1
    assert entries[0]["episode"]["number"] == 3
