"""Navigate real cloud routes against synthetic provider read APIs; no live accounts."""
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from lib.clients.debrid import cloud_history as cloud, offcloud, torbox, realdebrid
from lib.nav import debrid as nav
from lib.utils.general.utils import DebridType
from lib.utils.player.utils import resolve_playback_url


@pytest.fixture(params=[DebridType.RD,DebridType.TB,DebridType.OC])
def provider(request,monkeypatch):
    kind=request.param
    state=SimpleNamespace(token="fixture-credential-a",epoch=1,calls=[],rows=[],links=[],closed=[])
    def account(*_): return {"account_id":"","authenticated":False,"epoch":state.epoch}
    monkeypatch.setattr(cloud,"call",account)
    monkeypatch.setattr(cloud,"get_setting",lambda *_:state.token)
    names=["DC/Feature.mkv","Theatrical/Feature.mkv"]
    if kind==DebridType.RD:
        helper=realdebrid.RealDebridHelper.__new__(realdebrid.RealDebridHelper)
        state.rows=[dict(id=str(i),filename=n,download=f"https://files.invalid/{i}?sig=temporary") for i,n in enumerate(names)]
        client=SimpleNamespace(get_user_downloads_list=lambda page:list(state.rows))
    elif kind==DebridType.TB:
        helper=torbox.TorboxHelper.__new__(torbox.TorboxHelper)
        state.rows=[{"id":0,"download_present":True,"hash":"a"*40,"files":[dict(id=i,name=n,size=i+1) for i,n in enumerate(names)]}]
        client=SimpleNamespace(get_user_torrent_list=lambda:{"data":state.rows},
            create_download_link=lambda tid,fid,ip:state.calls.append(("open",fid)) or {"data":f"https://files.invalid/{fid}?sig=temporary"})
        monkeypatch.setattr(torbox,"get_public_ip",lambda:"fixture")
    else:
        helper=offcloud.OffcloudHelper.__new__(offcloud.OffcloudHelper)
        state.rows=[f"https://files.invalid/private-prefix/R/{n}?sig=temporary" for n in names]
        client=SimpleNamespace(get_cloud_history=lambda:[{"status":"downloaded","requestId":"R"}],
            explore_cloud_download=lambda parent,detailed:state.rows)
    helper.client=client
    def acquire(provider):
        assert provider==kind
        client.token=state.token
        state.calls.append(("helper",kind))
        return helper
    monkeypatch.setattr(cloud,"get_debrid_helper",acquire)
    class Item:
        def __init__(self,label): self.label=label; self.actions=[]
        def addContextMenuItems(self,actions): self.actions.extend(actions)
        def setProperty(self,*a): pass
    monkeypatch.setattr(nav,"build_list_item",lambda name,_:Item(name))
    monkeypatch.setattr(nav,"get_random_color",lambda *a,**k:"white")
    monkeypatch.setattr(nav,"end_of_directory",lambda **kw:state.closed.append(kw))
    monkeypatch.setattr(nav,"apply_section_view",lambda *a,**kw:None)
    monkeypatch.setattr(nav,"addDirectoryItem",lambda handle,url,item,isFolder:state.links.append((url,item,isFolder)))
    nav._personal_downloads(kind,{})
    assert state.closed==[{"cache":False}]
    assert all("sig=" not in text and "private-prefix" not in text and "fixture-credential" not in text and "files.invalid" not in text
        for url,item,_ in state.links for text in (url,item.label,str(item.actions)))
    items=[(url,item) for url,item,folder in state.links if not folder]
    assert len(items)==2 and all("action=play_media" in url for url,_ in items)
    state.payloads=[json.loads(parse_qs(urlsplit(url).query)["data"][0]) for url,item in items]
    return kind,state


def test_play_and_download_use_same_fresh_row(provider):
    kind,state=provider
    data=next(d for d in state.payloads if d["title"].startswith("DC/"))
    if kind==DebridType.RD: state.rows[0]["download"]="https://files.invalid/renewed"
    if kind==DebridType.OC: state.rows[0]=state.rows[0].replace("sig=temporary","sig=renewed")
    from bobbi_core.playback_request import data_identity
    identity=data_identity(data)
    assert data["selection_policy"]=="exact"
    got=resolve_playback_url(data)
    assert data_identity(got)==identity
    assert got and got["transient_url"] and cloud.resolve_cloud_row(data["_debrid_cloud_row"])==got["url"]
    assert ("renewed" in got["url"]) if kind!=DebridType.TB else got["url"].startswith("https://files.invalid/0?")


@pytest.mark.parametrize("change",["provider-account","bobbi-account","rename","duplicate","forged-title"])
def test_stale_row_does_not_open_or_download_another_file(provider,change):
    kind,state=provider
    ref=next(d["_debrid_cloud_row"] for d in state.payloads if d["title"].startswith("DC/"))
    if change=="provider-account": state.token="fixture-credential-b"
    if change=="bobbi-account": state.epoch+=1
    if change=="forged-title": ref["name"]="Theatrical/Feature.mkv"
    if change=="rename":
        if kind==DebridType.RD: state.rows[0]["filename"]="Other.mkv"
        elif kind==DebridType.TB: state.rows[0]["files"][0]["name"]="Other.mkv"
        else: state.rows[0]=state.rows[0].replace("/DC/","/Other/")
    if change=="duplicate":
        if kind==DebridType.TB: state.rows[0]["files"].append(state.rows[0]["files"][0])
        else: state.rows.append(state.rows[0])
    state.calls.clear()
    assert cloud.resolve_cloud_row(ref) is None
    assert not any(k=="open" for k,_ in state.calls)
    if change in ("provider-account","bobbi-account","forged-title"): assert not state.calls


def test_account_changes_after_lookup_discards_resolved_url(provider, monkeypatch):
    kind,state=provider
    original=cloud.CloudHistory._scope
    def scope(self):
        helper=original(self)
        state.epoch+=1
        return helper
    monkeypatch.setattr(cloud.CloudHistory,"_scope",scope)
    data=state.payloads[0]
    assert resolve_playback_url(data) is None and "url" not in data
