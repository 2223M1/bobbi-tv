"""The host owns executable code. Bobbi reads only the host registry and content API."""
import json
from urllib.parse import urlsplit, parse_qs
import pytest
from bobbi_core import t4
from bobbi_core.library_contract import LibraryError
from bobbi_platform import t4_ui
from test_tvbox_import_ui import local, config, SPIDER, CMS, Dialog, from_file

URL = 'http://192.168.10.2:9978/api/sites'
SITE = dict(key='站点_1', name='Movies', type=3, api='csp_Local', hasJar=True, builtin=False,
            jar='private-value.jar', ext={'cookie':'private-value'}, ready=False, reason='', error='')
RAW = json.dumps([SITE,dict(SITE,key='missing',hasJar=False),dict(SITE,key='failed',error='private-value')]).encode()


def test_service_as_subscription_or_selected_bridge(local, monkeypatch):
    calls = []
    monkeypatch.setattr(t4_ui, 'read', lambda u,*_:calls.append(u) or RAW)
    dialog = Dialog(choices=[0], inputs=[URL], answers=[True])
    assert t4_ui.add(dialog, None, local)
    source, = local.sources()
    direct, = source.metadata['sites']
    assert direct['protocol']=='spider' and direct['key']=='站点_1'
    assert direct['api']==URL[:-5]+'spider/%E7%AB%99%E7%82%B9_1'
    assert 'private-value' not in str((source.metadata, dialog.messages))
    assert calls == [URL]
    dialog = Dialog(choices=[1,1],inputs=[URL],answers=[True,True])
    assert from_file(local, dialog, config(CMS,dict(SPIDER,key='站点 1'),dict(SPIDER,key='failed')))
    merged = next(s for s in local.sources() if s.id!=source.id)
    assert [v.get('protocol') for v in merged.metadata['sites']] == ['cms1','spider']
    assert merged.metadata['sites'][1]['api']==direct['api']
    assert calls == [URL,URL]
    assert 'private-value' not in str((merged.metadata, dialog.messages))
    assert len(t4_ui.saved_services(local)) == 1
    # Selecting a saved service still requires consent. No second address prompt.
    dialog = Dialog(choices=[1,2],answers=[False])
    assert not from_file(local, dialog, config(dict(SPIDER,key='站点 1')))
    assert calls == [URL,URL]
    dialog = Dialog(choices=[1,2],answers=[True,True])
    assert from_file(local, dialog, config(dict(SPIDER,key='站点 1')))
    assert calls == [URL,URL,URL] and '使用已保存的服务' in str(dialog.messages)
    assert '/api/' not in str(dialog.messages).split('使用已保存的服务')[-1]


def test_no_ambiguous_alias_and_exact_match_wins():
    keys=t4.bridge_keys(URL, lambda _:RAW)
    assert keys == ['站点_1']
    a,b = (dict(SPIDER,key=k) for k in ['站点 1','站点|1'])
    assert not t4.preview(config(a,b),bridge_url=URL,bridge_keys=keys).sites
    matched,=t4.preview(config(a,b,dict(SPIDER,key='站点_1')),bridge_url=URL,bridge_keys=keys).sites
    assert matched['key']=='站点_1'


def test_shared_host_can_be_larger_than_each_subscription():
    hosts = [dict(SITE,key='site_%d'%i) for i in range(366)]
    keys = t4.bridge_keys(URL, lambda _:json.dumps(hosts).encode())
    raw = config(dict(SPIDER,key='site_365'))
    result = t4.preview(raw,bridge_url=URL,bridge_keys=keys)
    assert len(result.sites)==1 and result.sites[0]['api'].endswith('/api/spider/site_365')
    assert not t4.diagnose_config(json.dumps(hosts).encode(), URL)['can_save']
    source = result.source('')
    t4.validate_saved(source)
    source.metadata['sites'][0]['api'] = URL.replace('/sites','/spider/site_1')
    with pytest.raises(LibraryError,match='INVALID_SOURCE'):
        t4.validate_saved(source)


@pytest.mark.parametrize('key',['..','foo/../a','a?query','a%2fb','a\\b','a#b'])
def test_site_keys_are_not_url_fragments(key):
    with pytest.raises(LibraryError):
        t4.bridge_keys(URL,lambda _:json.dumps([dict(SITE,key=key)]).encode())


def test_host_queries_and_direct_playback():
    site,=t4.preview(RAW,URL).sites
    calls = []
    def fetch(url):
        assert url.split('?')[0]==site['api'] and 'private-value' not in url
        p = {k:v[0] for k,v in parse_qs(urlsplit(url).query,keep_blank_values=True).items()}
        action=p.pop('do')
        calls.append(action)
        if action=='home':
            assert p=={'filter':'1'}
            return b'{"class":[]}'
        if action=='category':
            assert json.loads(p.pop('extend'))=={'year':'2001','country':'中国 & USA'}
            assert p=={'tid':'A&B','pg':'3','filter':'1'}
        if action=='search':
            assert p=={'key':'A&B 测试','quick':'0','pg':'2'}
        if action=='detail':
            assert p=={'ids':'a+b'}
            return b'{"list":[{"vod_id":"a+b","vod_name":"Demo","vod_play_from":"line","vod_play_url":"part$ep=3"}]}'
        if action=='player':
            assert p=={'flag':'line','id':'ep=3','vipFlags':''}
            return b'{"parse":0,"url":"https://media.invalid/demo.mp4"}'
        return b'{"list":[{"vod_id":"a+b"}]}'
    c=t4.Client(site,fetch)
    assert c.home()['list']
    assert c.category('A&B',3,{'year':'2001','country':'中国 & USA'})['list']
    assert c.search('A&B 测试',2)['list']
    assert c.detail('a+b')==[('line',[('part','ep=3')])]
    assert c.play('line','ep=3')==('https://media.invalid/demo.mp4',{})
    assert calls==['home','homeVideo','category','search','detail','player']


@pytest.mark.parametrize('reason', ['site_not_ready','site_not_registered','spider_unavailable','empty_result'])
def test_host_http_200_error_is_not_an_empty_catalog(reason):
    s,=t4.preview(RAW,URL).sites
    with pytest.raises(LibraryError,match='T4_SPIDER_') as e:
        t4.Client(s,lambda _:json.dumps({'error':reason,'hint':'private-value'}).encode()).home()
    assert 'private-value' not in str(e.value)
