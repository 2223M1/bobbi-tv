"""Existing-account sign-in uses a first-party identity reply before the UI can commit."""
import json
import sys
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bobbi_platform import pan_baidu, pan_ui, paths, runtime
from bobbi_platform.pan_accounts import PanError, empty_scope
from bobbi_platform.pan_http import Session
from bobbi_platform.pan_providers import descriptor
from bobbi_platform.pan_service import PanService
from test_ce2096_pan_tokens import Wire, aliyun_token, token_saved


def owner(tmp_path):
    return PanService(tmp_path, SimpleNamespace(snapshot=lambda: dict(account_id='', epoch=0, authenticated=False)))


def begin(service, provider, secret):
    keys = dict(provider=provider, attempt=uuid4().hex)
    return keys, dict(keys, expected=service.accounts.snapshot(provider), secret=secret)


@pytest.mark.parametrize('provider', ('baidu', '123', 'aliyun', 'xunlei', 'guangya'))
def test_ready_contains_no_secret_and_needs_explicit_commit(tmp_path, provider):
    service = owner(tmp_path)
    secret = 'synthetic-input-' + 'x'*70
    wire = Wire(*{
        'baidu': [dict(errno=0, data={'fields': {'uid': 12345}})],
        '123': [dict(code=0, data={'UID': 12345})],
        'aliyun': [aliyun_token()],
        'xunlei': [dict(access_token='new', user_id='12345', expires_in=800)],
        'guangya': [dict(access_token='new', expires_in=800), dict(sub='12345')],
    }[provider])
    session = Session(provider)
    session.request = wire.request
    service.login_factory[provider] = lambda: descriptor(provider).login(session=session)
    keys, request = begin(service, provider, secret)
    try:
        reply = service.dispatch('pan_login_manual', request)
        assert reply == dict(attempt=keys['attempt'], state='ready')
        assert service.accounts.snapshot(provider) == request['expected']
        count = len(wire.calls)
        assert service.dispatch('pan_login_manual', request) == reply and len(wire.calls) == count
        with pytest.raises(PanError, match='CONFLICT'):
            service.dispatch('pan_login_begin', dict(keys, expected=request['expected']))
        assert all(secret not in c['url'] and secret not in str(c['query']) for c in wire.calls)
        if provider == 'baidu':
            assert session.cookie_header(pan_baidu.IDENTITY_URL) == 'BDUSS=' + secret
            assert session.cookie_header('https://example.org/') == ''
        result = service.dispatch('pan_login_commit', keys)
        assert result['state'] == 'committed'
        stored = service.accounts.credentials(result['account'])
        assert stored['subject'] == '12345'
        assert secret not in json.dumps([reply, result, service.status()])
    finally:
        service.close()


@pytest.mark.parametrize('provider', ('115','189','139','quark','uc','emby'))
def test_unwired_modes_rejected_before_exchange(tmp_path, provider):
    service = owner(tmp_path)
    try:
        with pytest.raises(PanError):
            service.dispatch('pan_login_manual', dict(provider=provider, attempt=uuid4().hex,
                             expected=empty_scope(provider), secret='not-used'))
    finally:
        service.close()


@pytest.mark.parametrize('change', ('cancel','switch','logout','denied','forged','expired'))
def test_failed_or_late_verification_never_replaces_existing_account(tmp_path, change):
    svc = owner(tmp_path)
    old = svc.accounts.install(token_saved('123'), svc.accounts.snapshot('123'))
    keys, request = begin(svc, '123', 'fixture-replacement')
    entered, release = Event(), Event()
    clock = [0.]
    svc.clock = lambda: clock[0]
    def verified():
        entered.set()
        assert release.wait(4)
        if change == 'denied':
            raise PanError('PAN_LOGIN_REQUIRED')
        if change == 'forged':
            return {'code':0,'data':{'subject':'12345'}}
        return {'code':0,'data':{'UID':222}}
    wire = SimpleNamespace(request=lambda *a, **kw: verified())
    svc.login_factory['123'] = lambda: descriptor('123').login(session=wire)
    outcome = []
    def worker():
        try:
            outcome.append(svc.dispatch('pan_login_manual', request)['state'])
        except PanError:
            outcome.append('failed')
    job = Thread(target=worker)
    try:
        job.start()
        assert entered.wait(4)
        wanted = old
        if change == 'cancel':
            svc.dispatch('pan_login_cancel', keys)
        if change == 'switch':
            wanted = svc.accounts.install(token_saved('123', subject='3456'), old)
        if change == 'logout':
            wanted = svc.logout(old)
        if change == 'expired':
            clock[0] += 181
        release.set()
        job.join(4)
        assert outcome and outcome[0] in ('failed','cancelled','account_changed')
        with pytest.raises(PanError):
            svc.dispatch('pan_login_commit', keys)
        assert svc.accounts.snapshot('123') == wanted
        if wanted == old:
            assert svc.accounts.credentials(old) == token_saved('123')
    finally:
        release.set()
        job.join(4)
        svc.close()


@pytest.mark.parametrize('action', ['cancel-input','cancel-pending','success','failure','profile-change','lost-commit','debug'])
def test_hidden_local_input_and_outcomes(monkeypatch, tmp_path, action):
    secret = 'synthetic-never-echo'
    from bobbi_platform import private_input
    monkeypatch.setattr(private_input, 'keyboard_input_allowed', lambda: action != 'debug')
    calls, messages, masks, closed = [], [], [], []
    binding_ok, verifying = [True], Event()
    class Binding:
        def root(self): return tmp_path
        def is_current(self): return binding_ok[0]
        def require_current(self):
            if not self.is_current(): raise ValueError('PROFILE_CHANGED')
    def send(op, body, **kwargs):
        calls.append(op)
        if op == 'pan_login_manual':
            assert body['secret'] == secret
            verifying.set()
            if action == 'failure': raise ValueError(secret)
            return dict(state='ready')
        if op == 'pan_login_commit':
            if action == 'lost-commit': raise OSError(secret)
            return dict(state='committed')
    def prompt(_, **options):
        masks.append(options)
        if action == 'profile-change': binding_ok[0] = False
        return '' if action == 'cancel-input' else secret
    monitor = SimpleNamespace(abortRequested=lambda: False, waitForAbort=lambda t: False)
    progress = SimpleNamespace(create=lambda *a: messages.extend(a), close=lambda: closed.append(1),
        iscanceled=lambda: action == 'cancel-pending' and verifying.is_set())
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(ALPHANUM_HIDE_INPUT=2,DialogProgress=lambda:progress))
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(executebuiltin=lambda _s:None))
    monkeypatch.setattr(paths, 'ProfileBinding', Binding)
    monkeypatch.setattr(runtime, 'bind_call', lambda path: send)
    dialog = SimpleNamespace(input=prompt, ok=lambda *a:messages.extend(a))
    pan_ui._manual_login(dict(provider='123',account=empty_scope('123'),capabilities=['manual_login']),dialog,monitor)
    assert masks == ([] if action == 'debug' else [dict(option=2)]) and secret not in str(messages)
    if action in ('cancel-input','profile-change','debug'):
        assert not calls and not closed
    elif action == 'success':
        assert calls == ['pan_login_manual','pan_login_commit'] and closed == [1]
    else:
        assert calls[0]=='pan_login_manual' and calls[-1]=='pan_login_cancel' and closed == [1]
        assert ('pan_login_commit' in calls) == (action == 'lost-commit')
