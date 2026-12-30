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


def test_unmapped_search_never_enumerates_installed_plugins(tmp_path):
    prefs, _, _, _ = setup(tmp_path)
    def unexpected(*_):
        pytest.fail('No local mapping could match this request')
    assert available(unexpected, prefs(), search=True) == []
    prefs().save(A, pinned=True)
    assert available(unexpected, prefs(), search=True) == []


def test_live_preference_edit_cannot_hide_installed_plugins_or_local_search(tmp_path, monkeypatch):
    import sqlite3
    import sys
    from contextlib import closing
    from lib.cinema import search_groups as groups
    from bobbi_platform import paths

    prefs, _, _, call = setup(tmp_path)
    p = prefs()
    p.save(A, pinned=True, search='/?q={title}')
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: p.binding)
    monkeypatch.setattr(ui, '_prefs', lambda: p)
    for module in (groups, ui):
        monkeypatch.setattr(module, '_rpc', call)
        monkeypatch.setattr(module, '_text', str)
    rows, menus, ends = [], [], []
    def item(**kwargs):
        assert kwargs['offscreen'] is True
        return SimpleNamespace(setArt=lambda *_:None, setProperty=lambda *_:None,
                               addContextMenuItems=menus.extend)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=item))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setPluginCategory=lambda *_: None, setContent=lambda *_: None,
        addDirectoryItem=lambda _, url, item, isFolder:rows.append(url),
        addDirectoryItems=lambda _, items, n:rows.extend(r[0] for r in items),
        endOfDirectory=lambda *a, **kw:ends.append(kw)))
    monkeypatch.setattr(sys, 'argv', ['plugin', '7'])
    with closing(sqlite3.connect(p.file)) as edit:
        edit.execute('BEGIN EXCLUSIVE')
        ui.listing({})
        assert {'plugin://' + k + '/' for k in (A,B)} <= set(rows)
        assert not menus, 'An unknown pin state must not offer an opposite edit'
        rows.clear()
        groups.listing({'query':'Twin'})
        assert any('group=kodi' in url for url in rows)
        rows.clear()
        groups.listing({'query':'Twin','group':'kodi'})
        assert {urlsplit(url).netloc for url in rows} == {'movies','tvshows'}
        rows.clear()
        groups.listing({'query':'Twin','group':'plugins'})
        assert len(rows) == 1 and parse_qs(urlsplit(rows[0]).query)['group'] == ['plugins']
        assert A not in rows[0]
        rows.clear()
        ui.listing({'pins':'1'})
        assert len(rows) == 1 and parse_qs(urlsplit(rows[0]).query)['pins'] == ['1']
        assert len(ends) == 5 and not any(x.get('succeeded') is False for x in ends)
        edit.rollback()
    rows.clear()
    ui.listing({'pins':'1'})
    assert rows == ['plugin://' + A + '/'] and p.all()[A] == (True, '/?q={title}')


@pytest.mark.parametrize("text", ['abc&action=play', 'a"b', 'RunPlugin(other)', '%', 'a%2', 'x,y', 'x\n'])
def test_cached_title_cannot_add_another_parameter_or_command(text):
    from lib.catalog_cards import search_menu
    assert not search_menu(text, 'Search')
