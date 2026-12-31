"""Synthetic UDP only. No sockets are opened on the user's network."""
import json
import socket
from types import SimpleNamespace

import pytest

from bobbi_core.library_contract import LibraryError
from bobbi_platform import nearby_servers as nearby, source_setup, server_ui

PEER = '192.168.10.23'
BASE = 'http://' + PEER + ':8096'
BINDING = SimpleNamespace(require_current=lambda: None)


def packet(address=BASE, name='Living Room', identity='server1'):
    return json.dumps(dict(Name=name, Id=identity, Address=address)).encode()


def parse(data):
    return nearby.announcement(data, PEER, 'emby')


@pytest.mark.parametrize('payload', [
    b'[]', b'not JSON', b'X'*4097, packet(identity=''), packet(identity='[tag]'),
    packet('http://example.org'), packet('http://127.0.0.1'),
    packet('http://192.168.10.24'), packet('http://name:password@'+PEER),
    packet(BASE+'?key=do-not-save'), packet(BASE+'/#login'), packet('file:///home'),
    packet(BASE+'/%2e%2e/next'), packet('http://'+PEER+':0'),
])
def test_discard_unrelated_advertisements(payload):
    assert parse(payload) is None


def test_discard_external_or_markup():
    assert nearby.announcement(packet('http://8.8.8.8'), '8.8.8.8', 'emby') is None
    assert parse(packet(name='[B]External[/B]')).name == 'Emby'
    assert parse(packet(BASE+'/jellyfin/')).address == BASE + '/jellyfin'


def test_verify_exact_id_and_detect_legacy_jellyfin():
    calls = []
    def read(url, deadline, cancelled):
        calls.append((url, deadline))
        return b'{"ProductName":"Jellyfin Server","Id":"server1"}'
    assert nearby.verify(parse(packet()), 32, lambda: False, read=read) == 'jellyfin'
    assert len(calls)==1 and calls[0][0]==BASE + '/System/Info/Public' and calls[0][1] <= 32
    with pytest.raises(LibraryError, match='SERVER_DISCOVERY_CHANGED'):
        nearby.verify(parse(packet(identity='different')), 32, lambda: False, read=read)


class Wire:
    now = 1.
    def __init__(self, replies):
        self.sent, self.sockets, self.replies = [], [], iter(replies)

    def create(self, family, kind):
        assert (family, kind) == (socket.AF_INET, socket.SOCK_DGRAM)
        queue = iter(next(self.replies))
        sock = SimpleNamespace(closed=False)
        def receive(size):
            assert size == 4097
            raw = next(queue, None)
            if raw is not None:
                return raw, (PEER, 7359)
            self.now += sock.timeout
            raise socket.timeout()
        sock.recvfrom = receive
        sock.sendto = lambda data, dest: self.sent.append((data, dest))
        sock.setsockopt = lambda *args: None
        sock.settimeout = lambda delay: setattr(sock, 'timeout', delay)
        sock.close = lambda: setattr(sock, 'closed', True)
        self.sockets.append(sock)
        return sock

    def run(self, stop=lambda: False):
        rows = nearby.find(12, stop, make_socket=self.create, clock=lambda: self.now)
        assert all(s.closed for s in self.sockets)
        assert self.now <= 2.652
        return rows


def test_three_opt_in_queries_sorted_deduplicated_and_bounded():
    wire = Wire([[packet(), packet(name='Living Room')], [packet(), packet(BASE+'/alpha','Alpha','other')], []])
    assert [(r.provider,r.name) for r in wire.run()] == [('emby','Alpha'), ('jellyfin','Living Room')]
    assert [p for p, _ in wire.sent[:2]] == [b'Who is JellyfinServer?', b'who is EmbyServer?']
    assert all(dest == ('255.255.255.255', 7359) for _, dest in wire.sent[:2])
    assert wire.sent[2] == (b'M-SEARCH * HTTP/1.0', ('239.0.0.250', 32414))
    assert Wire([[packet()], [packet(identity='changed'), packet()], []]).run() == []
    assert len(Wire([[packet(BASE+'/'+str(i)) for i in range(180)], [], []]).run()) == 24


def test_cancel_discards_partial_results_and_closes_all_sockets():
    wire = Wire([[packet()], [], []])
    assert wire.run(lambda: wire.now > 1) == []
    assert len(wire.sockets) == 3


def test_plex_gdm_uses_sender_and_requires_the_same_public_identity(monkeypatch):
    from bobbi_platform import server_plex
    message = (b'HTTP/1.0 200 OK\r\nContent-Type: plex/media-server\r\nName: Lounge\r\n'
               b'Port: 32400\r\nHost: wrong.invalid\r\nResource-Identifier: pms1\r\n')
    row, = Wire([[], [], [message, message]]).run()
    assert row == nearby.Server('plex', 'Lounge', 'http://' + PEER + ':32400', 'pms1')
    for bad in (message.replace(b'32400', b'808080'), message.replace(b'pms1', b'../wrong'),
                message + b'PORT: 1234\r\n', message.replace(b'media-server', b'media-player')):
        assert nearby.announcement(bad, PEER, 'plex') is None
    assert nearby.announcement(message, '8.8.8.8', 'plex') is None
    monkeypatch.setattr(server_plex, 'public_identity', lambda *args: 'other')
    with pytest.raises(LibraryError, match='SERVER_DISCOVERY_CHANGED'):
        nearby.verify(row, 9, lambda: False)
    monkeypatch.setattr(server_plex, 'public_identity', lambda *args: 'pms1')
    assert nearby.verify(row, 9, lambda: False) == 'plex'


def test_existing_connection_handoff_and_no_write(monkeypatch):
    account = SimpleNamespace(id='opaque',name='Family',kind='media_server',location=BASE,
                              metadata={'provider':'emby','server_id':'server1'})
    saved = SimpleNamespace(sources=lambda:[account], get=lambda key:account)
    answers = iter([[parse(packet())], 'emby'])
    monkeypatch.setattr(source_setup,'operation',lambda *args, **kw:next(answers))
    monkeypatch.setattr(source_setup,'_pick',lambda *args:'0')
    monkeypatch.setattr(server_ui,'browse',lambda dialog,source:source is account)
    handoff = []
    assert not source_setup._nearby(SimpleNamespace(select=lambda *args:0),saved,BINDING,handoff)
    assert handoff == ['NAVIGATED']


def test_retry_and_manual_fallback(monkeypatch):
    choices = iter(['retry','manual'])
    monkeypatch.setattr(source_setup,'operation',lambda *args, **kwargs:[])
    monkeypatch.setattr(source_setup,'_pick',lambda *args:next(choices))
    monkeypatch.setattr(source_setup,'_server',lambda dialog,store,kind,url,binding:kind=='server' and not url)
    assert source_setup._nearby(None,SimpleNamespace(sources=lambda:[]),BINDING,[])


def test_network_root_cancel_rejects_wrong_protocol_and_requires_confirmation(monkeypatch):
    def choose(path):
        return source_setup._network_browser(SimpleNamespace(browse=lambda *args:path),None,BINDING,'smb')
    assert not choose('smb://')
    assert not choose('')
    with pytest.raises(LibraryError):
        choose('nfs://nas.local/share/')
    calls=[]
    monkeypatch.setattr(source_setup.library_ui, 'confirm_folder',
                        lambda dialog,store,source,guard:calls.append(source.location) or True)
    assert choose('smb://nas.local/Movies/')
    assert calls == ['smb://nas.local/Movies/']


def test_paste_identification_and_cancel_do_not_guess_by_port(monkeypatch):
    selected=[]
    server = nearby.Server('jellyfin','Office',BASE,'abc1')
    answers=iter([server,None])
    monkeypatch.setattr(source_setup,'operation',lambda *args,**kw:next(answers))
    monkeypatch.setattr(server_ui,'add',lambda *args,**kw:selected.append(kw) or True)
    assert source_setup._server(None,None,'server',BASE,BINDING)
    assert not source_setup._server(None,None,'server',BASE,BINDING)
    assert len(selected)==1 and selected[0]['discovered'] == server
    assert selected[0]['selected']=='jellyfin'


def test_paste_ambiguous_response_still_offers_manual_choice(monkeypatch):
    def unavailable(*args,**kw):
        raise LibraryError('T4_NETWORK')
    monkeypatch.setattr(source_setup,'operation',unavailable)
    d=SimpleNamespace(select=lambda *args:0)
    monkeypatch.setattr(server_ui,'add',lambda *args,**kw:kw['selected']=='emby')
    assert source_setup._server(d,None,'server',BASE,BINDING)


@pytest.mark.parametrize('protocol', ['smb', 'nfs', 'dav', 'davs'])
def test_browse_kodi_reuses_credentials_only_in_separate_private_fields(monkeypatch, protocol):
    ui = source_setup.library_ui
    seen, prompts, consents = [], [], []
    auth = '' if protocol == 'nfs' else 'device:never-copy@'
    location = f'{protocol}://box.local/Movies/'
    def browse(*args):
        assert args[0] == 0 and args[2:] == ('', '', False, False, 'zeroconf://')
        return location.replace('://', '://' + auth)
    def confirm(dialog, store, source, check):
        check()
        seen.append((source.location,source.username,source.password))
        return True
    monkeypatch.setattr(ui, '_credential_input', lambda *a, **kw: prompts.append(a) or '')
    monkeypatch.setattr(ui, 'confirm_folder', confirm)
    dialog = SimpleNamespace(browse=browse,yesno=lambda *a: consents.append(a) or True)
    assert source_setup._network_browser(dialog,None,BINDING,'zeroconf')
    expected = ('', '') if protocol == 'nfs' else ('device', 'never-copy')
    assert seen == [(location, *expected)] and 'never-copy' not in repr([prompts,consents])
    assert not prompts and not consents


@pytest.mark.parametrize('path', ['', 'zeroconf://', 'zeroconf://_webdav._tcp.%40local.%40Films'])
def test_kodi_share_cancel_or_service_alias_never_saves(monkeypatch, path):
    ui = source_setup.library_ui
    monkeypatch.setattr(ui,'_credential_input',lambda *_: '')
    dialog = SimpleNamespace(browse=lambda *args:path,ok=lambda *args:None,yesno=lambda *args:False)
    store = SimpleNamespace(save=lambda *_:pytest.fail('Unconfirmed share'))
    assert not source_setup._network_browser(dialog,store,BINDING,'zeroconf')


@pytest.mark.parametrize('path', ['smb://nas.local/', 'ftp://nas.local/Movies/',
                                   'plugin://arbitrary/Movies/', '/storage/Other/', 'dav://nas.local/dav/%2e%2e/private'])
def test_discovery_never_saves_a_different_source_type_or_a_server_root(path):
    with pytest.raises(LibraryError):
        source_setup._network_browser(SimpleNamespace(browse=lambda *a:path), None, BINDING, 'zeroconf')


def test_changed_profile_during_native_browse_or_credentials_never_opens_confirmation(monkeypatch):
    ui = source_setup.library_ui
    active = True
    def current():
        if not active:
            raise ValueError('PROFILE_CHANGED')
    def revoked(*args):
        nonlocal active
        active = False
        return ''
    def confirm(dialog, store, source, check):
        check()
        pytest.fail('stale confirmation')
    monkeypatch.setattr(ui, 'confirm_folder', confirm)
    path = 'davs://nas.local/Films/'
    binding = SimpleNamespace(require_current=current)
    dialog = SimpleNamespace(browse=lambda *args:revoked() or path)
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        source_setup._network_browser(dialog, None, binding, 'zeroconf')
    active = True
    dialog.browse = lambda *args: path
    original=ui.split_location
    monkeypatch.setattr(ui, 'split_location', lambda value: revoked() or original(value))
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        source_setup._network_browser(dialog, None, binding, 'zeroconf')
