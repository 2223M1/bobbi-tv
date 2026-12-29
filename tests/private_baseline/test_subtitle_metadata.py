"""Missing release membership is retriable, never evidence of no subtitle."""
import json

import pytest

from bobbi_core import metadata_cache
from bobbi_core.metadata_cache import SELECTED_BACKEND, MetadataCache
from bobbi_core.subtitle_binding import prepared_video
from bobbi_core.torrent_subtitles import MATCHER_POLICY
from test_subtitle_pack import matcher, metadata
from test_subtitle_preparation import checked_file, finish, subject


SOURCE = 'a' * 40


def state(subject):
    row = subject.queue.db.execute('SELECT * FROM subtitle_preparation WHERE resource=?',
                                   (subject.rid,)).fetchone()
    return dict(row, detail=json.loads(row['detail'])) if row else None


@pytest.fixture
def missing(subject, monkeypatch):
    monkeypatch.setattr(metadata_cache, 'MAX_ENTRIES', 1)
    cache = subject.worker.cache
    assert cache.store(dict(metadata(subject.raw), hash='e' * 40))
    assert cache.load(SOURCE) is None
    return subject


def test_unprocessed_binding_retry_export_and_lease_pin_until_finished(subject):
    worker = subject.worker
    video = prepared_video(subject.queue, subject.rid, SOURCE)
    assert SOURCE in worker.metadata_pins()
    for status in ('RETRY', 'METADATA_UNAVAILABLE', 'EXPORT_RETRY'):
        worker._record(subject.rid, video['key'], status, 1, {})
        assert SOURCE in worker.metadata_pins()
    worker._record(subject.rid, video['key'], 'RETRY', 1, {})
    finish(subject)
    assert SOURCE not in worker.metadata_pins()
    checked_file(subject)
    assert SOURCE in worker.metadata_pins()
    subject.queue.db.execute('UPDATE leases SET expires=0')
    assert SOURCE not in worker.metadata_pins()


@pytest.mark.parametrize('legacy', [False, True])
def test_missing_table_is_not_a_negative_and_exact_readmission_wakes_it(missing, legacy):
    worker = missing.worker
    if legacy:
        video = prepared_video(missing.queue, missing.rid, SOURCE)
        worker._record(missing.rid, video['key'], 'NO_EXACT_SIDECAR', 1,
                       dict(reason='NO_UNIQUE_RELEASE_CHINESE_FILE', matcher_policy=MATCHER_POLICY))
    assert worker.next_action() is None
    waiting = state(missing)
    assert waiting['state'] == 'METADATA_UNAVAILABLE' and waiting['attempts'] == 0
    assert worker.next_action() is None and state(missing) == waiting
    assert missing.reads == []
    assert worker.cache.store(metadata(missing.raw))
    plan, _ = finish(missing)
    assert plan['attempts'] == 1 and state(missing)['state'] == 'READY_NOT_VISUAL_PROOF'
    assert len(missing.reads) == 1 and worker.next_action() is None


def test_same_policy_negative_with_verified_table_is_not_retried(subject):
    worker = subject.worker
    worker.matcher = lambda *args: []
    assert worker.next_action() is None
    negative = state(subject)
    assert negative['state'] == 'NO_EXACT_SIDECAR'
    assert negative['detail']['metadata_sha256'] == metadata_cache.file_table_digest(
        metadata(subject.raw)['file_stats'])
    assert SOURCE not in worker.metadata_pins()
    assert worker.next_action() is None and state(subject) == negative


def test_all_pinned_defers_without_contact_or_spending_read_budget(missing):
    worker = missing.worker
    worker.cache.set_pins({'e' * 40})
    worker.recover_metadata = lambda *a, **kw: pytest.fail('full cache need not reactivate a torrent')
    plan = worker.next_action()
    assert worker.complete(plan, worker.perform(plan))
    assert state(missing)['detail'] == dict(reason='METADATA_CACHE_PINNED', metadata_attempts=0)
    assert worker.next_action() is None
    worker.cache.set_pins(set())
    worker.recover_metadata = lambda *a, **kw: metadata(missing.raw)
    missing.queue.db.execute('UPDATE subtitle_preparation SET next_attempt=0')
    plan = worker.next_action()
    assert worker.complete(plan, worker.perform(plan))
    assert finish(missing)[0]['attempts'] == 1


def test_pending_font_check_keeps_a_table_only_until_font_worker_finishes(subject):
    from bobbi_core.subtitle_font_preparation import SubtitleFontPreparation
    worker = subject.worker
    finish(subject)
    fonts = SubtitleFontPreparation(worker, None, None, lambda: True)
    assert SOURCE in worker.metadata_pins(fonts=True)
    assert fonts.next_action() is None  # No font work for this SRT.
    assert SOURCE not in worker.metadata_pins(fonts=True)


@pytest.mark.parametrize('manual', [False, True])
def test_only_proved_original_table_can_recover_on_existing_io_lane(missing, manual):
    worker, calls = missing.worker, []
    if manual:
        missing.queue.db.execute("""UPDATE preparation_targets SET payload=json_set(payload,'$.purpose','manual')""")
    def registered(source, *, selected):
        calls.append((source, selected))
        assert not missing.queue.db.in_transaction
        table = metadata(missing.raw)
        return dict(table, backend=SELECTED_BACKEND) if selected else table
    worker.recover_metadata = registered
    recovery = worker.next_action()
    assert not calls and recovery['kind'] == 'metadata_recovery'
    result = worker.perform(recovery)
    assert calls == [(SOURCE, manual)] and worker.cache.load(SOURCE) is None
    assert worker.complete(recovery, result)
    assert not worker.complete(recovery, result)
    assert bool(worker.cache.load(SOURCE)) is not manual
    assert missing.reads == [] and missing.exports == []
    plan, _ = finish(missing)
    assert plan['attempts'] == 1
    record, = worker.store.records(plan['video'], current_manual_intent=0, ready_only=True)
    assert record['timing']['selection']['subtitle_file']['id'] == 8
    assert len(missing.reads) == 1 and len(missing.exports) == 1


@pytest.mark.parametrize('change', ['hash', 'video_id', 'length', 'sidecar_id', 'order', 'extra', 'backend',
                                    'unauthorized_147'])
def test_unrelated_or_partial_recovery_cannot_store_or_start_subtitle_read(missing, change):
    table = metadata(missing.raw)
    files = table['file_stats']
    if change == 'hash':
        table['hash'] = 'c' * 40
    elif change == 'video_id':
        files[0]['id'] += 3
    elif change == 'length':
        files[1]['length'] += 1
    elif change == 'sidecar_id':
        files[1]['id'] += 2
    elif change == 'order':
        files.reverse()
    elif change == 'extra':
        files.append(dict(id=9, path='unrelated', length=2))
    else:
        table['backend'] = SELECTED_BACKEND if change == 'unauthorized_147' else 'unknown'
    worker = missing.worker
    worker.recover_metadata = lambda *args, **kwargs: table
    plan = worker.next_action()
    assert worker.complete(plan, worker.perform(plan))
    row = state(missing)
    assert row['state'] == 'METADATA_UNAVAILABLE'
    assert row['detail']['reason'] == 'REGISTERED_METADATA_CHANGED'
    assert worker.next_action() is None
    assert worker.cache.load(SOURCE) is None and worker.cache.load(SOURCE, backend=SELECTED_BACKEND) is None
    assert missing.reads == [] and missing.exports == []


def test_recovery_has_separate_bounded_retries_and_accepts_later_fresh_evidence(missing):
    worker, calls = missing.worker, []
    def unavailable(*args, **kwargs):
        calls.append(1)
        raise TimeoutError('private-token-omitted')
    worker.recover_metadata = unavailable
    for attempt in range(1, 4):
        plan = worker.next_action()
        assert worker.complete(plan, worker.perform(plan))
        row = state(missing)
        assert row['state'] == 'METADATA_UNAVAILABLE' and row['attempts'] == 0
        assert row['detail']['metadata_attempts'] == attempt and 'private' not in str(row)
        assert worker.next_action() is None
        if attempt < 3:
            missing.queue.db.execute('UPDATE subtitle_preparation SET next_attempt=0')
    assert row['next_attempt'] < 0 and len(calls) == 3
    assert worker.cache.store(metadata(missing.raw))
    replacement = MetadataCache(worker.cache.root)
    worker.cache = worker.store.metadata_cache = replacement
    plan, _ = finish(missing)
    assert plan['attempts'] == 1 and len(calls) == 3


@pytest.mark.parametrize('change', ['retire', 'cancel', 'manual', 'target'])
def test_late_recovery_cannot_publish_after_owner_change(missing, change):
    worker = missing.worker
    worker.recover_metadata = lambda *args, **kwargs: metadata(missing.raw)
    plan = worker.next_action()
    result = worker.perform(plan)
    if change == 'retire':
        missing.queue.retire_offline('account', '/115open/inbox', SOURCE, True)
    elif change == 'cancel':
        worker.cancelled = lambda: True
    elif change == 'manual':
        worker.store.put(plan['video'], missing.raw, '.srt', 'zh', True, False,
                         dict(kind='manual', id='user'), manual_intent=1)
    else:
        missing.queue.db.execute("""UPDATE preparation_targets
            SET payload=json_set(payload,'$._selection.metadata_sha256',?)""", ('d' * 64,))
    worker.complete(plan, result)
    assert worker.cache.load(SOURCE) is None and state(missing) is None
    assert missing.reads == [] and missing.exports == []
    if change == 'manual':
        assert worker.next_action() is None and worker.next_action() is None
        assert state(missing)['state'] == 'MANUAL_SELECTION'
