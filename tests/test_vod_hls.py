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
