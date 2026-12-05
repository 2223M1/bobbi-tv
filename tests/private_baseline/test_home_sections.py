import copy
from types import SimpleNamespace
import sys
import pytest
from bobbi_platform.paths import ProfileBinding
from lib.cinema import sections, section_ui
from lib.db.pickle_db import PickleDatabase


def test_section_tree_edits_never_change_playback_or_shared_child_identity():
    rows = sections.edit([], 'section', title='客厅')
    root = rows[0]['id']
    rows = sections.edit(rows, 'section', title='资料库', parent=root)
    child = rows[1]['id']
    rows = sections.edit(rows, 'widget', section=child, kind='plugin', ref='org.example.video', title='插件')
    rows = sections.edit(rows, 'widget', section=root, kind='rail', ref='continue_watching', title='继续观看')
    old = copy.deepcopy(rows)
    copied = sections.edit(rows, 'copy', section=root)
    clone = copied[1]
    assert rows == old and clone['id'] != root and clone['widgets'][0]['id'] != rows[0]['widgets'][0]['id']
    new_child, = [r for r in copied if r['parent'] == clone['id']]
    assert new_child['widgets'][0]['id'] != rows[1]['widgets'][0]['id']
    assert sections.edit(copied, 'delete', section=clone['id']) == rows
    assert not sections.edit(rows, 'reset', section=root)[0]['widgets']
    assert not rows[1]['hidden'] and sections.edit(rows, 'hide', section=child)[1]['hidden']
    with pytest.raises(ValueError):
        sections.edit(rows, 'section', parent=child, title='Grandchild')
    with pytest.raises(ValueError):
        sections.edit(rows, 'widget', section=root, kind='plugin', ref='https://example.invalid/a', title='Invalid')


@pytest.mark.parametrize(('installed','expected'), [(True,'Cinema Archive'), (False,'Offline collection')])
def test_reset_one_widget_resolves_even_disabled_names_and_keeps_its_neighbours(tmp_path,monkeypatch,installed,expected):
    store=sections.HomeSections(ProfileBinding(lambda addon:tmp_path/addon))
    def change(op,**kwargs):
        return store.change(store.snapshot(),op,**kwargs)
    root=change('section',title='Home')[0]['id']
    change('widget',section=root,kind='rail',ref='popular_movies',layout='wall',title='My movies')
    rows=change('widget',section=root,kind='plugin',ref='org.example.archive',layout='wall',title='Cinema Archive')
    first,second=rows[0]['widgets']
    assert sections.default_layout('rail','popular_movies')=='poster'
    change('rename',section=root,widget=second['id'],title='Offline collection')
    change('hide',section=root,widget=second['id'])
    def rpc(method,args):
        assert method=='Addons.GetAddonDetails' and args['addonid']==second['ref']
        return {'addon':{'addonid':second['ref'],'name':'Cinema Archive','enabled':False}} if installed else {}
    monkeypatch.setattr(section_ui,'_rpc',rpc)
    monkeypatch.setattr(section_ui,'_choices',lambda *args:'reset')
    monkeypatch.setattr(section_ui,'_text',str)
    monkeypatch.setattr(section_ui,'_dialog',lambda:SimpleNamespace(yesno=lambda *args:True))
    snapshot=store.snapshot()
    section_ui._options(store,snapshot,snapshot[1][0],snapshot[1][0]['widgets'][1])
    assert store.snapshot()[1][0]['widgets']==[first,dict(second,title=expected,layout='wide',hidden=False)]


def test_two_editors_and_profile_switch(tmp_path):
    profile = [tmp_path/'A']
    bind = lambda: ProfileBinding(lambda addon: profile[0]/addon)
    a, b = sections.HomeSections(bind()), sections.HomeSections(bind())
    before = b.snapshot()
    a.change(a.snapshot(), 'section', title='影院')
    with pytest.raises(ValueError, match='section_changed'):
        b.change(before, 'section', title='Overwritten')
    assert b.snapshot()[1][0]['title'] == '影院'
    profile[0] = tmp_path/'B'
    assert sections.HomeSections(bind()).snapshot()[1] == []
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        a.snapshot()


def test_each_widget_publishes_only_one_layout_and_stale_slots_clear(monkeypatch):
    home = {}
    window = SimpleNamespace(setProperty=home.__setitem__, getProperty=lambda k: home.get(k,''),
                             clearProperty=lambda k: home.pop(k,None))
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(Window=lambda _:window))
    store = SimpleNamespace(binding=SimpleNamespace(require_current=lambda:None))
    monkeypatch.setattr(section_ui,'inventory',lambda _: {'org.example.v': {}})
    rows=sections.edit([], 'section',title='Selected')
    root=rows[0]['id']
    for kind,ref,layout in [('rail','continue_watching','wide'),('view','b'*32,'wall'),('plugin','org.example.v','poster')]:
        rows=sections.edit(rows, 'widget', section=root, title=kind, kind=kind, ref=ref, layout=layout)
    section_ui._publish(store, rows[0], rows)
    assert home['Bobbi.CustomSlot1.StripPath'].endswith('continue_watching_menu')
    assert home['Bobbi.CustomSlot2.WallPath'].endswith('view_id='+'b'*32)
    assert home['Bobbi.CustomSlot2.StripPath'] == home['Bobbi.CustomSlot3.WallPath'] == ''
    assert 'bobbi_section_plugin' in home['Bobbi.CustomSlot3.StripPath']
    home['Bobbi.CustomSelected']='3'
    rows=sections.edit(rows,'widget',section=root,title='NAS',kind='library',ref='c'*32)
    rows=sections.edit(rows,'up',section=root,widget=rows[0]['widgets'][3]['id'])
    section_ui._publish(store, rows[0], rows)
    assert home['Bobbi.CustomSelected']=='4'  # Follow the selected plugin, not its former slot.
    assert home['Bobbi.CustomSlot3.StripPath'].endswith('action=home_browse&source='+'c'*32)
    rows=sections.edit(rows,'reset',section=root)
    section_ui._publish(store, rows[0], rows)
    assert not any('.StripPath' in k or '.WallPath' in k for k in home)
    assert not home['Bobbi.CustomSelected']


def test_open_section_back_returns_to_parent_in_1199_without_previous_menu(tmp_path, monkeypatch):
    store = sections.HomeSections(ProfileBinding(lambda addon: tmp_path / addon))
    root = store.change(store.snapshot(), 'section', title='客厅')[0]['id']
    rows = store.change(store.snapshot(), 'section', title='资料库', parent=root)
    child = rows[1]['id']
    home = {}
    window = SimpleNamespace(
        setProperty=home.__setitem__,
        getProperty=lambda k: home.get(k, ''),
        clearProperty=lambda k: home.pop(k, None),
    )
    builtins = []
    active_1199 = [True]
    xbmc_stub = SimpleNamespace(
        executebuiltin=builtins.append,
        getCondVisibility=lambda expr: active_1199[0] if expr == 'Window.IsActive(1199)' else False,
    )
    monkeypatch.setitem(sys.modules, 'xbmc', xbmc_stub)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda _: window))
    monkeypatch.setattr(section_ui, 'HomeSections', lambda: store)

    # 1. Normal sub-space back: publishes parent, clears Bobbi.CustomParent, focuses 9150 (sub-space entry), no PreviousMenu.
    section_ui._publish(store, rows[1], rows)
    assert home['Bobbi.CustomParent'] == root
    section_ui.open_section({'back': '1'})
    assert home['Bobbi.CustomSection'] == root
    assert home['Bobbi.CustomParent'] == ''
    assert home['Bobbi.CustomChildren'] == '1'
    assert builtins == ['SetFocus(9150)']

    # 2. Sub-space back when child was concurrently hidden: falls back to 9100 instead of hidden 9150.
    builtins.clear()
    rows = store.change(store.snapshot(), 'hide', section=child)
    home['Bobbi.CustomParent'] = root
    section_ui.open_section({'back': '1'})
    assert home['Bobbi.CustomSection'] == root
    assert home['Bobbi.CustomChildren'] == ''
    assert builtins == ['SetFocus(9100)']

    # 3. Sub-space back when parent was concurrently hidden/deleted while still in 1199: exits once via PreviousMenu.
    builtins.clear()
    store.change(store.snapshot(), 'hide', section=root)
    home['Bobbi.CustomParent'] = root
    section_ui.open_section({'back': '1'})
    assert builtins == ['PreviousMenu']

    # 4. Stale back callback after user already left window 1199 must not send SetFocus or PreviousMenu elsewhere.
    builtins.clear()
    active_1199[0] = False
    home['Bobbi.CustomParent'] = root
    section_ui.open_section({'back': '1'})
    assert builtins == []
