"""Host, Kodi adapter and credential-free wire contract with synthetic data only."""
from contextlib import closing
from dataclasses import replace
from io import BytesIO
import json
import sys
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from bobbi_core.library_contract import LibraryError, validate_source
from bobbi_platform import plex_link_ui, private_input, server_http, server_ui
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_service import PanService
from bobbi_platform.server_accounts import Accounts

PMS = 'https://192-168-8-2.test.plex.direct:32400'
LOCAL = 'http://192.168.8.2:32400'


class Reply(BytesIO):
    def __init__(self, url, value, status=200):
        super().__init__(json.dumps(value).encode())
        self.status, self.geturl = status, lambda: url


class Wire:
    def __init__(self):
        self.requests = []
        self.claimed = True
        self.machine = 'server1'
        self.user = 9
        self.before = lambda path: None
        self.resources = [
            dict(name='Lounge', clientIdentifier='server1', accessToken='fixture-pms', provides='server',
                 connections=[dict(local=True, protocol='http', uri=LOCAL, relay=False),
                              dict(local=False, protocol='https', uri='https://relay.invalid', relay=True),
                              dict(local=True, protocol='https', uri=PMS, address='192.168.8.2', relay=False)]),
            dict(name='Office', clientIdentifier='server2', accessToken='fixture-other', provides='server',
                 connections=[dict(local=False, protocol='https', uri='https://office.invalid:443', relay=False)]),
        ]

    def open(self, request, timeout):
        url = request.full_url
        assert 'fixture-' not in url and '1234' not in url and 'A2CD' not in url
        assert 0 < timeout <= 8
        auth = request.get_header('X-plex-token')
        device = request.get_header('X-plex-client-identifier')
        assert len(device) == 32 and request.get_header('X-plex-product') == 'Bobbi TV'
        host, path = urlsplit(url).hostname, urlsplit(url).path
        self.requests.append((request.get_method(), host, path, auth, device))
        self.before(path)
        if path == '/api/v2/pins':
            assert request.get_method() == 'POST' and not auth and host == 'plex.tv'
            return Reply(url, dict(id=785, code='A2CD', expiresIn=120, clientIdentifier=device), 201)
        if path == '/api/v2/pins/785':
            assert not auth and request.get_method() == 'GET' and host == 'plex.tv'
            return Reply(url, dict(id=785, authToken='fixture-owner' if self.claimed else None))
        if path == '/api/v2/user':
            assert auth == 'fixture-owner' and host == 'plex.tv'
            return Reply(url, dict(id=1, home=True))
        if path == '/api/v2/home/users':
            assert auth == 'fixture-owner' and host == 'clients.plex.tv'
            return Reply(url, dict(users=[dict(id=1, title='Owner'),
                                          dict(id=9, uuid='guest', title='Guest', protected=True)]))
        if path == '/api/v2/home/users/guest/switch':
            assert auth == 'fixture-owner' and request.get_method() == 'POST'
            assert json.loads(request.data) == {'pin': '1234'}
            return Reply(url, dict(id=self.user, authToken='fixture-guest'))
        if path == '/api/v2/resources':
            assert host == 'clients.plex.tv' and auth in ('fixture-owner', 'fixture-guest')
            return Reply(url, self.resources)
        assert host in ('office.invalid', urlsplit(PMS).hostname, '192.168.8.2')
        if path == '/identity':
            assert auth is None
            return Reply(url, dict(MediaContainer=dict(machineIdentifier=self.machine)))
        assert path == '/library/sections' and auth in ('fixture-pms', 'fixture-other')
        return Reply(url, dict(MediaContainer=dict(Directory=[dict(key='1', title='Movies', type='movie')])))


@pytest.fixture
def app(tmp_path, monkeypatch):
    wire = Wire()
    monkeypatch.setattr(server_http, 'build_opener', lambda *args: wire)
    now, current = [1.], [True]
    accounts = Accounts(tmp_path, current=lambda: current[0])
    host = PanService(tmp_path, AccountManager(tmp_path / 'fixture.json'), servers=accounts, clock=lambda: now[0])
    with closing(Registry(accounts.path)) as registry:
        def command(step, **kwargs):
            if step == 'start':
                app.attempt = uuid4().hex
                previous = kwargs.pop('previous', None)
                kwargs.setdefault('source_id', previous.id if previous else None)
                kwargs.setdefault('generation', registry.source_snapshot(previous.id)[1] if previous else None)
                kwargs.setdefault('binding', list(registry.server_binding('plex')[1]))
                kwargs.setdefault('address', '')
                kwargs.setdefault('discovered_id', '')
            return host.dispatch('pan_plex_link', dict(attempt=app.attempt, step=step, **kwargs))

        app = SimpleNamespace(wire=wire, now=now, current=current, accounts=accounts, host=host, store=registry,
                              command=command)
        yield app
    host.close()


def begin(app, *, guest=True, **kwargs):
    assert app.command('start', **kwargs) == dict(code='A2CD', expires=120)
    users = app.command('poll')
    assert users == dict(users=[dict(name='Owner', protected=False), dict(name='Guest', protected=True)])
    reply = app.command('user', index=int(guest), pin='1234' if guest else '')
    assert 'fixture-' not in str(reply)
    assert app.wire.requests[-1][-2] == ('fixture-guest' if guest else 'fixture-owner')
    return reply['servers']


def pair(app, *, index=0, **kwargs):
    begin(app, **kwargs)
    assert app.command('probe', index=index, name='') == dict(verified=True)
    assert app.command('save') == dict(saved=True, source_id=app.store.server_binding('plex')[0].id)
    assert app.host.plex_link is None
    return app.accounts.snapshot('plex')


def test_tv_code_home_user_server_binding_and_legacy_schema(app):
    app.wire.claimed = False
    app.command('start')
    assert app.command('poll') == dict(waiting=True)
    app.command('cancel')
    app.wire.claimed = True
    servers = begin(app, address=LOCAL, discovered_id='server1')
    assert [s['address'] for s in servers] == [PMS, LOCAL]
    assert app.command('probe', index=0, name='') == dict(verified=True)
    assert not app.store.sources()
    assert app.command('save') == dict(saved=True, source_id=app.store.server_binding('plex')[0].id)
    saved, binding = app.store.server_binding('plex')
    assert saved.name == 'Lounge · Guest' and saved.location == PMS
    assert saved.metadata == dict(schema=2, server_id='server1', user_id='9', provider='plex')
    assert saved.password == 'fixture-pms' and 'fixture-' not in repr(saved)
    assert binding[0] == saved.id == app.wire.requests[-1][-1] == app.wire.requests[-3][-1]
    assert 'fixture-' not in str(app.host.status())
    assert 'user_token' not in app.accounts.credentials(app.accounts.snapshot('plex'))
    assert all(b'fixture-' + suffix not in app.store.path.read_bytes() for suffix in (b'owner', b'guest', b'other'))
    with pytest.raises(LibraryError):
        validate_source(replace(saved, metadata=dict(saved.metadata, schema=1)))
    with pytest.raises(LibraryError):
        validate_source(replace(saved, password=''))
    with pytest.raises(PanError, match='EXPIRED'):
        app.command('save')


def test_pair_two_users_and_two_servers_and_prevent_aba(app):
    first = pair(app)
    second = pair(app, guest=False)
    app.wire.machine = 'server2'
    third = pair(app, index=2, guest=False)
    assert len(app.store.sources()) == 3
    assert len({s['account_id'] for s in (first, second, third)}) == 3
    assert not app.accounts.is_current(first) and not app.accounts.is_current(second)
    assert app.accounts.credentials(third)['token'] == 'fixture-other'
    expected = app.accounts.activate_server(first['source_id'], app.store.source_snapshot(first['source_id'])[1], third)
    assert expected['source_id'] == first['source_id'] and not app.accounts.is_current(first)
    with pytest.raises(PanError, match='ACCOUNT_ID_INVALID'):
        begin(app, guest=False, previous=app.store.get(first['source_id']))
    assert app.accounts.is_current(expected)


@pytest.mark.parametrize('condition', ['cancel', 'profile', 'expire', 'wrong-user', 'new-host', 'stale-cas',
                                      'edit-during-check', 'new-attempt', 'wrong-server'])
def test_revocation_or_misdirected_credentials_cannot_save(app, condition):
    saved = pair(app)
    original = app.store.get(saved['source_id'])
    app.command('start')
    attempt = app.attempt
    if condition == 'cancel':
        app.command('cancel')
    elif condition == 'profile':
        app.current[0] = False
    elif condition == 'expire':
        app.now[0] += 121
    elif condition == 'wrong-user':
        app.wire.user = 8
    elif condition == 'new-host':
        app.host.close()
    elif condition == 'new-attempt':
        app.command('start')
        app.attempt = attempt
    elif condition == 'stale-cas':
        app.store.save(replace(original, name='other'))
        app.store.save(original)
    elif condition == 'edit-during-check':
        def revoke(path):
            if path == '/identity':
                app.store.save(replace(original, name='other'))
                app.store.save(original)
        app.wire.before = revoke
    else:
        app.wire.machine = 'other'
    with pytest.raises(PanError):
        app.command('poll')
        app.command('user', index=1, pin='1234')
        app.command('probe', index=0, name='')
    if condition in ('wrong-server', 'edit-during-check'):
        assert app.wire.requests[-1][2:4] == ('/identity', None)
    if condition == 'profile':
        app.current[0] = True
        with pytest.raises(PanError):
            app.command('poll')
    with pytest.raises(PanError):
        app.command('save')
    assert app.store.sources() == (original,)


def test_cancel_before_first_worker_request_never_opens_a_pin(app):
    attempt = uuid4().hex
    app.host.dispatch('pan_plex_link', dict(step='cancel', attempt=attempt))
    with pytest.raises(PanError, match='EXPIRED'):
        app.host.dispatch('pan_plex_link', dict(step='start', attempt=attempt, source_id=None, generation=None,
                          binding=[None, None, None], address='', discovered_id=''))
    assert not app.wire.requests and app.host.plex_link is None


def test_only_a_transient_pin_read_is_retried_within_the_original_lifetime(app):
    app.command('start')
    def fail(_):
        raise OSError()
    app.wire.before = fail
    for _ in range(2):
        assert app.command('poll') == dict(waiting=True)
    with pytest.raises(PanError, match='NETWORK_ERROR'):
        app.command('poll')
    assert [row[0] for row in app.wire.requests] == ['POST', 'GET', 'GET', 'GET']
    app.wire.before = lambda _: None
    app.command('start')
    def expired(_):
        raise HTTPError('https://plex.tv', 404, 'expired', None, BytesIO())
    app.wire.before = expired
    with pytest.raises(PanError, match='QR_EXPIRED'):
        app.command('poll')
    assert not app.store.sources()


@pytest.mark.parametrize('address', ['https://alien.invalid', 'http://192.168.8.9:32400',
                                     'http://192.168.8.2:32400/prefix', 'https://relay.invalid'])
def test_pasted_address_and_gdm_cannot_inject_unlisted_origin(app, address):
    with pytest.raises(PanError, match='SERVER_NOT_FOUND'):
        begin(app, address=address)
    assert all(host.endswith('plex.tv') for _, host, *_ in app.wire.requests)


def test_code_only_route_never_allows_arbitrary_anonymous_plex_request(app):
    session = server_http.Session('plex', LOCAL, None, device_id=uuid4().hex)
    for path, method in [('/library/sections', 'GET'), ('/api/v2/pins', 'POST'), ('/Users/AuthenticateByName', 'POST')]:
        with pytest.raises(PanError, match='ROUTE_REJECTED'):
            session.request(path, method=method)
    with pytest.raises(PanError):
        server_http.Session('plex', PMS, 'fixture-pms').request('/api/v2/home/users/guest/switch', query={'pin': '1234'})
    assert not app.wire.requests


@pytest.mark.parametrize('cancel', [True, False])
def test_kodi_quick_setup_closes_attempt_on_back_and_only_saves_after_verified(app, monkeypatch, cancel):
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ALPHANUM_HIDE_INPUT=3))
    monkeypatch.setattr(plex_link_ui, 'bind_call', lambda path: lambda action, body, timeout: app.host.dispatch(action, body))
    monkeypatch.setattr(plex_link_ui, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(private_input, 'keyboard_input_allowed', lambda: True)
    messages = []

    def run(action, **kwargs):
        messages.append(kwargs['message_text'])
        return action(180, lambda: False)
    monkeypatch.setattr(plex_link_ui, 'operation', run)
    picks = iter([-1] if cancel else [1, 0])
    visits = []
    monkeypatch.setattr(server_ui, 'browse', lambda _, source:visits.append(source.id))
    dialog = SimpleNamespace(select=lambda *_: next(picks), notification=lambda *args: messages.extend(args),
                             ok=lambda *args: pytest.fail('unexpected blocking dialog'),
                             input=lambda _, option: '1234' if option == 3 else '')
    assert server_ui.add(dialog, app.store, address=LOCAL, selected='plex', quick=True) is not cancel
    assert app.host.plex_link is None and len(app.store.sources()) == int(not cancel)
    assert visits == ([] if cancel else [app.store.sources()[0].id])
    assert 'plex.tv/link' in messages[1] and 'A2CD' in messages[1] and 'fixture-' not in str(messages)


def test_tv_code_converts_only_matching_legacy_source_in_place(app):
    from bobbi_core.library_contract import Source
    old = Source(uuid4().hex, 'Lounge', 'media_server', PMS,
                 metadata=dict(schema=1, provider='plex', server_id='server1', user_id='9'))
    app.store.save(old, activate_server=app.store.server_binding('plex')[1], plex_tag='a' * 64)
    scope = pair(app)
    linked = app.store.get(old.id)
    assert scope['source_id'] == old.id and linked.name == old.name
    assert linked.metadata['schema'] == 2 and linked.password == 'fixture-pms'
    assert len(app.store.sources(kind='media_server')) == 1
