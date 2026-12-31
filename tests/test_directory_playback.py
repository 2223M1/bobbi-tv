"""Real profile registry, playback owner and directory handoff with disposable media."""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
import sys
import threading
from urllib.parse import urlsplit

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core import typed_ref
from bobbi_core.directory_episode import Episode, adjacent, bind
from bobbi_core.next_episode_summary import episode_ref, checked, project
from bobbi_platform import directory_playback as directories
from bobbi_platform.libraries import Registry, vfs_source
from bobbi_platform.owned_playback import library_source_scope, next_selection_identity
from test_catalog_playback import catalog
from test_library_plugin import plugin
from test_standard_product import product, selected, handoff


@pytest.mark.parametrize('name,season,number', [
    ('Show.S01E02.1080p.HEVC.mkv',1,2), ('剧名 第12集.mkv',1,12),
    ('Show Ep09.mp4',1,9), ('Show - 11.mkv',1,11), ('Drama.S02E01.strm',2,1)])
def test_directory_coordinates(name,season,number):
    value=Episode.read(name)
    assert value and (value.season,value.episode)==(season,number)


@pytest.mark.parametrize('name', ['Film.2025.mkv', 'Show.S01E01E02.mkv','Show.S01E01-03.mkv',
    '../Show.S01E02.mkv','Show.S01E02.sample.mkv','Show.S01E02.trailer.mkv','1080p.mkv'])
def test_ambiguous_anchor_has_no_sibling_grant(name):
    assert Episode.read(name) is None


def test_same_show_natural_order_skips_holes_preserves_codec_and_rejects_ties():
    anchor=Episode.read('Show.S01E02.1080p.HEVC.mkv')
    rows=[('Show.S01E10.1080p.HEVC.mkv',10), ('Show.S01E4.2160p.AVC.mkv',40),
          ('Show.S01E4.1080p.x265.mkv',41), ('Show II.S01E03.mkv',3),
          ('Show.S01E01.mp4',1),('Show.S00E03.mkv',0)]
    assert adjacent(anchor,rows,1)==41 and adjacent(anchor,rows,-1)==1
    assert adjacent(anchor,rows+[('Show.S01E04.1080p.HEVC.mkv',42)],1) is None


def local_scene(product,tmp_path,*,pointer=False):
    home=tmp_path/'profile'
    path=tmp_path/'videos'
    path.mkdir()
    names=['Show.S01E01', 'Other.S01E02', 'Show.S01E10', 'Show.S01E03']
    ext='.strm' if pointer else '.mkv'
    for i,name in enumerate(names):
        (path/(name+ext)).write_bytes(f'https://media.example/file{i}.mkv'.encode() if pointer else bytes(32+i))
    source=vfs_source('Films',path.as_posix())
    with closing(Registry(home/'libraries.sqlite3')) as store:
        store.save(source)
        _,revision=store.source_snapshot(source.id)
    p=product
    host=p.actor.host
    host.root=home
    host.playback_accounts=host.accounts
    p.account.clear()
    p.account.update(library_source_scope(source.id,revision))
    p.actor.history.directory_offset=lambda _:0
    current=names[0]+ext
    data=selected(p)
    data.pop('tv_data')
    data.pop('mode')
    data.update(_directory_relative=current, file_evidence='USER_CONFIRMED_FILE')
    if pointer:
        data.update(url='http://127.0.0.1:9000/stream/'+'a'*32+'/video.mkv')
        data['_owned_source']=directories._directory_data(source,p.account,current,'strm',None)[0]
    else:
        port,authority=directories.path_port(home,source)
        ref=directories.observe_file(port,authority,current,lambda:True)
        data.update(_mounted_path=True, _directory_kind='local_path', url=str(path/current).replace('\\','/'),
                    _owned_source=directories.file_meta(source.id,revision,typed_ref.digest(ref)))
    host.requests=[]
    def dispatch(action,body):
        host.requests.append((action,body))
        assert action=='source_stream_open' and body['source_id']==source.id and body['generation']==revision
        return dict(url='http://127.0.0.1:9000/stream/'+body['request_id']+'/video.mkv', size=1000)
    host._dispatch=dispatch
    return data,path,source


@pytest.mark.parametrize('pointer',[False,True])
def test_directory_preview_never_opens_and_final_rechecks_original_selection(product,tmp_path,pointer):
    data,path,_=local_scene(product,tmp_path,pointer=pointer)
    bind(data)
    host=product.actor.host
    assert episode_ref(data).startswith('folder:series:')
    lookup=EpisodeHandoff.start(data)
    preview=product.module.next_data(lookup,lambda:False,host=host)
    assert lookup.reply.proof.recheck and not preview.get('url') and not host.requests
    assert checked(project(data,preview))['next_media_ref'].endswith(':s1:e3')
    final=EpisodeHandoff.start(data, final=True, identity=next_selection_identity(preview))
    chosen=product.module.next_data(final,lambda:False,host=host)
    assert chosen['tv_data']==dict(season=1,episode=3) and chosen['request_id']!=data['request_id']
    assert bool(host.requests)==pointer and chosen['url']!=data['url']
    previous=product.module.next_data(EpisodeHandoff.start(chosen, final=True, direction=-1),
                                      lambda:False,host=host)
    assert previous['tv_data']==dict(season=1,episode=1)
    assert previous['_owned_source']['content_fingerprint']==data['_owned_source']['content_fingerprint']
    (path/preview['_directory_relative']).write_bytes(b'https://media.example/replaced.mkv' if pointer else b'new')
    with pytest.raises(ValueError,match='CATALOG_FILE_CHANGED'):
        product.module.next_data(final,lambda:False,host=host)


@pytest.mark.parametrize('change',['cancel','profile','source','parent','file','stop'])
def test_directory_change_never_submits_a_different_file(product,tmp_path,change):
    data,path,source=local_scene(product,tmp_path)
    bind(data)
    host=product.actor.host
    if change=='profile':
        host.check_profile=lambda:False
    if change=='source':
        with closing(Registry(host.root/'libraries.sqlite3')) as store:
            store.remove(source.id)
    if change=='parent':
        data['_directory_relative']='../'+data['_directory_relative']
    if change=='file':
        (path/data['_directory_relative']).write_bytes(b'replaced')
    if change=='stop':
        host.stopping.set()
    with pytest.raises((ValueError,OSError,RuntimeError)):
        product.module.next_data(EpisodeHandoff.start(data, final=True),lambda:change=='cancel',host=host)
    assert not host.requests and not product.state.opened


def test_real_owner_opens_registered_directory_successor_once_after_eof(product,tmp_path):
    p=product
    data,path,_=local_scene(product,tmp_path)
    handoff(p,data)
    p.actor.player.onAVStarted()
    p.actor.tick()
    row=p.actor.session.current
    assert row.data['_folder_series']
    p.state.position=99
    p.actor.tick()
    p.state.playing=False
    p.actor.player.onPlayBackEnded()
    for _ in range(12):
        if p.actor.session.worker:
            p.actor.session.worker.join(2)
        p.clock[0]+=.35
        p.actor.tick()
        if len(p.state.opened)>1:
            break
    assert len(p.state.opened)==2, (p.state.reports,row.next_episode.resolution)
    assert Path(p.state.opened[-1][0]).name=='Show.S01E03.mkv'
    assert p.state.saved[-1]['completed']
    assert all('url' not in record and '_directory_relative' not in record for record in p.state.saved)


def test_pan_episode_uses_a_new_ticket_and_file_writer_in_the_original_account(catalog):
    from bobbi_core.file_ref import from_selected,locator
    from bobbi_platform.pan_stream import body
    _,pans,account,_,_,upstream=catalog
    upstream.items=[dict(file_id=str(n),name=f'Show.S01E{n:02}.mkv',size=100+n,directory=False)
                    for n in (8,1,3)]
    ref=from_selected(account,upstream.items[1],'folder')
    data=dict(_account=account,_pan_file=True,_pan_locator=locator(ref),selection_policy='exact',
              url='http://127.0.0.1:8123/stream/'+'a'*32+'/video.mkv',
              _file_history=dict(file_ref=ref,generation=1,session_id='s'*32))
    bind(data)
    calls=[]
    def dispatch(action,params):
        assert action=='pan_claim_play'
        calls.append(action)
        result=pans.claim_play(params['ticket'])
        return dict(result, history=dict(generation=2,session_id='c'*32))
    def stream(expected,selected,request):
        calls.append('stream')
        identity=body(account['provider'],selected,request)
        return dict(state='ready',account=expected,request_id=request,guid=identity['guid'],media=identity['media'],
                    bytes=selected['size'],url='http://127.0.0.1:8123/stream/'+request+'/video.mkv')
    pans.open_stream=stream
    host=NS(_pans=lambda:pans,_file_history=lambda:NS(get=lambda _:data['_file_history']),
            _dispatch=dispatch,check_profile=lambda:True,playback_accounts=pans.accounts,
            stopping=threading.Event())
    preview=directories.resolve(deepcopy(data),host,lambda:False)
    assert not calls and not pans.play_tickets and preview['tv_data']['episode']==3
    final=EpisodeHandoff.start(data, final=True, identity=next_selection_identity(preview))
    choice=directories.resolve(final,host,lambda:False)
    assert calls==['pan_claim_play','stream'] and not pans.play_tickets
    assert choice['_file_history']['file_ref']['parent']=='folder' and choice['_file_history']['generation']==2
    upstream.items[-1]['size']+=1
    with pytest.raises(ValueError,match='CATALOG_FILE_CHANGED'):
        directories.resolve(final,host,lambda:False)
    assert len(calls)==2


@pytest.mark.parametrize('start_over', [True,False])
def test_direct_browse_to_vfs_registration_and_resume_keeps_credentials_out_of_observer(plugin,monkeypatch,start_over):
    from bobbi_platform import owned_playback
    p=plugin
    source=p.source
    home=p.path.parent
    with closing(Registry(p.path)) as store:
        _,revision=store.source_snapshot(source.id)
    calls=[]
    def call(action,body,**options):
        assert 'test-secret' not in repr(body)
        if action=='status':
            return dict(playback_adapter='standard')
        assert action=='standard_playback'
        calls.append(deepcopy(body))
        if body['operation']=='register':
            return dict(accepted=True,resume_seconds=0 if body['data'].get('_bobbi_start_over') else 90)
        return dict(request_id=body['request_id'],current=True)
    def fetch(self,path,maximum):
        return dict(files=[dict(file=path.rstrip('/')+'/Show.S01E01.mkv', filetype='file',size=333,
                                lastmodified='2026-01-01 10:00:00')],limits=dict(start=0,end=1,total=1))
    from bobbi_platform.network_sources import NetworkPort
    original=NetworkPort.__init__
    monkeypatch.setattr(NetworkPort,'__init__',lambda self,root:original(self,root,fetch=lambda *a:fetch(self,*a)))
    monkeypatch.setattr(owned_playback,'capture_transport',lambda binding:(binding,None,call))
    (home/'runtime.json').write_text('{}')
    p.module.execute(17,dict(action='play',source=source.id,relative='Show.S01E01.mkv',rev=revision,
                             start_over='true' if start_over else 'false'))
    [(_,success,item)]=p.resolved
    assert success and item.path.startswith('smb://user:test-secret@')
    assert float(item.properties['StartOffset'])==(0 if start_over else 90)
    assert [r['operation'] for r in calls]==['select','register','current']
    observed=calls[1]['data']
    assert observed['url']=='smb://nas.example/Movies/Show.S01E01.mkv'
    assert observed['_directory_relative']=='Show.S01E01.mkv'
    assert typed_ref.LibraryFile.for_playback(observed)
    assert observed['_account']==library_source_scope(source.id,revision)


def test_restart_menu_does_not_embed_credentials_or_pointer_urls(plugin,monkeypatch):
    from urllib.parse import parse_qs
    p=plugin
    p.files=['Film.strm','Movie.mkv']
    menu=[]
    monkeypatch.setattr(sys.modules['xbmcgui'].ListItem,'addContextMenuItems',lambda self,actions: menu.extend(actions),
                        raising=False)
    p.module.execute(17,dict(action='browse',source=p.source.id))
    assert len(menu)==2
    for label,command in menu:
        assert label=='从头播放' and command.startswith('PlayMedia("plugin://plugin.video.bobbi.library/')
        assert 'test-secret' not in command and 'smb:' not in command
        assert parse_qs(urlsplit(command.split('"')[1]).query)['start_over']==['true']


@pytest.mark.parametrize('kind', ['cancel','play','replace'])
def test_manual_step_uses_standard_session_and_restores_only_target_bookmark(product,tmp_path,kind):
    p=product
    data,path,_=local_scene(product,tmp_path)
    p.state.total=1200
    handoff(p,data)
    p.actor.player.onAVStarted()
    p.actor.tick()
    session=p.actor.session
    parent=session.current
    assert session.change_episode(parent.request_id,1)
    if kind=='cancel':
        session.cancel_change()
    for _ in range(5):
        if session.worker:
            session.worker.join(2)
        p.actor.tick()
        if not session.change or session.change.done:
            break
    if kind=='cancel':
        assert len(p.state.opened)==1 and session.current is parent
        return
    result=session.take_change()
    assert result.outcome=='candidate'
    chosen=result.candidate
    assert chosen['tv_data']['episode']==3
    if kind=='replace':
        path.joinpath(chosen['_directory_relative']).write_bytes(b'changed after lookup')
    p.actor.history.directory_offset=lambda key: 37 if key!=parent.directory else 999
    outcome=p.actor.open_next(chosen,direction=1,require_current=lambda:None)
    if kind=='replace':
        assert outcome=='before_submission_failed' and len(p.state.opened)==1
        assert session.current is parent
    else:
        assert outcome=='submitted' and len(p.state.opened)==2
        assert float(p.state.opened[-1][1].properties['StartOffset'])==37
        assert session.current.directory!=parent.directory


def test_mock_nas_in_order_uses_current_revision_and_transfers_credentials_only_to_kodi(product,tmp_path,monkeypatch):
    from bobbi_platform.network_sources import NetworkPort
    host=product.actor.host
    source=vfs_source('My NAS','smb://nas/Shows/','movie-user','test-secret')
    with closing(Registry(tmp_path/'libraries.sqlite3')) as store:
        store.save(source)
        _,revision=store.source_snapshot(source.id)
    current='Drama.S01E01.mkv'
    previous='Drama.S01E04.mkv'
    listing={current:128,previous:256,'Another.S01E02.mkv':1024}
    def fetch(path,maximum):
        assert path.startswith('smb://movie-user:test-secret@nas/Shows/')
        return dict(files=[dict(file=path+name,filetype='file',size=size,lastmodified='2025-02-01 13:04:00')
                           for name,size in listing.items()],limits=dict(start=0,end=len(listing),total=len(listing)))
    real=NetworkPort.__init__
    monkeypatch.setattr(NetworkPort,'__init__',lambda self,root:real(self,root,fetch=fetch))
    port,authority=directories.path_port(tmp_path,source)
    ref=directories.observe_file(port,authority,current,lambda:True)
    data=dict(_account=library_source_scope(source.id,revision),_mounted_path=True,_directory_relative=current,
              _directory_kind='network_path',selection_policy='exact',url='smb://nas/Shows/'+current,
              _owned_source=directories.file_meta(source.id,revision,typed_ref.digest(ref)))
    bind(data)
    host.root=tmp_path
    host.playback_accounts=NS(is_current=lambda value:value==data['_account'])
    preview=directories.resolve(deepcopy(data),host,lambda:False)
    final=EpisodeHandoff.start(data, final=True, identity=next_selection_identity(preview))
    chosen=directories.resolve(deepcopy(final),host,lambda:False)
    assert chosen['tv_data']['episode']==4
    assert 'test-secret' not in repr((data,preview,chosen))
    playback=directories.playback_data(host,chosen)
    assert 'test-secret' in playback['url'] and 'test-secret' not in chosen['url']
    listing[previous]+=1
    with pytest.raises(ValueError,match='CATALOG_FILE_CHANGED'):
        directories.resolve(final,host,lambda:False)


def test_nas_episode_handoff_keeps_credentials_out_of_history_and_subtitle_context(product,tmp_path,monkeypatch):
    from bobbi_platform.network_sources import NetworkPort
    p=product
    host=p.actor.host
    host.root=tmp_path
    host.playback_accounts=host.accounts
    source=vfs_source('My NAS','smb://nas/Shows/','movie-user','test-secret')
    with closing(Registry(tmp_path/'libraries.sqlite3')) as store:
        store.save(source)
        _,rev=store.source_snapshot(source.id)
    p.account.clear()
    p.account.update(library_source_scope(source.id,rev))
    p.actor.history.directory_offset=lambda _:0
    def fetch(path,maximum):
        return dict(files=[dict(file=path+f'Show.S01E{n:02}.mkv',filetype='file',size=10+n,
                                lastmodified='2025-01-01 10:00:00') for n in (1,3)],
                    limits=dict(start=0,end=2,total=2))
    real=NetworkPort.__init__
    monkeypatch.setattr(NetworkPort,'__init__',lambda self,root: real(self,root,fetch=fetch))
    port,authority=directories.path_port(tmp_path,source)
    name='Show.S01E01.mkv'
    ref=directories.observe_file(port,authority,name,lambda:True)
    data=selected(p)
    data.update(_account=p.account,_mounted_path=True,_directory_relative=name,_directory_kind='network_path',
                selection_policy='exact',url='smb://nas/Shows/'+name,
                _owned_source=directories.file_meta(source.id,rev,typed_ref.digest(ref)))
    handoff(p,data)
    p.actor.player.onAVStarted()
    p.actor.tick()
    current=p.actor.session.current
    preview=directories.resolve(deepcopy(current.data),host,lambda:False)
    child=directories.resolve(EpisodeHandoff.start(current.data, final=True,
                              identity=next_selection_identity(preview)),host,lambda:False)
    assert p.actor.open_next(child,direction=1,require_current=lambda:None)=='submitted'
    assert 'test-secret' in p.state.opened[-1][0]
    observed=p.actor.session.current
    assert 'test-secret' not in repr((p.state.saved,observed.data,observed.tracks.context,p.state.reports))


def test_conflicting_show_tags_do_not_authorize_an_episode():
    start=Episode.read('Show.S01E02.{tmdb-tv-123}.mkv')
    assert start and not adjacent(start,[('Show.S01E03.{tmdb-tv-124}.mkv',123)],1)
    assert Episode.read('Show.S01E02.{tmdb-tv-123}.{tmdb-tv-124}.mkv') is None


@pytest.mark.parametrize('kind', ['local_vfs', 'smb_vfs', 'strm', 'emby', 't4'])
def test_library_plugin_getitem_label_keeps_subtitle_visit_and_osd_bound(product, tmp_path, kind):
    from urllib.parse import urlencode
    from lib.services.native_streams import LocalProjection
    from lib.services.osd_session import observation
    p = product
    p.actor.history.directory_offset = lambda _: 0
    source_id = 'a' * 32
    rev = 'b' * 64
    p.account.clear()
    data = selected(p)
    data.pop('tv_data', None)
    data.pop('mode', None)
    if kind in ('local_vfs', 'smb_vfs'):
        p.account.update(library_source_scope(source_id, rev))
        playing_url = ('smb://user:secret@nas.example/Videos/Coast.S01E01.mp4'
                       if kind == 'smb_vfs' else str(tmp_path / 'Coast.S01E01.mp4').replace('\\', '/'))
        data.update(
            _account=deepcopy(p.account), _mounted_path=True, _directory_relative='Coast.S01E01.mp4',
            _directory_kind='network_path' if kind == 'smb_vfs' else 'local_path',
            url='smb://nas.example/Videos/Coast.S01E01.mp4' if kind == 'smb_vfs' else playing_url,
            title='Coast.S01E01.mp4', source_title='Coast.S01E01.mp4',
            _owned_source=directories.file_meta(source_id, rev, 'c' * 64),
        )
        route = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='play', source=source_id, relative='Coast.S01E01.mp4', rev=rev))
        wrong = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='play', source=source_id, relative='Other.S01E02.mp4', rev=rev))
    elif kind == 'strm':
        p.account.update(library_source_scope(source_id, rev))
        playing_url = 'http://127.0.0.1:9000/stream/' + 'd' * 32 + '/video.mkv'
        data.update(
            _account=deepcopy(p.account), _directory_relative='Coast.S01E01.strm', url=playing_url,
            title='Coast.S01E01', source_title='Coast.S01E01',
            _owned_source=dict(provider='strm', source_id=source_id, source_generation=rev,
                               item_id='Coast.S01E01.strm', content_fingerprint='c' * 64),
        )
        route = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='play_pointer', source=source_id, relative='Coast.S01E01.strm', rev=rev))
        wrong = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='play', source=source_id, relative='Coast.S01E01.strm', rev=rev))
    elif kind == 'emby':
        from bobbi_platform.owned_playback import emby_source_scope
        p.account.update(emby_source_scope(provider='emby', source_id=source_id, generation=rev,
                                           server_id='srv1', user_id='usr1'))
        playing_url = 'http://127.0.0.1:9000/stream/' + 'e' * 32 + '/video.mkv'
        data.update(
            _account=deepcopy(p.account), url=playing_url, title='Coast', source_title='Coast',
            _owned_source=dict(provider='emby', source_id=source_id, source_generation=rev,
                               server_id='srv1', user_id='usr1', item_id='item-42'),
        )
        route = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='emby_play', source=source_id, revision=rev, id='item-42'))
        wrong = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='emby_play', source=source_id, revision=rev, id='item-99'))
    else:
        p.account.update(library_source_scope(source_id, rev))
        playing_url = 'http://127.0.0.1:9000/stream/' + 'f' * 32 + '/video.m3u8'
        data.update(
            _account=deepcopy(p.account), url=playing_url, title='Coast', source_title='Coast',
            _owned_source=dict(provider='t4', source_id=source_id, source_generation=rev, item_id='tok-1'),
        )
        route = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='t4_play', source=source_id, rev=rev, site='0', ptok='tok-1'))
        wrong = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='t4_play', source=source_id, rev=rev, site='0', ptok='tok-other'))

    p.actor.dispatch(dict(operation='select', request_id=data['request_id'], account=deepcopy(p.account)))
    handoff(p, data)
    p.state.url = playing_url
    p.state.item.getPath = lambda: route
    p.state.position, p.state.total = 12.0, 1200.0
    p.actor.player.onAVStarted()
    p.actor.tick()
    row = p.actor.session.current

    def make_rpc(item_file):
        def rpc(method, params):
            if method == 'Player.GetActivePlayers':
                return [dict(playerid=1, type='video')]
            if method == 'Player.GetItem':
                return dict(item=dict(type='video', id=-1, file=item_file))
            if method == 'Player.GetProperties':
                return dict(subtitles=[], currentsubtitle={}, subtitleenabled=False)
            raise AssertionError(method)
        return rpc

    obs = observation(p.actor, make_rpc(route), subtitles=True, metadata=True)
    assert len(obs['proof']) == 64 and 'secret' not in repr(obs)
    assert LocalProjection.capture(row, wrong) is None
    with pytest.raises(ValueError, match='OSD_CHANGED'):
        observation(p.actor, make_rpc(wrong), subtitles=True, metadata=True)
    with pytest.raises(ValueError, match='OSD_CHANGED'):
        observation(p.actor, make_rpc('plugin://plugin.video.bobbi.library/?action=play&source=' + '9' * 32 + '&relative=Coast.S01E01.mp4'),
                    subtitles=True, metadata=True)
