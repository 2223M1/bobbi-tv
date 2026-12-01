"""Explicit fresh QR attempts using real owners and synthetic grants only.

No provider, Kodi, cloud account or device is accessed. Protocol adapters have
their own wire tests; these exercise the actual UI/runner/Host/owner boundary.
"""
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
import sys
import time

import pytest

from bobbi_platform import cloud_ui, pan_ui, i18n
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.cloud115 import CloudError
from bobbi_platform.login_flow import can_refresh_expired, LoginFlowError
from bobbi_platform.pan_accounts import PanAccounts, PanError, PROVIDERS
from bobbi_platform.pan_service import PanService
from test_accounts import credential
from test_ce2096_pan_ui import ui
from test_login_flow import scene


NATIVE = [key for key, _ in PROVIDERS if key != '115']


@pytest.fixture
def native(ui, tmp_path, monkeypatch, request):
    provider = getattr(request, 'param', 'quark')
    store = PanAccounts(tmp_path / 'synthetic-accounts.json',
        {provider: lambda value: (value['subject'], dict(value))})
    original = store.install(dict(provider=provider, subject='fixture-A'), store.snapshot(provider))
    before = store.path.read_bytes(), store.path.stat().st_mtime_ns
    state = SimpleNamespace(ui=ui, provider=provider, store=store, original=original, before=before,
                            flows=[], confirmations=[], refresh=True, switch=False,
                            cancel_receipt=True, lost_save=False, now=0.0, poll_mode='protocol',
                            expiry_code='PAN_QR_EXPIRED', user_cancel=False,
                            cancel_delay=0.0, cancel_release=None, cancel_finished=Event())
    class Flow:
        phase = 'confirm'
        def __init__(self):
            self.index = len(state.flows)
            self.cancelled = False
            state.flows.append(self)
        def begin(self):
            return 'https://fixture.invalid/qr/' + str(self.index)
        def poll(self):
            if self.index == 0:
                raise PanError(state.expiry_code)
            return 'ready', dict(provider=provider, subject='fixture-B')
        def cancel(self):
            self.cancelled = True
    service = PanService(tmp_path, SimpleNamespace(snapshot=lambda: {}), accounts=store,
                         login_factory={provider: Flow},
                         client_factory=lambda *a: pytest.fail('Login must not probe files'),
                         clock=lambda: state.now)
    state.service = service
    ui.row = dict(provider=provider, account=original, capabilities=['qr_login', 'list_files', 'personal_play'])
    def call(action, body, **kwargs):
        ui.calls.append((action, deepcopy(body)))
        if action == 'pan_login_begin':
            return service.begin(body['provider'], body['attempt'], body['expected'])
        if action == 'pan_login_poll':
            if state.user_cancel:
                ui.window.cancelled = True
            if state.poll_mode == 'host_cancelled':
                service.cancel(body['provider'], body['attempt'])
            elif state.poll_mode == 'host_expired' and len(state.flows) == 1:
                state.now = 241.0  # Exercise the public Host prune / missing-attempt path.
            return service.poll(body['provider'], body['attempt'])
        if action == 'pan_login_commit':
            value = service.commit(body['provider'], body['attempt'])
            if state.lost_save:
                raise PanError('PAN_QR_EXPIRED')  # A save reply cannot authorize a fresh login.
            return value
        if action == 'pan_login_cancel':
            try:
                if state.cancel_delay:
                    Event().wait(state.cancel_delay)
                if state.cancel_release is not None:
                    assert state.cancel_release.wait(2)
                value = service.cancel(body['provider'], body['attempt'])
                state.cancellation = value
                return value if state.cancel_receipt else None
            finally:
                state.cancel_finished.set()
        raise AssertionError(action)
    monkeypatch.setattr(pan_ui, 'call', call)
    def confirm(*args, **kwargs):
        state.confirmations.append((args, kwargs))
        assert not list(tmp_path.glob('bobbi-pan-qr-*')), 'Old image/window lifecycle must finish first'
        assert store.snapshot(provider) == original
        assert (store.path.read_bytes(), store.path.stat().st_mtime_ns) == before
        assert state.cancellation['state'] in ('cancelled', 'cancel_requested')
        if state.switch:
            state.switched = store.install(dict(provider=provider, subject='fixture-C'), original)
        return state.refresh
    ui.dialog.yesno = confirm
    try:
        yield state
    finally:
        service.close()


@pytest.mark.parametrize('native', NATIVE, indirect=True)
def test_expired_native_refresh_keeps_old_account_until_single_new_save(native):
    s = native
    assert pan_ui.login(s.ui.row, s.ui.dialog) is True
    assert len(s.confirmations) == 1
    begins = [body for action, body in s.ui.calls if action == 'pan_login_begin']
    assert len(begins) == 2 and begins[0]['attempt'] != begins[1]['attempt']
    assert begins[0]['expected'] == begins[1]['expected'] == s.original
    assert [action for action, _ in s.ui.calls] == [
        'pan_login_begin', 'pan_login_poll', 'pan_login_cancel',
        'pan_login_begin', 'pan_login_poll', 'pan_login_commit']
    assert s.store.credentials(s.store.snapshot(s.provider))['subject'] == 'fixture-B'
    assert s.flows[0].cancelled


@pytest.mark.parametrize('native', NATIVE, indirect=True)
def test_declining_refresh_preserves_original_account_bytes_and_generation(native):
    s = native
    s.refresh = False
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert len(s.flows) == len(s.confirmations) == 1
    assert s.store.snapshot(s.provider) == s.original
    assert (s.store.path.read_bytes(), s.store.path.stat().st_mtime_ns) == s.before
    assert not any(action == 'pan_login_commit' for action, _ in s.ui.calls)


def test_native_account_changed_while_refresh_prompt_open_cannot_be_replaced(native):
    s = native
    s.switch = True
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert s.store.snapshot(s.provider) == s.switched
    assert s.store.credentials(s.switched)['subject'] == 'fixture-C'
    assert len(s.flows) == 1  # CAS rejects before constructing the new protocol.
    assert not any(action == 'pan_login_commit' for action, _ in s.ui.calls)
    assert '账号已变更' in repr(s.ui.messages)


def test_native_missing_cancel_receipt_never_mints_another_qr(native):
    s = native
    s.cancel_receipt = False
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert len(s.flows) == 1 and not s.confirmations
    assert '尚未确认旧二维码已关闭' in repr(s.ui.messages)
    assert s.store.snapshot(s.provider) == s.original


def test_expired_qr_waits_for_delayed_host_receipt_before_offering_refresh(native):
    s = native
    s.cancel_delay = .12
    assert pan_ui.login(s.ui.row, s.ui.dialog) is True
    assert len(s.flows) == 2 and len(s.confirmations) == 1
    assert s.ui.progress_opened == s.ui.progress_closed == 1
    assert s.cancel_finished.is_set()


def test_back_during_expired_receipt_wait_cannot_reopen_qr_on_late_receipt(native):
    s = native
    s.cancel_release = Event()
    s.ui.progress_cancel = True
    try:
        assert pan_ui.login(s.ui.row, s.ui.dialog) is False
        assert not s.cancel_finished.is_set()
        assert s.ui.progress_opened == s.ui.progress_closed == 1
        assert len(s.flows) == 1 and not s.confirmations and not s.ui.messages
        assert s.store.snapshot(s.provider) == s.original
    finally:
        s.cancel_release.set()
    assert s.cancel_finished.wait(1)
    assert len(s.flows) == 1 and not s.confirmations and not s.ui.messages


def test_expired_receipt_wait_has_hard_deadline_and_never_starts_without_receipt(native):
    s = native
    s.cancel_release = Event()
    started = time.monotonic()
    try:
        assert pan_ui.login(s.ui.row, s.ui.dialog) is False
        assert time.monotonic() - started < 1.6
        assert not s.cancel_finished.is_set()
        assert s.ui.progress_opened == s.ui.progress_closed == 1
        assert len(s.flows) == 1 and not s.confirmations
        assert '尚未确认旧二维码已关闭' in repr(s.ui.messages)
    finally:
        s.cancel_release.set()
    assert s.cancel_finished.wait(1)


def test_ordinary_back_keeps_short_receipt_budget_without_progress(native):
    s = native
    s.cancel_release, s.user_cancel = Event(), True
    started = time.monotonic()
    try:
        assert pan_ui.login(s.ui.row, s.ui.dialog) is False
        assert time.monotonic() - started < .3
        assert not s.cancel_finished.is_set()
        assert s.ui.progress_opened == s.ui.progress_closed == 0
        assert len(s.flows) == 1 and not s.confirmations
    finally:
        s.cancel_release.set()
    assert s.cancel_finished.wait(1)


def test_host_pruned_attempt_offers_explicit_refresh_with_new_attempt(native):
    s = native
    s.poll_mode = 'host_expired'
    assert pan_ui.login(s.ui.row, s.ui.dialog) is True
    assert len(s.flows) == 2 and len(s.confirmations) == 1
    assert s.store.credentials(s.store.snapshot(s.provider))['subject'] == 'fixture-B'


def test_host_cancelled_state_is_never_inferred_to_be_expiry(native):
    s = native
    s.poll_mode = 'host_cancelled'
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert len(s.flows) == 1 and not s.confirmations
    assert s.store.snapshot(s.provider) == s.original
    assert not any(action == 'pan_login_commit' for action, _ in s.ui.calls)


@pytest.mark.parametrize('code', ['PAN_QR_EXPIRED', 'PAN_ATTEMPT_EXPIRED'])
def test_user_back_wins_over_same_poll_expiry(native, code):
    s = native
    s.expiry_code, s.user_cancel = code, True
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert len(s.flows) == 1 and not s.confirmations
    assert s.store.snapshot(s.provider) == s.original
    assert not any(action == 'pan_login_commit' for action, _ in s.ui.calls)


def test_expiry_shaped_lost_save_reply_cannot_offer_another_login(native):
    s = native
    s.lost_save = True
    assert pan_ui.login(s.ui.row, s.ui.dialog) is False
    assert len(s.confirmations) == 1  # Only the first real expiry, before any save.
    assert len(s.flows) == 2
    assert s.store.credentials(s.store.snapshot(s.provider))['subject'] == 'fixture-B'
    assert sum(action == 'pan_login_commit' for action, _ in s.ui.calls) == 1
    assert s.ui.messages[-1][0] == '登录已保存'


@pytest.fixture
def legacy(ui, tmp_path, monkeypatch):
    owner = AccountManager(tmp_path / '115-os_linux.json')
    expected = owner.install(credential('501'), owner.snapshot())
    state = SimpleNamespace(ui=ui, owner=owner, expected=expected, before=owner.path.read_bytes(),
                            flows=[], confirmations=[], refresh=True, switch=False, saves=[])
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: ui.dialog))
    monkeypatch.setattr(cloud_ui, 'choose_client', lambda *a: ('alipaymini', 'Fixture Client'))
    class Flow:
        phase = 'confirm'
        terminal = False
        def __init__(self, **kwargs):
            self.index = len(state.flows)
            self.cancelled = False
            state.flows.append(self)
        def begin(self):
            return 'https://fixture.invalid/qr/' + str(self.index)
        def poll(self):
            if self.index == 0:
                raise CloudError('QR_EXPIRED')
            return 'confirmed', credential('502')
        def cancel(self):
            self.cancelled = True
    monkeypatch.setattr(cloud_ui, 'Login', Flow)
    def call(action, body):
        if action == 'account_status':
            return owner.snapshot()
        assert action == 'account_install'
        state.saves.append(deepcopy(body))
        return owner.install(body['credentials'], body['expected'])
    monkeypatch.setattr(cloud_ui, 'call', call)
    ui.selections = [0]  # Switch an existing account; no logout first.
    def confirm(*args, **kwargs):
        state.confirmations.append(args)
        assert state.flows[-1].cancelled
        assert owner.snapshot() == expected and owner.path.read_bytes() == state.before
        assert not list(tmp_path.glob('bobbi-qr-*'))
        if state.switch:
            state.switched = owner.install(credential('503'), expected)
        return state.refresh
    ui.dialog.yesno = confirm
    return state


def test_115_expired_refresh_uses_new_protocol_but_same_owner_generation(legacy):
    s = legacy
    assert cloud_ui.login() is True
    assert len(s.flows) == 2 and all(flow.cancelled for flow in s.flows)
    assert len(s.saves) == 1 and s.saves[0]['expected'] == s.expected
    assert s.owner.credentials(s.owner.snapshot())['cookies']['UID'].startswith('502_')


def test_115_declining_refresh_keeps_account_and_does_not_exchange_again(legacy):
    s = legacy
    s.refresh = False
    assert cloud_ui.login() is False
    assert len(s.flows) == len(s.confirmations) == 1 and not s.saves
    assert s.owner.snapshot() == s.expected and s.owner.path.read_bytes() == s.before


def test_115_account_switch_during_refresh_cannot_be_overwritten(legacy):
    s = legacy
    s.switch = True
    assert cloud_ui.login() is False
    assert len(s.flows) == 2 and len(s.saves) == 1
    assert s.owner.snapshot() == s.switched
    assert s.owner.credentials(s.switched)['cookies']['UID'].startswith('503_')


def test_expired_refresh_waits_for_actual_worker_after_local_deadline(scene):
    release, finished = Event(), Event()
    error = LoginFlowError('EXPIRED')
    def blocked():
        scene.now += 181
        assert release.wait(2)
        finished.set()
        return dict(state='waiting', qr='https://fixture.invalid/late')
    scene.adapter.begin = blocked
    try:
        with pytest.raises(LoginFlowError, match='EXPIRED'):
            scene.runner.run(scene.adapter, scene.render)
        assert scene.runner.worker_pending
        assert not can_refresh_expired(scene.runner, error)
        assert not scene.rendered and not scene.calls
    finally:
        release.set()
    assert finished.wait(1)
    deadline = time.monotonic() + 1
    while scene.runner.worker_pending and time.monotonic() < deadline:
        time.sleep(.001)
    assert not scene.runner.worker_pending
    assert can_refresh_expired(scene.runner, error)


@pytest.mark.parametrize('error', [PanError('PAN_QR_EXPIRED'), PanError('PAN_ATTEMPT_EXPIRED'),
    CloudError('QR_EXPIRED'), LoginFlowError('EXPIRED')])
def test_expiry_error_during_actual_commit_cannot_start_another_login(scene, error):
    def commit():
        scene.calls.append('commit')
        raise error
    scene.adapter.commit = commit
    with pytest.raises(type(error)):
        scene.runner.run(scene.adapter, scene.render)
    assert scene.calls == ['begin', 'poll', 'commit']
    assert not can_refresh_expired(scene.runner, error)


@pytest.mark.parametrize('error', [PanError('PAN_QR_CANCELLED'), CloudError('QR_CANCELLED'),
    PanError('PAN_NETWORK_ERROR'), LoginFlowError('WAIT_TIMEOUT'), OSError('fixture-secret')])
def test_nonexpiry_never_offers_refresh(scene, error):
    assert not can_refresh_expired(scene.runner, error)


def test_cancel_or_shutdown_does_not_offer_expired_refresh(scene):
    scene.window.cancelled = True
    assert not can_refresh_expired(scene.runner, PanError('PAN_QR_EXPIRED'))
    scene.window.cancelled, scene.aborted = False, True
    assert not can_refresh_expired(scene.runner, PanError('PAN_QR_EXPIRED'))


def test_missing_qr_capability_cannot_open_login_or_send_ipc(ui):
    ui.row['capabilities'] = ['list_files']
    assert pan_ui.login(ui.row, ui.dialog) is False
    assert not ui.calls and not ui.window
    assert '扫码登录尚未接入' in repr(ui.messages)


@pytest.mark.parametrize('signed_in', [False, True])
def test_list_only_provider_menu_never_invents_a_qr_action(ui, monkeypatch, signed_in):
    ui.row['capabilities'] = ['list_files']
    ui.row['account']['authenticated'] = signed_in
    monkeypatch.setattr(pan_ui, '_status', lambda: [ui.row])
    monkeypatch.setattr(pan_ui.cd2_mounts, 'discover', lambda: [])
    ui.selections = [0, -1, -1] if signed_in else [0, -1]
    pan_ui.manage(ui.dialog)
    assert not ui.calls and not ui.window
    if signed_in:
        assert ui.menus[1][1] == ['浏览我的文件', '退出此网盘']
    else:
        assert '当前能力尚不可用' in repr(ui.messages)


def test_runner_statuses_follow_live_english_language(scene, monkeypatch):
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    scene.replies = [dict(state='scanned'), PanError('PAN_NETWORK_ERROR'),
        dict(state='retry', phase='confirm'), dict(state='retry', phase='exchange'),
        dict(state='retry', phase='identity'), dict(state='ready')]
    assert scene.runner.run(scene.adapter, scene.render) is True
    assert any('Preparing a QR' in text for text in scene.statuses)
    assert any('Code scanned' in text for text in scene.statuses)
    assert any('Connection unavailable' in text for text in scene.statuses)
    assert any('phone confirmation' in text for text in scene.statuses)
    assert any('sign-in exchange' in text for text in scene.statuses)
    assert any('account verification' in text for text in scene.statuses)
    assert all(not any('\u4e00' <= char <= '\u9fff' for char in text) for text in scene.statuses)


def test_115_refresh_and_completion_follow_english_language(legacy, monkeypatch):
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    assert cloud_ui.login() is True
    assert legacy.ui.messages[-1][0] == '115 Sign-In Saved'
    assert legacy.confirmations[0][0] == 'QR Code Expired'
    assert all(not any('\u4e00' <= char <= '\u9fff' for char in text)
               for message in legacy.ui.messages for text in message)
