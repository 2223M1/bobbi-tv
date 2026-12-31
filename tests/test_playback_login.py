"""Exercise attended login with real profile stores and no remote service."""
from copy import deepcopy
import sys
from threading import Event
from types import SimpleNamespace as NS

import pytest

from bobbi_core.file_ref import from_selected
from bobbi_platform import account_dialog, cloud_ui, pan_stream
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.pan_service import PanService
from bobbi_platform.standard_session import StandardSession
from test_accounts import credential
from test_ce2096_pan_accounts import saved
from test_ce2096_pan_playback import entry
from test_portable_picker import picker, source


def fake_qr(monkeypatch, state):
    class QR:
        def __init__(self, **kwargs):
            pass

        def begin(self):
            state.begins += 1
            return 'offline-qr'

        def poll(self):
            state.interrupt()
            return (('confirmed', credential(state.user)) if state.provider == '115'
                    else ('ready', saved(uid=state.user)))

        def cancel(self):
            pass

    state.begins, state.user, state.interrupt = 0, '123', lambda: None
    state.qr_window = NS(cancelled=False, show=lambda: None, close=lambda: None, set_status=lambda *_: None)
    monkeypatch.setattr(account_dialog, 'create', lambda *_: state.qr_window)
    monkeypatch.setattr(account_dialog, 'render_qr', lambda *_: None)
    monkeypatch.setattr(cloud_ui, 'Login', QR)
    monkeypatch.setattr(cloud_ui, 'choose_client', lambda *_: ('os_linux', 'fixture'))
    return QR


@pytest.mark.parametrize('provider', ['115', 'quark'])
@pytest.mark.parametrize('case', ['resume', 'decline', 'back', 'wrong_user', 'takeover', 'switched',
                                  'changed_record', 'lost_commit', 'changed_epoch', 'wrong_file', 'timeout',
                                  'back_during_commit', 'renamed'])
def test_history_login_uses_one_attempt_and_only_its_original_file(entry, monkeypatch, tmp_path, provider, case):
    p = entry
    p.provider = provider
    qr = fake_qr(monkeypatch, p)
    legacy = AccountManager(tmp_path / 'legacy.json')
    service = PanService(tmp_path, legacy, login_factory={'quark': qr})
    accounts = service.accounts
    if provider == '115':
        legacy.install(credential(), legacy.snapshot())
        p.file.update(parent='0', sha1='a' * 40)
    else:
        accounts.install(saved(uid='123'), accounts.snapshot(provider))
    ref = from_selected(accounts.snapshot(provider), p.file, '0')
    prior = accounts.logout(accounts.snapshot(provider))
    record = dict(file_ref=ref, position=42, generation=1)
    owner = StandardSession(accounts)
    p.claim_extra = dict(file_ref=ref)
    p.switched = False
    if case == 'wrong_user':
        p.user = '999'

    def interrupt():
        if case == 'back':
            p.qr_window.cancelled = True
        if case == 'takeover':
            owner.generation += 1
        if case == 'switched':
            p.switched = True
        if case == 'changed_record':
            record['generation'] += 1
        if case == 'timeout':
            raise TimeoutError('fixture')

    if case == 'decline':
        p.qr_window.cancelled = True
    p.interrupt = interrupt
    p.binding.is_current = lambda: not p.switched
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: NS(
        yesno=lambda *_: case != 'decline', ok=lambda *args: p.errors.append(args)))
    monkeypatch.setattr(p.module, '_history_record', lambda *_: deepcopy(record))
    original = p.module.call
    writes, selections = [], []

    def call(action, body, **kwargs):
        if action == 'standard_playback':
            if body['operation'] == 'select':
                selections.append(body)
            return owner.dispatch(body)
        if action == 'pan_status':
            return service.status()
        if action == 'account_status':
            return legacy.snapshot()
        if action in ('pan_login_commit', 'account_install'):
            writes.append(action)
            reply = (service.dispatch(action, body) if provider != '115'
                     else legacy.install(body['credentials'], body['expected']))
            if case == 'lost_commit':
                raise OSError('lost')
            if case == 'changed_epoch':
                accounts.logout(accounts.snapshot(provider))
            if case == 'back_during_commit':
                p.qr_window.cancelled = True
            return reply
        if action.startswith('pan_login_'):
            return service.dispatch(action, body)
        if action == 'pan_prepare_history_play':
            assert body['history_id'] == ref['id'] and body['request_id'] == selections[0]['request_id']
            p.ticket = body['request_id']
            p.expected = accounts.snapshot(provider)
            if case in ('wrong_file', 'renamed'):
                p.file['file_id' if case == 'wrong_file' else 'name'] = 'changed.mkv'
                p.claim_extra['file_ref'] = from_selected(p.expected, p.file, '0')
            p.body = pan_stream.body(provider, p.file, p.ticket)
            return dict(ticket=p.ticket)
        if action == 'pan_claim_play' and provider == '115':
            # Host.dispatch reserves a new writer while retaining the previous observation.
            p.claim_extra['history'] = dict(generation=2, session_id='b' * 32)
            record.update(p.claim_extra['history'], duration=100, completion_reason='STOP', sequence=0)
        return original(action, body, **kwargs)

    monkeypatch.setattr(p.module, 'call', call)
    try:
        p.module.resume(dict(history_id=ref['id']))
        assert len(writes) <= 1 and p.begins == (0 if case == 'decline' else 1)
        assert len(selections) == (1 if case in ('resume', 'wrong_file', 'renamed') else 0)
        if case == 'resume':
            assert len(p.played) == 1 and not p.errors
            assert p.played[0]['request_id'] == p.ticket and p.played[0]['_file_resume_position'] == 42
            assert p.played[0]['_account'] == accounts.snapshot(provider)
        else:
            assert not p.played
            if case not in ('lost_commit', 'changed_epoch', 'wrong_file', 'renamed', 'back_during_commit'):
                assert accounts.snapshot(provider) == prior
    finally:
        service.close()


@pytest.mark.parametrize('case', ['confirm', 'decline', 'takeover', 'card', 'source', 'request', 'automatic'])
def test_manual_115_picker_login_keeps_card_and_request(picker, monkeypatch, tmp_path, case):
    from lib.clients import catalog_providers
    p = picker
    p.provider = '115'
    fake_qr(monkeypatch, p)
    account = AccountManager(tmp_path / 'login.json')
    actor = StandardSession(account)
    dialog = NS(yesno=lambda *_: case != 'decline')
    monkeypatch.setattr(p.module.xbmcgui, 'Dialog', lambda: dialog)
    monkeypatch.setattr(p.module.xbmc, 'Monitor', lambda: NS(abortRequested=lambda: False, waitForAbort=lambda _: False))
    monkeypatch.setattr(catalog_providers, 'provider_for', lambda _: 'sharelib')
    original = source(guid='sharelib:chosen', title='selected.mkv', size=75)
    card = deepcopy(original)
    window = p.window([])
    window._source_closed = Event()
    window._source_interacted = case != 'automatic'
    window._picker_account = account.snapshot()
    window.source_session = NS(epoch=3, confirmed='key', key=lambda _: 'key',
                               inspect=lambda *_: card, cancelled=False)
    owner = NS()
    captured = NS(owner=owner)
    owner.current = lambda: captured
    window._catalog_source = captured

    def interrupt():
        if case == 'takeover':
            actor.select('c' * 32, account.snapshot())
        if case == 'source':
            owner.current = lambda: None
        if case == 'card':
            card.size += 1
        if case == 'request':
            window.item_information['request_id'] = 'e' * 32

    if case == 'decline':
        p.qr_window.cancelled = True
    p.interrupt = interrupt

    def send(action, body, **kwargs):
        if action == 'account_status':
            return account.snapshot()
        if action == 'account_install':
            return account.install(body['credentials'], body['expected'])
        assert action == 'standard_playback'
        return actor.dispatch(body)

    binding = NS(require_current=lambda: None, is_current=lambda: True, root=lambda: tmp_path)
    window._picker_transport = (binding, None, send)
    p.module.queue_selected(window, original)
    if case == 'confirm':
        assert window._pending_selection == original and p.begins == 1
        assert actor.current.request_id == window.item_information['request_id']
        assert actor.current.account == account.snapshot() and account.snapshot()['authenticated']
        assert not window._picker_account['authenticated']
    elif case == 'automatic':
        assert p.begins == 0 and not account.snapshot()['authenticated']
    else:
        assert not window._selection_locked and not window._pending_selection
        assert not account.snapshot()['authenticated']
        if case == 'takeover':
            assert actor.current.request_id == 'c' * 32
        else:
            assert not actor.current


@pytest.mark.parametrize('case', ['external_playback', 'new_owner', 'new_owner_cancelled', 'boolean'])
def test_login_cannot_displace_a_newer_request_even_if_it_has_stopped(picker, case):
    from lib.services.standard_playback import StandardPlayback
    actor = picker.actor
    owner = StandardPlayback.__new__(StandardPlayback)
    owner.closed, owner.session = False, actor
    owner.player = NS(isPlaying=lambda: False)
    owner.clear_subtitle_state = lambda: pytest.fail('Cannot change the newer request')
    checkpoint = owner.dispatch(dict(operation='login_checkpoint'))['generation']
    if case == 'external_playback':
        owner.player.isPlaying = lambda: True
    elif case == 'boolean':
        checkpoint = False
    else:
        actor.select('b' * 32, {})
        if case == 'new_owner_cancelled':
            actor.retire()
    assert not owner.dispatch(dict(operation='select', request_id='a' * 32, account={}, after_login=checkpoint))
    assert not actor.current or actor.current.request_id == 'b' * 32
