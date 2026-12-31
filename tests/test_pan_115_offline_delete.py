"""Offline-task deletion via a simulated 115 HTTPS transport only."""
from io import BytesIO
import json
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from bobbi_platform import cloud_hub, pan_115, pan_ui, paths, runtime
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_http import OFFLINE_115, Session
from bobbi_platform.pan_request_policy import Operation
from test_accounts import credential
from test_pan_115_personal import drive


TASK = dict(name='[A] Movie', info_hash='A' * 40, status=2, add_time=1771111234, size=54321,
            file_id='59', wp_path_id='12', delete_file_id='67', pick_code='secret')
DELETE = 'pan_delete_offline_task'


@pytest.fixture
def offline(drive):
    state = SimpleNamespace(tasks=[TASK.copy()], calls=[], response=dict(state=True, errcode=0),
                            status=200, before=lambda: None)

    def transport(request, timeout):
        assert request.full_url.split('?')[0] == OFFLINE_115
        state.calls.append(request.get_method())
        if request.get_method() == 'GET':
            page = int(parse_qs(urlsplit(request.full_url).query)['page'][0])
            value = dict(state=True, count=len(state.tasks), page=page, page_size=30,
                         tasks=state.tasks[(page - 1) * 30:page * 30])
            value.update(getattr(state, 'list_fields', {}))
            status = 200
        else:
            assert request.full_url == OFFLINE_115
            assert request.get_header('Content-type') == 'application/x-www-form-urlencoded'
            state.form = parse_qs(request.data.decode('ascii'))
            if isinstance(state.response, Exception):
                raise state.response
            value, status = state.response, state.status
        state.before()
        response = BytesIO(json.dumps(value).encode('utf-8'))
        response.status, response.headers = status, {}
        return response

    def client(provider, saved):
        session = Session(provider, saved, opener=SimpleNamespace(open=transport))
        state.session = session
        return pan_115.Client(saved, session=session)
    drive.pans.client_factory = client

    def read(page=1):
        return drive.pans.dispatch('pan_offline_tasks',
                                   dict(expected=drive.expected, page=page, operation_id=uuid4().hex))['items']
    state.read = read
    state.body = lambda: dict(expected=drive.expected, ticket=read()[0]['delete_ticket'], delete_files=True)
    return state


@pytest.mark.parametrize('files', [False, True])
def test_delete_by_single_revalidated_hash_even_after_insert(drive, offline, files):
    item, = offline.read()
    assert item['name'] == '［A］ Movie'
    assert not any(key in str(item) for key in ('secret', 'revision', 'delete_file_id', 'A' * 40))
    body = dict(expected=drive.expected, ticket=item['delete_ticket'], delete_files=files)
    offline.tasks.insert(0, dict(TASK, info_hash='b' * 40))
    assert drive.pans.dispatch(DELETE, body) == {'accepted': True}
    assert offline.form == {'ac': ['task_del'], 'hash[0]': ['A' * 40], 'flag': [str(int(files))]}
    with pytest.raises(PanError):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET', 'GET', 'POST']


@pytest.mark.parametrize('change', [
    dict(add_time=1771111288), dict(name='Another movie'), dict(status=1), dict(wp_path_id='444'),
    dict(file_id='17'), dict(delete_file_id='23'), dict(info_hash='b' * 40), 'gone', 'duplicate'])
def test_stale_ambiguous_or_readded_task_has_no_write(drive, offline, change):
    body = offline.body()
    if change == 'gone':
        offline.tasks.clear()
    elif change == 'duplicate':
        offline.tasks.append(dict(TASK, info_hash='a' * 40))
    else:
        offline.tasks[0].update(change)
    with pytest.raises(PanError, match='PAN_FILE_CHANGED'):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET', 'GET']


def test_malformed_or_duplicate_tasks_can_only_be_viewed(offline):
    offline.tasks = [TASK, dict(TASK, info_hash='a' * 40), dict(TASK, info_hash='b' * 40, name='magnet:secret'),
                     dict(TASK, info_hash='c' * 40, add_time=None), dict(TASK, info_hash='d' * 39)]
    assert all('delete_ticket' not in task for task in offline.read())


def test_changed_session_during_recheck_does_not_authorize_a_write(offline, drive):
    body = offline.body()
    offline.before = lambda: offline.session.jar.clear()
    with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET', 'GET']


def test_expired_selection_cannot_be_revived(offline, drive, monkeypatch):
    body = offline.body()
    now = drive.pans.clock()
    monkeypatch.setattr(drive.pans, 'clock', lambda: now + 241)
    with pytest.raises(PanError, match='PAN_SELECTION_CANCELLED'):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET']


@pytest.mark.parametrize('when', ['before', 'recheck', 'after'])
def test_account_change_and_return_cannot_restore_a_selection(drive, offline, when):
    body = offline.body()
    def switch():
        drive.legacy.install(credential('456'), drive.legacy.snapshot())
        drive.legacy.install(credential(), drive.legacy.snapshot())
    if when == 'before':
        switch()
    else:
        offline.before = lambda: switch() if offline.calls[-1] == ('GET' if when == 'recheck' else 'POST') else None
    with pytest.raises(PanError):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls.count('POST') == int(when == 'after')


@pytest.mark.parametrize('response, status', [
    (dict(state=False), 200), (dict(state=1), 200), (dict(state=True, errcode=7), 200),
    (dict(state=True, real_state=False), 200), (dict(state=True, real_state=0), 200),
    ({}, 200), (OSError('timeout'), 200),
    (dict(state=True), 429), (dict(state=True), 401)])
def test_unconfirmed_write_is_never_replayed_or_reported_as_accepted(drive, offline, response, status):
    body = offline.body()
    offline.response, offline.status = response, status
    for _ in range(2):
        with pytest.raises(PanError):
            drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET', 'GET', 'POST']


@pytest.mark.parametrize('extra', [dict(delete_files=1), dict(delete_files='false'), dict(file_id='12'),
                                   dict(ticket='a' * 32), dict(info_hash='a' * 40)])
def test_host_rejects_forged_or_ambiguous_inputs_before_transport(drive, offline, extra):
    with pytest.raises(PanError):
        drive.pans.dispatch(DELETE, dict(offline.body(), **extra))
    assert offline.calls == ['GET']


@pytest.mark.parametrize('change', [{'hash[1]': 'b' * 40}, {'hash[0]': 'c' * 39}, {'ac': 'task_clear'},
                                    {'flag': True}, {'flag': 2}, {'file_id': '12'}])
def test_session_rejects_batch_other_actions_and_additional_fields(drive, change):
    session = Session('115', credential(), opener=SimpleNamespace(open=lambda *_a, **_k: pytest.fail('network')))
    session.operation = Operation(drive.expected, uuid4().hex, 'offline_delete')
    with pytest.raises(PanError, match='PAN_REQUEST_INVALID'):
        session.request(OFFLINE_115, form=dict({'ac': 'task_del', 'hash[0]': 'a' * 40, 'flag': 1}, **change))


@pytest.mark.parametrize('mode,confirm', [(2, False), (3, False), (2, True), (3, True)])
def test_hub_task_menu_separate_confirmation_and_refresh(drive, offline, monkeypatch, tmp_path, mode, confirm):
    picks = iter([6, 0, mode, -1, -1])
    messages, prompts, menus = [], [], []
    def select(title, rows, *args, **kwargs):
        menus.append(rows)
        return next(picks)
    def send(action, body, timeout):
        return drive.pans.dispatch(action, body)
    dialog = SimpleNamespace(select=select, ok=lambda *args: messages.append(args),
                             yesno=lambda *args, **kwargs: (prompts.append((args, kwargs)), confirm)[1])
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: dialog))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: SimpleNamespace(abortRequested=lambda: False)))
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: SimpleNamespace(require_current=lambda: None,
                        root=lambda: tmp_path, is_current=lambda: True))
    monkeypatch.setattr(runtime, 'bind_call', lambda _: send)
    monkeypatch.setattr(cloud_hub, 'status', lambda: dict(authenticated=True, preparation={'state': 'NOT_CONFIGURED'}))
    monkeypatch.setattr(cloud_hub.cd2_mounts, 'discover', lambda: ())
    monkeypatch.setattr(pan_ui, 'call', send)
    assert cloud_hub.show_outcome(dialog) == cloud_hub.CANCELLED
    assert menus[0][6] == '115 离线任务'
    assert menus[2] == ['打开保存目录', '查看任务信息', '仅删除任务', '删除任务及文件']
    (title, prompt), buttons = prompts[0]
    assert buttons == dict(nolabel='取消', yeslabel=menus[2][mode]) and title == menus[2][mode]
    assert '［A］ Movie' in prompt and ('保留' if mode == 2 else '全部文件') in prompt
    if confirm:
        assert offline.calls == ['GET', 'GET', 'POST', 'GET']
        assert offline.form['flag'] == ['0' if mode == 2 else '1']
        assert '已提交删除请求' in messages[0][1] and '已删除' not in messages[0][1]
    else:
        assert not messages and offline.calls == ['GET', 'GET']


def test_cross_page_ambiguity_never_posts(drive, offline):
    offline.tasks.extend(dict(TASK, info_hash=('%040x' % i)) for i in range(29))
    offline.tasks.append(dict(TASK, info_hash='a'*40, add_time=1771113333))
    body = offline.body()
    with pytest.raises(PanError, match='PAN_FILE_CHANGED'):
        drive.pans.dispatch(DELETE, body)
    assert offline.calls == ['GET','GET','GET']


def test_confirmed_deletion_notifies_same_account_owner_without_returning_hash(drive, offline):
    removed = []
    drive.pans.offline_removed = lambda *args: removed.append(args)
    assert drive.pans.dispatch(DELETE, offline.body()) == {'accepted': True}
    assert removed == [(drive.expected, 'a'*40, True)]


def test_real_list_with_false_real_state_and_explicit_actions(drive, offline):
    offline.list_fields = dict(real_state=False, errcode=0)
    offline.tasks[0]['available_actions'] = ['copy', 'delete', 'view']
    body = offline.body()
    offline.tasks[0]['available_actions'] = ['copy', 'view']
    with pytest.raises(PanError, match='PAN_FILE_CHANGED'):
        drive.pans.dispatch(DELETE, body)
    assert 'delete_ticket' not in offline.read()[0]
    assert 'POST' not in offline.calls
