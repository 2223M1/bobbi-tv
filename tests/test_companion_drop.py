"""Actual paired file transport, bounded grants and exact one-time TV handoffs."""
import base64
from hashlib import sha256
from http.client import HTTPConnection
from http.server import HTTPServer, BaseHTTPRequestHandler
import importlib
import json
from pathlib import Path
import sys
from threading import Event, enumerate as threads
from types import SimpleNamespace

import pytest

from bobbi_platform.paths import ProfileBinding


PLUGIN = Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'
SRT = b'1\n00:00:00,000 --> 00:00:01,000\nExample\n\n'
DOC = json.dumps(dict(schema='bobbi-library-v1', name='Films',
    items=[dict(id='one',title='A',url='https://example.invalid/film.mp4?secret=123')])).encode()


@pytest.fixture
def drop(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(PLUGIN))
    state = SimpleNamespace(now=3., root=tmp_path/'A', notices=[], session='T1')
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda path:str(state.root / path.rsplit('/',1)[-1])))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda:SimpleNamespace(
        ok=lambda *args:state.notices.append(args))))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        ADDON_PATH=str(PLUGIN), ADDON_PROFILE_PATH=str(tmp_path), translation=str,
        get_property=lambda name:state.session, kodilog=lambda *args:pytest.fail('Unexpected web log')))
    monkeypatch.setitem(sys.modules, 'lib.cinema.source_facets', SimpleNamespace(plain_label=str))
    state.phone = importlib.import_module('lib.services.phone_management')
    state.binding = ProfileBinding()
    return state


def session(drop, name):
    expected = dict(local_scope=name)
    if name == 'subtitle_upload':
        expected.update(target_id='1'*32, source_key='K')
    manager = drop.phone.PhoneManagement(expected, 'http://127.0.0.1:8081',
        scopes={name}, profile_binding=drop.binding, clock=lambda:drop.now)
    headers = {'Host':manager.host, 'Origin':manager.origin}
    code = manager.pairing_url.split('#')[1]
    grant, cookie = manager.handle('/manage/api/pair', headers, drop.phone.encode({'code':code}))
    assert grant['catalog_kind'] == name and grant['scopes'] == [name]
    assert not {'91307','91308','91473','91465'} & grant['ui_strings'].keys()
    headers.update({'Cookie':cookie.split(';')[0], 'X-Bobbi-CSRF':grant['csrf']})
    def request(verb, **params):
        if verb == 'revoke':
            return manager.handle('/manage/api/revoke',headers,b'{}')[0]
        body = dict(action=name + '_' + verb, params=params)
        return manager.handle('/manage/api', headers, drop.phone.encode(body))[0]
    return manager, request


def begin(request, name, data):
    uid = 'a'*32
    details = dict(upload_id=uid, file_name='a.srt' if name == 'subtitle_upload' else 'a.json',
                   total_bytes=len(data), sha256=sha256(data).hexdigest())
    request('begin', **details)
    payload = dict(upload_id=uid, offset=0, data_b64=base64.b64encode(data).decode())
    assert request('chunk', **payload)['offset'] == len(data)
    assert request('chunk', **payload)['offset'] == len(data)
    return uid, details


@pytest.mark.parametrize('name,data', [('subtitle_upload', SRT),('source_import', DOC)])
@pytest.mark.parametrize('change', ['expire','revoke','switch','consume'])
def test_pending_file_never_outlives_grant_or_original_profile(drop, name, data, change):
    manager, request = session(drop,name)
    uid, details = begin(request, name, data)
    reply = request('commit', upload_id=uid)
    assert reply['committed'] and 'secret' not in repr(reply)
    with pytest.raises(drop.phone.PhoneError,match='UPLOAD_ALREADY_USED|SUBTITLE_PENDING'):
        request('begin', **details)
    with pytest.raises(drop.phone.PhoneError,match='UPLOAD_NOT_FOUND'):
        request('commit',upload_id=uid)
    if change == 'expire':
        drop.now += 901
    elif change == 'revoke':
        assert request('revoke') == {'revoked': True}
    elif change == 'switch':
        drop.root = drop.root.parent/'B'
        assert not manager.active()
        drop.root = drop.root.parent/'A'
    else:
        manager.revoke()  # A normal TV close may claim the verified file once.
    def consume():
        if name == 'source_import':
            return manager.consume_committed_import()
        return manager.consume_committed_subtitle('1'*32, 'K')
    result = consume()
    assert bool(result) == (change == 'consume')
    assert not consume()
    if name == 'subtitle_upload' and change != 'consume':
        assert not list(drop.root.rglob('*.srt'))


@pytest.mark.parametrize('name,data', [('subtitle_upload', SRT),('source_import', DOC)])
@pytest.mark.parametrize('seconds', [61,301])
def test_idle_and_total_deadlines_remove_the_private_part(drop, name, data, seconds):
    manager, request = session(drop,name)
    uid, _ = begin(request, name, data)
    staged, = drop.root.rglob('*.part')
    drop.now += seconds
    with pytest.raises(drop.phone.PhoneError,match='UPLOAD_TIMEOUT'):
        request('commit',upload_id=uid)
    assert not staged.exists() and request('status')['state'] == 'idle'
    manager.revoke()


def test_opening_another_drop_does_not_destroy_a_live_transfer(drop):
    first, send = session(drop, 'source_import')
    uid, _ = begin(send, 'source_import', DOC)
    second, _ = session(drop, 'source_import')
    assert send('commit', upload_id=uid)['committed']
    assert first.consume_committed_import()['raw_bytes'] == DOC
    first.revoke()
    second.revoke()


@pytest.mark.parametrize('case', ['file','changed_target','changed_profile','cancel','revoke'])
def test_real_subtitle_qr_closes_listener_and_consumes_only_the_original_target(drop, monkeypatch, case):
    """The only simulated edges are Kodi controls. Pair and upload through actual loopback HTTP."""
    from bobbi_platform.qr import write_png
    from lib.services import webserver
    window = SimpleNamespace(source_session=SimpleNamespace(cancelled=False))
    source = SimpleNamespace(infoHash='a'*40, stremioMetadata={'fileIdx': 3}, title='Film')
    closed = Event()
    state = {}
    def qr_image(url, file):
        state.update(code=url.split('#')[1], path=file)
        return write_png(url,file)
    def request(path, payload, headers=None):
        connection = HTTPConnection('127.0.0.1', state['server'].port, timeout=2)
        try:
            request_headers = {'Content-Type':'application/json','Origin':state['manager'].origin}
            connection.request('POST', path, body=drop.phone.encode(payload), headers={**request_headers, **(headers or {})})
            response = connection.getresponse()
            data = json.loads(response.read())
            assert response.status == 200, data
            return data, response.getheader('Set-Cookie')
        finally:
            connection.close()
    class QR:
        iscanceled = False
        def __init__(self,*args):
            pass
        def setup(self, **kwargs):
            assert state['code'] not in repr(kwargs)
            assert state['path'].read_bytes().startswith(b'\x89PNG')
        def close(self):
            closed.set()
        def doModal(self):
            reply,cookie = request('/manage/api/pair', dict(code=state['code']))
            auth = {'Cookie':cookie.split(';')[0], 'X-Bobbi-CSRF':reply['csrf']}
            def command(verb,**params):
                return request('/manage/api',dict(action='subtitle_upload_'+verb, params=params),auth)[0]
            uid,_ = begin(command, 'subtitle_upload',SRT)
            assert command('commit',upload_id=uid)['committed']
            if case == 'changed_target':
                source.stremioMetadata['fileIdx'] = 4
            elif case == 'changed_profile':
                drop.root = drop.root.parent/'B'
            elif case == 'cancel':
                self.iscanceled = True
                return
            elif case == 'revoke':
                assert request('/manage/api/revoke',{},auth)[0]['revoked']
            assert closed.wait(2)
    monkeypatch.setitem(sys.modules,'lib.gui.qr_progress_dialog',SimpleNamespace(QRProgressDialog=QR))
    spec = importlib.util.spec_from_file_location('drop_session', PLUGIN/'lib/services/companion_drop.py')
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    class Server(webserver.PhoneServer):
        def start(self):
            super().start()
            state.update(server=self, manager=self.phone_management)
    monkeypatch.setattr(launcher, 'PhoneServer', Server)
    monkeypatch.setattr(launcher, 'get_local_ip', lambda:'127.0.0.1')
    monkeypatch.setattr(launcher, 'write_png', qr_image)
    with HTTPServer(('127.0.0.1',0),BaseHTTPRequestHandler) as occupied:
        monkeypatch.setattr(launcher,'_SERVER_PORT',occupied.server_port)
        result = launcher.receive_subtitle(window,source)
        assert occupied.server_port != state['server'].port
    assert not state['path'].exists()
    assert not state['server'].is_running and state['manager'].closed
    assert not [t for t in threads() if t.name=='bobbi-companion-drop']
    assert not drop.notices
    if case == 'file':
        assert Path(result).read_bytes() == SRT
    else:
        assert not result and not list(drop.root.parent.rglob('*.srt'))


@pytest.mark.parametrize('name,data', [('subtitle_upload', SRT), ('source_import', DOC)])
def test_reused_id_cannot_retarget_a_pending_or_withdrawn_file(drop, name, data):
    manager, request = session(drop, name)
    uid, begin_args = begin(request, name, data)
    assert request('begin', **begin_args)['offset'] == len(data)
    with pytest.raises(drop.phone.PhoneError, match='UPLOAD_ALREADY_USED'):
        request('begin', **dict(begin_args, total_bytes=len(data)+1))
    assert request('status')['offset'] == len(data)
    request('cancel', upload_id=uid)
    with pytest.raises(drop.phone.PhoneError, match='UPLOAD_ALREADY_USED'):
        request('begin', **begin_args)
    assert request('status')['state'] == 'idle'
    manager.revoke()


def test_unavailable_home_network_does_not_open_a_loopback_qr(drop, monkeypatch):
    from lib.services import webserver
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(getIPAddress=lambda:'127.0.0.1'))
    def offline(*args):
        raise OSError('offline')
    monkeypatch.setattr(webserver.socket,'socket',offline)
    assert webserver.get_local_ip() is None
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(getIPAddress=lambda:'192.168.44.3'))
    assert webserver.get_local_ip() == '192.168.44.3'


@pytest.mark.parametrize('choice,kind', [(1, 'webdav'), (2, 'media_server')])
@pytest.mark.parametrize('change', ['same', 'switch'])
def test_phone_spider_fallback_uses_original_profile_and_shared_add_flow(drop, monkeypatch, choice, kind, change):
    from bobbi_platform import library_ui
    monkeypatch.setitem(sys.modules, 'lib.gui.qr_progress_dialog', SimpleNamespace(QRProgressDialog=object))
    spec = importlib.util.spec_from_file_location('phone_handoff', PLUGIN/'lib/services/companion_drop.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls, commands = [], []
    start = drop.binding.root()
    def choose(*args):
        if change == 'switch':
            drop.root = drop.root.parent / 'B'
        return choice
    prompt = SimpleNamespace(yesno=lambda *args: True, select=choose, ok=lambda *args: None)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(executebuiltin=commands.append))
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: prompt)
    record = dict(diagnosis=dict(can_save=False, pending_spiders=True))
    manager = SimpleNamespace(consume_committed_import=lambda: record)
    monkeypatch.setattr(module, 'CompanionDrop', lambda: SimpleNamespace(
        binding=drop.binding, present=lambda *a, **kw:manager))
    monkeypatch.setattr(module, '_review_phone_import', lambda *args:'declined')
    def add(dialog, vfs, store, *, kind_key):
        assert dialog.binding is drop.binding and store.path == start / 'libraries.sqlite3'
        calls.append(kind_key)
        return True
    monkeypatch.setattr(library_ui, 'add_source', add)
    assert module.source_import_manage_phone({}) is (change == 'same')
    assert calls == ([kind] if change == 'same' else [])
    assert commands == (['Container.Refresh'] if change == 'same' else [])
    assert not list((start.parent.parent/'B').rglob('*.sqlite3'))
