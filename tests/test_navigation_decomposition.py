"""Check the real lazy route registry, each declared owner and short playback paths."""
import importlib.util
import sys
from types import SimpleNamespace

import pytest
import ast
from pathlib import Path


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
        play=lambda path, item: opened.append((path, item.path)))))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=lambda path, label: SimpleNamespace(
        path=path, setPath=lambda path: None, setProperty=lambda *args: None)))
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?action=play_url&url=%2Fsample.mkv'])
    routes.addon_router(prepare_catalog=lambda: pytest.fail("saved views on a direct URL"))
    assert opened == [('/sample.mkv', '/sample.mkv')]
