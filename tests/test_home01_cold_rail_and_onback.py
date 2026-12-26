"""Targeted regressions for HOME-01 r2: cold continue_watching imports, zero spurious boot bumps, and absolute <onback>."""
import builtins
import os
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
    import sys

    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    monkeypatch.setitem(sys.modules, "xbmc", SimpleNamespace(executebuiltin=lambda *_: None))
    monkeypatch.setitem(
        sys.modules,
        "xbmcplugin",
        SimpleNamespace(setContent=lambda *_: None, setPluginCategory=lambda *_: None),
    )
    monkeypatch.setitem(sys.modules, "lib.db.pickle_db", SimpleNamespace(PickleDatabase=object))
    monkeypatch.setitem(
        sys.modules,
        "lib.utils.kodi.utils",
        SimpleNamespace(
            get_addon_handle=lambda: 1,
            ADDON_PATH="",
            add_directory_items_batch=lambda *_: None,
            apply_section_view=lambda *_: None,
            build_url=lambda *_, **__: "",
            end_of_directory=lambda *_, **__: None,
            make_list_item=lambda *_, **__: None,
            notification=lambda *_, **__: None,
            translation=lambda x: str(x),
        ),
    )
    mod = _load_module("cw_lazy_test", "addons/plugin.video.bobbi/lib/utils/views/continue_watching.py")
    real_import = builtins.__import__
    blocked = {"bobbi_core.account_scope", "bobbi_platform.catalog_routes", "lib.cinema.focus_anchor"}

    def guarded_import(name, *args, **kwargs):
        if name in blocked:
            raise AssertionError(f"Unexpected eager import on account-free row: {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    rows = [("Studio Home 01", {"title": "Studio Home 01", "progress": 25, "mode": "movie"}, ["Studio Home 01"])]
    out = list(mod.visible_history(rows))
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
    # Logout on the active UI still refreshes. Unloading it must revoke
    # without sending another directory request to the closing service.
    pans.change("quark", account_id="", epoch=2, authenticated=False)
    controller.tick()
    assert props["Bobbi.Rail.Scope.quark"] == ""
    assert props["Bobbi.Rail.Revision.continue_watching"] == "2"
    pans.change("quark", account_id="quark:" + "b" * 64, epoch=3, authenticated=True)
    controller.tick()
    assert props["Bobbi.Rail.Scope.quark"]
    assert props["Bobbi.Rail.Revision.continue_watching"] == "3"
    controller.close()
    assert props["Bobbi.Rail.Scope.quark"] == ""
    assert props["Bobbi.Rail.Revision.continue_watching"] == "3"


def test_continue_watching_menu_bypasses_legacy_prepare_catalog(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    router = _load_module("router_cw_test", "addons/plugin.video.bobbi/lib/router.py")
    spec = router.ROUTE_BY_ACTION["continue_watching_menu"]
    assert spec.bypass_prepare_catalog is True
    assert spec.ensure_tmdb is False


def test_top_bar_back_uses_absolute_zero_but_sidebar_keeps_the_current_card():
    xml_path = ROOT / "addons/skin.bobbi.cinema/1080p/Includes_Home.xml"
    tree = ET.parse(xml_path).getroot()
    onbacks = [
        el.text.strip()
        for el in tree.iter("onback")
        if el.get("condition") == "Skin.HasSetting(BobbiNavTopBar) + !Integer.IsEqual(Container($PARAM[id]).CurrentItem,1)"
    ]
    sidebar = [el for el in tree.iter("onback") if el.get("condition") ==
               "!Skin.HasSetting(BobbiNavTopBar) | Integer.IsEqual(Container($PARAM[id]).CurrentItem,1)"]
    assert len(sidebar) == 2 and all(el.text == "SetFocus(9701)" for el in sidebar)
    assert len(onbacks) == 2
    assert onbacks == ["SetFocus($PARAM[id],0,absolute)", "SetFocus($PARAM[id],0,absolute)"]


def test_widget_refresh_seed_initial_baselines_without_spurious_cold_bump(monkeypatch, tmp_path):
    import sqlite3
    import sys
    from threading import RLock

    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    state = SimpleNamespace(props={}, values={"jt:lfh": {"a": {"progress": 25}}, "files": {}})
    history_path = tmp_path / "history.pkl"
    history_path.write_bytes(b"v1")

    class Database:
        def __init__(self, profile_root=None):
            self._database_path = str(history_path)

        def get_keys_checked(self, keys):
            return state.values

    monkeypatch.setitem(sys.modules, "lib.db.pickle_db", SimpleNamespace(PickleDatabase=Database))
    monkeypatch.setitem(sys.modules, "lib.db.file_history", SimpleNamespace(KEY="files"))
    monkeypatch.setitem(sys.modules, "xbmc", SimpleNamespace(getSkinDir=lambda: "skin.bobbi.cinema"))
    window = SimpleNamespace(
        getProperty=lambda key: state.props.get(key, ""),
        setProperty=lambda key, value: state.props.update({key: value}),
    )
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE catalog_meta(singleton,generation,revision)")
    db.execute("INSERT INTO catalog_meta VALUES(1,'boot',1)")
    try:
        host = SimpleNamespace(catalog=SimpleNamespace(index=SimpleNamespace(db=db, lock=RLock())))
        mod = _load_module("widget_seed_test", "addons/plugin.video.bobbi/lib/services/widget_refresh.py")
        service = mod.WidgetRefreshService(host=host, window=window, seed_initial=True)
        # First sample records baseline without cancelling Kodi's initial Home load.
        service.refresh_dependencies()
        service.tick()
        assert state.props == {}
        assert "continue_watching" in service._seeded
        assert "personal_library" in service._seeded
        # Subsequent real history change immediately bumps ONLY continue_watching.
        state.values["jt:lfh"]["b"] = {"progress": 50}
        history_path.write_bytes(b"v2-updated")
        service.refresh_dependencies()
        service.tick()
        assert state.props == {"Bobbi.Rail.Revision.continue_watching": "1"}
        # Subsequent catalog change immediately bumps ONLY personal_library.
        db.execute("UPDATE catalog_meta SET revision=2")
        service.refresh_dependencies()
        service.tick()
        assert state.props == {
            "Bobbi.Rail.Revision.continue_watching": "1",
            "Bobbi.Rail.Revision.personal_library": "1",
        }
    finally:
        db.close()


def test_widget_refresh_seed_initial_absent_first_write_and_coalesced_reads(monkeypatch, tmp_path):
    import sys

    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    monkeypatch.syspath_prepend(str(ROOT / "addons/script.module.bobbi.core/lib"))
    monkeypatch.setitem(sys.modules, "xbmc", SimpleNamespace(getSkinDir=lambda: "skin.bobbi.cinema"))
    from lib.db.pickle_db import PickleDatabase

    mod = _load_module("widget_seed_realdb_test", "addons/plugin.video.bobbi/lib/services/widget_refresh.py")

    def run_scenario(sub_dir, mode):
        profile = tmp_path / sub_dir
        profile.mkdir()
        db = PickleDatabase(profile_root=str(profile))
        props = {}
        window = SimpleNamespace(getProperty=lambda k: props.get(k, ""), setProperty=props.__setitem__)
        service = mod.WidgetRefreshService(host=SimpleNamespace(plugin_root=str(profile)), window=window, seed_initial=True)
        rev_key = "Bobbi.Rail.Revision.continue_watching"

        def sample():
            service.refresh_dependencies()
            service.tick()
            return int(props.get(rev_key, 0))

        def write(progress):
            db.set_key("jt:lfh", {"review-fixture": {"progress": progress, "label": f"{progress}%"}})
            # Atomically replaced, equal-size files can share a filesystem tick.
            os.utime(db._database_path, (1700000000, 1700000000))

        if mode == "absent_first_write":
            assert not Path(db._database_path).exists()
            out = [sample()]
            write(25)
            out += [sample(), sample()]
            write(100)
            return out + [sample()]
        if mode == "coalesced_before_tick":
            write(5)
            service.refresh_dependencies()
            write(25)
            service.refresh_dependencies()
            service.tick()
            out = [int(props.get(rev_key, 0)), sample()]
            write(100)
            return out + [sample()]
        write(25)
        out = [sample(), sample()]
        write(50)
        out += [sample(), sample()]
        write(25)
        out.append(sample())
        Path(db._database_path).unlink()
        out.append(sample())
        return out

    assert run_scenario("absent", "absent_first_write") == [0, 1, 1, 2]
    assert run_scenario("coalesced", "coalesced_before_tick") == [1, 1, 2]
    assert run_scenario("existing_revert_delete", "existing") == [0, 0, 1, 1, 2, 3]


def test_emby_rail_bypasses_prepare_catalog_and_fast_exits_without_registry(monkeypatch, tmp_path):
    import sys

    monkeypatch.syspath_prepend(str(ROOT / "addons/plugin.video.bobbi"))
    router = _load_module("router_emby_fast_test", "addons/plugin.video.bobbi/lib/router.py")
    spec = router.ROUTE_BY_ACTION["emby_rail"]
    assert spec.bypass_prepare_catalog is True
    assert spec.ensure_tmdb is False

    ended = []
    monkeypatch.setattr(sys, "argv", ["bobbi.py", "17", "?action=emby_rail&section=resume"])
    monkeypatch.setitem(
        sys.modules,
        "xbmcplugin",
        SimpleNamespace(endOfDirectory=lambda handle, **kw: ended.append((handle, kw))),
    )
    monkeypatch.setitem(
        sys.modules,
        "bobbi_platform.paths",
        SimpleNamespace(ProfileBinding=lambda: SimpleNamespace(root=lambda: tmp_path)),
    )
    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "bobbi_platform.emby_dynamic":
            raise AssertionError("emby_dynamic should not import when libraries.sqlite3 is absent")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    prepared = []
    router.addon_router(prepare_catalog=lambda: prepared.append(True))
    assert prepared == []
    assert ended == [(17, {"succeeded": True, "cacheToDisc": False})]


def test_addon_version_write_is_skipped_when_already_current():
    src = (ROOT / "addons/plugin.video.bobbi/lib/services/background_service.py").read_text(encoding="utf-8")
    assert 'set_setting("addon_version"' not in src
    assert "set_setting('addon_version'" not in src


@pytest.mark.parametrize('arrival, expected', [
    ('empty', ['local']), ('warm', ['true']), ('timeout', []), ('replacement', []),
    ('closed', []), ('other_profile', []), ('absent', []),
])
def test_home_startup_never_reopens_or_releases_another_visits_providers(monkeypatch, tmp_path, arrival, expected):
    import sys
    from bobbi_core.rail_properties import RailProperties as Keys
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace())
    mod = _load_module('cold_providers', 'addons/plugin.video.bobbi/lib/services/widget_refresh.py')
    (tmp_path / 'plugin.video.bobbi.cached.sqlite').touch()
    props = {Keys.PUBLIC_VISIT: '' if arrival == 'absent' else 'one'}
    current, writes = True, []
    window = SimpleNamespace(getProperty=lambda key: props.get(key, ''),
                             setProperty=lambda key, value: writes.append((key, value)))
    host = SimpleNamespace(plugin_root=tmp_path, check_profile=lambda: current)
    service = mod.WidgetRefreshService(host=host, window=window, seed_initial=True,
                                       player=SimpleNamespace(isPlayingVideo=lambda: False))

    def read(*args):
        nonlocal current
        if arrival == 'timeout':
            props[Keys.READY] = 'true'
        if arrival == 'replacement':
            props[Keys.PUBLIC_VISIT] = 'two'
        if arrival == 'closed':
            service.stop.set()
        current = arrival != 'other_profile'
        return arrival == 'warm'

    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.anime_fast_catalog', SimpleNamespace(prime_public_shelves=read))
    service._prime_shelves()
    assert writes == [(Keys.READY, value) for value in expected]
