from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import pytest
from bobbi_platform.paths import ProfileBinding
from lib.cinema import companion_search as ui
from lib.cinema.video_addons import Preferences, available, compile_search, destination

A, B = 'plugin.video.example', 'org.example.archive'


def setup(tmp_path):
    location = [tmp_path/'A']
    def prefs():
        return Preferences(ProfileBinding(lambda key: location[0]/key))
    enabled = {A: True, B: True}
    def call(method, params):
        assert method == 'Addons.GetAddons' and params['enabled'] and params['type']=='xbmc.addon.video'
        return dict(addons=[dict(addonid=k, name=k, enabled=e) for k,e in enabled.items()])
    return prefs, enabled, location, call


def test_discovery_install_disable_upgrade_removal_and_independent_preferences(tmp_path):
    prefs, enabled, loc, call = setup(tmp_path)
    del enabled[A]
    assert destination(call, prefs(), A) is None
    enabled[A] = True
    current = prefs()
    assert destination(call, current, A) == 'plugin://'+A+'/'
    assert destination(call, current, A,'movie') is None
    current.save(A,pinned=True,search='/search/?term={title}&type=movie')
    assert current.save(B,pinned=False,search='/?q={title}') is True
    def keys(**kw): return [r['addonid'] for r in available(call,prefs(),**kw)]
    assert keys(pinned=True)==[A] and set(keys(search=True))=={A,B}
    enabled[A]=False
    assert keys(pinned=True)==[] and destination(call,current,A,'movie') is None
    enabled[A]=True
    assert keys(pinned=True)==[A]  # restart/update, new connection and addon object
    del enabled[A]
    assert not keys(pinned=True) and destination(call,prefs(),A) is None
    loc[0]=tmp_path/'B'
    assert not prefs().all()
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        current.save(B,pinned=True)
    loc[0]=tmp_path/'A'
    assert not current.binding.is_current() and prefs().all()[A][0]


def test_title_is_only_an_encoded_value_and_menu_does_not_query_inventory(monkeypatch,tmp_path):
    prefs, _, _, call=setup(tmp_path)
    name='片名，(2) "&q=other,中文'
    p=prefs();p.save(B,search='/find/list?type=film&term={title}')
    u=urlsplit(destination(call,p,B,name))
    assert (u.scheme,u.netloc,u.path)==('plugin',B,'/find/list') and parse_qs(u.query)=={'type':['film'],'term':[name]}
    monkeypatch.setattr(ui,'_text',lambda _: 'Search')
    monkeypatch.setattr(ui,'_rpc',lambda *_:pytest.fail('plugin lookup building a card'))
    (label,cmd),=ui.search_menu(name)
    assert label=='Search' and cmd.count('"')==2 and name not in cmd
    assert not ui.search_menu('bad\nname') and not ui.search_menu('  ')


@pytest.mark.parametrize('template',['https://a/?q={title}','//host/?q={title}','/../?q={title}','/%2e%2e/?q={title}',
                                '/?q={title}&q=1','/?q={title}&x={title}','/?q=abc','/x#f?q={title}','/x?q={title},no'])
def test_invalid_mapping_cannot_overwrite_live_mapping(tmp_path,template):
    prefs,_,_,call=setup(tmp_path);p=prefs();p.save(A,search='/?q={title}')
    with pytest.raises(ValueError): p.save(A,search=template)
    assert destination(call,p,A,'ok').endswith('/?q=ok')


def test_disabling_addon_while_chooser_is_open_never_dispatches(tmp_path,monkeypatch):
    import sys
    prefs,en,_,call=setup(tmp_path);p=prefs();p.save(A,search='/?q={title}')
    def pick(*_):
        en[A]=False
        return 0
    monkeypatch.setattr(ui,'_prefs',lambda:p);monkeypatch.setattr(ui,'_rpc',call);monkeypatch.setattr(ui,'_text',str)
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(Dialog=lambda:SimpleNamespace(select=pick)))
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(executebuiltin=lambda *_:pytest.fail('disabled plugin handoff')))
    ui.search({'title':'movie'})
