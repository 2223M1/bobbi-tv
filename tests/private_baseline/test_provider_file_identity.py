"""Provider snapshots exercise the actual helpers; no live accounts or Kodi decoder."""
from types import SimpleNamespace
from threading import Event

import pytest

from lib.clients.debrid import alldebrid, realdebrid, torbox, offcloud
from lib.clients.debrid.common import PackChoiceRequired, manual_file_choice
from lib.domain.torrent import TorrentStream
from lib.gui import resolver_window, source_pack_select
from lib.utils.general.utils import DebridType

BASE = "https://files.invalid/"
HASH = "a" * 40


def ad(folders):
    helper = alldebrid.AllDebridHelper.__new__(alldebrid.AllDebridHelper)
    events = []
    def record(name, out):
        def f(arg):
            events.append((name, arg))
            return out
        return f
    helper.client = SimpleNamespace(
        add_magnet=record("add", {"data": {"magnets": [{"id": 71, "ready": True}]}}),
        get_files_and_links=record("files", [{"id": 71, "files": folders}]),
        create_download_link=record("unlock", {"data": {"link": BASE + "direct"}}))
    return helper, events


def folders(*names):
    return [{"n": n, "e": [{"n": "Feature.mkv", "l": BASE + str(i)}]} for i, n in enumerate(names)]


def test_single_uncategorized_movie_excludes_extras_and_invalid_leaves():
    helper, events = ad(folders("Extras", "Directors") +
        [{"n": "Feature.Remux.mkv", "l": ""}, {"n": "notes.txt", "l": BASE + "notes"}])
    got = helper.get_link(HASH, {"debrid_type": DebridType.AD, "is_torrent": True, "magnet": "unused"})
    assert got["filename"] == "Directors/Feature.mkv" and got["transient_url"]
    assert got["url"] == BASE + "direct" and not got["is_torrent"] and "magnet" not in got
    assert [e for e in events if e[0] == "unlock"] == [("unlock", BASE + "1")]


@pytest.mark.parametrize("nodes", [[], folders("Extras"), [{"n": "Feature.mkv", "l": "bad"}]])
def test_zero_does_not_resolve(nodes):
    helper, events = ad(nodes)
    assert helper.get_link(HASH, {}) is None
    assert [k for k, _ in events] == ["add", "files"]


def test_foreground_reuses_snapshot_and_background_never_chooses():
    helper, events = ad(folders("Theatrical", "DC"))
    assert helper.get_link(HASH, {}) is None
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as exc:
        helper.get_link(HASH, {})
    assert BASE not in str(exc.value)
    assert exc.value.pack["files"] == [(BASE+"0","Theatrical/Feature.mkv"),(BASE+"1","DC/Feature.mkv")]
    assert helper.get_link(HASH, {}) is None
    chosen = exc.value.pack.resolve({}, BASE + "1", "DC/Feature.mkv")
    assert chosen["filename"] == "DC/Feature.mkv"
    assert [e for e in events if e[0] == "unlock"] == [("unlock", BASE + "1")]


def test_episode_only_offers_the_requested_episode_versions():
    helper, _ = ad([{"n": folder, "e": [{"n": name, "l": BASE + str(i)}]}
        for i, (folder,name) in enumerate([("DC","Show.S02E03.mkv"),("Standard","Show.S02E03.mkv"),
                                           ("Other","Show.S02E04.mkv"),("Other","Show.S01E03.mkv")])])
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as exc:
        helper.get_link(HASH, {"tv_data":{"season":"2","episode":"3"}})
    assert [x[0] for x in exc.value.pack["files"]] == [BASE+"0", BASE+"1"]


def rd():
    helper = realdebrid.RealDebridHelper.__new__(realdebrid.RealDebridHelper)
    files = [dict(id=1, path="/notes.nfo", selected=1),
             dict(id=33, path="/DC/Feature.mkv", selected=1),
             dict(id=4, path="/not-selected.mkv", selected=0),
             dict(id=72, path="/Theatrical/Feature.mkv", selected=1)]
    info = {"id": "T", "files":files, "links":[BASE+str(i) for i in (1,33,72)]}
    calls = []
    helper.add_magnet = lambda *a, **k: "T"
    helper.client = SimpleNamespace(get_torrent_info=lambda _:info,
        create_download_link=lambda link: calls.append(link) or {"download":BASE+"direct"})
    return helper, info, calls


def test_rd_row_index_is_never_a_provider_link_index():
    helper, info, calls = rd()
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as exc:
        helper.get_link(HASH, {})
    assert exc.value.pack["files"] == [(33,"DC/Feature.mkv"),(72,"Theatrical/Feature.mkv")]
    info["files"].reverse()
    info["links"].reverse()
    assert exc.value.pack.resolve({}, 33, "DC/Feature.mkv")["filename"] == "DC/Feature.mkv"
    assert calls == [BASE+"33"]
    info["files"][2]["path"] = "/Different.mkv"
    assert exc.value.pack.resolve({}, 33, "DC/Feature.mkv") is None
    assert calls == [BASE+"33"]


@pytest.mark.parametrize("bad", ["missing", "duplicate", "link-count", "link-type", "changed-torrent", "missing-id"])
def test_rd_bad_mapping_never_unlocks_a_neighbor(bad):
    helper, info, calls = rd()
    if bad == "missing": info["files"][1]["id"] = 100
    if bad == "duplicate": info["files"][0]["id"] = 33
    if bad == "link-count": info["links"].pop()
    if bad == "link-type": info["links"][0] = None
    if bad == "changed-torrent": info["id"] = "other"
    if bad == "missing-id": info["files"][1].pop("id")
    if bad in ("duplicate","link-count","link-type","missing-id"):
        with pytest.raises(RuntimeError):
            helper.get_pack_link({"pack_info":dict(torrent_id="T",file_id=33,file_position=0)})
    else:
        assert helper.get_pack_link({"pack_info":dict(torrent_id="T",file_id=33,file_position=0)}) is None
    assert not calls


def test_rd_one_selected_video_can_follow_unselected_non_video():
    helper, info, calls = rd()
    for row in info["files"]:
        row["selected"] = int(row["id"] == 72)
    info["links"] = [BASE+"72"]
    assert helper.get_link(HASH, {})["filename"] == "Theatrical/Feature.mkv"
    assert calls == [BASE+"72"]


def test_torbox_file_zero_does_not_fallback_and_cloud_keeps_both_cuts(monkeypatch):
    helper = torbox.TorboxHelper.__new__(torbox.TorboxHelper)
    calls = []
    info = {"id":0, "download_present": True, "files":[
        {"id":0,"name":"DC/Feature.mkv","short_name":"Feature.mkv","size":12},
        {"id":92,"name":"Theatrical/Feature.mkv","short_name":"Feature.mkv","size":44}]}
    helper.client = SimpleNamespace(create_download_link=lambda *args: calls.append(args) or {"data": BASE+"play"},
        get_user_torrent_list=lambda: {"data":[info]})
    helper.add_torbox_torrent = lambda _: info
    monkeypatch.setattr(torbox, "get_public_ip", lambda:"fixture")
    assert helper.get_link(HASH, {}) is None and not calls
    assert helper.get_link(HASH, {"torrent_id":0,"file_id":0})["url"] == BASE+"play"
    assert calls == [(0,0,"fixture")]
    assert helper.get_link(HASH, {"torrent_id":0,"file_id":None}) is None
    assert [r["name"] for r in helper.get_cloud_downloads()] == ["DC/Feature.mkv","Theatrical/Feature.mkv"]


def test_offcloud_single_pack_is_available_and_alternatives_remain_distinct():
    helper = offcloud.OffcloudHelper.__new__(offcloud.OffcloudHelper)
    rows = [{"path":"DC/Feature.mkv","url":BASE+"dc"}]
    helper._get_cache_download_files = lambda _:rows
    assert helper.get_pack_info(HASH)["files"] == [(BASE+"dc","DC/Feature.mkv")]
    rows.append({"path":"Theatrical/Feature.mkv","url":BASE+"theatrical"})
    assert helper.get_link(HASH,{}) is None
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as exc:
        helper.get_link(HASH,{})
    assert exc.value.pack.resolve({},BASE+"dc","DC/Feature.mkv")["url"] == BASE+"dc"


@pytest.mark.parametrize("loss", ["before-click", "during-unlock", "cancel", "none"])
def test_native_normal_movie_uses_discovered_snapshot_and_rechecks_owner(monkeypatch, loss):
    helper, events = ad(folders("DC", "Theatrical"))
    state={"owner":True}
    def unlock(link):
        events.append(("unlock", link))
        if loss == "during-unlock":
            state["owner"] = False
        return {"data":{"link":BASE+"played"}}
    helper.client.create_download_link = unlock
    class Picker:
        def __init__(self, *args, **kw):
            self.kw = kw
            self.attempted = False
        def doModal(self):
            if loss == "cancel": return None
            if loss == "before-click": state["owner"] = False
            self.attempted = True
            obj = source_pack_select.SourcePackSelect.__new__(source_pack_select.SourcePackSelect)
            for key, val in self.kw.items(): setattr(obj, key, val)
            obj.position, obj.playback_info = 1, None
            obj.setProperty = lambda *a: None
            obj.close = lambda: None
            obj._resolve_item()
            return obj.playback_info
    monkeypatch.setattr(resolver_window, "SourcePackSelect", Picker)
    obj=resolver_window.ResolverWindow.__new__(resolver_window.ResolverWindow)
    obj.source=TorrentStream(type="Debrid", debridType=DebridType.AD, infoHash=HASH)
    obj.playback_client=object()
    obj.cancel_event=Event()
    obj._owns_selection=lambda:state["owner"]
    obj.item_information={}
    obj.close_windows=lambda:None
    obj._merge_item_information=obj._cache_playback_info=lambda:None
    obj._ensure_playback_info=lambda source:helper.get_link(source.infoHash, {})
    obj.resolve_single_source()
    assert [k for k,_ in events].count("add") == [k for k,_ in events].count("files") == 1
    assert [e for e in events if e[0]=="unlock"] == ([("unlock",BASE+"1")] if loss in ("none","during-unlock") else [])
    assert (obj.playback_info or {}).get("url") == (BASE+"played" if loss=="none" else None)
    if loss == "none":
        from bobbi_core.playback_request import data_identity, source_identity
        assert data_identity(obj.playback_info) == source_identity(obj.source) == "bt:" + HASH
    if loss == "cancel": assert obj.user_cancelled


@pytest.mark.parametrize("name,cls,container,key", [
    ("premiumize","PremiumizeHelper","content","link"),
    ("easydebrid","EasyDebridHelper","files","url"),
    ("debrider","DebriderHelper","files","download_link"),
])
def test_direct_file_providers_share_exact_version_policy(name, cls, container, key):
    from importlib import import_module
    typ = getattr(import_module("lib.clients.debrid." + name), cls)
    helper = typ.__new__(typ)
    entries = []
    helper.client = SimpleNamespace(create_download_link=lambda _: {container:entries})
    assert helper.get_link(HASH,{}) is None
    entries.append({"path":"Extras/Preview.mkv",key:BASE+"extra"})
    entries.append({"path":"Standard/Feature.mkv",key:BASE+"standard"})
    assert helper.get_link(HASH,{})["url"] == BASE+"standard"
    entries.append({"path":"DC/Feature.mkv",key:BASE+"dc"})
    assert helper.get_link(HASH,{}) is None
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as choice:
        helper.get_link(HASH,{})
    assert [r[1] for r in choice.value.pack["files"]] == ["Standard/Feature.mkv","DC/Feature.mkv"]
    assert choice.value.pack.resolve({},BASE+"dc","DC/Feature.mkv")["url"] == BASE+"dc"


@pytest.mark.parametrize("when", ["after-discovery", "during-unlock", "same-account"])
def test_actual_helper_dispatch_cannot_unlock_across_provider_token_replacement(monkeypatch, when):
    from lib.utils.debrid import debrid_utils as du
    helper, events = ad(folders("A","B"))
    state = {"token":"first"}
    helper.client.token = state["token"]
    monkeypatch.setattr(du, "get_setting", lambda key, default:state["token"])
    monkeypatch.setattr(du, "get_debrid_helper", lambda provider:helper)
    def unlock(link):
        events.append(("unlock",link))
        if when == "during-unlock": state["token"]="second"
        return {"data":{"link": BASE+"opened"}}
    helper.client.create_download_link = unlock
    with manual_file_choice(), pytest.raises(PackChoiceRequired) as choice:
        du.get_debrid_direct_url(DebridType.AD, {"info_hash": HASH})
    if when == "after-discovery": state["token"]="second"
    pack=choice.value.pack
    result=pack.resolve({}, *pack["files"][1])
    assert bool(result) == (when=="same-account")
    assert [v for k,v in events if k=="unlock"] == ([] if when=="after-discovery" else [BASE+"1"])


@pytest.mark.parametrize("kind", ["single", "choose-second", "back", "account-change"])
def test_standard_picker_reaches_existing_handoff_with_only_selected_media(monkeypatch, kind):
    from lib import portable
    from lib.utils.debrid import debrid_utils as du
    from lib.utils.player.utils import resolve_playback_url
    from lib.gui import source_pack_select as ui
    from bobbi_platform.standard_session import StandardSession
    from bobbi_platform.playback import Handoff
    props, opened, dialogs = {}, [], []
    state = {"account": {"account_id":"", "authenticated":False,"epoch":0}, "pressed":False}
    actor = StandardSession(SimpleNamespace(is_current=lambda s:s==state["account"],require_current=lambda *a,**kw:None))
    def call(action, body):
        if action=="account_status": return dict(state["account"])
        if body["operation"]=="subtitle_start": return {}
        return actor.dispatch(body)
    monkeypatch.setattr(portable,"call",call)
    monkeypatch.setattr(portable.xbmc,"Monitor",lambda:SimpleNamespace(abortRequested=lambda:False))
    monkeypatch.setattr(portable.xbmcgui,"Window",lambda _:SimpleNamespace(
        setProperty=lambda k,v:props.update({k:v}),getProperty=lambda k:props.get(k,"")))
    monkeypatch.setattr(portable.xbmcgui,"Dialog",lambda:SimpleNamespace(ok=lambda *args:dialogs.append(args)))
    helper, events = ad(folders("Standard") if kind=="single" else folders("Standard","DC"))
    helper.client.token = "fixture"
    monkeypatch.setattr(du,"get_setting",lambda *_:"fixture")
    monkeypatch.setattr(du,"get_debrid_helper",lambda _:helper)
    selected=TorrentStream(type="Debrid", debridType=DebridType.AD, guid="fixture-request",infoHash=HASH)
    win=SimpleNamespace(_selection_locked=False, item_information={}, playback_client=object(), position=2,
                        source_session=None, resolved=False, close=lambda:None,setProperty=lambda *a:None)
    win._ensure_playback_info=lambda src:resolve_playback_url({"type":src.type,"debrid_type":src.debridType,
        "info_hash":src.infoHash,"is_torrent": True, "is_pack":True})
    def opened_picker(source, pack, information, owner, current, **kw):
        class Picker:
            attempted=False
            def __init__(self,*a,**kw): self.current=kw["selection_current"]
            def doModal(self):
                if kind=="account-change": state["account"]["epoch"] = 1
                if kind=="back" or not self.current(): return None
                self.attempted=True
                return ui.resolve_pack_file(source,pack,information,1,playback_client=owner)
        return real_choose(source,pack,information,owner,current,factory=Picker)
    real_choose=ui.choose_pack
    monkeypatch.setattr(ui,"choose_pack",opened_picker)
    def submit(identity, handle, ready):
        return Handoff(identity, -1, lambda *a:None, lambda path,item: opened.append((path,item)),
                       lambda path,data:dict(data), ready)
    monkeypatch.setattr(portable,"standard_handoff",submit)
    def modal():
        if not state["pressed"]:
            state["pressed"]=True
            portable.queue_selected(win,selected)
    assert portable.manual_modal(win,modal) == (kind in ("single","choose-second"))
    assert len(opened) == (1 if kind in ("single","choose-second") else 0)
    assert not dialogs
    if opened:
        path,item=opened[0]
        assert path==BASE+"direct" and item["filename"]==("DC" if kind=="choose-second" else "Standard")+"/Feature.mkv"
        assert item["provider_file_key"] and item["transient_url"] and "pack_info" not in item
    assert [v for k,v in events if k=="unlock"] == (
        [BASE+"0"] if kind=="single" else [BASE+"1"] if kind=="choose-second" else [])
