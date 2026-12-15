"""Mixed TVBox subscriptions: selected directory → scoped file → host; no remote code."""
from contextlib import closing
import json
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

import pytest

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError
from bobbi_platform import catalog_compatibility, paths, source_library_ui, t4_http, t4_ui, tvbox_search
from bobbi_platform.libraries import Registry
from bobbi_platform.t4_tokens import T4TokenStore

API = 'http://192.168.2.4:5244'
FILE = '夜空 #1 $ 星空.mkv'
CLOUD = dict(type=3, key='library', name='家庭影院', api='csp_AListSh', ext=[
    dict(type='global', username='NOT_A_SOURCE', syncWatch=True),
    dict(name='影视', server=API, startPage='/Movie'),
    dict(name='私人', server=API, startPage='/Other', search=False)])
T4 = dict(key='tv', name='测试频道', type=4, api='https://tv.invalid/list')
LATE = dict(key='late', name='慢站', type=4, api='https://slow.invalid/list')


def raw(*rows):
    return t4.compact(dict(sites=list(rows))).encode()


def test_standalone_annotated_array_keeps_literal_urls_and_quotes_and_limits_tolerance_to_imports():
    item = dict(T4, name='Text "/* // ,] */"', api='https://tv.invalid/a//file?q=/**/')
    annotated = b'\xef\xbb\xbf[// group\r\n' + t4.compact(item).encode() + b', /* end */ \n]'
    assert t4.preview(annotated) == t4.preview(raw(item))
    assert t4.diagnose_config(annotated)['can_save_t4']
    assert t4.collection(b'{"urls":[{"url":"https://a.invalid",},],}') == [('a.invalid','https://a.invalid')]
    for bad in (b'{"sites":[,]}', b'{"sites":[{},,]}', b'{"sites":[],"sites":[],}', b'{"sites":[]}/*'):
        assert not t4.diagnose_config(bad)['ok']
    for reply in (annotated, b'{"list":[],}', b'{"list":[/* empty */]}'):
        with pytest.raises(LibraryError):
            t4.document(reply)


def reply(**data):
    return t4.compact(dict(code=200, data=data)).encode()


def test_native_paths_and_safe_projection(tmp_path):
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as db:
        src = t4.preview(raw(CLOUD, T4)).source('')
        assert src.name == '家庭影院'
        db.save(src)
        sites = db.get(src.id).metadata['sites']
        assert [s['name'] for s in sites] == ['影视', '私人', '测试频道']
        assert [s['searchable'] for s in sites] == [True, False, True]
        assert 'NOT_A_SOURCE' not in str(sites)
        with pytest.raises(LibraryError, match='T4_NO_SEARCH'):
            t4.Client(sites[1], pytest.fail).search('星', 1)
        assert t4.preview(raw(dict(CLOUD, ext=list(reversed(CLOUD['ext']))))).sites[1] == sites[0]
    with closing(Registry(tmp_path / 'libraries.sqlite3', read_only=True)) as db:
        assert db.sources()[0] == src


def test_old_reader_blocked_only_after_new_protocol_is_persisted(tmp_path):
    with closing(Registry(tmp_path / 'addon_data' / catalog_compatibility.REGISTRY)) as store:
        store.save(t4.preview(raw(T4)).source(''))
        assert catalog_compatibility.registry_requirements(tmp_path) == {'t4'}
        store.save(t4.preview(raw(CLOUD)).source(''))
        assert catalog_compatibility.registry_requirements(tmp_path) == {'t4', 'tvbox_protocols'}


def test_real_layout_multiple_roots_and_only_registered_spiders():
    rows = [dict(CLOUD, ext=[dict(server='http://cloud.invalid:5678', name='Films'+str(i),
                                  startPage='/Films'+str(i)) for i in range(11)])]
    rows += [dict(type=3, key='ext'+str(i), name='S'+str(i), api='csp_Custom',
                  jar='./ignored.jar', ext={'password':'NEVER_PERSIST'}) for i in range(49)]
    doc = raw(*rows)
    diag = t4.diagnose_config(doc)
    assert diag['counts']['type3'] == 50 and diag['alist_needs_server'] == 11 and not diag['can_save']
    assert 'NEVER_PERSIST' not in str(diag)
    opts = dict(alist_url=API, bridge_url='https://bridge.invalid/api', bridge_keys=['ext5', 'outside'])
    parsed = t4.preview(doc, **opts)
    assert len(parsed.sites) == 12 and parsed.unsupported == 48
    assert parsed.sites[-1]['key'] == 'ext5'
    assert 'NEVER_PERSIST' not in str(parsed.sites)
    assert t4.diagnose_config(doc, **opts)['can_save']
    assert not t4.diagnose_config(doc, bridge_url=API)['can_save']


@pytest.mark.parametrize('bad', ['/MovieX', '/Movie/..', '/Movie/%2e%2E', '/Movie/a%2Fb', '/Movie/../Private'])
def test_filesystem_rejects_scope_escape_before_fetch(bad):
    site = t4.preview(raw(CLOUD)).sites[0]
    client = t4.Client(site, lambda *a: pytest.fail('Unexpected network I/O'))
    with pytest.raises(LibraryError):
        client.category(bad, 1)
    with pytest.raises(LibraryError):
        client.detail(bad + '/movie.mkv')


def test_paging_guest_search_and_line_validation():
    site = t4.preview(raw(CLOUD)).sites[0]
    def request(url, payload):
        assert payload['page'] == 2 and payload['per_page'] == 100 and payload['password'] == ''
        if url.endswith('/search'):
            assert payload['keywords'] == '夜空' and payload['parent'] == '/Movie'
            return reply(content=[dict(parent='/Movie/2026', name=FILE, is_dir=False)], total=202)
        assert url.endswith('/list') and payload['path'] == '/Movie'
        return reply(content=[dict(name='2026', is_dir=True), dict(name='notes.txt', is_dir=False)], total=201)
    client = t4.Client(site, request)
    assert client.category('/Movie', 2) == {'class':[{'type_id':'/Movie/2026','type_name':'2026'}],
                                             'page':2, 'pagecount':3, 'list':[]}
    match = client.search('夜空', 2)['list'][0]
    line, eps = client.detail(match['vod_id'])[0]
    assert line == 'AList' and len(eps) == 1 and match['vod_remarks'] == '2026'
    with pytest.raises(LibraryError, match='T4_CHANGED'):
        t4.Client(site, lambda *a: reply(name='other.mkv', is_dir=False)).play(line, eps[0][1])
    with pytest.raises(LibraryError, match='T4_AUTH'):
        t4.Client(site, lambda *a: b'{"code":403}').play(line, eps[0][1])


def test_directory_single_file_and_subscription_search(tmp_path, monkeypatch):
    rows, calls = [], []
    def request(url, *args, **kw):
        calls.append(url)
        if url.startswith(API):
            assert kw['payload'].get('path', kw['payload'].get('parent')) == '/Movie'
            return reply(content=[dict(name=FILE, is_dir=False),dict(name='2026', is_dir=True)], total=2)
        if 'slow.invalid' in url:
            raise LibraryError('T4_TIMEOUT')
        return t4.compact({'list':[dict(vod_id='secret-id', vod_name='夜空')]}).encode()

    def item(label, url, folder, label2='', **kwargs):
        return url, SimpleNamespace(label=label, label2=label2, setInfo=lambda *a:None), folder

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: SimpleNamespace(abortRequested=lambda:False)))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda:SimpleNamespace(input=lambda *_:'夜空')))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(setPluginCategory=lambda *a:None,
        setContent=lambda *a:None, addDirectoryItems=lambda h, entries, n: rows.extend(entries),
        endOfDirectory=lambda *a, **kw:None))
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: SimpleNamespace(root=lambda:tmp_path, is_current=lambda:True))
    monkeypatch.setattr(source_library_ui, 'operation', lambda f:f(time.monotonic()+5,lambda:False))
    monkeypatch.setattr(t4_ui, 'read', request)
    def params(index):
        return {k:v[0] for k,v in parse_qs(urlsplit(rows[index][0]).query).items()}
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        src = t4.preview(raw(CLOUD, T4, LATE)).source('')
        store.save(src)
        t4_ui.execute_directory(8, dict(action='browse', source=src.id), store, item)
        search, home = params(0), params(1)
        assert not calls and search['site']=='all'
        assert not rows[0][2]
        commands = []
        monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', commands.append, raising=False)
        t4_ui.execute_directory(-1, search, store, item)
        assert len(commands) == 1 and commands[0].startswith('Container.Update("')
        result_url = commands[0][len('Container.Update("'):-2]
        search = {k:v[0] for k,v in parse_qs(urlsplit(result_url).query).items()}
        assert search['q']=='夜空' and not calls
        monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(Dialog=lambda:SimpleNamespace(
            input=lambda *_: pytest.fail('Reopening a result folder must not prompt again'))))
        rows.clear()
        t4_ui.execute_directory(8, home, store, item)
        assert rows[1][2] and params(1)['action']=='t4_cat'
        assert not rows[2][2] and params(2)['action']=='t4_play'
        rows.clear()
        calls.clear()
        t4_ui.execute_directory(8, search, store, item)
        assert len(calls)==3
        assert [params(i)['site'] for i in range(len(rows))]==['0','0','2','3']
        assert rows[1][1].label2=='影视' and rows[2][1].label2=='测试频道'
        assert params(3)['q']=='夜空' and params(3)['action']=='t4_search'
        assert all('secret-id' not in u and '/Movie' not in u and API not in u for u,_,_ in rows)
        play = params(1)
        with T4TokenStore(tmp_path / 't4-tokens.sqlite3', read_only=True) as tokens:
            choice=t4_http.selection_with_play_token(src.metadata['sites'][0],play['ptok'])
            def get(url, payload):
                assert url==API+'/api/fs/get' and payload['path']=='/Movie/'+FILE
                return reply(name=FILE,is_dir=False,raw_url=API+'/media/test.mkv?sig=a%2Fb')
            url, headers, _ = t4_http.resolve_selected(src, choice, generation=play['rev'], token_store=tokens, fetch=get)
            assert url==API+'/media/test.mkv?sig=a%2Fb' and not headers
            with pytest.raises(LibraryError,match='T4_TOKEN_EXPIRED'):
                t4_http.resolve_selected(src,choice,generation='a'*64,token_store=tokens,fetch=get)


def test_subscription_search_collapses_aliased_roots_and_discards_late_results(monkeypatch):
    from threading import Event
    spec = dict(CLOUD, ext=[dict(name=n, server=API, startPage='/Films') for n in ('A','B')])
    sites = t4.preview(raw(spec, LATE)).sites
    slow = Event()
    exited = Event()
    calls = []
    def fetch(site, url, deadline, cancelled, body):
        calls.append(site['name'])
        if site['key'] == 'late':
            slow.set()
            while not cancelled():
                time.sleep(.01)
            exited.set()
            raise LibraryError('T4_CANCELLED')
        assert slow.wait(2)
        return reply(content=[dict(name=f'Film{i}.mp4', parent='/Films', is_dir=False)
                              for i in range(10)], total=10)
    monkeypatch.setattr(tvbox_search, 'FIRST_RESULT_GRACE', .1)
    found, late = tvbox_search.search(sites, 'Film', fetch, time.monotonic()+4, lambda: False)
    assert sorted(calls)==['A','慢站'] and exited.is_set()
    assert len(found[1]['list'])==8 and found[1]['pagecount']==2
    assert late==(2,None,'T4_TIMEOUT')


def test_overlap_keeps_first_site_and_disambiguates_same_names(tmp_path):
    spec = dict(CLOUD, ext=[dict(name=n, server=API, startPage=p) for n,p in
                            [('主目录','/'), ('电影','/Films'), ('副本','/Films')]])
    source = t4.preview(raw(spec)).source('')
    sites = source.metadata['sites']
    assert tvbox_search.searchable_indices(sites) == [0,1]
    def fetch(site, url, deadline, cancelled, body):
        return reply(content=[dict(name='shared.mkv',parent='/Films/S',is_dir=False),
                              dict(name='same', parent='/Films/S1',is_dir=True),
                              dict(name='same', parent='/Films/S2',is_dir=True)],total=3)
    (a,one,_),(b,two,_) = tvbox_search.search(sites,'same',fetch,time.monotonic()+3,lambda:False)
    assert (a,b)==(0,1) and not two['list'] and not two['class']
    assert len(one['list'])==1 and len(one['class'])==2
    rows = []
    with T4TokenStore(tmp_path/'tokens.sqlite3') as db:
        t4_ui._add_site_results(rows,lambda name,url,folder,label2: (name,label2,url),
                                 db,source,'a'*64,a,one,grouped=True)
    assert [row[1] for row in rows] == ['主目录 · Films/S1','主目录 · Films/S2','主目录 · Films/S']
    assert all('site=0' in r[2] and '/Films' not in r[2] for r in rows)


def test_identical_results_collapse_but_disagreeing_ids_are_rejected():
    a = {'vod_id': 1,'vod_name': 'a'}
    b = dict(a,vod_id=2)
    data = {'list':[a]*10+[b]}
    summary = tvbox_search._summary(data,False)
    assert summary['pagecount'] == 1
    assert t4_ui._vod_cards(data) == t4_ui._vod_cards(summary)
    assert [c[1] for c in t4_ui._vod_cards(data)] == ['1','2']
    data['list'].append(dict(a,vod_name='different'))
    with pytest.raises(LibraryError,match='T4_CHANGED'):
        t4_ui._vod_cards(data)
    with pytest.raises(LibraryError,match='T4_CHANGED'):
        tvbox_search._summary(data,False)
