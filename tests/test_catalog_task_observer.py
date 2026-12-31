"""Native visible task observation never changes executor ownership or retries writes."""
from copy import deepcopy
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import catalog_ui, cloud_hub, i18n


@pytest.fixture
def observer(monkeypatch):
    state = SimpleNamespace(now=0., calls=[], messages=[], closed=False, canceled=False,
                            cancel_at=None, responses=[], account_reads=0,
                            expected={'account_id': '115:'+'a'*64, 'epoch': 1, 'authenticated': True})
    progress = SimpleNamespace(create=lambda *args:state.messages.append(args),
        update=lambda percent,message:state.messages.append((percent,message)),
        close=lambda:setattr(state,'closed',True),
        iscanceled=lambda:state.canceled or state.cancel_at is not None and state.now>=state.cancel_at)
    def wait(seconds):
        state.now += seconds
        return False
    monitor = SimpleNamespace(abortRequested=lambda:False,waitForAbort=wait)
    monkeypatch.setitem(sys.modules,'xbmc',SimpleNamespace(Monitor=lambda:monitor))
    monkeypatch.setitem(sys.modules,'xbmcgui',SimpleNamespace(DialogProgress=lambda:progress))
    monkeypatch.setattr(catalog_ui,'time',SimpleNamespace(monotonic=lambda:state.now))
    def call(action,body,timeout):
        assert timeout == 2
        state.calls.append((state.now,action,deepcopy(body)))
        if action=='account_status':
            state.account_reads+=1
            return deepcopy(state.expected)
        result=state.responses.pop(0) if state.responses else OSError('offline')
        if isinstance(result,Exception):
            raise result
        return result
    monkeypatch.setattr(catalog_ui,'call',call)
    return state


def job(state='running',cancel=False):
    return {'items':[{'state':state,'kind':'scan','stage':'directory_scan','task_id':'b'*32,
                      'counts':{'scanned':7,'discovered':2},'cancel_requested':cancel}], 'next_offset':None}


def test_native_observer_shows_requested_then_confirmed_cancel_without_inventing_percent(observer):
    observer.responses=[job(cancel=True),job('canceled')]
    catalog_ui._watch_jobs({'provider':'quark'},offset=5)
    assert [(round(t),action) for t,action,_ in observer.calls]==[(0,'catalog_jobs'),(5,'catalog_jobs')]
    assert '正在取消' in observer.messages[1][1] and '已取消' in observer.messages[2][1]
    assert '已扫描 7 / 已发现 2' in observer.messages[1][1]
    assert all('%' not in str(message) for message in observer.messages)
    assert observer.closed and not any(action=='catalog_cancel' for _,action,_ in observer.calls)


@pytest.mark.parametrize('locale', ['zh_cn', 'en_gb'])
@pytest.mark.parametrize('reason,state,zh,en', [
    ('SCAN_IDLE_PAUSED', 'interrupted', '空闲时自动续扫', 'Resumes when idle'),
    ('SCAN_RESUMED_PARTIAL', 'interrupted', '已分批核对', 'Checked in batches'),
    ('ACCOUNT_REVOKED', 'interrupted', '核对账号', 'Check account'),
    ('CATALOG_AUTHORITY_CHANGED', 'failed', '核对账号', 'Check account'),
], ids=['idle', 'resumed', 'revoked', 'changed'])
def test_scan_guidance_matches_source_job_and_live_view(observer, monkeypatch, locale, reason, state, zh, en):
    monkeypatch.setattr(i18n, 'current_locale', lambda: locale)
    label = en if locale == 'en_gb' else zh
    snapshot = job(state)
    snapshot['items'][0]['result_summary'] = reason
    expected = dict(observer.expected, provider='115')
    observation = dict(latest_state=state, scan_hint=reason, coverage='partial', recheck_required=True)
    card = catalog_ui.source_status(dict(observation=observation))
    menus, messages, choices = [], [], iter([0, -1])
    dialog = SimpleNamespace(select=lambda title, rows: menus.append(rows) or next(choices),
                             ok=lambda title, message: messages.append(message))
    context = SimpleNamespace(require_current=lambda: None), lambda *a, **kw: snapshot
    catalog_ui._jobs(dialog, expected, context)
    observer.responses = [snapshot]
    catalog_ui._watch_jobs(expected)
    for line in (card, menus[0][0], messages[0], observer.messages[1][1]):
        assert label in line and reason not in line
        if reason in ('SCAN_IDLE_PAUSED', 'SCAN_RESUMED_PARTIAL'):
            assert all(word not in line for word in ('已中断', '重新扫描', 'Interrupted', 'Rescan'))
        if reason != 'SCAN_IDLE_PAUSED':
            assert '自动' not in line and 'when idle' not in line
    offline = catalog_ui.source_status(dict(observation=dict(observation, availability='source_unavailable')))
    assert offline.startswith(('来源离线', 'Source offline')) and label not in offline
    assert 'rescan' not in offline.lower() and '重扫' not in offline


def test_two_line_tv_picker_keeps_the_action_and_total_visible(observer, monkeypatch):
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'zh_cn')
    rows = [
        dict(name='电影', observation=dict(latest_state='completed', indexed_count=21)),
        dict(name='115 · 云下载', observation=dict(latest_state='interrupted', coverage='partial',
             scan_hint='SCAN_IDLE_PAUSED', recheck_required=True, indexed_count=803)),
    ]
    menus = []
    context = SimpleNamespace(require_current=lambda: None), lambda op: dict(items=rows)
    dialog = SimpleNamespace(select=lambda title, labels: menus.append((title, labels)) or -1)
    catalog_ui.manage_sources(dict(observer.expected, provider='115'), dialog, context)
    title, labels = menus[0]
    assert len(title) <= 15
    assert labels == ['电影\n扫描完成 · 已收录 21', '115 · 云下载\n已暂停，空闲时自动续扫 · 已收录 803']


def test_english_picker_keeps_six_digit_totals_on_the_status_line(monkeypatch):
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    for state, reason, label in [('cancel_requested', '', 'Cancel requested'),
                                 ('interrupted', 'ACCOUNT_REVOKED', 'Check account access')]:
        row = dict(observation=dict(latest_state=state, indexed_count=123456, scan_hint=reason))
        assert catalog_ui.source_status(row, compact=True) == label + ' · 123456 indexed'


def test_return_closes_only_observer_not_background_task(observer):
    observer.responses=[job()];observer.cancel_at=1
    catalog_ui._watch_jobs({'provider':'quark'})
    assert len(observer.calls)==1 and observer.closed and observer.now<2


def test_failure_backoff_and_total_deadline_are_finite(observer):
    observer.responses=[job()]
    catalog_ui._watch_jobs({'provider':'quark'})
    times=[round(t) for t,_,_ in observer.calls]
    assert times==[0,5,15,35,65,95]
    assert observer.now<=120.001 and observer.closed
    assert all(action=='catalog_jobs' for _,action,_ in observer.calls)


def test_account_generation_failure_stops_old_summary_immediately(observer):
    observer.responses=[job(),ValueError('CATALOG_ACCOUNT_MISMATCH')]
    catalog_ui._watch_jobs({'provider':'quark'})
    assert len(observer.calls)==2 and observer.now<6
    assert '账号或服务已变化' in observer.messages[-1][1] and observer.closed


def test_preparation_observer_uses_current_115_scope_and_keeps_uncertain_as_uncertain(observer):
    observer.responses=[{'items':[{'state':'uncertain','stage':'uncertain','counts':{},'cancel_requested':False}], 'next_offset':None}]
    dialog=SimpleNamespace(ok=lambda *args:pytest.fail('valid current account must display tasks'))
    catalog_ui.watch_preparation(dialog=dialog)
    calls=[(action,body) for _,action,body in observer.calls]
    assert calls==[('account_status',{}),('account_status',{}),
                  ('jobs',dict(expected=observer.expected,kind='preparation',offset=0,limit=5))]
    assert '待确认' in observer.messages[-1][1]
    assert 'uncertain' not in observer.messages[-1][1] and '已完成' not in observer.messages[-1][1]
    assert observer.closed


def test_preparation_explicit_stale_scope_cannot_query_new_account(observer):
    messages=[]
    catalog_ui.watch_preparation(dict(observer.expected,epoch=0),dialog=SimpleNamespace(ok=lambda *args:messages.append(args)))
    assert [action for _,action,_ in observer.calls]==['account_status']
    assert messages[0][0]=='准备任务暂不可读'


def test_preparation_scope_rechecked_before_every_snapshot(observer,monkeypatch):
    old=deepcopy(observer.expected);calls=[]
    def call(action,body,timeout):
        calls.append((action,deepcopy(body)))
        if action=='account_status':
            return dict(old,epoch=2) if len(calls)>3 else old
        return {'items':[{'state':'running','stage':'downloading','counts':{},'cancel_requested':False}], 'next_offset':None}
    monkeypatch.setattr(catalog_ui,'call',call)
    catalog_ui.watch_preparation(dialog=SimpleNamespace(ok=lambda *args:None))
    assert [action for action,_ in calls].count('jobs')==1
    assert '账号或服务已变化' in observer.messages[-1][1] and observer.closed


def test_cloud_detailed_menu_has_live_preparation_entry_and_preserves_existing_indexes(observer,monkeypatch,tmp_path):
    monkeypatch.setitem(sys.modules,'xbmcvfs',SimpleNamespace(translatePath=lambda _:str(tmp_path)))
    selected=[7,-1];seen=[];menus=[]
    monkeypatch.setattr(cloud_hub,'status',lambda:dict(authenticated=True,preparation={'state':'NOT_CONFIGURED'}))
    monkeypatch.setattr(cloud_hub.cd2_mounts,'discover',lambda:())
    monkeypatch.setattr(catalog_ui,'watch_preparation',lambda **kw:seen.append(kw))
    preselected=[]
    def choose(title, labels, autoclose=0, preselect=-1):
        menus.append(labels)
        preselected.append(preselect)
        return selected.pop(0)
    dialog=SimpleNamespace(select=choose)
    cloud_hub.details(dialog)
    assert len(seen)==1 and seen[0]['dialog'].binding.is_current()
    assert seen[0]['dialog']._dialog is dialog
    assert menus[0][6]=='原生多网盘 · 接入与验证'
    assert menus[0][7]=='115 准备任务 · 只读实时状态'
    assert preselected==[-1,7]
