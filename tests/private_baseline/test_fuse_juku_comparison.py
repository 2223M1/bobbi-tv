from contextlib import closing
from types import SimpleNamespace

from bobbi_core import library_directory as browse, library_labels as labels
from bobbi_core import sharelib_catalog as cat
from lib.cinema.source_filters import Preferences, catalog_options, choice
from lib.utils.general.source_platform import delivery_key
from lib.domain.torrent import TorrentStream
from test_named_library_filters import directory, fixture_row, stream
from test_source_incremental_ui import window
from bobbi_platform.paths import ProfileBinding


def test_alias_directory_works_paging_duplicate_titles_revocation_and_profile(tmp_path):
    source = SimpleNamespace(root=tmp_path/'first')
    active = [source]
    source.owner = SimpleNamespace(current=lambda:active[0])
    code = 'sampleOne'
    with closing(cat.Cache(source.root)) as c:
        directory(c,[dict(shareCode=code,version=1,name='ShareLib 原盘馆',creatorName='演示者',itemCount=0,shareType=2),
                     dict(shareCode='sampleTwo',version=1,name='副库'),
                     dict(shareCode='sampleOff',version=1,isPublic=False,name='不公开')])
        first = fixture_row('shared:'+code)
        rows = [dict(first,tmdb=i+1,key=str(i),work_title='作品 '+str(i)) for i in range(33)]
        rows.append(dict(rows[0],key='other-file'))
        c.replace_library(code,'1',rows)
    a,b=browse.catalog_rows(source)
    assert a['public_name']=='ShareLib 原盘馆' and a['creatorName']=='演示者' and a['shareType']==2 and a['itemCount']==0
    assert 'itemCount' not in b and 'shareType' not in b
    key=a['key']
    assert not any(x in str([a,b]) for x in [code,'sampleTwo','sampleOff'])
    page, more=browse.library_titles(source,key)
    assert len(page)==30 and more and page[0]['files']==2
    tail,end=browse.library_titles(source,key,1)
    assert len(tail)==3 and not end and not {v['id'] for v in page}.intersection(v['id'] for v in tail)
    assert not browse.library_titles(source,b['key'])
    for invalid in ['https://example.invalid/', '别名 '+code, '名\u202e称']:
        assert not browse.set_alias(source,key,invalid)
    assert browse.set_alias(source,key,'副库')
    assert len({v['name'] for v in browse.catalog_rows(source)})==2
    assert catalog_options(source)[key].startswith('副库 · ')
    with closing(cat.Cache(source.root)) as c:
        projected=labels.memberships(['shared:'+code],labels.directory(c))
        assert projected[key]==catalog_options(source)[key]
        assert cat.fields(first)['guid']=='sharelib:'+first['key']
    assert browse.set_alias(source,key,None) and catalog_options(source)[key]==a['public_name']
    with closing(cat.Cache(source.root)) as c,c.db:
        c.db.execute('INSERT INTO library_visibility VALUES(?,1,?)',(code,'withdrawn'))
    assert key not in catalog_options(source) and browse.library_titles(source,key) is None
    assert not browse.set_alias(source,key,'拒绝') and all(v['key']!=key for v in browse.catalog_rows(source))
    active[0]=None
    assert not browse.catalog_rows(source) and not browse.set_alias(source,b['key'],'切换后')


def test_facets_preserve_named_memberships_origin_and_picker_preferences(window,tmp_path):
    a,b='a'*32,'b'*32
    one=stream('Film1',{a:'ShareLib 原盘馆'})
    two=stream('Film2',{a:'ShareLib 原盘馆',b:'Jackett 公开收藏'})
    torrent=TorrentStream(type='Torrent',title='4K 115',indexer='Jackett',guid='b',debridType='optional')
    window.sources=[one,two,torrent];window._preferences=Preferences(ProfileBinding(lambda addon:tmp_path/addon), lambda: ())
    window.setFocusId=lambda *a:None;window.set_default_focus=lambda *a,**k:None
    window._filters={}
    window._change_filter('library',b,'Jackett 公开收藏')
    assert window._facet_counts('type')[1]['delivery','115']==1
    assert window._facet_counts('type')[1]['delivery','bt']==0
    window._change_filter('delivery','bt')
    assert not window.list_sources and window._facet_counts('source')[1]['library',b]==0
    assert window._preferences.read()['type']==choice('delivery','bt')
    window._change_filter('clear_type')
    assert window.list_sources==[two] and window.display_list.items[0].props['type_plain']=='ShareLib 原盘馆、Jackett 公开收藏'
    assert window._preferences.read()=={'source':('library',b,'Jackett 公开收藏')}
    assert delivery_key(torrent)=='bt'
    torrent.addedToDebrid=True
    assert delivery_key(torrent)=='debrid'
    assert delivery_key(TorrentStream(type='Direct',title='115 magnet 4K'))=='direct'
    assert not delivery_key(TorrentStream(type='Unknown',title='115'))


def test_remark_is_display_only_no_locator_or_quality_promotion(window):
    work=dict(tmdbId=1,typeId=1,year=2020,title='Movie')
    link=dict(url='https://115.com/s/sfixture',fileId='7',fileName='Movie.2020.mkv',fileSize=10000000)
    bare=cat._row(work,link,'shared:test')
    note='8个文件 1.4 GB 4.1Mbps 4K WEB-DL DDP5.1'
    marked=cat._row(work,dict(link,remark=note),'shared:test')
    assert cat.fields(marked)['sourceReleaseNote']==note
    assert all(bare[k]==marked[k] for k in ('key','fid','name','size','share'))
    assert not labels.release_note('https://example.invalid/4K') and not labels.release_note('私人文案')
    assert cat.fields(bare)['url']==cat.fields(marked)['url']
    s=stream('Movie1',{'a'*32:'公开馆'});s.sourceReleaseNote=note
    window.sources=[s];window.populate_sources_list()
    card=window.display_list.items[0].props
    assert '来源备注：'+note in card['version_hint'] and card['quality_plain']!='4K'


def test_owned_card_shows_server_once_and_keeps_full_filter_labels_and_note(window):
    from lib.domain.torrent import OwnedFile
    from lib.utils.general.source_platform import source_libraries

    for server in ('Emby', 'Jellyfin'):
        names = {'a'*32: '电影 · ' + server, 'b'*32: '科幻 · ' + server}
        note = '导演剪辑版，含原版配音和中文字幕。' * 5
        row = OwnedFile(type='Direct', indexer=server, provider=server, guid='owned:' + server,
                        title='Film.1080p.mkv', size=4*1024**3, sourceLibraries=dict(names),
                        sourceReleaseNote=note)
        window.sources = [row]
        window.populate_sources_list()
        card = window.display_list.items[0].props
        assert (card['type_plain'], card['source_site']) == ('电影、科幻', server)
        assert card['version_hint'].endswith(note)
        assert source_libraries(row) == names
