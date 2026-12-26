"""Preparation transport is explicit; subtitle capture stays on the real owner."""
import ast
import builtins
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread, get_ident
from types import SimpleNamespace

import pytest

from bobbi_core import preparation_client as client
from bobbi_core.capabilities import descriptor
from bobbi_platform import prepared_sessions, runtime
from bobbi_platform.host import Host
from test_accounts import logged_in, credential

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = dict(account_id='115:' + 'a' * 64, epoch=1, authenticated=True)


def test_actual_core_io_never_imports_platform_or_kodi(monkeypatch):
    requests = []
    def host_call(action, body, timeout):
        assert 0 < timeout <= .3
        requests.append((action, deepcopy(body)))
        return ACCOUNT if action == 'account_status' else dict(component=descriptor(), state='unavailable')
    original = builtins.__import__
    def imported(name, *args, **kwargs):
        if name.startswith(('bobbi_platform', 'xbmc')):
            pytest.fail('Core discovered its environment: ' + name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', imported)
    data = dict(request_id='c' * 32, ids={'tmdb_id': '1'}, mode='movie',
        prepared_resource_id='d' * 64, prepared_source_info_hash='e' * 40)
    assert client.capture_account(data, host_call=host_call) == ACCOUNT
    assert client.call('status', {}, host_call=host_call)['state'] == 'unavailable'
    assert client.prepare_fonts(data, dict(request_id=data['request_id']), host_call=host_call)['state'] == 'unavailable'
    entry = dict(key='d' * 64, prepared_source_info_hash='e' * 40)
    assert client.resolve_entry(data, dict(generation=1, account='fixture'), entry, host_call=host_call) is None
    missing = {}
    with pytest.raises(RuntimeError, match='BINDING_REQUIRED'):
        client.capture_account(missing)
    assert missing == {'_account': None}
    with pytest.raises(RuntimeError, match='BINDING_REQUIRED'):
        client.call('status', {}, expected_account=ACCOUNT)
    assert [body['method'] for action, body in requests if action == 'preparation'] == ['status', 'font_preflight', 'resolve']


def test_prepared_access_cannot_rebind_after_logout_and_profile_return(tmp_path, monkeypatch):
    accounts, first = logged_in(tmp_path)
    active = [True]
    host = Host(tmp_path / 'platform', plugin_root=tmp_path / 'plugin', profile_current=lambda: active[0])
    host.accounts = accounts
    seen = []
    def serve(method, body, account):
        seen.append((method, account))
        return dict(component=descriptor(), state='ready', account_scope=dict(account))
    host.preparation = SimpleNamespace(request=serve)
    bound = prepared_sessions.from_host(host, first)
    assert bound.call('status', {})['account_scope'] == first
    accounts.logout(first)
    second = accounts.install(credential(), accounts.snapshot())
    assert second != first
    with pytest.raises(RuntimeError):
        bound.call('status', {})
    fresh = prepared_sessions.from_host(host, second)
    active[0] = False
    with pytest.raises(RuntimeError):
        fresh.call('status', {})
    active[0] = True
    with pytest.raises(RuntimeError):
        fresh.call('status', {})
    assert seen == [('status', first)]


def test_inflight_runtime_token_replacement_permanently_revokes_bound_session(tmp_path):
    path = tmp_path / 'runtime.json'
    begun, release = Event(), Event()
    calls = []
    def dispatch(action, body):
        calls.append(action)
        if action == 'account_status':
            return ACCOUNT
        begun.set()
        assert release.wait(2)
        return dict(component=descriptor(), state='ready')
    server = runtime.Runtime(dispatch, path)
    server.start()
    errors = []
    session = prepared_sessions.PreparedSession(tmp_path, runtime.bind_call(path), ACCOUNT, lambda: True)
    def work():
        try:
            session.call('status', {})
        except Exception as error:
            errors.append(type(error))
    worker = Thread(target=work)
    original = path.read_text()
    try:
        worker.start()
        assert begun.wait(1)
        value = json.loads(original)
        value['token'] = 'f' * 64 if value['token'] != 'f' * 64 else 'e' * 64
        path.write_text(json.dumps(value))
        release.set()
        worker.join(2)
        assert not worker.is_alive() and errors == [OSError]
        path.write_text(original)
        assert not session.account_current(ACCOUNT)
        assert calls == ['account_status', 'preparation']
    finally:
        release.set()
        worker.join(2)
        path.write_text(original)
        server.close()


def test_readiness_probe_executes_bound_session_without_fake_kodi():
    path = ROOT / 'tools/ce_transport_readiness_probe.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    remote = next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Attribute) and target.attr == 'REMOTE' for target in node.targets))
    ast.parse(remote)
    assert 'bind_call(' in remote and 'session.load_index()' in remote
    assert 'session.call(' in remote and 'session.resolve_entry(' in remote
    assert "sys.modules['xbmcvfs']" not in remote


@pytest.mark.parametrize('order', ['legacy-first', 'core-first'])
def test_real_legacy_wrapper_runs_in_both_import_orders(tmp_path, order):
    script = r'''
import importlib, json, sys, types
from pathlib import Path
sys.path[:0] = sys.argv[1:4]
root = Path(sys.argv[4])
names = ['lib.cinema.preparation_client', 'bobbi_core.preparation_client']
if sys.argv[5] == 'core-first': names.reverse()
first, second = (importlib.import_module(name) for name in names)
legacy = importlib.import_module('lib.cinema.preparation_client')
core = importlib.import_module('bobbi_core.preparation_client')
assert legacy is not core and legacy.source_intent is core.source_intent
from bobbi_platform import runtime, prepared_sessions
from bobbi_core.capabilities import descriptor
scope = dict(account_id='115:'+'a'*64,epoch=1,authenticated=True)
calls=[]
resolves=[]
captures=[]
original_capture=prepared_sessions.capture
def capture(*args,**kwargs):
 captures.append(True)
 return original_capture(*args,**kwargs)
prepared_sessions.capture=capture
def dispatch(action,body):
 calls.append(action)
 if action == 'account_status': return scope
 if body['method']=='resolve':
  resolves.append(body['body']['verification_id'])
  if len(resolves)==1:return dict(component=descriptor(),state='pending')
  return dict(component=descriptor(),state='ready',**body['body'],file_id='fixture-file',
   path='/fixture.mkv',bytes=100,version_key='fixture-version')
 return dict(component=descriptor(),state='unavailable')
sys.modules['xbmcvfs']=types.SimpleNamespace(translatePath=lambda path:str(root/path.split('/')[-1]))
server=runtime.Runtime(dispatch,root/'script.module.bobbi.platform/runtime.json')
server.start()
try:
 data={}
 assert legacy.capture_account(data)==scope and data['_account']==scope
 before=len(calls)
 assert legacy.capture_account(data)==scope and len(calls)==before
 assert legacy.call('status',{},expected_account=scope)['state']=='unavailable'
 data.update(request_id='b'*32,ids={'tmdb_id':'1'},mode='movie',prepared_resource_id='c'*64,prepared_source_info_hash='d'*40)
 entry=dict(key='c'*64,prepared_source_info_hash='d'*40,prepared_file_id='fixture-file',
  path='/fixture.mkv',bytes=100,prepared_version_key='fixture-version')
 before_capture=len(captures)
 assert legacy.resolve_entry(data,dict(generation=1,account='fixture'),entry)==entry
 assert len(captures)==before_capture+1 and len(resolves)==2 and len(set(resolves))==1
 assert legacy.prepare_fonts(data,dict(request_id=data['request_id']))['state']=='unavailable'
 unknown={'_account':None}
 before=len(calls)
 try: legacy.capture_account(unknown)
 except RuntimeError: pass
 else: raise AssertionError('Unknown account was adopted')
 assert len(calls)==before
 assert core.call.__module__=='bobbi_core.preparation_client'
 assert calls.count('preparation')==4
 before=len(calls)
 assert legacy.prepare_fonts({}, {})==dict(state='not_applicable')
 assert legacy.resolve_entry({}, {}, {}) is None
 try:legacy.prepare_fonts(data,{},lambda:True)
 except RuntimeError:pass
 else:raise AssertionError('Cancellation was lost')
 try:legacy.call('not_supported',{})
 except ValueError:pass
 else:raise AssertionError('Invalid command admitted')
 assert len(calls)==before
finally: server.close()
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script,
        str(ROOT / 'addons/plugin.video.bobbi'), str(ROOT / 'addons/script.module.bobbi.core/lib'),
        str(ROOT / 'addons/script.module.bobbi.platform/lib'), str(tmp_path), order],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
