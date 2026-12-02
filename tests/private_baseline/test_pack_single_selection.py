"""Pack cardinality and native positions must not select a different file."""
from threading import Event
from types import SimpleNamespace

import pytest

from lib.domain.torrent import TorrentStream
from lib.gui import resolver_window as resolver_ui
from lib.gui import source_pack_select as pack_ui
from lib.utils.general.utils import DebridType


@pytest.fixture
def pack(monkeypatch):
    state = SimpleNamespace(current=True, calls=[], modals=[], constructed=[], closes=[],
        fetched=[], merged=0, cached=0, modal_result=None, after_fetch=None,
        pack_info={"torrent_id": "torrent-owned", "files": [(71, "Only.Episode.mkv")]})
    owner = object()
    source = TorrentStream(type="Torrent", debridType=DebridType.RD, infoHash="a" * 40,
        isPack=True, streamSubtitles=[{"lang": "eng", "url": "https://fixture.invalid/sub.srt"}],
        stremioMetadata={"title": "Selected release"})
    information = {"mode": "tv", "ids": {"tmdb_id": "10"}, "tv_data": {"season": 1, "episode": 2},
        "request_id": "owned-request", "selection_policy": "exact"}

    def get_pack_info(**kwargs):
        state.fetched.append(kwargs)
        if state.after_fetch:
            state.after_fetch()
        return state.pack_info

    def resolve(data, *, playback_client):
        state.calls.append((data, playback_client))
        return dict(data, url="https://fixture.invalid/exact-file.mkv")

    class Picker:
        def __init__(self, *args, **kwargs):
            state.constructed.append(kwargs)

        def doModal(self):
            state.modals.append(True)
            return state.modal_result

    monkeypatch.setattr(resolver_ui, "get_pack_info", get_pack_info)
    monkeypatch.setattr(resolver_ui, "SourcePackSelect", Picker)
    monkeypatch.setattr(pack_ui, "resolve_stremio_playback_url", resolve)
    obj = resolver_ui.ResolverWindow.__new__(resolver_ui.ResolverWindow)
    obj.source, obj.item_information, obj.playback_client = source, information, owner
    obj.playback_info = None
    obj.cancel_event = Event()
    obj._owns_selection = lambda: state.current
    obj._merge_item_information = lambda: setattr(state, "merged", state.merged + 1)
    obj._cache_playback_info = lambda: setattr(state, "cached", state.cached + 1)
    obj.close_windows = lambda: state.closes.append("resolver")
    return SimpleNamespace(state=state, owner=owner, source=source, info=information, resolver=obj)


@pytest.mark.parametrize("pack_info", [None, {}, {"files": []}, {"files": None}, {"files": "bad"}])
def test_zero_or_malformed_file_list_never_opens_a_picker(pack, pack_info):
    pack.state.pack_info = pack_info
    pack.resolver.resolve_pack_source()
    assert pack.state.constructed == pack.state.modals == pack.state.calls == []
    assert pack.resolver.playback_info is None
    assert pack.state.merged == pack.state.cached == 0


@pytest.mark.parametrize("provider,locator,torrent_id", [
    (DebridType.RD, "opaque-file-id", "opaque-torrent-id"),
    (DebridType.TB, 0, 0),
    (DebridType.TB, 93, 22),
    (DebridType.AD, "https://fixture.invalid/locked-link", None),
    (DebridType.OC, "https://fixture.invalid/oc-file", None),
    (DebridType.PM, "https://fixture.invalid/pm-file", None),
])
def test_one_valid_file_resolves_exact_id_with_captured_owner_without_picker(pack, provider, locator, torrent_id):
    pack.source.debridType = provider
    pack.state.pack_info = {"files": [(locator, "Only.Episode.mkv")], "torrent_id": torrent_id}
    pack.resolver.resolve_pack_source()
    assert pack.state.constructed == pack.state.modals == []
    assert len(pack.state.calls) == 1
    data, owner = pack.state.calls[0]
    assert owner is pack.owner
    assert data["debrid_type"] == provider and data["is_pack"] is True
    assert data["is_torrent"] is False
    assert data["title"] == "Only.Episode.mkv"
    assert data["ids"] is pack.info["ids"] and data["tv_data"] is pack.info["tv_data"]
    assert data["stream_subtitles"] is pack.source.streamSubtitles
    assert data["stremio_metadata"] is pack.source.stremioMetadata
    assert data["pack_info"] == ({"file_id": locator, "file_position": 0, "torrent_id": torrent_id}
        if provider in (DebridType.RD, DebridType.TB) else {"url": locator, "file_position": 0})
    assert pack.state.merged == pack.state.cached == 1
    assert pack.state.closes == []
    assert pack.resolver.playback_info["url"] == "https://fixture.invalid/exact-file.mkv"


@pytest.mark.parametrize("row", [None, [], [71], [71, "file.mkv", "extra"], "bad",
    [None, "file.mkv"], [True, "file.mkv"], [-1, "file.mkv"], ["", "file.mkv"], [71, ""], [71, None]])
def test_invalid_single_file_never_opens_picker_or_resolves_a_fallback(pack, row):
    pack.state.pack_info["files"] = [row]
    pack.resolver.resolve_pack_source()
    assert pack.state.constructed == pack.state.modals == pack.state.calls == []
    assert pack.resolver.playback_info is None


@pytest.mark.parametrize("when", ["before", "after-fetch"])
@pytest.mark.parametrize("loss", ["cancel", "owner"])
def test_cancel_or_owner_loss_never_starts_pack_resolution(pack, when, loss):
    def lose():
        if loss == "cancel":
            pack.resolver.cancel_event.set()
        else:
            pack.state.current = False
    if when == "before":
        lose()
    else:
        pack.state.after_fetch = lose
    pack.resolver.resolve_pack_source()
    assert pack.state.constructed == pack.state.modals == pack.state.calls == []
    assert len(pack.state.fetched) == (0 if when == "before" else 1)


@pytest.mark.parametrize("result", [None, {"url": "https://fixture.invalid/chosen.mkv"}])
def test_multiple_files_keep_original_modal_and_cancel_result(pack, result):
    pack.state.pack_info["files"].append((99, "Other.Episode.mkv"))
    pack.state.modal_result = result
    pack.resolver.resolve_pack_source()
    assert len(pack.state.constructed) == len(pack.state.modals) == 1
    assert pack.state.constructed[0]["playback_client"] is pack.owner
    assert pack.state.constructed[0]["source"] is pack.source
    assert pack.state.constructed[0]["pack_info"] is pack.state.pack_info
    assert pack.state.calls == []
    assert pack.resolver.playback_info == result
    assert pack.state.merged == pack.state.cached == (1 if result else 0)
    assert pack.state.closes == ([] if result else ["resolver"])


def picker(pack, position):
    obj = pack_ui.SourcePackSelect.__new__(pack_ui.SourcePackSelect)
    obj.source, obj.pack_info = pack.source, pack.state.pack_info
    obj.item_information, obj.playback_client = pack.info, pack.owner
    obj.selection_current = lambda: pack.state.current
    obj.position, obj.playback_info = position, None
    obj.setProperty = lambda *args: None
    obj.close = lambda: pack.state.closes.append("picker")
    return obj


@pytest.mark.parametrize("position", [-1, -2, 2, 50, None, True, "0", 0.0])
def test_invalid_native_position_never_selects_last_or_another_file(pack, position):
    pack.state.pack_info["files"].append((99, "Other.Episode.mkv"))
    obj = picker(pack, position)
    obj._resolve_item()
    assert pack.state.calls == []
    assert obj.playback_info is None
    assert pack.state.closes == ["picker"]


@pytest.mark.parametrize("position", [0, 1])
def test_valid_native_position_preserves_original_row_and_exact_ids(pack, position):
    pack.state.pack_info["files"].append((99, "Other.Episode.mkv"))
    obj = picker(pack, position)
    obj._resolve_item()
    assert len(pack.state.calls) == 1
    data, owner = pack.state.calls[0]
    assert owner is pack.owner
    assert data["pack_info"] == dict(file_position=position,
        file_id=pack.state.pack_info["files"][position][0], torrent_id="torrent-owned")
    assert data["title"] == pack.state.pack_info["files"][position][1]
    assert pack.state.closes == ["picker"]


@pytest.mark.parametrize("provider", [DebridType.RD, DebridType.TB, DebridType.AD, DebridType.OC])
def test_single_uses_actual_stremio_adapter_and_existing_pack_helper_path(pack, monkeypatch, provider):
    from lib.clients.stremio.playback import resolve_stremio_playback_url
    from lib.utils.player import utils as player_utils

    pack.source.debridType = provider
    locator = 71 if provider in (DebridType.RD, DebridType.TB) else "https://fixture.invalid/file-link"
    pack.state.pack_info["files"] = [(locator, "Only.Episode.mkv")]
    helper_calls = []

    def get_link(debrid_type, data):
        helper_calls.append((debrid_type, dict(data["pack_info"])))
        data["url"] = "https://fixture.invalid/exact-file.mkv"
        return data

    monkeypatch.setattr(pack_ui, "resolve_stremio_playback_url", resolve_stremio_playback_url)
    monkeypatch.setattr(player_utils, "get_debrid_pack_direct_url", get_link)
    pack.resolver.resolve_pack_source()
    assert len(helper_calls) == 1
    assert helper_calls[0][0] == provider
    assert helper_calls[0][1] == (dict(file_id=locator, file_position=0, torrent_id="torrent-owned")
        if provider in (DebridType.RD, DebridType.TB) else dict(url=locator, file_position=0))
    assert pack.resolver.playback_info["url"] == "https://fixture.invalid/exact-file.mkv"
