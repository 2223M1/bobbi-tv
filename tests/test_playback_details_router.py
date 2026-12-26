"""The stock playback retry callback has no directory or implicit online lookup."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace


def test_retry_dispatches_only_to_the_stock_offer(monkeypatch):
    path = Path(__file__).resolve().parents[1]/'addons/plugin.video.bobbi/lib/router.py'
    spec = importlib.util.spec_from_file_location('picker_router_test', path)
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    calls = []
    def forbidden():
        raise AssertionError('unverified callback must not initialize metadata or load views')
    monkeypatch.setitem(sys.modules, 'lib.utils.player.next_source_picker', SimpleNamespace(open_picker=calls.append))
    monkeypatch.setitem(sys.modules, 'lib.utils.tmdb_init', SimpleNamespace(ensure_tmdb_init=forbidden))
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?action=bobbi_retry_sources&ticket=abc'])
    router.addon_router(prepare_catalog=forbidden)
    assert calls == [{'action': 'bobbi_retry_sources', 'ticket': 'abc'}]
    assert router.ROUTE_BY_ACTION['bobbi_retry_sources'].completion == 'run_plugin'
