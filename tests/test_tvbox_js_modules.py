"""End-to-end service tests use only a locally authored ES module."""
from http.client import HTTPConnection
import json
import shutil
from threading import Thread
import time

import pytest

from bobbi_core import t4
from bobbi_platform import source_media_http, t4_http
from test_tvbox_spider_service import service, KEY, bridge


def test_service_root_is_a_subscription_without_disclosing_its_path(bridge):
    proxy = HTTPConnection(*bridge.server_address,timeout=2)
    proxy.request('GET',bridge.route,headers={'Host':'evil.invalid'})
    resp=proxy.getresponse()
    raw=resp.read()
    proxy.close()
    assert resp.status==200 and b'evil.invalid' not in raw and bridge.route.encode() not in raw
    sites=t4.preview(raw,'http://spider.lan:8793'+bridge.route).sites
    assert [s['key'] for s in sites]==[KEY,'backup']
    assert all(s['api'].startswith('http://spider.lan:8793'+bridge.route+'?site=') for s in sites)


@pytest.mark.parametrize('name',['../thing.mjs','sub/adapter.mjs','https://example.invalid/code.mjs',
                                 'file:///tmp/adapter.mjs','untrusted.js','bad.mjs?x=1'])
def test_registry_module_is_local_and_explicit(tmp_path,name,monkeypatch):
    reg=tmp_path/'config.json'
    reg.write_text(json.dumps({'sites':{'A':{'module':name}}}))
    monkeypatch.setattr(service.subprocess,'run',lambda *_a,**_k:pytest.fail('must not run'))
    with pytest.raises(ValueError):
        service.load_spiders(reg)


@pytest.mark.skipif(not shutil.which('node'),reason='Node.js runtime required')
def test_real_js_module_via_local_http(tmp_path,monkeypatch):
    (tmp_path/'demo.mjs').write_text("""
        export function __jsEvalReturn() {
          let id
          return {
            init: value => {id=value.id;console.log('private-value')},
            home: () => JSON.stringify({class:[{type_id:'new',type_name:'Newest'}]}),
            homeVod: async () => ({list:[{vod_id:id}]}),
            category: (cat,pg,filter,e) => ({list:[{vod_id:id,vod_name:cat+pg+e.year}]}),
            search: (term,quick,pg) => ({list:[{vod_id:id,vod_name:term+pg}]}),
            detail: key => ({list:[{vod_id:key,vod_name:'Demo',vod_play_from:'L',vod_play_url:'Test$E'}]}),
            play: (line,episode) => ({parse:0,url:'https://media.invalid/'+line+episode+'.mp4'})
          }
        }
    """,encoding='utf8')
    reg=tmp_path/'registry.json'
    reg.write_text(json.dumps({'sites':{'JS':{'module':'demo.mjs','ext':{'id':'item'}}}}))
    with service.SpiderServer(('127.0.0.1',0),service.load_spiders(reg),'/test') as server:
        def socket(host,port,timeout):
            assert host=='spider.lan' and port==server.server_address[1]
            return HTTPConnection('127.0.0.1',port,timeout=timeout)
        monkeypatch.setattr(source_media_http,'HTTPConnection',socket)
        def fetch(u):
            return t4_http.read(u,time.monotonic()+6,lambda:False)
        thread=Thread(target=server.serve_forever,args=(0.02,),daemon=True)
        thread.start()
        try:
            url='http://spider.lan:%d/test'%server.server_address[1]
            assert t4.bridge_keys(url,fetch)==['JS']
            site,=t4.preview(fetch(url),url).sites
            client=t4.Client(site,fetch)
            assert client.home()['list']==[{'vod_id':'item'}]
            assert client.category('new',2,{'year':'2026'})['list'][0]['vod_name']=='new22026'
            assert client.search('测试',1)['list'][0]['vod_name']=='测试1'
            [(line,[(label,ep)])]=client.detail('item')
            assert client.play(line,ep)==('https://media.invalid/LE.mp4',{})
        finally:
            server.shutdown()
            thread.join(timeout=2)
