"""Viewer opt-in, exact BT metadata and the existing prepared-file stock handoff."""
from copy import deepcopy
import sys
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from test_bobbi_torrent_adapter import (RID, HASH, FILE, MAGNET, Clock, BackendError,
                                        request, status)
from test_portable_picker import picker, source
from test_preav_prepared_retry import ready
from bobbi_core import preparation_client
from bobbi_torrent import entry
from bobbi_torrent.offline_115 import wait_for_ready


def ping(account):
    return dict(state='RUNNING', account=account, dependency={'ready': True})


def test_plain_click_never_checks_or_opts_in_and_only_ready_bound_magnets_can_opt_in(picker):
    window = picker.window([])
    account = dict(account_id='115:' + '3' * 64, authenticated=True, epoch=2)
    card = source(type='Torrent', url=MAGNET, infoHash=HASH)
    actions = []
    def control(action, body):
        if action == 'account_status':
            return account
        actions.append(body)
        return dict(request_id=body['request_id'])
    picker.module.call = control
    window._picker_account = account
    window.prepared_session = SimpleNamespace(account=account, call=lambda *_: pytest.fail('implicit lookup'))
    picker.module.queue_selected(window, card)
    assert 'offline_115' not in actions[0] and 'offline_115' not in window._standard_options
    window._selection_locked = False
    for invalid in (source(), source(type='Torrent', url='https://host/x.torrent', infoHash=''),
                    source(type='Torrent', url='https://host/x.torrent', infoHash='wrong'),
                    source(type='Torrent', url=MAGNET, infoHash='f' * 40),
                    source(type='Torrent', url=MAGNET, guid=MAGNET.replace(HASH, 'f' * 40)),
                    source(type='Torrent', url=MAGNET, debridType='provider')):
        assert not picker.module.offline_115_available(window, invalid)
    for value in (dict(ping(account), state='STOPPED'), dict(ping(account), account=dict(account, epoch=3)),
                  dict(ping(account), dependency={'ready': False}), {}):
        window.prepared_session.call = lambda *_: value
        assert not picker.module.offline_115_available(window, card)
    window.prepared_session.call = lambda *_: ping(account)
    jackett = source(type='Torrent', url='https://host/x.torrent', infoHash=HASH)
    assert picker.module.offline_115_available(window, jackett)
    assert picker.module.offline_115_magnet(jackett) == (HASH, MAGNET)
    picker.module.queue_selected(window, card, offline_115=True)
    assert actions[1]['offline_115'] is True and window._standard_options['offline_115'] is True


@pytest.fixture
def offline(ready):
    clock = Clock()
    calls = []
    def call(method, body):
        calls.append((method, body))
        return dict(request_id=RID, state='accepted')
    owner = SimpleNamespace(offline_data=dict(ready.data, title='Series', source_title='Series S01'),
        active=lambda: ready.owner, request_id=RID, progress=lambda *_: None,
        cancelled=lambda: False, wait=lambda delay: setattr(clock, 'now', clock.now + delay),
        prepared_session=SimpleNamespace(verified_entry=ready.verify, call=call,
                                         account_current=ready.accounts.is_current))
    return owner, clock, calls


@pytest.mark.parametrize('change', ['timeout', 'cancel', 'replaced', 'failed', 'wrong_receipt', 'space'])
def test_no_replay_or_fallback_after_manual_attempt(offline, change):
    owner, clock, calls = offline
    owner.prepared_session.verified_entry = lambda *args, **kwargs: None
    def receipt(method, body):
        calls.append(method)
        if method == 'prepare_selected':
            raise TimeoutError('Lost response')
        if change == 'failed':
            return dict(request_id=RID, state='failed')
        if change == 'space':
            return dict(request_id=RID, state='accepted', result=dict(tasks=[dict(state='space_blocked')]))
        return dict(request_id='a' if change == 'wrong_receipt' else RID, state='validating')
    owner.prepared_session.call = receipt
    if change in ('cancel', 'replaced'):
        def stop(_):
            raise BackendError('TORRENT_CANCELLED', 'cancelled' if change == 'cancel' else 'superseded')
        owner.wait = stop
    with pytest.raises(BackendError) as error:
        wait_for_ready(owner, HASH, FILE, clock)
    assert calls.count('prepare_selected') == 1
    assert set(calls) <= {'prepare_selected', 'status'}
    if change == 'timeout':
        assert error.value.category == 'offline_timeout' and clock.now == 100
    elif change in ('cancel', 'replaced'):
        assert len(calls) == 1 and error.value.category in ('cancelled', 'superseded')
    else:
        assert error.value.category == 'offline_unavailable' and clock.now <= 2


def test_original_account_revoked_before_submit(offline, ready):
    owner, clock, calls = offline
    ready.accounts.logout(ready.account)
    with pytest.raises(BackendError, match='ACCOUNT_CHANGED'):
        wait_for_ready(owner, HASH, FILE, clock)
    assert not calls


def test_existing_file_with_pending_or_failed_verification_never_submits(offline):
    owner, clock, calls = offline
    def verify(*args, **kwargs):
        kwargs['verification_binding']['entry'] = 'already indexed'
        if clock.now == 0:
            raise TimeoutError()
        return None
    owner.prepared_session.verified_entry = verify
    with pytest.raises(BackendError, match='OFFLINE_TIMEOUT'):
        wait_for_ready(owner, HASH, FILE, clock)
    assert calls == []


@pytest.mark.parametrize('mode', ['already_ready', 'prepare', 'unverified', 'changed', 'cancel'])
def test_picker_through_stock_adapter_and_final_prepared_recheck(picker, ready, offline, monkeypatch, mode):
    owner, clock, calls = offline
    modal, actions, notices = [], [], []
    prepared = owner.prepared_session
    prepared.account = ready.account
    prepared.load_index = lambda: deepcopy(ready.projection)
    prepared.prepare_fonts = lambda *args: {}
    prepared.resolve_entry = preparation_client.resolve_entry
    def verify(*args, **kwargs):
        if mode in ('prepare', 'cancel') and not calls:
            return None
        return ready.verify(*args, **kwargs)
    prepared.verified_entry = verify
    original = prepared.call
    prepared.call = lambda m, b: ping(ready.account) if m == 'ping' else original(m, b)
    if mode == 'changed':
        prepared.resolve_entry = lambda *args, **kwargs: None
    def control(action, body, **kwargs):
        if action == 'account_status':
            return ready.account
        assert action == 'standard_playback'
        operation = body['operation']
        actions.append(operation)
        if operation == 'select':
            assert body['offline_115'] is True and body['request_id'] == RID
            return dict(request_id=RID)
        if operation in ('torrent_reserve', 'torrent_current'):
            assert body['selection_identity'] == 'bt:' + HASH
            return dict(ready.owner)
        return dict(current=True, accepted=True, cancelled=True)
    picker.module.call = control
    picker.module.uuid4 = lambda: SimpleNamespace(hex=RID)
    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False,
        waitForAbort=lambda delay: owner.wait(delay))
    xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.log = 1, 2, lambda *args: None
    gui.DialogProgress = lambda: SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
        iscanceled=lambda: mode == 'cancel' and bool(calls), close=lambda: None)
    gui.Dialog = lambda: SimpleNamespace(ok=lambda *args: notices.append(args),
                                        notification=lambda *args, **kwargs: notices.append(args))
    row = dict(FILE, path='video.mkv') if mode == 'unverified' else FILE
    # This backend has no stream or preload capability. Only metadata is required.
    backend = SimpleNamespace(config=dict(metadata_seconds=5), ready=lambda *_: None, add=lambda *_: None,
                              status=lambda *_: status(row), close=lambda: None)
    monkeypatch.setattr(entry, 'playback_config', lambda **kwargs: {})
    monkeypatch.setattr(entry, 'Backend', lambda *_: backend)
    resolver = entry.Resolver
    monkeypatch.setattr(entry, 'Resolver', lambda *args: resolver(*args, clock=clock))
    card = source(type='Torrent', url=MAGNET, infoHash=HASH, title='Series S01')
    window = picker.window([])
    window.prepared_session, window._picker_account = prepared, ready.account
    window.item_information = dict(mode='tv', ids=ready.data['ids'], tv_data=ready.data['tv_data'], title='Series')
    payload = request()
    payload.pop('action')
    url = 'plugin://plugin.video.bobbi.torrent/play_magnet?' + urlencode(payload)
    def ensure(chosen, *, offline_115):
        assert chosen is card and offline_115
        return dict(owner.offline_data, url=url, magnet=MAGNET)
    window._ensure_playback_info = ensure
    def select():
        modal.append(True)
        if len(modal) == 1:
            picker.module.queue_selected(window, card, offline_115=True)
    result = picker.module.manual_modal(window, select)
    if mode in ('unverified', 'changed', 'cancel'):
        assert not result and not picker.opened and len(modal) == 2 and notices
        assert actions[-1] == 'cancel'
    else:
        assert result and len(picker.opened) == 1 and actions.count('register') == 1
        path, data = picker.opened[0][-1]
        assert path.endswith('/115open/inbox/' + FILE['path'])
        assert data['_torrent']['file'] == FILE and data['file_evidence'] == 'AUTO_VERIFIED_FILE'
        assert ready.provider_calls == 2
    if mode in ('prepare', 'cancel'):
        assert len(calls) == 1
        method, intent = calls[0]
        assert method == 'prepare_selected' and intent['purpose'] == 'manual'
        assert intent['request_id'] == RID and intent['selected'] == ready.intent['selected']
    else:
        assert not calls
