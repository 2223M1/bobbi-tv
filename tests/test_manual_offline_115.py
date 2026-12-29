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
    # A reported hash alone cannot turn a private URL into a public magnet.
    assert not picker.module.offline_115_available(window, source(
        type='Torrent', url='https://host/x.torrent', infoHash=HASH))
    jackett = source(type='Torrent', url='https://nyaa.si/download/123.torrent', infoHash=HASH)
    assert picker.module.offline_115_available(window, jackett)
    assert picker.module.offline_115_source(jackett) == (HASH, '', jackett.url, 'nyaasi')
    with pytest.raises(ValueError, match='REQUIRES_VERIFICATION'):
        picker.module.offline_115_magnet(jackett)
    assert picker.module.offline_115_magnet(card) == (HASH, MAGNET)
    checks = []
    window.prepared_session.call = lambda m, b: checks.append(m) or ping(account)
    assert picker.module.offline_115_available(window, card)
    picker.module.queue_selected(window, card, offline_115=True)
    assert checks == ['ping']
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
    def load_index():
        if mode in ('prepare', 'unverified', 'cancel') and not calls:
            return dict(ready.projection, titles=[])
        return deepcopy(ready.projection)
    prepared.load_index = load_index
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
    def configuration(**kwargs):
        assert mode not in ('already_ready', 'changed'), 'A verified cache hit must not touch TorrServer'
        return {}
    monkeypatch.setattr(entry, 'playback_config', configuration)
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


@pytest.mark.parametrize('failure', ['offline_timeout', 'offline_unavailable', 'cancelled', 'superseded', 'changed'])
def test_only_unavailable_cloud_can_fall_back_on_same_live_file(monkeypatch, failure):
    from test_bobbi_torrent_adapter import FakeOwner, Resolver, config
    from bobbi_torrent import offline_115
    calls = []
    clock = Clock()
    owner = FakeOwner(clock)
    owner.offline_data = {'target': RID}
    def wait(*args):
        calls.append('wait')
        raise BackendError('TORRENT_OFFLINE_TIMEOUT', failure if failure != 'changed' else 'offline_timeout')
    monkeypatch.setattr(offline_115, 'wait_for_ready', wait)
    def read(*args):
        if failure == 'changed' and 'wait' in calls:
            return status(dict(FILE, id=9))
        return status()
    backend = SimpleNamespace(config=config(), ready=lambda *_: None, add=lambda *_: calls.append('add'),
        status=read, preload=lambda *_: calls.append('local'), opening_readable=lambda *_: True,
        stream_url=lambda *_: 'http://127.0.0.1:18090/stream/selected')
    resolver = Resolver(backend, owner, SimpleNamespace(), clock=clock)
    if failure in ('cancelled', 'superseded', 'changed'):
        with pytest.raises(BackendError):
            resolver.resolve(request())
        assert calls == ['add', 'wait']
    else:
        result = resolver.resolve(request())
        assert result['file'] == FILE and result['info_hash'] == HASH
        assert calls == ['add', 'wait', 'local']


def test_progress_uses_measurements_instead_of_elapsed_seconds():
    from bobbi_torrent.owner import _offline_status
    pct, text = _offline_status(dict(progress_percent=12.5, download_bps=2097152))
    assert pct == 12 and '12.5%' in text and '2.00 MiB/s' in text
    pct, text = _offline_status({})
    assert pct == 0 and '%' not in text and '/s' not in text
    assert _offline_status(dict(state='mapping'))[0] == 100


def test_unsaved_torrent_kept_alive_on_slow_cloud(offline):
    owner, clock, calls = offline
    owner.prepared_session.verified_entry = lambda *args, **kwargs: None
    ticks = []
    with pytest.raises(BackendError, match='OFFLINE_TIMEOUT'):
        wait_for_ready(owner, HASH, FILE, clock, lambda deadline: ticks.append(clock.now))
    assert ticks == list(range(10, 100, 10))
    assert sum(method == 'prepare_selected' for method, _ in calls) == 1


def test_ambiguous_pack_keeps_inline_picker_and_never_uploads(monkeypatch):
    from test_bobbi_torrent_adapter import FakeOwner, Resolver, config
    from bobbi_torrent import offline_115
    rows = [dict(FILE, id=i, path=f'Series.S01E01.{height}p.mkv')
            for i, height in enumerate((720, 1080), 1)]
    other = dict(FILE, id=3, path='Series.S01E02.1080p.mkv')
    clock = Clock()
    owner = FakeOwner(clock)
    owner.offline_data = {'target': RID}
    picked = []
    def choose(files):
        assert files == rows
        picked.append(files[1])
        return files[1]
    owner.choose_file = choose
    monkeypatch.setattr(offline_115, 'wait_for_ready', lambda *a: pytest.fail('ambiguous cloud write'))
    backend = SimpleNamespace(config=config(), ready=lambda *_: None, add=lambda *_: None,
        status=lambda *a: dict(status(), file_stats=rows + [other]), preload=lambda *_: None,
        opening_readable=lambda *_: True, stream_url=lambda *_: 'http://127.0.0.1:18090/stream/selected')
    result = Resolver(backend, owner, SimpleNamespace(), clock=clock).resolve(request())
    assert picked == [rows[1]] and result['file'] == rows[1]
    assert result['file_evidence'] == 'USER_CONFIRMED_FILE'


def test_verified_cd2_replay_preserves_selected_subtitle_context(picker, ready):
    from lib.services.standard_playback import resolve_selected
    from bobbi_platform.kodi import _prepared_input
    row = ready.projection['titles'][0]['sources'][0]
    data = dict(ready.data, prepared_resource_id=row['key'], prepared_source_info_hash=HASH,
                prepared_version_key=row['prepared_version_key'])
    url = 'http://127.0.0.1:19798/static/http/file.mkv'
    def resolve(*args, **kwargs):
        assert kwargs['return_verification']
        return dict(entry=dict(row, _playback_url=url), verification={})
    session = SimpleNamespace(load_index=lambda: ready.projection, resolve_entry=resolve)
    result = resolve_selected(data, lambda: False, session=session)
    assert result['_torrent'] == dict(file=FILE, info_hash=HASH)
    assert _prepared_input(url, result)
    for other in ('https://example.com/file.mkv', 'http://127.0.0.1:19798/file|foo=1', '/storage/a.mkv'):
        assert not _prepared_input(other, dict(result, url=other))
    assert not _prepared_input(url, dict(result, prepared_version_key='f'*64))
    with pytest.raises(ValueError, match='SELECTED_CLOUD_FILE_CHANGED'):
        resolve_selected(dict(data, prepared_source_info_hash='f'*40), lambda: False, session=session)
