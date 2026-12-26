"""The former unscoped dialog route cannot perform a seek on a new player."""
import sys
from types import SimpleNamespace

import pytest
from lib import router


@pytest.mark.parametrize('action', ['run_skip_intro_dialog', 'playback_details'])
def test_saved_private_routes_do_not_command_the_current_player(monkeypatch, action):
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Player=lambda: pytest.fail('stale script acquired the current player'),
        executebuiltin=lambda *_: pytest.fail('stale script issued a Kodi command')))
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '-1', '?action=' + action])
    assert router.addon_router(prepare_catalog=lambda: pytest.fail('stale route touched the directory')) is None
