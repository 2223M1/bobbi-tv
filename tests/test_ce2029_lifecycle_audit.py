"""Independent account-generation audit through the standard playback preparation client.

Only Kodi method importing and the IPC transport/owner queue are substituted.
AccountManager, Host admission, client scope selection, Session, Intake and
DirectQueue are production implementations. No device or network is used.
"""
import ast
from copy import deepcopy
import json
from pathlib import Path
import re
import sys
import time
from threading import Event
from types import MethodType, ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))
sys.path.insert(0, str(ROOT / 'addons/plugin.video.bobbi'))

from bobbi_core import preparation_client, direct_cloud, direct_cloud_client
from bobbi_core.account_readiness import AccountReadiness
from bobbi_core.capabilities import descriptor
from bobbi_core.ledger import Ledger
from bobbi_platform.standard_session import StandardSession
from bobbi_core.preparation_host import Lease, Session
from bobbi_core.preparation_intake import Intake
from bobbi_platform.host import Host
from bobbi_platform.account_manager import AccountError
import bobbi_platform.runtime as runtime
from test_accounts import credential, logged_in


@pytest.fixture
def stock_prepare(tmp_path, monkeypatch):
    accounts, initial = logged_in(tmp_path)
    calls = []
    host = Host(tmp_path / 'host')
    host.accounts = accounts
    request = 'a' * 32
    actor = StandardSession(accounts)
    data = dict(request_id=request, selection_policy='exact', mode='movies',
                ids={'tmdb_id': 1}, title='Fixture', source_title='Fixture.2025', _account=initial,
                resolved_backend='local_torrserver', url='http://127.0.0.1/fixture.mkv',
                file_evidence='AUTO_VERIFIED_FILE', info_hash='b'*40, file_id=1, torrent_path='Fixture.2025.mkv',
                _torrent=dict(info_hash='b'*40, file=dict(id=1, path='Fixture.2025.mkv', length=16384)))
    actor.select(request, initial)
    assert actor.register(request, data)['accepted']
    assert actor.observe(request, data['url'], 1., 120.)
    host._owner_request = actor.dispatch
    accounts.subscribe(host._account_changed)
    ledgers, queues = [], []
    sessions = {}

    def session_for(scope):
        key = (scope['account_id'], scope['epoch'])
        if key not in sessions:
            suffix = str(len(sessions))
            ledger = Ledger(tmp_path / ('ledger-' + suffix + '.sqlite'))
            ledgers.append(ledger)
            session = object.__new__(Session)
            session.lease = Lease(accounts, scope)
            session.intake = Intake(ledger)
            session.readiness = AccountReadiness('fixture')
            queue = direct_cloud.DirectQueue(tmp_path / ('direct-' + suffix + '.sqlite'),
                tmp_path / ('direct-' + suffix + '.json'), scope['account_id'],
                '/115open/fixture', SimpleNamespace(perform=lambda *a: pytest.fail('no cloud IO')),
                account_scope=scope)
            queues.append(queue)
            session.direct_queue = queue
            sessions[key] = session
        return sessions[key]

    def request_preparation(method, body, scope):
        accounts.require_current(scope)
        calls.append((method, deepcopy(scope)))
        return dict(ok=True, component=descriptor(), **session_for(scope).dispatch(method, body))

    host.preparation = SimpleNamespace(request=request_preparation)
    lost = [True]

    def transport(action, body, **kwargs):
        result = host.dispatch(action, body)
        if action == 'preparation' and body['method'] in ('prepare', 'catalog_prepare') and lost[0]:
            lost[0] = False
            raise OSError('fixture reply lost AFTER durable intake')
        return result

    monkeypatch.setattr(runtime, 'call', transport)
    # The installed catalogue can independently validate this exact fixture;
    # no directory listing, live provider or cloud operation is represented.
    monkeypatch.setattr(direct_cloud, 'validate_catalog', lambda body: direct_cloud.checked(body)[0])
    for name in ('lib', 'lib.cinema'):
        if name not in sys.modules:
            stub = ModuleType(name)
            if name == 'lib':
                stub.__path__ = [str(ROOT / 'addons/plugin.video.bobbi/lib')]
            monkeypatch.setitem(sys.modules, name, stub)
    monkeypatch.setitem(sys.modules, 'bobbi_core.preparation_client', preparation_client)
    from bobbi_platform.prepared_sessions import PreparedSession
    prepared = PreparedSession(tmp_path, lambda *a, **kw: runtime.call(*a, **kw), initial, host.check_profile)
    state = SimpleNamespace(accounts=accounts, initial=initial, host=host, actor=actor, data=data,
        prepared=prepared, calls=calls, session_for=session_for, lost=lost)
    try:
        yield state
    finally:
        actor.close()
        for queue in queues:
            queue.close()
        for ledger in ledgers:
            ledger.close()


@pytest.mark.parametrize('transition', ['renewal', 'switch', 'logout_return'])
def test_unconfirmed_durable_intent_never_repeats_or_follows_another_account(stock_prepare, transition, monkeypatch):
    p = stock_prepare
    call = runtime.call
    def lost_then_rotate(action, body, **kwargs):
        try:
            return call(action, body, **kwargs)
        except OSError:
            if transition == 'renewal':
                p.accounts.install(credential(suffix='renewed'), p.initial)
            elif transition == 'switch':
                p.accounts.install(credential('456'), p.initial)
            else:
                p.accounts.logout(p.initial)
                p.accounts.install(credential(), p.accounts.snapshot())
            raise
    monkeypatch.setattr(runtime, 'call', lost_then_rotate)
    intent = preparation_client.playback_intent(p.data)
    assert intent and p.lost == [True]
    outcome = preparation_client.submit_verified(p.prepared, intent, Event())
    assert outcome is (transition == 'renewal')
    assert p.calls == [('prepare', p.initial)] + ([('status', p.initial)] if outcome else [])
    assert p.session_for(p.initial).intake.status(intent['request_id'])['state'] == 'queued'


@pytest.mark.parametrize('field', ['request', 'file', 'evidence', 'cancelled', 'stale_account', 'profile'])
def test_recheck_before_preparation_requires_the_original_current_file(stock_prepare, field):
    p = stock_prepare
    intent = preparation_client.playback_intent(p.data)
    if field == 'request':
        intent['request_id'] = 'd' * 32
    if field == 'file':
        intent['selected']['torrent_path'] = 'other.mkv'
    if field == 'evidence':
        p.actor.current['data']['file_evidence'] = 'USER_CONFIRMED_FILE'
    if field == 'cancelled':
        p.actor.retire('CANCELLED')
    if field == 'stale_account':
        p.accounts.install(credential('456'), p.initial)
    if field == 'profile':
        p.host.profile_current = lambda: False
    assert not preparation_client.submit_verified(p.prepared, intent, Event())
    assert not p.calls


@pytest.mark.parametrize('method', ['prepare', 'advance', 'status', 'resolve', 'font_preflight',
                                    'catalog_prepare', 'catalog_status', 'catalog_resolve'])
def test_explicit_client_scope_is_not_replaced_even_before_first_host_call(stock_prepare, method):
    p = stock_prepare
    p.accounts.install(credential('456'), p.initial)
    with pytest.raises(AccountError, match='ACCOUNT_CHANGED'):
        preparation_client.call(method, {}, expected_account=p.initial, host_call=runtime.call)
    assert not p.calls


def test_capture_returns_copies_without_importing_current_account(stock_prepare, monkeypatch):
    p = stock_prepare
    data = {'_account': deepcopy(p.initial)}
    def forbidden(*args, **kwargs):
        pytest.fail('existing scope must not query current account')
    monkeypatch.setattr(runtime, 'call', forbidden)
    captured = preparation_client.capture_account(data)
    assert captured == data['_account'] == p.initial
    assert captured is not data['_account']
    captured['epoch'] += 1
    assert data['_account'] == p.initial


@pytest.mark.parametrize('scope', [None, {}, {'epoch': 1}])
def test_invalid_explicit_scope_never_becomes_default_account(stock_prepare, scope):
    with pytest.raises(AccountError, match='ACCOUNT_SCOPE_INVALID'):
        preparation_client.call('status', {}, expected_account=scope)
    assert not stock_prepare.calls


def test_explicit_scope_cannot_fall_back_to_unscoped_legacy_socket(stock_prepare):
    with pytest.raises(ValueError, match='Account-scoped'):
        preparation_client.call('status', {}, socket_path='fixture-unused.sock',
                                expected_account=stock_prepare.initial)
    assert not stock_prepare.calls


@pytest.mark.parametrize('operation', ['resolve', 'catalog_resolve', 'font_preflight'])
@pytest.mark.parametrize('transition', ['renewal', 'switch', 'logout_return'])
def test_retrying_read_clients_keep_original_scope_through_real_host(stock_prepare, monkeypatch,
                                                                    operation, transition):
    p = stock_prepare
    data = p.data
    entry = dict(key='c' * 64, state='ready', prepared_source_info_hash='b' * 40,
        prepared_file_id='123', path='/Fixture.mkv', bytes=16384, prepared_version_key='d' * 64,
        proof='fixture-proof', source={'size': 16384}, file={'path': '/Fixture.mkv'})
    data.update(prepared_resource_id=entry['key'], prepared_source_info_hash='b' * 40)
    snapshot = dict(generation=1, account='fixture-legacy-account')
    session = p.session_for(p.initial)
    session.readiness = SimpleNamespace(ready=True)
    count = [0]
    def request(body):
        count[0] += 1
        if count[0] == 1:
            if transition == 'renewal':
                p.accounts.install(credential(suffix='new-session'), p.initial)
            elif transition == 'switch':
                p.accounts.install(credential('456'), p.initial)
            else:
                p.accounts.logout(p.initial)
                p.accounts.install(credential(), p.accounts.snapshot())
            return dict(state='pending')
        if operation == 'resolve':
            return dict(body, state='ready', file_id=entry['prepared_file_id'], path=entry['path'],
                        bytes=entry['bytes'], version_key=entry['prepared_version_key'])
        if operation == 'catalog_resolve':
            return dict(body, state='ready', proof=entry['proof'], bytes=entry['bytes'],
                        path=direct_cloud.MOUNT + entry['path'])
        return dict(body, state='ready')
    session.resolve_lane = session.direct_resolve = session.font_preflight = SimpleNamespace(request=request)
    session.font_cache = True
    monkeypatch.setattr(direct_cloud_client, 'entry', lambda data: entry)
    if operation == 'resolve':
        invoke = lambda: preparation_client.resolve_entry(data, snapshot, entry, host_call=runtime.call)
    elif operation == 'catalog_resolve':
        invoke = lambda: direct_cloud_client.resolve(data, host_call=runtime.call)
    else:
        invoke = lambda: preparation_client.prepare_fonts(data, {'request_id': data['request_id']}, host_call=runtime.call)
    if transition != 'renewal' and operation != 'font_preflight':
        with pytest.raises(AccountError, match='ACCOUNT_CHANGED'):
            invoke()
    else:
        result = invoke()
        if transition == 'renewal':
            assert result == entry if operation == 'resolve' else result['state'] == 'ready'
        else:
            assert result['state'] == 'unavailable'
    assert data['_account'] == p.initial
    assert count[0] == (2 if transition == 'renewal' else 1)
    assert p.calls == [(operation, p.initial)] * count[0]


def source_functions(relative, names, namespace):
    path = ROOT / relative
    tree = ast.parse(path.read_text(encoding='utf-8'))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


@pytest.mark.parametrize('representation', ['pending_direct', 'prepared_mirror', 'prepared_bt'])
def test_same_account_next_episode_preserves_scope_into_real_prepare_or_resolve(stock_prepare, monkeypatch,
                                                                              representation):
    p = stock_prepare
    current = dict(p.data, mode='tv', tv_data={'season': 1, 'episode': 1}, is_torrent=False,
        _account=deepcopy(p.initial), source_title='Fixture.S01E01.Group.mkv',
        prepared_version_key='d' * 64, prepared_source_info_hash='b' * 40,
        direct_source=dict(provider='mdsub', guid='mdsub:' + 'a' * 64,
            locator='https://pan.mdsub.top/api/raw?original', title='Fixture.S01E01.Group.mkv', size=16384),
        url='/115open/Fixture.S01E01.Group.mkv')
    fields = dict(guid='mdsub:' + 'c' * 64, url='https://pan.mdsub.top/api/raw?fixture',
                  title='Fixture.S01E02.Group.mkv', size=16384, indexer='fixture')
    following = dict(key='e' * 64, title=fields['title'], bytes=fields['size'], season=1, episode=2,
        state='qualified', prepared_qualification='f' * 64, prepared_source_info_hash='b' * 40,
        prepared_version_key='d' * 64, prepared_file_id='123', path='/Fixture.S01E02.Group.mkv')
    index = dict(mount_root='/115open', generation=1, account='fixture-legacy',
        titles=[] if representation == 'pending_direct' else
        [dict(kind='tv', tmdb_id=1, sources=[following])])
    namespace = source_functions('addons/plugin.video.bobbi/lib/utils/player/direct_continuity.py',
        {'episode_data', '_identity', 'next_direct_data'},
        dict(deepcopy=deepcopy, uuid4=uuid4, time=time))
    # Catalogue matching is separately tested; this probe starts with its
    # successful exact-next-file receipt and follows production payload clones.
    namespace['_mdsub'] = lambda *args: (dict(fields), 'INDEXED_DIRECT_SAME_RELEASE')
    for name in ('lib.clients', 'lib.utils', 'lib.utils.player', 'lib.utils.general'):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, ModuleType(name))
    library = ModuleType('lib.clients.bobbi_library')
    library.local_path = lambda root, path: root + path
    monkeypatch.setitem(sys.modules, library.__name__, library)
    if representation == 'prepared_bt':
        direct = ModuleType('lib.utils.player.direct_continuity')
        direct.episode_data = namespace['episode_data']
        monkeypatch.setitem(sys.modules, direct.__name__, direct)
        dedupe = ModuleType('lib.utils.general.cinema_source_dedupe')
        dedupe._normalized_btih = lambda value: value
        monkeypatch.setitem(sys.modules, dedupe.__name__, dedupe)
        cloud = source_functions('addons/plugin.video.bobbi/lib/utils/player/continuity.py',
            {'next_cloud_data'}, dict(re=re, uuid4=uuid4))
        prepared = cloud['next_cloud_data'](current, index)
    else:
        prepared, _ = namespace['next_direct_data'](current)
    assert prepared['_account'] == p.initial and prepared['_account'] is not current['_account']
    assert preparation_client.capture_account(prepared, allow_capture=False) == p.initial
    assert p.accounts.install(credential(suffix='renewed'), p.initial) == p.initial
    monkeypatch.setattr(runtime, 'call', lambda action, body, **kwargs: p.host.dispatch(action, body))
    if representation == 'pending_direct':
        result = direct_cloud_client.prepare(prepared, host_call=runtime.call)
        assert result['state'] == 'queued'
        assert p.calls == [('catalog_prepare', p.initial)]
    elif representation == 'prepared_mirror':
        # A personal copy is eligible only through the catalogue's source key,
        # not a qualified torrent row of equal size in a different index.
        assert 'prepared_resource_id' not in prepared
        body = direct_cloud_client.intent(prepared)
        row = dict(key=direct_cloud.source_key(body), media=body['media'], source=body['source'],
                   state='ready', file={'path': following['path']}, proof='fixture-proof')
        session = p.session_for(p.initial)
        session.readiness = SimpleNamespace(ready=True)
        session.direct_resolve = SimpleNamespace(request=lambda query: dict(query, state='ready',
            path=direct_cloud.MOUNT + following['path'], proof=row['proof'], bytes=following['bytes']))
        result = direct_cloud_client.resolve(prepared, view={'entries': [row]}, host_call=runtime.call)
        assert result['key'] == row['key'] and p.calls == [('catalog_resolve', p.initial)]
    else:
        session = p.session_for(p.initial)
        session.readiness = SimpleNamespace(ready=True)
        session.resolve_lane = SimpleNamespace(request=lambda body: dict(body, state='ready',
            file_id=following['prepared_file_id'], path=following['path'], bytes=following['bytes'],
            version_key=following['prepared_version_key']))
        assert preparation_client.resolve_entry(prepared, index, following, host_call=runtime.call) == following
        assert p.calls == [('resolve', p.initial)]
