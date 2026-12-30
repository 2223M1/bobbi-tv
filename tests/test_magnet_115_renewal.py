"""Attended QR recovery for the interrupted 115 read on the original selection."""
from types import SimpleNamespace as NS
from urllib.parse import urlencode

import pytest
import requests

from bobbi_platform import cloud_ui
from bobbi_platform.paths import ProfileBinding
from episode_request_fixture import produced_request
from test_accounts import credential
from test_bobbi_torrent_adapter import Response
from test_cold_magnet_115 import HASH, RID, TOTAL, card, choose, cold, picker, scene
from test_playback_login import fake_qr
from test_public_torrent_115 import DIRECT, metainfo
from bobbi_torrent import entry
from bobbi_torrent.backend import BackendError


@pytest.mark.parametrize('case', [
    'ready', 'lost_retry', 'second_401', 'declined', 'back', 'wrong_user', 'lost_commit',
    'changed_profile', 'changed_source', 'new_request', 'changed_account', 'outage', 'missing',
])
def test_picker_rechecks_the_bound_torrent_once_after_an_attended_renewal(
        scene, picker, cold, tmp_path, monkeypatch, case):
    body, actual = metainfo()
    selected = card()
    selected.url, selected.guid, selected.infoHash, selected.indexer = DIRECT, DIRECT, '', 'Public'
    cold.ready.update(info_hash=actual)
    if case == 'missing':
        cold.jobs.clear()
    payload = produced_request(RID, '', 1, 2, selected.title, locator=DIRECT, action='play_url')
    payload.pop('action')
    url = 'plugin://plugin.video.bobbi.torrent/play_url?' + urlencode(payload)
    window = picker.window([])
    window.item_information = dict(mode='tv', ids=dict(tmdb_id=1), tv_data=dict(season=1, episode=2), title='Series')
    window._picker_account, window.prepared_session = scene.scope, scene.client
    window._ensure_playback_info = lambda *args, **kw: dict(
        scene.media, tv_data=window.item_information['tv_data'], url=url, info_hash='')
    root = NS(path=tmp_path, provider='115')
    fake_qr(monkeypatch, root)
    monkeypatch.setattr(cloud_ui, 'render_qr', lambda *_: None)
    if case == 'wrong_user':
        root.user = '456'
    def interrupt():
        if case == 'back':
            root.qr_window.cancelled = True
        if case == 'changed_profile':
            root.path = tmp_path / 'other'
        if case == 'changed_source':
            selected.url = DIRECT.replace('665', '666')
        if case == 'new_request':
            scene.select(request='c' * 32)
        if case == 'changed_account':
            scene.accounts.install(credential('456'), scene.scope)
    root.interrupt = interrupt
    reads, downloads, installs, methods, prompts, local, progress = [], [], [], [], [], [], []
    service = scene.service
    original = scene.client.call
    def prepare(method, intent):
        methods.append(method)
        assert intent['source_info_hash'] == actual and intent['release_bytes'] == TOTAL
        result = original(method, intent)
        if method == 'magnet_retry' and case == 'lost_retry':
            raise TimeoutError('unknown retry result')
        return result
    scene.client.call = prepare
    def send(action, data, **kwargs):
        if action == 'account_status':
            return scene.accounts.snapshot()
        if action == 'account_install':
            installs.append(True)
            result = scene.accounts.install(data['credentials'], data['expected'])
            if case == 'lost_commit':
                raise TimeoutError('unknown login result')
            return result
        assert action == 'standard_playback'
        return scene.player.dispatch(data)
    window._picker_transport = ProfileBinding(lambda _: root.path), None, send
    def tick(delay):
        cold.clock.now += delay
        action = service.magnet.take()
        if action:
            reads.append(action[1])
            if case == 'outage':
                result = dict(state='unavailable')
            elif len(reads) == 1 or case == 'second_401':
                result = dict(state='login_required')
            else:
                result = service.magnet.perform(action)
            service._complete('magnet', action, result)
        return False
    def fetch(session, address, **kwargs):
        downloads.append(address)
        reply = Response(body, 200)
        reply.raise_for_status = lambda: None
        return reply
    monkeypatch.setattr(requests.Session, 'get', fetch)
    def configure(**options):
        local.append(True)
        raise BackendError('LOCAL_FALLBACK', 'metadata_timeout')
    monkeypatch.setattr(entry, 'playback_config', configure)
    xbmc, gui = picker.module.xbmc, picker.module.xbmcgui
    xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.log = 1, 2, lambda *_: None
    xbmc.Monitor = lambda: NS(abortRequested=lambda: False, waitForAbort=tick)
    gui.DialogProgress = lambda: NS(create=lambda *_: progress.append('open'), update=lambda *_: None,
        iscanceled=lambda: False, close=lambda: progress.append('closed'))
    def prompt(*args):
        assert progress[-1] == 'closed'
        prompts.append(True)
        return case != 'declined'
    gui.Dialog = lambda: NS(yesno=prompt, ok=lambda *_: None, notification=lambda *a, **kw: None)
    picker.module.uuid4 = lambda: NS(hex=RID)
    def select():
        if not downloads:
            picker.module.queue_selected(window, selected, offline_115=True)
    opened = case in ('ready', 'lost_retry')
    retried = opened or case in ('second_401', 'missing')
    assert picker.module.manual_modal(window, select) is opened
    assert len(prompts) == int(case != 'outage')
    assert root.begins == int(case not in ('declined', 'outage'))
    assert len(installs) == int(retried or case == 'lost_commit')
    assert methods.count('manual_magnet') == 1 and methods.count('magnet_retry') == int(retried)
    assert set(methods) <= {'manual_magnet', 'magnet_status', 'magnet_retry'}
    assert reads[0] and not any(reads[1:]) and not cold.sent and not service.worker.followup
    assert downloads == [DIRECT] and len(local) == int(case in ('second_401', 'outage', 'missing'))
    assert len(picker.opened) == int(opened)
    if opened:
        assert picker.opened[0][-1][0] == 'http://127.0.0.1:19798/fixture/2'
    if case == 'new_request':
        assert scene.player.session.current.request_id == 'c' * 32
    if case != 'changed_account':
        assert scene.accounts.snapshot() == scene.scope


@pytest.mark.parametrize('case', ['stale', 'wrong_hash', 'repeated', 'expired', 'pending'])
def test_retry_ipc_cannot_start_another_write_or_replace_the_selection(scene, picker, cold, case):
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    service = scene.service
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    action = service.magnet.take()
    if case != 'pending':
        service._complete('magnet', action, dict(state='login_required'))
    if case == 'expired':
        cold.clock.now += 101
        service.magnet.take()
    if case == 'repeated':
        assert scene.client.call('magnet_retry', intent)['state'] == 'pending'
        action = service.magnet.take()
        assert action[1] is False
        service._complete('magnet', action, dict(state='login_required'))
    if case in ('stale', 'wrong_hash'):
        if case == 'stale':
            scene.player.session.retire('CANCELLED')
        else:
            intent['source_info_hash'] = 'a' * 40
        with pytest.raises(ValueError):
            scene.client.call('magnet_retry', intent)
    else:
        assert scene.client.call('magnet_retry', intent)['state'] == 'unavailable'
    assert not service.magnet.take() and not cold.sent
