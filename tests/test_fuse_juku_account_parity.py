from types import SimpleNamespace
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_platform import cloud115, cloud_ui, pan_115
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_http import OFFLINE_115, Session
from test_accounts import credential
from test_pan_115_personal import drive


@pytest.mark.parametrize('client', ('alipaymini', 'wechatmini', '115android', '115ios', '115ipad', 'tv', 'web'))
def test_each_login_can_open_share_catalog_and_private_drive(client):
    from bobbi_catalog.api import Client as ShareClient
    replies = iter([{'state': 1, 'data': dict(sign='s', uid='u', time=1, qrcode='https://115.com/qr')},
                    {'state': 1, 'data': {'status': 2}}, {'state': 1, 'data': {'cookie': credential()['cookies']}}])
    calls = []
    def transport(url, **kwargs):
        calls.append((url, kwargs))
        return next(replies)
    flow = cloud115.Login(transport, app=client)
    flow.begin()
    status, value = flow.poll()
    assert status == 'confirmed' and value['app'] == client
    assert calls[-1] == ('https://qrcodeapi.115.com/app/1.0/' + client + '/1.0/login/qrcode/', {'values': {'account': 'u'}})
    assert ShareClient(session=value).cookie and pan_115.Client(value).subject == '123'


def test_client_picker_restores_focus_and_cancel_does_not_change_preference(tmp_path):
    calls, answers = [], iter((5, -1))
    def select(title, names, preselect):
        calls.append((len(names), preselect))
        return next(answers)
    dialog = SimpleNamespace(select=select)
    assert cloud_ui.choose_client(dialog, tmp_path)[0] == 'alipaymini'
    assert calls == []
    assert cloud_ui.choose_client(dialog, tmp_path, choose=True)[0] == 'tv'
    assert cloud_ui.choose_client(dialog, tmp_path)[0] == 'tv'
    assert cloud_ui.choose_client(dialog, tmp_path, choose=True) is None
    assert calls == [(7, 0), (7, 5)] and (tmp_path/'115-login-client.txt').read_text() == 'tv'
    with pytest.raises(cloud115.CloudError, match='INVALID_CLIENT'):
        cloud115.Login(app='os_linux')


def test_offline_page_projection_and_account_change(drive, monkeypatch):
    q = dict(expected=drive.expected, operation_id=uuid4().hex, page=2)
    def read(url, query):
        assert url == OFFLINE_115 and query == {'ac': 'task_lists', 'page': 2, 'page_size': 30}
        return dict(state=True, count=32, total=1500, page=2, page_size=30, tasks=[
            dict(name='[B]片名', status=2, display_percent=100, url='private'),
            dict(name='magnet:private', status=0, display_percent=12.75, pick_code='private')])
    monkeypatch.setattr(drive.wire, 'request', read)
    assert drive.pans.dispatch('pan_offline_tasks', q) == dict(count=32, has_more=False,
        items=[dict(name='［B］片名', status=2, percent=100), dict(name='', status=0, percent=12)])
    def switch(*args, **kwargs):
        ans = read(*args, **kwargs)
        drive.legacy.logout(drive.legacy.snapshot())
        return ans
    monkeypatch.setattr(drive.wire, 'request', switch)
    with pytest.raises(PanError):
        drive.pans.dispatch('pan_offline_tasks', dict(q, operation_id=uuid4().hex))


@pytest.mark.parametrize('bad', [dict(ac='delete', page=1, page_size=30), dict(ac='task_lists', page=True, page_size=30),
    dict(ac='task_lists', page=1, page_size=30, file_id='unsafe'), dict(ac='task_lists', page=1, page_size=300)])
def test_offline_route_rejects_other_actions_before_transport(bad):
    with pytest.raises(PanError, match='PAN_REQUEST_INVALID'):
        Session('115', credential()).request(OFFLINE_115, query=bad)


def test_only_completed_tasks_with_real_directory_ids_can_open_a_folder(drive, monkeypatch):
    rows = [(2, '0'), (2, 432), (2, True), (2, 2**63), (2, '0001'), (0, 432), (2, None)]
    def read(*_, **__):
        return dict(state=True, count=len(rows), page=1, page_size=30, tasks=[
            dict(name='A', status=s, wp_path_id=p, file_id='18', info_hash='a'*40) for s,p in rows])
    monkeypatch.setattr(drive.wire, 'request', read)
    result = drive.pans.dispatch('pan_offline_tasks', dict(expected=drive.expected, operation_id=uuid4().hex, page=1))
    assert [t.get('destination') for t in result['items']] == ['0', '432', None, None, None, None, None]
    assert len(result['items'][0]['key']) == 64 and 'a'*40 not in str(result)


def test_task_folder_return_survives_insert_and_cancel_keeps_account(drive, monkeypatch, tmp_path):
    from bobbi_platform import pan_ui, paths, runtime
    binding = SimpleNamespace(require_current=lambda: None, is_current=lambda: True, root=lambda: tmp_path)
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: binding)
    monkeypatch.setattr(runtime, 'bind_call', lambda _: pan_ui.call)
    rows = [dict(name='Other',status=0,percent=25),dict(name='Movie',status=2,percent=100,destination='93')]
    calls = []
    def read(body, title, monitor, action, *, send):
        assert send is pan_ui.call
        assert action == 'pan_offline_tasks' and body == dict(expected=drive.expected, page=1)
        return dict(items=rows[:],has_more=False)
    def folder(row, dialog):
        calls.append((row['account'],row['entry_parent']))
        rows.insert(0,dict(name='New',status=0,percent=1))
    def choose(title, options, **kw):
        if 'preselect' not in kw:
            return 0
        if not calls:
            return 1
        assert kw['preselect'] == 2 and 'Movie' in options[2]
        return -1
    monkeypatch.setattr(pan_ui,'_read_directory',read)
    monkeypatch.setattr(pan_ui,'browse',folder)
    pan_ui.offline_tasks(dict(provider='115',account=drive.expected),SimpleNamespace(select=choose),
                         SimpleNamespace(abortRequested=lambda:False))
    assert calls == [(drive.expected,'93')]
