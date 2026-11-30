"""Targeted regressions for HOME-01 r2: cold continue_watching imports, zero spurious boot bumps, and absolute <onback>."""
import builtins
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from test_focus_anchor import Accounts

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_rail_cards_skips_account_imports_for_local_rows(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    mod = _load_module("cw_lazy_test", "addons/plugin.video.bobbi/lib/utils/views/continue_watching.py")
    real_import = builtins.__import__
    blocked = {"bobbi_core.account_scope", "bobbi_platform.catalog_routes", "lib.cinema.focus_anchor"}

    def guarded_import(name, *args, **kwargs):
        if name in blocked:
            raise AssertionError(f"Unexpected eager import on account-free row: {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    rows = [("Studio Home 01", {"title": "Studio Home 01", "progress": 25, "mode": "movie"}, ["Studio Home 01"])]
    out = list(mod._rail_cards(rows))
    assert out == [(rows[0], None)]


def test_unauthenticated_cold_boot_does_not_fire_spurious_revision_bumps(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    focus = _load_module("focus_cold_test", "addons/plugin.video.bobbi/lib/cinema/focus_anchor.py")
    props = {}
    window = SimpleNamespace(
        getProperty=lambda key: props.get(key, ""),
        setProperty=lambda key, value: props.update({key: value}),
    )
    legacy = Accounts({"115": dict(account_id="", epoch=0, authenticated=False)}, legacy=True)
    pans = Accounts({})
    host = SimpleNamespace(accounts=legacy, pans=SimpleNamespace(accounts=pans))
    controller = focus.HomeRailLifecycle(host, window)
    # Cold clear() with already-empty window properties must not bump any rail revision.
    assert not any(k.startswith("Bobbi.Rail.Revision.") for k in props)
    controller.tick()
    # Initial unauthenticated _publish_scope() must not bump any rail revision either.
    assert not any(k.startswith("Bobbi.Rail.Revision.") for k in props)
    # Logging in MUST publish scope and bump account-backed rails immediately.
    pans.change("quark", account_id="quark:" + "a" * 64, epoch=1, authenticated=True)
    controller.tick()
    assert props["Bobbi.Rail.Scope.quark"]
    assert props["Bobbi.Rail.Revision.continue_watching"] == "1"
    # Logging out / closing MUST revoke and bump again.
    controller.close()
    assert props["Bobbi.Rail.Scope.quark"] == ""
    assert props["Bobbi.Rail.Revision.continue_watching"] == "2"


def test_continue_watching_menu_bypasses_legacy_prepare_catalog(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    router = _load_module("router_cw_test", "addons/plugin.video.bobbi/lib/router.py")
    spec = router.ROUTE_BY_ACTION["continue_watching_menu"]
    assert spec.bypass_prepare_catalog is True
    assert spec.ensure_tmdb is False


def test_home_rails_onback_uses_absolute_zero():
    xml_path = ROOT / "addons/skin.bobbi.cinema/1080p/Includes_Home.xml"
    tree = ET.parse(xml_path).getroot()
    onbacks = [
        el.text.strip()
        for el in tree.iter("onback")
        if el.get("condition") == "!Integer.IsEqual(Container($PARAM[id]).CurrentItem,1)"
    ]
    assert len(onbacks) == 2
    assert onbacks == ["SetFocus($PARAM[id],0,absolute)", "SetFocus($PARAM[id],0,absolute)"]
