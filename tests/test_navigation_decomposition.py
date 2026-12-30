"""Check the real lazy route registry, each declared owner and short playback paths."""
import ast
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from fake_kodi_host import FakeKodiHost, ListItem

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "addons/plugin.video.bobbi"


def test_every_navigation_action_targets_its_defining_module(routes):
    modules = {}
    actions = set()
    for action, route in routes.ROUTE_BY_ACTION.items():
        if route.module != 'lib.navigation' and not route.module.startswith('lib.nav.'):
            continue
        if route.module not in modules:
            path = PLUGIN.joinpath(*route.module.split('.')).with_suffix('.py')
            modules[route.module] = {fn.name for fn in ast.parse(path.read_text(encoding='utf8')).body
                                     if isinstance(fn, ast.FunctionDef)}
        assert route.attr_map[action] in modules[route.module], action
        actions.add(action)
    assert len(actions) >= 90
    assert routes.ROUTE_BY_ACTION['remove_continue_watching'].attr_map['remove_continue_watching'] == (
        'remove_from_continue_watching')


@pytest.fixture
def routes():
    spec = importlib.util.spec_from_file_location('navigation_routes', PLUGIN / 'lib/router.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_clear_library_reaches_its_own_confirmation_and_not_the_cache_group(routes, monkeypatch):
    called = []
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?action=clear_library&mode=tv'])
    monkeypatch.setitem(sys.modules, 'lib.utils.tmdb_init', SimpleNamespace(ensure_tmdb_init=lambda: None))
    monkeypatch.setitem(sys.modules, 'lib.nav.library_history', SimpleNamespace(clear_library=called.append))
    routes.addon_router()
    assert called == [dict(action='clear_library', mode='tv')]


def test_direct_url_avoids_unrelated_providers_views_and_metadata(routes, monkeypatch):
    opened = []
    for name in ('lib.navigation', 'lib.nav.debrid', 'lib.nav.trackers_nuvio', 'lib.db.cached',
                 'lib.clients.youtube_resolver', 'lib.utils.tmdb_init', 'lib.player'):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.delitem(sys.modules, 'lib.nav.playback_actions', raising=False)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Player=lambda: SimpleNamespace(
        play=lambda path, item: opened.append((path, item)))))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=ListItem))
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?action=play_url&url=%2Fsample.mkv'])
    routes.addon_router(prepare_catalog=lambda: pytest.fail("saved views on a direct URL"))
    (path, item), = opened
    assert path == item.path == '/sample.mkv'
    assert item.offscreen and item.getProperty('IsPlayable') == 'true'


@pytest.mark.parametrize('video, fallback, target', [
    ('https://video.invalid/clip.mpd', False, 'https://video.invalid/clip.mpd'),
    ('', True, 'plugin://plugin.video.youtube/play/?video_id=clip'),
    ('', False, ''),
])
def test_trailer_resolves_once_with_a_detached_item(routes, monkeypatch, video, fallback, target):
    answers = []
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.delitem(sys.modules, 'lib.nav.playback_actions', raising=False)
    FakeKodiHost().install(monkeypatch, kodi=dict(getCondVisibility=lambda _: True),
        plugin=dict(setResolvedUrl=lambda *args: answers.append(args)))
    monkeypatch.setitem(sys.modules, 'lib.clients.youtube_resolver', SimpleNamespace(
        extract_video_id=lambda url: 'clip',
        resolve_item_trailer=lambda **_: dict(playback=dict(source_type='dash', video_url=video))))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        execute_builtin=pytest.fail, get_addon_handle=lambda: 7, is_youtube_addon_enabled=lambda: fallback,
        kodilog=lambda _: None, notification=lambda _: None, translation=str))

    routes._invoke_spec(routes.ROUTE_BY_ACTION['play_trailer'], 'play_trailer',
                        dict(resolve='1', yt_id='clip', title='Preview'))
    (handle, accepted, item), = answers
    assert (handle, accepted, item.path) == (7, bool(target), target)
    assert item.offscreen
    if video:
        assert item.mime == 'application/dash+xml' and item.lookup is False
        assert item.getProperty('inputstream') == 'inputstream.adaptive'
