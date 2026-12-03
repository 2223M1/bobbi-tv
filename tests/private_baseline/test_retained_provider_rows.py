from bobbi_core.source_list_session import SourceListSession
from bobbi_core.search_completion import SearchCompletion, provider_diagnostics
from lib.cinema.source_presentation import search_status
from test_source_incremental_ui import source


def test_deadline_keeps_accepted_keys_and_retry_only_counts_new_candidates():
    session = SourceListSession({}, list, limit=2, capacity=3)
    e = session.epoch
    first, second, third = map(source, ('one', 'two', 'three'))
    session.publish(e, 'jackett:1', [first, second], state='RUNNING')
    session.publish(e, 'jackett:1', [second], state='RUNNING', completion=SearchCompletion(1, succeeded=1))
    session.publish(e, 'animegarden:1', [second])
    session.publish(e, 'jackett:1', state='TIMEOUT', error='SEARCH_DEADLINE')
    providers = session.status()['providers']
    counts = {p['provider']: p['count'] for p in provider_diagnostics(providers)}
    assert counts == {'jackett': 2, 'animegarden': 1}
    assert providers['jackett:1']['completion']['succeeded'] == 1
    assert search_status(providers, True)[2] == 'BT 检索查询超时，已收到 2 个候选'
    assert len(session.snapshot()['entries']) == 2
    assert not session.publish(e, 'jackett:1', [third])
    assert session.retry_providers(['jackett:1'])
    assert session.status()['providers']['jackett:1']['count'] == 2
    assert session.publish(e, 'jackett:1', [second, third])
    assert session.status()['providers']['jackett:1']['count'] == 3


def test_rejected_batch_and_other_providers_do_not_inflate_retained_count():
    session = SourceListSession({}, list, limit=1, capacity=2)
    e = session.epoch
    session.publish(e, 'jackett:1', [source('one')], state='RUNNING')
    session.publish(e, 'jackett:1', [source('two'), source('three')])
    session.publish(e, 'sharelib:1', state='FAILED')
    rows = session.status()['providers']
    assert rows['jackett:1']['error'] == 'CANDIDATE_CAPACITY_EXCEEDED'
    assert rows['jackett:1']['count'] == 1 and rows['sharelib:1']['count'] == 0
    assert len(session.snapshot()['entries']) == 1
    assert search_status({'sharelib:1': rows['sharelib:1']}, True)[2] == '共享目录查询失败'
