"""The resident admits only the observed source and one unambiguous next path."""
from queue import Queue
import socket
import sys
from threading import Event, Lock
from time import monotonic
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core.preparation_host import PreparationHost
from bobbi_core.prepared_transport import verified_playback
from bobbi_platform.host import Host
from test_same_pack_preparation import rig
from test_standard_product import handoff, product


@pytest.fixture
def playback(rig, product, monkeypatch):
    # Exercise the normal next loader, resolve lane and Kodi handoff, with
    # both owner queues pumped locally. No HTTP listener or peer connection.
    def deny(*args):
        pytest.fail('No network during playback verification')
    for operation in ('bind', 'connect'):
        monkeypatch.setattr(socket.socket, operation, deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr('bobbi_platform.host.Runtime', lambda *_: SimpleNamespace(close=lambda: None))
    settings = dict(cinema_continuity_enabled=True, include_tvshow_specials=True, autoscrape_next_episode=False)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils',
                        SimpleNamespace(ADDON_ID='plugin.video.bobbi', get_setting=settings.get))
    actor, state = product.actor, product.state
    actor.session.next_policy = product.module._next_enabled
    monkeypatch.setattr(actor, '_attach_seek_gate', lambda *_: None)
    _, source, videos, manual = rig.select('kamigami', 13)
    rig.drain()
    server = rig.service
    # Mounted subtitles have a separate, optional download client. Keep the
    # real preflight enabled and let its first verified sibling time out.
    captions = []

    def offline_caption(path):
        captions.append(path)
        raise TimeoutError('optional fixture subtitle is offline')

    server.lease.playback_subtitles.provider_factory = lambda: SimpleNamespace(
        download_path=offline_caption, session=SimpleNamespace(close=lambda: None))
    resolver = server.resolve_lane.resolver
    resolver.provider = rig.cloud
    addresses = []
    resolver.address = lambda _, item: addresses.append(item['path']) or 'http://127.0.0.1:19798/verified'
    service = PreparationHost.__new__(PreparationHost)
    service.stop, service.wake, service.calls, service.lock = Event(), Event(), Queue(), Lock()
    service.accounts, service.lease, service.state = rig.accounts, server.lease, 'RUNNING'
    service.current = lambda: rig.current
    host = Host(rig.root / 'bridge', plugin_root=rig.root, profile_current=service.current)
    host.accounts = rig.accounts
    host.bind_preparation(service)
    actor.host, actor.session.accounts = host, rig.accounts
    host.bind_owner(actor.dispatch)
    state.total = 1500.

    def tick():
        actor.tick()
        deadline = monotonic() + 5
        while actor.session.worker and monotonic() < deadline:
            host.tick()
            service._requests(server, server.lease)
            rig.tick()
            actor.session.worker.join(.005)
            if not actor.session.worker.is_alive():
                actor.tick()
        assert not actor.session.worker

    def start(route):
        request, file = 'd' * 32, videos[12]
        selection = dict(operation='select', request_id=request, account=rig.scope)
        identity = 'bt:' + source
        if route in ('transport', 'unbound'):
            identity = 'transport:' + 'b' * 64
        if route == 'unbound':
            selection.update(offline_115=True, offline_target=dict(selection_identity=identity, info_hash=''))
        actor.dispatch(selection)
        if route not in ('external', 'no_ticket', 'forged', 'successor'):
            assert actor.dispatch(dict(operation='torrent_reserve', request_id=request,
                                       selection_identity=identity))
        query = f'?link={source}&index={file["id"]}&play'
        base = 'http://127.0.0.1:18090/stream/' + quote(file['path'])
        url = base + query
        if route == 'external':
            url = 'https://media.example/unrelated.mkv'
        elif route == 'foreign_host':
            url = url.replace('127.0.0.1', 'media.example')
        elif route == 'wrong_path':
            url = base + '.other' + query
        elif route == 'wrong_file':
            url = url.replace('index=39', 'index=42')
        elif route == 'successor':
            url = 'http://127.0.0.1:8090/stream' + query
        data = dict(request_id=request, mode='tv', selection_policy='exact', _account=rig.scope,
            title=manual['media']['title'], source_title=manual['media']['release_title'], anime=True,
            ids=dict(tmdb_id=34121), tv_data=dict(season=1, episode=13), info_hash=source,
            url=url, file_evidence='AUTO_VERIFIED_FILE', resolved_backend='local_torrserver',
            _torrent=dict(info_hash=source, file=file), torrent_path=file['path'], file_id=file['id'],
            torrent_file_bytes=file['length'])
        if route in ('successor', 'forged'):
            video, = [row['video_context'] for row in rig.published() if row['season'] == 1]
            data.update(video_context=video,
                        size=file['length'], verified_bt_successor=True)
        if route == 'successor':
            actor.open_next(data, proof=EpisodeProof('bt', selected=video['selected']))
            state.url, state.item = state.opened[-1]
            state.playing = True
        else:
            handoff(product, data)
        actor.player.onAVStarted()
        tick()
        product.clock[0] += 1410
        state.position = 1410.
        tick()
        return actor.session.next_summary()['next_media_ref']

    def finish():
        product.clock[0] += 89
        state.position = 1499.
        tick()
        state.playing = False
        actor.player.onPlayBackEnded()
        tick()
        product.clock[0] += .3
        tick()
        assert not rig.cloud.adds

    return SimpleNamespace(start=start, finish=finish, actor=actor, state=state, resolver=resolver,
                           addresses=addresses, captions=captions)


@pytest.mark.parametrize('route', ['external', 'no_ticket', 'forged', 'foreign_host', 'wrong_path', 'wrong_file', 'unbound'])
def test_matching_pack_metadata_cannot_authorize_an_unrelated_player_item(playback, route):
    assert playback.start(route) is None
    playback.finish()
    assert len(playback.state.opened) == 1 and not playback.addresses


@pytest.mark.parametrize('change', ['ticket', 'file'])
def test_preview_cannot_survive_loss_of_current_bt_binding(playback, change):
    assert playback.start('reserved')
    row = playback.actor.session.current
    if change == 'ticket':
        row.source.ticket = ''
    else:
        row.data['file_id'] += 1
    playback.finish()
    assert len(playback.state.opened) == 1


@pytest.mark.parametrize('route', ['reserved', 'transport', 'successor'])
@pytest.mark.parametrize('mounted', [True, False])
@pytest.mark.parametrize('duplicate', [True, False])
def test_exact_local_bt_requires_a_unique_cloud_path_again_at_eof(playback, rig, route, mounted, duplicate):
    p = playback
    if mounted:
        p.resolver.address = None
    candidate = p.start(route)
    assert candidate == 'tmdb:tv:34121:s0:e1'
    if duplicate:
        sibling, = [row for row in rig.published() if (row['season'], row['episode']) == (0, 1)]
        file = rig.cloud.files[sibling['prepared_file_id']]
        rig.cloud.folders[file['path'].rsplit('/', 1)[0]].insert(0, dict(file, file_id='another'))
    before = len(p.addresses)
    p.finish()
    assert len(p.captions) == int(mounted and not duplicate)
    if p.captions:
        assert p.captions[0].endswith('.GB.ass')
    if duplicate:
        assert len(p.state.opened) == 1 and len(p.addresses) == before
    else:
        assert len(p.state.opened) == 2 and verified_playback(p.actor.session.current)
        assert p.actor.session.current.data['video_context']['selected']['torrent_file_id'] == 42
