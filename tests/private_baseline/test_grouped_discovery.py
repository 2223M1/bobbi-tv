import json
import sys
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from bobbi_platform import paths
from bobbi_platform.libraries import Registry, import_catalog
from lib.cinema import search_groups as groups
from lib.cinema.video_addons import Preferences


def test_group_rows_never_dispatch_titles_and_stale_plugin_row_cannot_open(tmp_path, monkeypatch):
    roots = [tmp_path/'A']
    binding = lambda: real(lambda addon: roots[0]/addon)
    real = paths.ProfileBinding
    monkeypatch.setattr(paths, 'ProfileBinding', binding)
    prefs = Preferences(binding())
    plugin = 'org.example.archive'
    prefs.save(plugin, search='/search/?q={title}')
    active = [True]
    def rpc(method, params):
        assert method == 'Addons.GetAddons' and params['enabled'] is True
        assert 'Twin' not in str(params)
        return dict(addons=[dict(addonid=plugin, enabled=active[0])])
    monkeypatch.setattr(groups, '_rpc', rpc)
    monkeypatch.setattr(groups, '_text', str)
    sent, rows = [], []
    monkeypatch.setattr(sys, 'argv', ['plugin', '7'])
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(executebuiltin=sent.append))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        ListItem=lambda **_:SimpleNamespace(setProperty=lambda *a:None, setArt=lambda *a:None)))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(setContent=lambda *a:None,
        setPluginCategory=lambda *a:None, addDirectoryItems=lambda _, r, n:rows.extend(r),
        endOfDirectory=lambda *a, **kw:None))
    groups.listing(dict(query='Twin'))
    assert len(rows)==5 and not sent and all(plugin not in r[0] for r in rows)
    rows.clear()
    groups.listing(dict(query='Twin',group='plugins'))
    url, _, folder = rows.pop()
    assert not folder and urlsplit(url).netloc=='plugin.video.bobbi' and not sent
    p = {k:v[0] for k,v in parse_qs(urlsplit(url).query).items()}
    active[0] = False
    groups.open_plugin(p)
    assert sent == ['Container.Refresh']
    active[0] = True
    roots[0] = tmp_path/'B'
    groups.open_plugin(p)
    assert sent == ['Container.Refresh']
    roots[0] = tmp_path/'A'
    groups.open_plugin(p)
    assert sent[-1] == 'Container.Update("plugin://org.example.archive/search/?q=Twin")'


def test_same_title_keeps_movie_and_series_queries_separate_and_library_routes_scoped(tmp_path):
    term='两部同名 & 影片'
    for media in ('movies','tvshows'):
        u = urlsplit(groups.local_query(media, term))
        rule = json.loads(parse_qs(u.query)['xsp'][0])
        assert u.netloc == media
        assert rule == {'type':media,'rules':{'and':[{'field':'title','operator':'contains','value':[term]}]}}
    document = dict(schema='bobbi-library-v1', name='家庭收藏', items=[
        dict(title=term, id=str(i), year=y, url='https://film.invalid/private-'+str(i)) for i,y in enumerate((1964,2024))])
    with closing(Registry(tmp_path/'libraries.sqlite3')) as reg:
        src = import_catalog(json.dumps(document));reg.save(src)
        (name,target,folder),=groups.registered(reg,tmp_path,term,'sources')
        p = parse_qs(urlsplit(target).query)
        assert folder and name==src.name and p['q']==[term] and p['rev']==[reg.source_snapshot(src.id)[1]]
        assert 'private-' not in target
        reg.remove(src.id)
        assert list(groups.registered(reg,tmp_path,term,'sources')) == []
