from contextlib import contextmanager
from urllib.parse import urljoin
from urllib.request import ProxyHandler,build_opener
from urllib.error import HTTPError
from types import SimpleNamespace

import pytest

from bobbi_core.library_contract import LibraryError
from bobbi_platform import vod_hls
from bobbi_platform.source_streams import local_media_url
from bobbi_platform.t4_http import _opaque
from bobbi_platform.t4_ui import queue_episodes, queue_selection, remaining_episodes

INDEX=b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,name\none.ts\n#EXTINF:4.0,\nhttps://cdn.example/film/two.ts\n#EXT-X-ENDLIST\n'


def test_real_local_index_keeps_media_private_and_rechecks_binding_for_each_segment():
    allowed=[True];calls=[]
    def policy(url):
        if not allowed[0]:raise LibraryError('SOURCE_STREAM_CHANGED')
    class Session:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        @contextmanager
        def get(self,url,*,headers,origin_policy,**opts):
            origin_policy(url);calls.append((url,dict(headers)))
            data=INDEX if url.endswith('index.m3u8') else b'frame'
            yield SimpleNamespace(iter_content=lambda n:iter([data]),status_code=200,final_url=url,
                                  headers={'Content-Length':str(len(data))})
    service=vod_hls.VodHls(Session);read=build_opener(ProxyHandler({})).open
    try:
        url=local_media_url(service.open('https://origin.example/my/index.m3u8',{'Referer':'https://origin.example/list'},policy))
        with read(url) as f:data=f.read().decode()
        assert 'https:' not in data and 'one.ts' not in data and 'part-1.ts' in data
        for i in range(2):
            with read(urljoin(url,'part-%d.ts'%i)) as f:assert f.read()==b'frame'
        assert calls[1][1].get('Referer') and 'Referer' not in calls[2][1]
        allowed[0]=False
        with pytest.raises(HTTPError):read(urljoin(url,'part-0.ts'))
        assert len(calls)==3
    finally:service.close()


@pytest.mark.parametrize('index',[INDEX.replace(b'#EXT-X-ENDLIST',b''),
    INDEX.replace(b'one.ts',b'file:///outside.ts'), INDEX.replace(b'one.ts',b'#EXT-X-KEY:METHOD=AES-128,URI="key"\none.ts'),
    INDEX.replace(b'one.ts',b'http://192.168.1.12/plain.ts'), INDEX+b'#EXTINF:1,\nmore.ts\n'])
def test_unverified_playlist_forms_never_reach_kodi(index):
    with pytest.raises(LibraryError):vod_hls.media_index(index,'https://origin.example/m/index.m3u8',lambda url:None)


def test_line_queue_respects_exact_selected_episode_and_line_and_changed_details():
    detail={'lines':[('A',[('One','a1'),('Two','a2')]),('B',[('One','b1'),('Two','b2'),('Three','b3')])]}
    meta={'line':_opaque('B'),'episode':_opaque('b2')}
    assert remaining_episodes(detail,meta)==('B',[('Two','b2'),('Three','b3')])
    with pytest.raises(LibraryError,match='T4_CHANGED'):remaining_episodes({'lines':detail['lines'][:1]},meta)


def test_a_line_longer_than_the_token_cache_keeps_its_first_episode_and_cannot_play_a_removed_successor(tmp_path):
    from bobbi_platform.t4_tokens import T4TokenStore, MAX_TOKENS
    scope = ('a'*32, 'b'*64, 'c'*64)
    entries = [('E%d'%i, 'episode:%d'%i) for i in range(MAX_TOKENS + 70)]
    detail = {'title':'Show', 'lines':[('B', entries)]}
    with T4TokenStore(tmp_path/'tokens.sqlite3') as db:
        item = db.put_item(*scope, 'show')
        anchor = db.put_play_batch(*scope, item, 'show', [('B', entries[0][1], 'E0')])[0]
        meta = db.get_play(*scope, anchor)
        queue = list(queue_episodes(detail, meta, 'Test'))
        assert len(queue) > MAX_TOKENS and db.db.execute('SELECT COUNT(*) FROM t4_tokens').fetchone()[0] == 2
        last = queue_selection(db, scope, anchor, detail, meta, queue[-1][0], 'Test')
        assert db.get_play(*scope, last)['episode'] == _opaque(entries[-1][1])
        assert db.get_play(*scope, anchor)['episode'] == _opaque(entries[0][1])
        assert queue[-1][1][2].startswith('Show · B · E')
        with pytest.raises(LibraryError, match='T4_CHANGED'):
            queue_selection(db, scope, anchor, dict(detail, lines=[('B', entries[:-1])]), meta, queue[-1][0], 'Test')


def test_adaptive_vod_keeps_key_and_segment_credentials_private():
    master = (b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS="avc1.64001f,mp4a.40.2"\n'
              b'http://cdn.invalid/small.m3u8?sig=redacted\n'
              b'#EXT-X-STREAM-INF:BANDWIDTH=8000000\nlarge.m3u8\n')
    playlist = (b'#EXTM3U\n#EXT-X-TARGETDURATION:6\n'
                b'#EXT-X-KEY:METHOD=AES-128,URI="key?a=1,b=2",IV=0x00000000000000000000000000000007\n'
                b'#EXTINF:5.2,\n1.ts\n#EXT-X-ENDLIST\n')
    calls = []
    class Session:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        @contextmanager
        def get(self,url,*,headers,origin_policy,**kwargs):
            origin_policy(url)
            calls.append((url, headers))
            data = (master if url.endswith('root.m3u8') else playlist if '.m3u8' in url else
                    b'a'*16 if '/key?' in url else b'part')
            yield SimpleNamespace(iter_content=lambda n:iter([data]),status_code=200,final_url=url,
                                  headers={'Content-Length':str(len(data))})
    service = vod_hls.VodHls(Session)
    read = build_opener(ProxyHandler({})).open
    try:
        url = local_media_url(service.open('https://t4.invalid/root.m3u8', {'Authorization':'demo'}, lambda _:None, request_id='a'*32))
        with read(url) as f:
            body = f.read()
            assert b'variant-0/video.m3u8' in body and b'variant-1/video.m3u8' in body
            assert b'cdn.invalid' not in body and b'sig=' not in body
        small = urljoin(url,'variant-0/video.m3u8')
        with read(small) as f:
            body = f.read()
            assert b'URI="part-0.key"' in body and b'IV=0x00000000000000000000000000000007' in body
            assert b'a=1' not in body and b'1.ts\n#EXT-X-ENDLIST' in body
        with read(urljoin(small,'part-0.key')) as f:
            assert f.read() == b'a'*16
        with read(urljoin(small,'part-1.ts')) as f:
            assert f.read() == b'part'
        assert calls[2][0] == 'http://cdn.invalid/key?a=1,b=2'
        assert all('Authorization' not in h for _,h in calls[1:])
        assert service.revoke('a'*32)
        with pytest.raises(HTTPError):
            read(urljoin(small,'part-0.key'))
    finally:
        service.close()


@pytest.mark.parametrize('ref',['file:///tmp/key','http://127.0.0.1/key','http://192.168.2.3/key'])
def test_hls_private_key_or_variant_never_reaches_player(ref):
    for index in ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128\n'+ref,
                  '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="'+ref+'"\n#EXTINF:1,\ns.ts\n#EXT-X-ENDLIST'):
        with pytest.raises(LibraryError):
            vod_hls.media_index(index.encode(), 'https://media.invalid/master.m3u8', lambda _:None)
