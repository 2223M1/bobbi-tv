"""An explicit task-list 401 may refresh this account and retry only the read."""
from io import BytesIO
import json
import sys
from types import SimpleNamespace as NS
from urllib.error import HTTPError

import pytest

from bobbi_platform import account_dialog, cloud_ui, pan_115, pan_ui, runtime
from bobbi_platform.pan_accounts import PanError, PUBLIC_ERRORS
from bobbi_platform.pan_http import OFFLINE_115, Session
from bobbi_platform.paths import ProfileBinding
from test_accounts import credential
from test_pan_115_personal import drive
from test_playback_login import fake_qr


class Reply(BytesIO):
    def __init__(self, status, **body):
        super().__init__(json.dumps(body).encode())
        self.status, self.headers = status, {}


@pytest.mark.parametrize('status,route,renewable', [
    (401, OFFLINE_115, True), (403, OFFLINE_115, False),
    (500, OFFLINE_115, False), (401, pan_115.WEB + '/files', False),
])
@pytest.mark.parametrize('raised', [True, False])
def test_only_http_401_on_task_list_crosses_ipc_as_renewable(status, route, renewable, raised):
    def reject(request, timeout):
        if raised:
            raise HTTPError(request.full_url, status, 'private', {}, BytesIO())
        return Reply(status)

    client = Session('115', credential(), opener=NS(open=reject))
    with pytest.raises(PanError) as caught:
        client.request(route, query=dict(ac='task_lists', page=1, page_size=30))
    assert str(caught.value) in PUBLIC_ERRORS
    assert (str(caught.value) == 'PAN_115_OFFLINE_UNAUTHORIZED') is renewable
    if status == 403:
        assert str(caught.value) == 'PAN_HTTP_REJECTED'


@pytest.mark.parametrize('case', [
    'success', 'again', 'forbidden', 'api_rejected', 'decline', 'back', 'wrong_user',
    'profile_changed', 'lost_commit', 'account_changed', 'lost_readback', 'back_during_commit',
])
def test_renewal_stays_on_same_account_with_one_new_read(drive, monkeypatch, tmp_path, case):
    state = NS(provider='115', root=tmp_path)
    fake_qr(monkeypatch, state)
    if case == 'wrong_user':
        state.user = '456'
    monkeypatch.setattr(cloud_ui, 'render_qr', lambda *_: None)
    monkeypatch.setitem(sys.modules, 'xbmc', NS())
    monkeypatch.setitem(sys.modules, 'xbmcgui', NS())
    monitor = NS(abortRequested=lambda: False, waitForAbort=lambda _: False)
    binding = ProfileBinding(lambda _: state.root)
    account = drive.legacy
    old = account.install(credential(seid='expired'), account.snapshot())
    reads, writes, statuses, prompts, messages, shown, cookies = [], [], [], [], [], [], []

    def interrupt():
        if case == 'back':
            state.qr_window.cancelled = True
        if case == 'profile_changed':
            state.root = tmp_path / 'other'
        if case == 'account_changed':
            account.install(credential('456'), old)

    state.interrupt = interrupt

    def factory(provider, saved):
        def read(request, timeout):
            assert request.get_method() == 'GET' and request.full_url.startswith(OFFLINE_115 + '?ac=task_lists&')
            cookies.append(saved['cookies']['SEID'])
            if case == 'api_rejected':
                return Reply(200, state=False, error='401')
            if len(cookies) == 1 or case == 'again':
                raise HTTPError(request.full_url, 403 if case == 'forbidden' else 401, 'private', {}, BytesIO())
            return Reply(200, state=True, count=1, page=1, page_size=30, tasks=[dict(name='Movie', status=2)])
        return pan_115.Client(saved, Session(provider, saved, opener=NS(open=read)))

    drive.pans.client_factory = factory

    def send(action, body, **options):
        if action == 'pan_offline_tasks':
            reads.append(body)
            return drive.pans.dispatch(action, body)
        if action == 'account_status':
            statuses.append(True)
            if case == 'lost_readback' and writes:
                raise OSError('private')
            return account.snapshot()
        assert action == 'account_install' and body['expected'] == old
        writes.append(action)
        receipt = account.install(body['credentials'], body['expected'])
        if case == 'lost_commit':
            raise TimeoutError('private')
        if case == 'back_during_commit':
            state.qr_window.cancelled = True
        return receipt

    def bind(path):
        assert path == tmp_path / 'runtime.json'
        return send

    monkeypatch.setattr(runtime, 'bind_call', bind)
    dialog = NS(yesno=lambda *args: prompts.append(args) or case != 'decline',
                ok=lambda *args: messages.append(args),
                select=lambda title, items, **options: shown.append(items) or -1)
    pan_ui.offline_tasks(dict(provider='115', account=drive.expected),
                         account_dialog.profile_dialog(dialog, binding), monitor)

    renewed = case in ('success', 'again')
    assert len(reads) == len(cookies) == 1 + renewed
    assert len({r['operation_id'] for r in reads}) == len(reads)
    assert all(r['expected'] == drive.expected and r['page'] == 1 for r in reads)
    assert cookies == ['expired'] + (['fixture-seid'] if renewed else [])
    assert len(prompts) == (case not in ('forbidden', 'api_rejected'))
    assert state.begins == (bool(prompts) and case != 'decline')
    assert bool(shown) == (case == 'success')
    assert len(writes) == (renewed or case in ('lost_commit', 'lost_readback', 'back_during_commit'))
    if renewed:
        assert len(statuses) == 3
    if case != 'account_changed':
        assert account.snapshot() == old
    else:
        assert account.snapshot()['account_id'] != old['account_id']
    assert 'private' not in str(messages)
    assert not list(tmp_path.glob('bobbi-offline-qr-*'))
