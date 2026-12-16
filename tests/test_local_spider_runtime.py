"""Build the actual optional add-on and exercise process isolation through the production client."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import zipfile
import pytest

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError
from bobbi_platform import local_spider, t4_http, t4_ui
from test_tvbox_import_ui import Dialog, SPIDER, config, from_file, local

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def extension(local, tmp_path, monkeypatch):
    reg = {'sites':{'one':{'adapter':'sample_provider:Spider','ext':'own-data'}}}
    (tmp_path/'registry.json').write_text(json.dumps(reg), encoding='utf8')
    (tmp_path/'sample_provider.py').write_text("""
import os,time
class Spider:
    def init(self, data):
        assert data=='own-data'
        print('do not log')
    def homeContent(self, f):
        return {'class':[{'type_id':'1','type_name':'Films'}],'pid':os.getpid()}
    def categoryContent(self,t,p,f,e):
        return {'list':[{'vod_id':'7','vod_name':t+p+e['year']}]}
    def searchContent(self,key,quick,page):
        if key=='sleep': time.sleep(20)
        if key=='fail': raise RuntimeError('private-value')
        return {'list':[{'vod_id':'7','vod_name':key+page}]}
    def detailContent(self,ids):
        return {'list':[{'vod_id':ids[0],'vod_name':'Film','vod_play_from':'A','vod_play_url':'Episode$part'}]}
    def playerContent(self,flag,id,flags):
        return {'parse':0,'url':'https://media.invalid/demo.mp4'}
""",encoding='utf8')
    (tmp_path/'secret.txt').write_text('do not include')
    subprocess.run([sys.executable,'-B',str(ROOT/'tools/build_tvbox_extension.py'),str(tmp_path),
                    '--output',str(tmp_path)],check=True,capture_output=True,timeout=10)
    package, = tmp_path.glob('*.zip')
    with zipfile.ZipFile(package) as archive:
        assert not any('secret.txt' in n for n in archive.namelist())
        archive.extractall(tmp_path/'addons')
    root = tmp_path/'addons'/local_spider.ADDON
    state = SimpleNamespace(enabled=True,root=root)
    sys.modules['xbmc'].getCondVisibility=lambda check: state.enabled and check=='System.AddonIsEnabled(script.module.bobbi.spiders)'
    monkeypatch.setitem(sys.modules,'xbmcaddon',SimpleNamespace(Addon=lambda _:SimpleNamespace(getAddonInfo=lambda _:str(root))))
    monkeypatch.setitem(sys.modules,'xbmcvfs',SimpleNamespace(translatePath=lambda value:value))
    return state


def _site(local):
    d = Dialog(choices=[1],answers=[True])
    assert from_file(local,d,config(SPIDER))
    site, = local.sources()[0].metadata['sites']
    assert site['protocol']=='localspider'
    assert 'private-value' not in str((site,d.messages)) and 'bobbi-runtime' not in str(d.messages)
    return site


def _client(site, deadline=6, cancelled=lambda:False):
    def fetch(url,body=None):
        return t4_http.site_read(site,url,time.monotonic()+deadline,cancelled,body,
                                 reader=lambda *a,**kw:pytest.fail('no network request expected'))
    return t4.Client(site,fetch)


def test_zip_local_runtime_uses_separate_process_and_stops_when_disabled(local,extension):
    import os
    client = _client(_site(local))
    assert client.home()['pid'] != os.getpid()
    assert client.category('A',2,{'year':'2025'})['list'][0]['vod_name']=='A22025'
    assert client.search('测试',1)['list'][0]['vod_name']=='测试1'
    assert client.detail('7') == [('A',[('Episode','part')])]
    assert client.play('A','part') == ('https://media.invalid/demo.mp4',{})
    with pytest.raises(LibraryError,match='T4_LOCAL_FAILED') as error:
        client.search('fail',1)
    assert 'private-value' not in str(error.value)
    extension.enabled=False
    assert local_spider.installed_sites()=={}
    with pytest.raises(LibraryError,match='T4_LOCAL_UNAVAILABLE'):
        client.home()
    extension.enabled=True
    with (extension.root/'sites.json').open('ab') as f:
        f.write(b'\n')
    with pytest.raises(LibraryError,match='T4_LOCAL_UNAVAILABLE'):
        client.home()


def test_timeout_and_cancel_do_not_hold_the_next_query(local,extension):
    site=_site(local)
    start=time.monotonic()
    with pytest.raises(LibraryError,match='T4_TIMEOUT'):
        _client(site,.18).search('sleep',1)
    with pytest.raises(LibraryError,match='T4_CANCELLED'):
        _client(site,6,lambda:time.monotonic()-start>.35).search('sleep',1)
    assert time.monotonic()-start < 2.5
    assert _client(site).home()['class']


def test_uninstalled_extension_does_not_run_config_or_save_shell(local,extension,monkeypatch):
    extension.enabled=False
    monkeypatch.setattr(local_spider.subprocess,'Popen',lambda *a,**kw:pytest.fail('must not start'))
    assert not from_file(local,Dialog(choices=[1,0]),config(SPIDER))
    assert not local.sources()
    assert not t4.diagnose_config(config(dict(SPIDER,type=4,api=t4.LOCAL_PREFIX+'a'*64)))['can_save']
