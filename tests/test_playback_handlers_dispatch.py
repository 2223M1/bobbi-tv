"""Unit tests for PlaybackAuthority table-driven domain handler dispatch."""
from pathlib import Path
import subprocess
import sys

import pytest

from bobbi_core.playback_authority import PlaybackAuthority, _WINDOW_CONTROL_OPERATIONS
from bobbi_core.playback_handlers import POST_REFRESH_HANDLERS, PRE_REFRESH_HANDLERS


ROOT = Path(__file__).resolve().parents[1]


def test_playback_handler_tables_are_disjoint_complete_and_callable():
    assert PRE_REFRESH_HANDLERS and POST_REFRESH_HANDLERS
    assert set(PRE_REFRESH_HANDLERS).isdisjoint(POST_REFRESH_HANDLERS)
    all_handlers = {**PRE_REFRESH_HANDLERS, **POST_REFRESH_HANDLERS}
    assert all(callable(handler) for handler in all_handlers.values())
    # Every operation permitted to reconcile native windows must be registered.
    assert set(_WINDOW_CONTROL_OPERATIONS) <= set(all_handlers)


def test_playback_handlers_import_without_kodi_platform_or_plugin():
    script = """
import importlib.abc, sys
class DenyEnvironment(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        assert fullname.split('.')[0] not in {'bobbi_platform', 'lib', 'xbmc', 'xbmcaddon', 'xbmcvfs', 'xbmcgui'}, fullname
sys.meta_path.insert(0, DenyEnvironment())
sys.path.insert(0, sys.argv[1])
from bobbi_core.playback_authority import PlaybackAuthority
from bobbi_core.playback_handlers import PRE_REFRESH_HANDLERS, POST_REFRESH_HANDLERS
assert 'capabilities' in PRE_REFRESH_HANDLERS
assert 'select' in POST_REFRESH_HANDLERS
assert PlaybackAuthority is not None
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(ROOT / "addons/script.module.bobbi.core/lib")],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


class _StubNative:
    def __init__(self):
        self.epoch = 1
        self.state_calls = 0

    def state(self):
        self.state_calls += 1
        return {
            "protocol": 1,
            "selection_epoch": self.epoch,
            "playback": None,
            "windows": [],
            "gui_generation": 1,
            "gui_user_intent": 0,
            "fullscreen_instance": "",
        }

    def intent(self, payload):
        if payload["expected_epoch"] != self.epoch:
            return {"reserved": False}
        self.epoch += 1
        return {"reserved": True, "selection_epoch": self.epoch}


def test_dispatch_table_handles_pre_post_and_unknown_operations():
    native = _StubNative()
    authority = PlaybackAuthority(native)

    caps = authority.dispatch({"operation": "capabilities"})
    assert "version" in caps and isinstance(caps["capabilities"], list)
    assert native.state_calls == 0

    snap = authority.dispatch({"operation": "snapshot"})
    assert snap["boot_id"] == authority.owner.boot_id
    assert native.state_calls == 1

    with pytest.raises(ValueError, match="Unknown playback-owner operation"):
        authority.dispatch({"operation": "nonexistent_operation"})
