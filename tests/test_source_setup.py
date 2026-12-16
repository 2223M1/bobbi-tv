"""Task-first connection and credential flows. No nonlocal requests."""
import json
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
import sys

import pytest
from bobbi_core import source_intake
from bobbi_core.library_contract import LibraryError
from bobbi_platform import library_ui, source_setup, server_ui, t4_ui
from bobbi_platform.server_accounts import Accounts
from bobbi_platform.libraries import Registry
from test_tvbox_import_ui import local, Dialog, BASE, config, CMS


@pytest.mark.parametrize('raw,kind,expected',[
    (r'\\nas.lan\Shared folder','smb','smb://nas.lan/Shared%20folder/'),
    ('nfs://192.168.20.3/films','nfs','nfs://192.168.20.3/films/'),
    ('nas.local:8096','server','http://nas.local:8096'),
    ('https://tv.invalid/jellyfin/web/index.html#!/home.html','jellyfin','https://tv.invalid/jellyfin'),
    ('https://tv.invalid/emby/','emby','https://tv.invalid/emby'),
    ('https://tv.invalid/dav/Movies','webdav','https://tv.invalid/dav/Movies'),
    ('https://tv.invalid/shared-libraries/public','library','https://tv.invalid/shared-libraries/public'),
    ('B1-'+'6'*32,'code','B1-'+'6'*32),
    ('https://tv.invalid/v.mp4?token=test','video','https://tv.invalid/v.mp4?token=test'),
    (BASE,'url',BASE),
    ('http://例子.invalid/config','url','http://例子.invalid/config'),
    ('http://192.168.1.20:9978/api/sites','url','http://192.168.1.20:9978/api/sites'),
])
def test_classify_paste(raw,kind,expected):
    assert source_intake.address(raw)==(kind,expected)


@pytest.mark.parametrize('raw',[
    'https://user:pw@tv.invalid/emby','smb://me@nas/share','file:///storage/pass.txt','plugin://add.on/x',
    'https://127.0.0.1/x','https://tv.invalid/a\nb','smb://nas/a/../b','B1-xyz','not a URL'])
def test_reject_ambiguous_or_unsafe_address(raw):
    with pytest.raises(LibraryError):
        source_intake.address(raw)


def test_first_level_and_return_to_previous_entry(local,monkeypatch):
    focus=[]
    def select(title,items,**kw):
        focus.append((title,kw.get('preselect')))
        if len(focus)==1:
            assert items[0].label=='粘贴地址或分享码'
            assert 'SMB' not in str([i.label for i in items])
            assert all(i.label2 and i.art for i in items)
            return 4
        return -1
    class Row:
        def __init__(self,label,label2):
            self.label,self.label2=label,label2
        def setArt(self,art):
            self.art=art
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(ListItem=Row))
    monkeypatch.setattr(library_ui.cd2_mounts,'discover',lambda:())
    monkeypatch.setattr(source_setup,'ProfileBinding',lambda:SimpleNamespace(require_current=lambda:None))
    assert not source_setup.choose(SimpleNamespace(select=select),None,local,None,[])
    assert focus==[('添加来源',-1),('文件夹在哪里？',-1),('添加来源',4)]
    assert not local.sources()


def test_one_read_per_catalog_or_subscription(local,monkeypatch):
    binding=SimpleNamespace(require_current=lambda:None)
    docs=[config(CMS),json.dumps({'schema':'bobbi-library-v1','name':'Films','items':[
        {'id':'1','title':'Sample','url':'https://media.invalid/v.mp4'}]}).encode()]
    seen=[]
    monkeypatch.setattr(source_setup,'operation',lambda f:f(10**12,lambda:False))
    monkeypatch.setattr(t4_ui,'read',lambda u,*_:seen.append(u) or docs.pop(0))
    for url in [BASE,'https://catalog.invalid/example.json']:
        d=Dialog(inputs=[url],answers=[True])
        assert source_setup.paste(d,local,binding,None)
        assert 'private-value' not in str(d.messages)
    assert len(seen)==2 and {s.kind for s in local.sources()}=={'catalog','t4'}


def test_no_unapproved_connection_or_profile_switch(local):
    binding=SimpleNamespace(require_current=lambda:None)
    assert not source_setup.paste(Dialog(inputs=['http://例子.invalid/sub'],answers=[False]),local,binding,None)
    changed=SimpleNamespace(require_current=lambda:(_ for _ in ()).throw(ValueError('PROFILE_CHANGED')))
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        source_setup.paste(Dialog(inputs=[BASE]),local,changed,None)
    assert not local.sources()


def test_cancel_blank_password_never_submits(local,monkeypatch):
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(ALPHANUM_HIDE_INPUT=1))
    monkeypatch.setattr(library_ui,'_credential_input',lambda *a,**kw:None)
    monkeypatch.setattr(server_ui,'call',lambda *a,**kw:pytest.fail('no call on keyboard cancel'))
    d=Dialog(choices=[0],inputs=['member'])
    assert not server_ui.add(d,local,address='https://media.invalid',selected='jellyfin',quick=True)
    assert not local.sources()


def test_jellyfin_password_member_http_and_final_confirmation(tmp_path,monkeypatch):
    calls=[]
    class API(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def reply(self,status,value):
            body=json.dumps(value).encode()
            self.send_response(status)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            calls.append(self.path)
            assert self.path=='/prefix/Users/AuthenticateByName'
            assert 'DeviceId=' in self.headers['Authorization']
            assert json.loads(self.rfile.read(int(self.headers['Content-Length'])))=={'Username':'member','Pw':'demo-pass'}
            self.reply(200,dict(ServerId='srv',User={'Id':'user1'},AccessToken='session-test'))
        def do_GET(self):
            calls.append(self.path)
            assert self.headers['Authorization']=='MediaBrowser Token="session-test"'
            if self.path=='/prefix/System/Info': return self.reply(403,{})
            self.reply(200,dict(Id='srv' if self.path.endswith('/Public') else 'user1'))
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(ALPHANUM_HIDE_INPUT=1))
    accounts=Accounts(tmp_path)
    def call(action,body,**kw):
        assert action=='pan_server_register'
        return accounts.register(**body)
    monkeypatch.setattr(server_ui,'call',call)
    monkeypatch.setattr(library_ui,'_credential_input',lambda prompt,hidden: 'demo-pass' if hidden else None)
    with ThreadingHTTPServer(('127.0.0.1',0),API) as http,closing(Registry(tmp_path/'libraries.sqlite3')) as store:
        thread=Thread(target=http.serve_forever,args=(.02,),daemon=True)
        thread.start()
        try:
            url='http://127.0.0.1:%d/prefix'%http.server_port
            for accept in (False,True):
                d=Dialog(choices=[0],inputs=['member'],answers=[accept])
                d.input=lambda *a,**kw:next(d.inputs)
                assert server_ui.add(d,store,selected='jellyfin',address=url,quick=True) is accept
                if not accept:
                    assert not calls and not store.sources()
                assert 'demo-pass' not in str(d.messages)
            assert calls==['/prefix/Users/AuthenticateByName','/prefix/System/Info',
                           '/prefix/System/Info/Public','/prefix/Users/Me']
            source,=store.sources()
            assert source.password=='session-test' and source.metadata['provider']=='jellyfin'
            assert 'demo-pass' not in str(list(store.db.iterdump()))
        finally:
            http.shutdown()
            thread.join(2)
