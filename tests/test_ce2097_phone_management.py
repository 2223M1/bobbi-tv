"""Real loopback HTTP fixture, never a phone/cloud/device verification claim."""
from http.client import HTTPConnection
from http.server import HTTPServer
import importlib.util
import json
from pathlib import Path
import sys
from threading import Thread
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def phone(monkeypatch, tmp_path):
    from bobbi_platform import runtime
    from bobbi_platform.paths import ProfileBinding
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.core/lib'))
    module = load('phone_management_fixture', 'lib/services/phone_management.py')
    state = SimpleNamespace(expected=dict(local_scope='source_import'), calls=[], now=100,
                            module=module, current=tmp_path / 'A')
    def forbidden(*args, **kwargs):
        state.calls.append(args)
        pytest.fail('A transfer cannot obtain a Host transport')
    monkeypatch.setattr(runtime, 'bind_call', forbidden)
    binding = ProfileBinding(lambda addon: state.current / addon)
    state.manager = module.PhoneManagement(state.expected, 'http://127.0.0.1:8081',
        scopes=module.SOURCE_IMPORT_SCOPES, profile_binding=binding, clock=lambda: state.now)
    state.headers = {'Host': '127.0.0.1:8081', 'Origin': 'http://127.0.0.1:8081'}
    return state


def pair(state):
    result, cookie = state.manager.handle('/manage/api/pair', state.headers,
        state.module.encode(dict(code=state.manager.pairing_url.split('#')[1])))
    state.headers.update(Cookie=cookie.split(';')[0], **{'X-Bobbi-CSRF': result['csrf']})
    return result, cookie


def invoke(state, action='source_import_status', params=None):
    return state.manager.handle('/manage/api', state.headers,
        state.module.encode(dict(action=action, params=params or {})))[0]


@pytest.mark.parametrize('mutation', ['origin', 'host', 'cross_site', 'missing_cookie', 'csrf', 'expired', 'revoked', 'profile'])
def test_browser_permission_gate_precedes_any_business_call(phone, mutation):
    pair(phone)
    if mutation == 'origin': phone.headers['Origin'] = 'http://evil.invalid'
    elif mutation == 'host': phone.headers['Host'] = 'evil.invalid'
    elif mutation == 'cross_site': phone.headers['Sec-Fetch-Site'] = 'cross-site'
    elif mutation == 'missing_cookie': phone.headers.pop('Cookie')
    elif mutation == 'csrf': phone.headers['X-Bobbi-CSRF'] = 'x'*43
    elif mutation == 'expired': phone.now += 901
    elif mutation == 'revoked': phone.manager.revoke()
    elif mutation == 'profile': phone.current = phone.current.parent / 'B'
    with pytest.raises(phone.module.PhoneError): invoke(phone)
    assert not phone.calls


def test_pairing_is_one_use_cookie_not_javascript_readable_and_refresh_recovers(phone):
    code=phone.manager.pairing_url.split('#')[1]
    result, cookie = pair(phone)
    assert 'HttpOnly' in cookie and 'SameSite=Strict' in cookie and 'Path=/manage/api' in cookie
    assert 'session' not in result and code not in json.dumps(result)
    with pytest.raises(phone.module.PhoneError):
        phone.manager.handle('/manage/api/pair', phone.headers, phone.module.encode(dict(code=code)))
    headers={key: value for key,value in phone.headers.items() if key != 'X-Bobbi-CSRF'}
    assert phone.manager.handle('/manage/api/session',headers,b'{}')[0]['csrf']==result['csrf']


@pytest.mark.parametrize('action,params', [
    ('pan_open_stream', {}), ('catalog_items', {'expected': {}}),
    ('catalog_items', {'selected': {}}), ('catalog_items', {'limit': 6}),
    ('catalog_items', {'limit': True}), ('catalog_scan', {'source_id': 'http://secret.invalid'}),
    ('catalog_apply', {'commands': [], 'request_id': 'a'*32})])
def test_closed_rpc_contract_rejects_arbitrary_authority_before_domain_call(phone, action, params):
    pair(phone)
    with pytest.raises(phone.module.PhoneError): invoke(phone,action,params)
    assert not phone.calls


RETIRED = ('catalog_sources', 'catalog_items', 'catalog_jobs', 'catalog_history', 'catalog_query',
           'catalog_item', 'catalog_receipt', 'catalog_candidates', 'catalog_group', 'catalog_preview',
           'catalog_apply', 'catalog_cancel', 'catalog_scan')


@pytest.mark.parametrize('action', RETIRED)
@pytest.mark.parametrize('scope', ('source_import', 'subtitle_upload'))
def test_no_authorized_transfer_can_reach_the_catalogue_via_http(http_server, action, scope):
    request, state = http_server
    if scope == 'subtitle_upload':
        state.manager = state.http.phone_management = state.module.PhoneManagement(
            dict(local_scope=scope, target_id='b'*32, source_key='private-stream'),
            state.manager.origin, scopes={scope}, profile_binding=state.manager.profile_binding)
    code = state.manager.pairing_url.split('#')[1]
    status, headers, raw = request('/manage/api/pair', dict(code=code))
    assert status == 200 and b'private-stream' not in raw
    auth = {'Cookie': headers['Set-Cookie'].split(';')[0], 'X-Bobbi-CSRF': json.loads(raw)['csrf']}
    for params in ({}, {'source_id': 'b'*32, 'url': 'https://private.invalid'}):
        status, _, reply = request('/manage/api', dict(action=action, params=params), auth)
        assert status == 403 and json.loads(reply) == {'error': 'ACTION_FORBIDDEN'}
        assert request('/manage/api/session', {}, auth)[0] == 200
    assert request('/manage/api', dict(action=scope + '_status', params={}), auth)[0] == 200
    assert not state.calls


@pytest.mark.parametrize('target', ['subtitle_upload', 'source_import'])
def test_only_public_transfer_state_can_leave_the_scope(phone, target):
    project = getattr(phone.module, 'public_' + target)
    value = project(dict(state='idle', selected='private', cookie='private', request_id='a'*32,
                         url='https://private.invalid', credentials={'password': 'secret'}))
    assert value == dict(state='idle')
    with pytest.raises(phone.module.PhoneError):
        project(dict(state='https://private.invalid'))


@pytest.fixture
def http_server(phone, monkeypatch):
    # The paired HTTP transport has no Kodi or Stremio dependencies.
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.setitem(sys.modules,'lib.services.phone_management',phone.module)
    web=load('webserver_phone_fixture','lib/services/webserver.py')
    server=HTTPServer(('127.0.0.1',0),web.PhoneRequestHandler)
    phone.manager.origin='http://127.0.0.1:%d'%server.server_port
    phone.manager.host='127.0.0.1:%d'%server.server_port
    phone.http=server
    server.phone_management=phone.manager
    thread=Thread(target=server.serve_forever,kwargs={'poll_interval':.01},daemon=True);thread.start()
    def request(path,body=None,headers=None,method='POST'):
        connection=HTTPConnection('127.0.0.1',server.server_port,timeout=2)
        try:
            connection.request(method,path,body=phone.module.encode(body or {}),headers=dict(
                {'Content-Type':'application/json','Origin':phone.manager.origin},**(headers or {})))
            reply=connection.getresponse()
            return reply.status,dict(reply.getheaders()),reply.read()
        finally: connection.close()
    yield request,phone
    phone.manager.revoke();server.shutdown();server.server_close();thread.join(1)


def test_actual_http_pair_static_api_cors_and_csrf(http_server):
    request,phone=http_server
    status,headers,html=request('/manage',method='GET')
    assert status==200 and b'innerHTML' not in html
    assert 'Access-Control-Allow-Origin' not in headers and headers['Cache-Control']=='no-store'
    code=phone.manager.pairing_url.split('#')[1]
    assert request('/manage/api/pair',dict(code=code),{'Origin':'http://evil.invalid'})[0]==403
    status,headers,raw=request('/manage/api/pair',dict(code=code))
    assert status==200
    cookie=headers['Set-Cookie'].split(';')[0];csrf=json.loads(raw)['csrf']
    assert request('/manage/api',dict(action='catalog_items',params={}),{'Cookie':cookie})[0]==403
    status,headers,raw=request('/manage/api',dict(action='catalog_items',params={}),{'Cookie':cookie,'X-Bobbi-CSRF':csrf})
    assert status==403 and json.loads(raw)==dict(error='ACTION_FORBIDDEN')
    status, headers, raw = request('/manage/api', dict(action='source_import_status', params={}),
                                   {'Cookie': cookie, 'X-Bobbi-CSRF': csrf})
    assert status == 200 and json.loads(raw)['state'] == 'idle'
    assert 'Access-Control-Allow-Origin' not in headers
    assert request('/api/addons',method='GET')[0]==404  # No unrelated legacy authority in this optional session.
    assert request('/manage/api',method='OPTIONS')[0]==403
    phone.manager.revoke()
    assert request('/manage/api',dict(action='catalog_items',params={}),{'Cookie':cookie,'X-Bobbi-CSRF':csrf})[0]==401


def test_page_has_no_html_interpolation_or_persistent_tokens():
    javascript=(PLUGIN/'resources/web/manage.js').read_text(encoding='utf-8')
    assert 'innerHTML' not in javascript and 'localStorage' not in javascript and 'sessionStorage' not in javascript
    assert 'textContent' in javascript and "history.replaceState(null,'',location.pathname)" in javascript
    assert all(action not in javascript for action in RETIRED)
    assert 'pan_open_stream' not in javascript and 'PlayMedia' not in javascript
