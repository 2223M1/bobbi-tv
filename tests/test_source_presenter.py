"""Pure-Python unit tests for lib.sources.source_presenter (zero Kodi/GUI imports)."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "addons/plugin.video.bobbi"), str(ROOT / "addons/script.module.bobbi.core/lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib.domain.torrent import OwnedFile, TorrentStream
from lib.sources import source_presenter as presenter


def test_source_presenter_imports_cleanly_without_kodi_or_gui():
    script = """
import sys
sys.path[:0] = sys.argv[1:3]
from lib.sources import source_presenter
assert source_presenter.plain_source_badges('HDR: DV · ATMOS · HDR10') == '杜比视界 · Atmos · HDR10'
assert source_presenter.provider_display_name('Torrent') == 'BT种子'
assert source_presenter.provider_display_name('Direct') == '直连资源'
assert source_presenter.provider_display_name('Debrid') == '离线服务'
forbidden = [name for name in sys.modules if name.startswith(
    ('xbmc', 'lib.gui', 'lib.db', 'lib.services', 'bobbi_platform'))]
assert not forbidden, forbidden
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            script,
            str(ROOT / "addons/plugin.video.bobbi"),
            str(ROOT / "addons/script.module.bobbi.core/lib"),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_format_source_card_projects_cinema_and_legacy_fields():
    stream = TorrentStream(
        guid="g1",
        type="Torrent",
        indexer="Jackett",
        title="Sample.Movie.2025.2160p.BluRay.REMUX.DV.HDR10.Atmos-GroupA.mkv",
        quality="4K",
        size=10 * 2**30,
        seeders=42,
        peers=7,
        languages=["Chinese", "English"],
    )
    cinema = presenter.format_source_card(
        stream,
        context={"mode": "movies", "title": "Sample Movie"},
        film_quality=True,
        recommended=True,
        fields=presenter.CINEMA_CARD_FIELDS,
        source_key="k1",
    )
    assert set(cinema) == presenter.CINEMA_CARD_FIELDS
    assert cinema["source_key"] == "k1"
    assert cinema["type_plain"] == "BT种子"
    assert cinema["quality_plain"] == "2160p"
    assert cinema["seeders"] == "42"
    assert cinema["peers"] == "7"
    assert "杜比视界" in cinema["badges_plain"]
    assert "Atmos" in cinema["badges_plain"]
    assert cinema["size"] == "10 GB"

    legacy = presenter.format_source_card(
        stream,
        context={"mode": "movies", "title": "Sample Movie"},
        film_quality=False,
        fields=None,
    )
    assert {"codec", "display_title", "guid", "quality", "isPack", "fullLanguages"} <= set(legacy)


def test_display_budget_preserves_focused_row_beyond_cutoff():
    rows = [TorrentStream(guid=f"r{i}", title=f"Film.{i}.1080p.mkv") for i in range(5)]
    limited = presenter.apply_display_budget(
        rows,
        3,
        selected_key="r4",
        key_for=lambda row: row.guid,
        preserve_selected=True,
    )
    assert [row.guid for row in limited] == ["r0", "r1", "r4"]


def test_quality_tabs_and_filter_mutation_roundtrip():
    rows = [
        TorrentStream(guid="a", title="Movie.2160p.mkv", quality="4K"),
        TorrentStream(guid="b", title="Movie.1080p.mkv", quality="1080p"),
        TorrentStream(guid="c", title="Movie.1080p.WEB.mkv", quality="1080p"),
    ]
    tabs = presenter.quality_tabs(rows)
    assert tabs == [("全部", "__all__", 3), ("4K", "4k", 1), ("1080", "1080p", 2)]

    rules, menu, align = presenter.mutate_filter_rules({}, "quality_tab", "1080p")
    assert rules["quality"][0] == "quality_tab" and rules["quality"][1] == "1080p"
    assert menu == "quality" and align is True

    filtered_rows, _ = presenter.filter_sources(rows, rules, {})
    assert [row.guid for row in filtered_rows] == ["b", "c"]

    cleared, _, align_reset = presenter.mutate_filter_rules(rules, "quality_tab", "__all__")
    assert cleared == {} and align_reset is True


def test_plan_incremental_list_order_and_cursor_fallback():
    a = TorrentStream(guid="a", title="A.1080p.mkv")
    b = TorrentStream(guid="b", title="B.1080p.mkv")
    c = TorrentStream(guid="c", title="C.1080p.mkv")
    options = dict(
        key_for=lambda s: s.guid,
        incremental=True,
        filter_change=False,
        recommended_key="c",
        filter_applied=False,
        filtered_sources=None,
    )
    keys, _, removed, reorder, rec = presenter.plan_incremental_list_order(
        ["a", "b"], [c, a, b], hold_order=False, **options
    )
    assert keys == ["c", "a", "b"]
    assert removed == [] and reorder is True and rec == "c"

    keys, desired, removed, reorder, rec = presenter.plan_incremental_list_order(
        ["a", "b"], [c, a, b], hold_order=True, **options
    )
    assert keys == ["a", "b", "c"]
    assert removed == [] and reorder is False and rec == "c"
    assert set(desired) == {"a", "b", "c"}

    pos, guard = presenter.resolve_cursor_after_rebind(keys, "b", 1, filter_change=False)
    assert pos == 1 and guard == ("b", 1)

    pos_missing, guard_missing = presenter.resolve_cursor_after_rebind(
        ["a", "c"], "b", 1, filter_change=True
    )
    assert pos_missing == 0 and guard_missing is None


def test_addon_filter_options_disambiguates_duplicate_labels_and_applies_aliases():
    first = TorrentStream(
        guid="1",
        type="Direct",
        indexer="Birch",
        addonKey="org.birch.one|one",
        addonName="Birch",
        addonInstanceLabel="Birch Collection",
    )
    second = TorrentStream(
        guid="2",
        type="Direct",
        indexer="Birch",
        addonKey="org.birch.two|two",
        addonName="Birch",
        addonInstanceLabel="Birch Collection",
    )
    options = presenter.addon_filter_options([first, second])
    assert len(options) == 2
    assert len({label for _, _, label in options}) == 2

    aliased = presenter.addon_filter_options([first], aliases={first.addonKey: "我的站点"})
    assert aliased[0][2] == "我的站点 Collection"


def test_context_menu_actions_matrix():
    assert [a for _, a in presenter.context_menu_actions(TorrentStream(type="Torrent"))] == [
        "download_to_debrid",
        "add_to_torrserver",
        "subtitle_download",
        "upload_subtitle",
    ]
    assert [a for _, a in presenter.context_menu_actions(TorrentStream(type="Direct"))] == [
        "download_file",
        "subtitle_download",
        "upload_subtitle",
    ]
    assert [a for _, a in presenter.context_menu_actions(TorrentStream(type="Debrid"))] == [
        "pack_select",
        "download_file",
        "subtitle_download",
        "upload_subtitle",
    ]
    assert isinstance(OwnedFile(title="Movie.mkv"), TorrentStream)
