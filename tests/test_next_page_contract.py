import ast
from pathlib import Path
from types import SimpleNamespace
import pytest

from fake_kodi_host import ListItem

ROOT=Path(__file__).resolve().parents[1]
PLUGIN=ROOT/'addons/plugin.video.bobbi/lib'


def function(path,name,namespace):
    tree=ast.parse(path.read_text(encoding='utf-8'))
    node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),namespace)
    return namespace[name]


def test_shared_next_button_preserves_page_and_filters():
    rows=[]
    import os
    make_item = function(PLUGIN/'utils/kodi/utils.py', 'make_list_item', dict(ListItem=ListItem))
    ns=dict(make_list_item=make_item,os=os,ADDON_PATH='addon',get_addon_handle=lambda: 1,
        addDirectoryItem=lambda h,url,row,isFolder:rows.append((url,row,isFolder)),
        build_url=lambda action,**params:dict(action=action,**params))
    function(PLUGIN/'utils/general/utils.py','add_next_button',ns)('search',page=2,query='动画')
    url,row,folder=rows[0]
    assert row.offscreen
    assert url==dict(action='search',page=3,query='动画') and folder
    assert row.label=='下一页' and row.props=={'Bobbi.NextPage':'true'}


@pytest.mark.parametrize('action,page', [('next_page_anime',2),('catalog',3)])
def test_anime_keeps_legacy_current_vs_target_page(action,page):
    rows=[]
    ns=dict(xbmcgui=SimpleNamespace(ListItem=ListItem),_build_url=lambda action,**params:dict(action=action,**params))
    function(PLUGIN/'clients/tmdb/anime_fast_catalog.py','_add_next_item',ns)(rows,action,2,label='旧标签',query='新番')
    url,row,folder=rows[0]
    assert row.offscreen
    assert url==dict(action=action,page=page,query='新番') and folder
    assert row.label=='下一页' and row.props=={'Bobbi.NextPage':'true'}


@pytest.mark.parametrize('path', ['utils/views/continue_watching.py','utils/views/last_titles.py','utils/views/library.py',
    'clients/mdblist/mdblist.py','nav/debrid.py'])
def test_remaining_next_row_creators_publish_contract(path):
    tree=ast.parse((PLUGIN/path).read_text(encoding='utf-8'))
    calls=[node for node in ast.walk(tree) if isinstance(node,ast.Call)]
    assert any(isinstance(c.func,ast.Attribute) and c.func.attr=='setProperty'
        and [a.value for a in c.args if isinstance(a,ast.Constant)]==['Bobbi.NextPage','true'] for c in calls)
    if path in ('utils/views/last_titles.py', 'utils/views/library.py'):
        assert any(isinstance(c.func, ast.Name) and c.func.id == 'translation'
                   and [a.value for a in c.args if isinstance(a, ast.Constant)] == [90515] for c in calls)
        for folder, label in [('resource.language.zh_cn', '下一页'), ('English', 'Next Page')]:
            strings = PLUGIN.parent / 'resources' / 'language' / folder / 'strings.po'
            entry = 'msgctxt "#90515"\nmsgid "Next Page"\nmsgstr "' + label + '"'
            assert entry in strings.read_text(encoding='utf-8')
    else:
        assert any(isinstance(n, ast.Constant) and n.value == '下一页' for n in ast.walk(tree))
    assert not any(isinstance(n,ast.Constant) and isinstance(n.value,str)
        and n.value.startswith(('Next Page','Next (')) for n in ast.walk(tree))
