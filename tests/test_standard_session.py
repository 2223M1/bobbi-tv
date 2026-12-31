"""Product standard lifecycle tests; no native receipt mocks or hardware claims."""
from contextlib import closing
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
import time

import pytest

from bobbi_platform.libraries import Registry, vfs_source
from bobbi_platform.owned_playback import library_source_scope
from bobbi_platform.playback_accounts import PlaybackAccounts
from bobbi_platform.standard_session import StandardSession


@pytest.fixture
def actor():
    clock = [100.]
    account = {'account_id': '', 'authenticated': False, 'epoch': 0}
    def require(value, authenticated=False):
        if value != account:
            raise ValueError('account changed')
    accounts = SimpleNamespace(require_current=require, is_current=lambda value: value == account)
    saved, opened = [], []
    owner = StandardSession(accounts, history=lambda row: saved.append(row),
        open_next=lambda data: opened.append(data), clock=lambda: clock[0])
    return SimpleNamespace(owner=owner, clock=clock, account=account, saved=saved, opened=opened)


def begin(actor, request='a' * 32, url='https://media.example/a.mkv'):
    actor.owner.select(request, actor.account)
    data = dict(request_id=request, _account=deepcopy(actor.account), url=url,
                selection_policy='exact', subtitles_path=['/profile/中文.ass'])
    assert actor.owner.register(request, data)['accepted']
    return data


def preview(session, candidate, *, proof=None):
    """Publish a candidate through the same bounded lookup as the resident."""
    loader = session.next_loader
    try:
        def publish(handoff, cancelled):
            if proof:
                handoff.reply.proof = proof
            return candidate
        session.next_loader = publish
        session.tick(True)
        session.worker.join(1)
        assert not session.worker.is_alive()
        session.tick(True)
    finally:
        session.next_loader = loader


def test_submission_is_not_av_start_and_wrong_file_cannot_attach(actor):
    data = begin(actor)
    assert actor.saved == []
    assert not actor.owner.observe(data['request_id'], 'https://media.example/wrong', 0, 100)
    assert not actor.owner.observe('b' * 32, data['url'], 0, 100)
    assert actor.owner.observe(data['request_id'], data['url'], 0, 100)
    assert actor.saved[-1]['terminal_reason'] == 'STARTED'
    assert not actor.saved[-1]['completed']
    assert 'native_instance' not in actor.saved[-1]


def test_reused_id_cannot_inherit_previous_request_state(actor):
    session = actor.owner
    first = begin(actor)
    old = session.current
    assert session.observe(first['request_id'], first['url'], 95, 100)
    session.terminal(first['request_id'], 'STOPPED', playing=True)
    old.tracks.manual_choice('subtitle')
    old.source.origin = 'http://127.0.0.1:12980/old'
    old.next_episode.choice = 'stop'
    assert old.pending_stop and old.recovery.blocked

    second = begin(actor, first['request_id'], 'https://media.example/second')
    current = session.current
    assert old.cancel.is_set() and not current.cancel.is_set()
    assert current.generation == old.generation + 1
    assert not current.tracks.manual_subtitle and not current.recovery.blocked
    assert not current.clock.has_progress and current.next_episode.choice is None
    assert session.observe(second['request_id'], second['url'], 99, 100)
    assert session.terminal(second['request_id'], 'ENDED')
    assert actor.saved[-1]['completed'] and actor.saved[-1]['url'] == second['url']


def test_selection_b_retires_late_a_and_cancel_cannot_reopen(actor):
    a = begin(actor)
    b = begin(actor, 'b' * 32, 'https://media.example/b')
    assert not actor.owner.register(a['request_id'], a)['accepted']
    assert not actor.owner.observe(a['request_id'], a['url'], 100, 100)
    assert not actor.owner.terminal(a['request_id'], 'ENDED')
    actor.owner.dispatch(dict(operation='cancel', request_id=b['request_id']))
    assert not actor.owner.observe(b['request_id'], b['url'], 0, 100)
    assert actor.opened == []


@pytest.mark.parametrize('kind,position', [('STOPPED', 99), ('ERROR', 99), ('ENDED', 45)])
def test_stop_error_or_short_read_never_becomes_completed_or_next(actor, kind, position):
    data = begin(actor)
    actor.owner.observe(data['request_id'], data['url'], position, 100)
    preview(actor.owner, {'url': 'https://media.example/next'})
    assert not actor.owner.terminal(data['request_id'], kind)
    actor.clock[0] += 1
    actor.owner.tick()
    assert not actor.saved[-1]['completed']
    assert actor.saved[-1]['current_time'] == position
    assert actor.opened == []


def test_natural_eof_continues_exact_worker_result_once(actor):
    data = begin(actor)
    expected = {'request_id': 'b' * 32, 'url': 'https://media.example/exact-next'}
    actor.owner.next_loader = lambda current, cancelled: expected
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    actor.owner.tick()
    actor.owner.worker.join(1)
    assert actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    actor.owner.tick()
    actor.owner.tick()
    assert actor.opened == [expected]
    assert actor.saved[-1]['completed']


@pytest.mark.parametrize('replacement', ['selection', 'account', 'stop'])
def test_late_next_result_loses_to_new_user_action(actor, replacement):
    release = Event()
    data = begin(actor)
    def load(current, cancelled):
        release.wait(1)
        return {'url': 'https://media.example/late'}
    actor.owner.next_loader = load
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    actor.owner.tick()
    actor.owner.terminal(data['request_id'], 'ENDED')
    if replacement == 'selection':
        begin(actor, 'b' * 32)
    elif replacement == 'account':
        actor.account['epoch'] += 1
    else:
        actor.owner.terminal(data['request_id'], 'STOPPED')
    release.set()
    actor.owner.worker.join(1)
    actor.clock[0] += 1
    actor.owner.tick()
    assert actor.opened == []


def test_unassociated_terminal_while_new_video_is_playing_is_ignored(actor):
    data = begin(actor)
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    assert not actor.owner.terminal(data['request_id'], 'ENDED', playing=True)
    assert actor.owner.current.state == 'playing'


def test_same_account_refresh_is_not_retirement(actor):
    data = begin(actor)
    actor.owner.observe(data['request_id'], data['url'], 2, 100)
    actor.owner.tick()
    assert actor.owner.current_request(data['request_id'])


@pytest.mark.parametrize('playing,revoke', [(True, False), (True, True), (False, False)],
                         ids=['unchanged', 'removed', 'stopped'])
def test_busy_registry_defers_prefetch_until_source_is_rechecked(actor, tmp_path, playing, revoke):
    owner, calls = actor.owner, []
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        source = vfs_source('Movies', str(tmp_path))
        store.save(source)
        _, generation = store.source_snapshot(source.id)
        actor.account = library_source_scope(source.id, generation)
        owner.accounts = PlaybackAccounts(owner.accounts, lambda: None, registry_root=tmp_path)
        owner.next_loader = lambda current, cancelled: calls.append(current.media['request_id'])
        data = begin(actor)
        assert owner.observe(data['request_id'], data['url'], 99, 100)
        row = owner.current
        with store.db:
            store.db.execute('BEGIN EXCLUSIVE')
            assert owner.current_request(data['request_id']) is False
            owner.tick(playing=playing)
            assert owner.current is row
            if playing:
                assert row.state == 'playing' and not row.cancel.is_set()
                assert [event['terminal_reason'] for event in actor.saved] == ['STARTED']
            else:
                assert row.state == 'retired' and row.cancel.is_set()
            assert owner.worker is None and not calls
            if revoke:
                store.db.execute('DELETE FROM sources WHERE id=?', (source.id,))

        owner.tick(playing=playing)
        if revoke or not playing:
            assert row.state == 'retired' and row.cancel.is_set()
            assert actor.saved[-1]['terminal_reason'] == 'ACCOUNT_CHANGED'
            assert owner.worker is None and not calls
        else:
            assert owner.current_request(data['request_id'])
            assert owner.worker is not None
            owner.worker.join(1)
            assert calls == [data['request_id']]


def test_missing_then_available_same_request_rechecks_with_backoff(actor):
    data = begin(actor)
    calls = []
    expected = {'request_id': 'b'*32, 'url': 'https://media.example/exact-next'}
    def load(current, cancelled):
        calls.append(current)
        return expected if len(calls) > 1 else None
    actor.owner.next_loader = load
    actor.owner.observe(data['request_id'], data['url'], 90, 200)
    actor.owner.tick(True)
    actor.owner.worker.join(1)
    actor.owner.tick(True)
    for _ in range(10): actor.owner.tick(True)
    assert len(calls) == 1 and actor.owner.worker is None
    actor.clock[0] += 5
    actor.owner.tick(True)
    actor.owner.worker.join(1)
    actor.owner.tick(True)
    actor.owner.observe(data['request_id'], data['url'], 199, 200)
    actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += .3
    actor.owner.tick()
    actor.owner.tick()
    assert len(calls) == 2 and actor.opened == [expected]


def test_final_eof_discovery_is_bounded_and_single_worker(actor):
    data = begin(actor)
    calls = []
    def absent(current, cancelled): calls.append(1)
    actor.owner.next_loader = absent
    actor.owner.observe(data['request_id'], data['url'], 90, 200)
    for _ in range(10):
        actor.owner.tick(True)
        if actor.owner.worker: actor.owner.worker.join(1)
        actor.owner.tick(True)
        actor.clock[0] += 35
    assert len(calls) == 5
    actor.owner.observe(data['request_id'], data['url'], 199, 200)
    actor.owner.terminal(data['request_id'], 'ENDED')
    actor.owner.tick()
    actor.owner.worker.join(1)
    actor.owner.tick()
    assert len(calls) == 6
    for _ in range(10): actor.owner.tick()
    assert len(calls) == 6
    actor.clock[0] += 20
    actor.owner.tick()
    assert actor.owner.current.cancel.is_set()
    assert actor.owner.current.state == 'retired'


@pytest.mark.parametrize('playing', [False, True])
def test_deadline_does_not_depend_on_ready_candidate_or_player(actor, playing):
    data = begin(actor)
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    preview(actor.owner, {'url': 'https://media.example/expired'})
    actor.owner.terminal(data['request_id'], 'ENDED')
    actor.clock[0] += 21
    actor.owner.tick(playing)
    actor.owner.tick()
    assert actor.owner.current.state == 'retired'
    assert not actor.owner.handoff_pending
    assert actor.opened == []


def test_miss_does_not_spawn_parallel_lookup_and_late_result_is_cancelled(actor):
    release, started = Event(), Event()
    data = begin(actor)
    calls, cancelled = [], []
    def slow(current, guard):
        calls.append(1)
        started.set()
        release.wait(2)
        cancelled.append(guard())
        return {'url': 'https://media.example/late'}
    actor.owner.next_loader = slow
    actor.owner.observe(data['request_id'], data['url'], 99, 100)
    actor.owner.tick(True)
    assert started.wait(1)
    actor.owner.terminal(data['request_id'], 'ENDED')
    for _ in range(10): actor.owner.tick()
    actor.clock[0] += 21
    actor.owner.tick(True)
    release.set()
    actor.owner.worker.join(1)
    actor.owner.tick()
    assert calls == [1] and cancelled == [True] and actor.opened == []


def test_new_selection_may_observe_previous_video_during_resolution(actor):
    old = begin(actor)
    actor.owner.observe(old['request_id'], old['url'], 99, 100)
    new = begin(actor, 'b'*32, 'https://media.example/new')
    assert not actor.owner.observe_other(old['request_id'], old['url'])
    assert actor.owner.current_request(new['request_id'])


def test_start_notification_that_replaces_the_request_cannot_mark_the_child_as_started(actor):
    session = actor.owner
    first = begin(actor)
    child = dict(first, request_id='b' * 32, url='https://media.example/child')

    def replace(event):
        if event['event'] == 'AV_START':
            staged = session.stage_episode(child, expected_av=2)
            assert session.select_successor(staged)

    session.observer = replace
    assert not session.observe(first['request_id'], first['url'], 1, 100, av_started_at=100., av_generation=1)
    session.observer = None
    assert session.current_request(child['request_id'])
    assert not session.observe(child['request_id'], child['url'], 1, 100, av_started_at=100., av_generation=1)
    assert not session.current.clock.av_started
    assert session.observe(child['request_id'], child['url'], 2, 100, av_started_at=100., av_generation=2)
    assert session.current.clock.av_started and session.current.next_episode.auto_count == 1


@pytest.mark.parametrize('first_valid', [True, False])
def test_file_checkpoint_follows_progress_observer_and_preserves_sequence(actor, first_valid):
    session, events = actor.owner, []
    session.history = lambda data: events.append(('save', data['terminal_reason'], data['_file_history_sequence']))
    session.observer = lambda signal: events.append((
        signal['event'], session.current.tracks.sequence or None))
    req, url = 'a' * 32, 'https://media.example/movie'
    session.select(req, actor.account)
    session.register(req, dict(request_id=req, url=url, _account=actor.account, selection_policy='exact',
                               _pan_file=True, _file_history={'fixture': True}))
    assert session.observe(req, url, 0, 100 if first_valid else 0)
    actor.clock[0] += 5
    session.paused = lambda: True
    assert session.observe(req, url, 5, 100)
    start = [('save', 'STARTED', 1), ('AV_START', 1)] if first_valid else [('AV_START', None), ('save', 'STARTED', 1)]
    assert events == start + [('PROGRESS', 1), ('save', 'PROGRESS', 2)]
