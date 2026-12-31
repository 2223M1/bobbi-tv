"""A late domain/projection rejection cannot commit half a review command."""
from uuid import uuid4

import pytest

from bobbi_core import catalog_query, catalog_segments, catalog_supplements
from test_media_library_index import index, scope, ref, insert, command
from test_catalog_segments import segment_command


@pytest.mark.parametrize('stage', ['supplement', 'segments', 'projection', 'revision'])
def test_late_rejection_rolls_back_domains_but_keeps_failed_receipt_and_next_item(index, monkeypatch, stage):
    first, second = ref(1), ref(2)
    insert(index, [first, second])
    before = index.item(scope(), first['id'])
    generation = index.db.execute('SELECT revision FROM catalog_meta').fetchone()[0]
    calls = []
    target, name = {
        'supplement': (catalog_supplements, 'write'),
        'segments': (catalog_segments, 'write'),
        'projection': (catalog_query, 'project'),
        'revision': (index, '_changed'),
    }[stage]
    real = getattr(target, name)

    def reject_after_write(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(True)
        if len(calls) == 1:
            raise ValueError('LATE_DOMAIN_REJECTION')
        return result

    monkeypatch.setattr(target, name, reject_after_write)
    request = uuid4().hex
    commands = [segment_command(index, first), command(second)]
    result = index.apply(scope(), request, commands)
    assert result['items'][0]['status'] == 'failed'
    assert result['items'][1]['status'] == 'applied'
    assert index.item(scope(), first['id']) == before
    assert index.item(scope(), second['id'])['revision'] == 1
    for table in ('review_changes', 'supplement_changes', 'file_supplements', 'segment_changes', 'file_segments'):
        assert index.db.execute('SELECT COUNT(*) FROM ' + table + ' WHERE file=?', (first['id'],)).fetchone()[0] == 0
    assert index.db.execute('SELECT revision FROM catalog_meta').fetchone()[0] == generation + 1
    after = index.db.total_changes
    assert index.receipt(scope(), request)['items'] == [dict(index=n, **value) for n, value in enumerate(result['items'])]
    assert index.db.total_changes == after
    assert index.apply(scope(), request, commands) == result
    assert len(calls) == 2, 'A receipt lookup or replay may not retry a failed domain write'


def test_unexpected_projection_io_failure_rolls_back_item_and_keeps_request_unknown(index, monkeypatch):
    file = ref(); insert(index, [file])
    before = index.item(scope(), file['id'])
    real = catalog_query.project

    def fail(*args, **kwargs):
        real(*args, **kwargs)
        raise OSError('projection IO fixture')

    monkeypatch.setattr(catalog_query, 'project', fail)
    request = uuid4().hex
    with pytest.raises(OSError):
        index.apply(scope(), request, [segment_command(index, file)])
    assert index.item(scope(), file['id']) == before
    assert index.db.execute('SELECT COUNT(*) FROM review_receipts WHERE request=?', (request,)).fetchone()[0] == 0
    assert index.db.execute('SELECT COUNT(*) FROM review_requests WHERE request=?', (request,)).fetchone()[0] == 1


@pytest.mark.parametrize('fault', ['domain','storage','scope','order','none'])
def test_all_pages_roll_back_together_and_receipts_are_single_use(index, monkeypatch, fault):
    files = [ref(i) for i in range(1, 13)]
    insert(index,files)
    rows = [command(f) for f in files]
    request=uuid4().hex
    before = index.scope_revision(scope())
    info = dict(total=12)
    for offset in (0,5):
        assert index.apply(scope(), request, rows[offset:offset+5], offset=offset, **info) == dict(staged=offset+5)
        assert not index.receipt(scope(), request)['items']
        assert all(index.item(scope(),f['id'])['revision']==0 for f in files)
    if fault in ('scope','order'):
        with pytest.raises(ValueError, match='CATALOG_BATCH_CHANGED'):
            index.apply(scope('b') if fault=='scope' else scope(), request, rows[10:],
                        offset=9 if fault=='order' else 10, **info)
    elif fault in ('domain','storage'):
        project=catalog_query.project
        def reject(db, file_id):
            project(db, file_id)
            if file_id==files[-1]['id']:
                if fault=='domain':
                    raise ValueError('late rejection')
                raise OSError('disk full')
        monkeypatch.setattr(catalog_query,'project',reject)
        if fault=='storage':
            with pytest.raises(OSError):
                index.apply(scope(), request, rows[10:], offset=10, **info)
            assert not index.receipt(scope(), request)['items']
        else:
            result=index.apply(scope(), request, rows[10:], offset=10, **info)
            assert all(r['status']=='failed' for r in result['items'])
            assert len(index.receipt(scope(),request)['items'])==12
    else:
        result=index.apply(scope(), request, rows[10:], offset=10, **info)
        assert len(result['items'])==12 and all(r['status']=='applied' for r in result['items'])
        for offset in (0,5,10):
            replay=index.apply(scope(), request, rows[offset:offset+5], offset=offset, **info)
        assert result==replay and not index.receipt(scope('b'),request)['items']
        assert all(index.item(scope(),f['id'])['revision']==1 for f in files)
        return
    assert all(index.item(scope(),f['id'])['revision']==0 for f in files)
    assert index.scope_revision(scope())==before


def test_large_selection_returns_a_wire_bounded_summary_with_full_receipts(index):
    files = [ref(i+1) for i in range(230)]
    task = index.start('a'*32,scope())
    index.begin(task)
    for offset in range(0, len(files), 20):
        chunk=files[offset:offset+20]
        index.batch(task,chunk,dict(page=1+offset//20),len(chunk))
    index.finish(task,'completed')
    request=uuid4().hex
    for offset in range(0,len(files),5):
        result=index.apply(scope(),request,[command(f) for f in files[offset:offset+5]],offset=offset,total=len(files))
    assert result==dict(saved=230,count=230)
    assert index.receipt(scope(),request)==dict(status='found', saved=230,count=230)
    assert index.db.execute('SELECT count(*) FROM review_receipts WHERE request=?',(request,)).fetchone()[0]==230
    assert all(index.item(scope(),f['id'])['revision']==1 for f in files)
