"""A frozen two-position window, checked against actual metadata and the ledger."""
from copy import deepcopy
from concurrent.futures import Future
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core.discovery_playback import admitted as playing_admits
from bobbi_core.episode_sequence import build_sequence
from bobbi_core.jackett_protocol import AbsoluteEpisodeQuery, JackettProtocol, JackettProtocolError
from bobbi_core.next_discovery import discover
from bobbi_core.next_source import project
from bobbi_core.source_intent import verified_intents
from bobbi_core.torrent_selection import select_exact_file
from test_episode_sequence import series, numbered_edition
from test_preparation_composition import setup
from test_public_jackett_discovery import item, rss
from test_rolling_preparation import (
    CATALOG, anchored_job, jobs, perform, playback_replies, prove, queue, selector, service, source,
)


def admit(queue, targets):
    return [dict(queue.request(r, s), media_id=r['media_id'], version_key=r['version_key'])
            for r, s in targets]


def anchored(queue, window, *, value=None):
    value = value or source()
    targets = prove(value)
    targets[0][1]['work_identity']['following'] = window
    return value[0], targets, admit(queue, targets)


@pytest.mark.parametrize('window', [
    [[2, 1], [2, 2]], [[1, 2], [2, 1]], [[0, 1], [0, 2]], [[2, 1]], [],
])
def test_scheduling_playback_and_proof_share_the_anchor_window(queue, window):
    discovery = service(queue)
    body, targets, tasks = anchored(queue, window)
    discovery.after_intent(targets, tasks)
    expected = ['tmdb:tv:1:s{}:e{}'.format(*pair) for pair in window]
    assert [job['media_id'] for job in jobs(queue)] == expected
    proof = project(queue.db, body, {'tasks': tasks})
    assert proof['following'] == window
    assert proof['next'] is None
    for job in jobs(queue):
        job = discovery.jobs.get(job['id'])
        assert expected[job['payload']['target_offset'] - 1] == job['media_id']
        assert playing_admits(job, playback_replies(job))
        assert not playing_admits(dict(job, media_id='tmdb:tv:1:s1:e9'), playback_replies(job))


def test_manual_selection_never_schedules_another_transfer(queue):
    discovery = service(queue)
    _, targets, tasks = anchored(queue, [[2, 1]], value=source(purpose='manual'))
    discovery.after_intent(targets, tasks)
    assert jobs(queue) == []
    with pytest.raises(ValueError):
        discovery.jobs.schedule(tasks[0]['task_id'], tasks[0]['media_id'], tasks[0]['version_key'])


@pytest.mark.parametrize('window', [
    [[1, 2], [1, 3], [1, 4]], [[True, 2]], [[2, 0]], [[2, 1], [2, 1]], 'S2E1',
])
def test_invalid_frozen_order_cannot_expand_or_fall_back_to_regular_offsets(queue, window):
    discovery = service(queue)
    body, targets, tasks = anchored(queue, [[1, 2]])
    # Corrupt the persisted evidence after admission. The current queue also
    # rejects malformed selections before insertion.
    queue.db.execute("""UPDATE preparation_targets SET payload=json_set(
        payload,'$._selection.work_identity.following',json(?))""", (json.dumps(window),))
    with pytest.raises(ValueError):
        discovery.after_intent(targets, tasks)
    assert jobs(queue) == []
    assert project(queue.db, body, {'tasks': tasks}) is None


@pytest.mark.parametrize('other_version', [False, True])
def test_harvested_sibling_suppresses_search_before_a_receipt_can_list_it(queue, other_version):
    discovery = service(queue)
    value = source((1, 2))
    targets = prove(value)
    if other_version:
        targets[1][0]['version_key'] = '0' * 64
    tasks = admit(queue, targets)
    discovery.after_intent(targets[:1], tasks[:1])
    assert [row['media_id'] for row in jobs(queue)] == ['tmdb:tv:1:s1:e3']
    proof = project(queue.db, value[0], {'tasks': tasks[:1]})
    if other_version:
        assert proof['next'] is None
    else:
        assert proof['next']['video_context']['selected']['torrent_file_id'] == 14


@pytest.mark.parametrize('other_version', [False, True])
def test_harvest_during_network_io_wins_without_a_competing_task(queue, other_version):
    discovery = service(queue)
    value = source((1, 2))
    targets = prove(value)
    current, = admit(queue, targets[:1])
    key = discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'])
    job = discovery.claim()
    proposal = perform(job, source((2,), current=2, source_hash='b' * 40)[1], [])
    assert proposal['state'] == 'SOURCE_PROVED_NOT_CLOUD_READY'
    if other_version:
        targets[1][0]['version_key'] = '0' * 64
    admit(queue, targets[1:])
    assert discovery.complete(job, proposal) is None
    assert discovery.jobs.get(key)['state'] == 'superseded'
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


def test_discovery_never_projects_a_reused_file_under_another_coordinate(queue):
    value = source((1, 2))
    targets = prove(value)
    targets[1][1]['file'] = deepcopy(targets[0][1]['file'])
    tasks = admit(queue, targets)
    assert project(queue.db, value[0], {'tasks': tasks})['next'] is None


def catalog(details, pages):
    return dict(CATALOG, id=details['id'], episode_sequence=build_sequence(details, pages))


def episode(checked, pair, token='a', group='Team'):
    season, number = pair
    body, metadata = source((number,), current=number, source_hash=token * 40)
    name = '[{}] Series S{:02}E{:02} 1080p.mkv'.format(group, season, number)
    metadata['file_stats'][0]['path'] = name
    body['media'].update(season=season, tmdb_id=checked['id'], release_title=name)
    body['selected'].update(torrent_path=name)
    body['request_id'] = token * 32
    return body, metadata


def actual(queue, checked, pair, token='a'):
    body, metadata = episode(checked, pair, token)
    targets = verified_intents(body, metadata, 'account', '/115open/inbox', select_exact_file, checked)
    return body, targets, admit(queue, targets)


def lookup(job, checked, metadata):
    searcher = JackettProtocol('http://127.0.0.1:9117', 'fixture')
    queries = []
    def request(path, *_):
        query = parse_qs(urlsplit(path).query)
        if query['t'] == ['indexers']:
            return b'<indexers><indexer configured="true" id="nyaasi"/></indexers>'
        queries.append(query)
        # The search label is intentionally unrelated to the verified file.
        return rss(item())
    searcher._request = request
    proposal = discover(job, checked, searcher, lambda *a, **kw: metadata, select_exact_file, mappings={})
    return proposal, queries


@pytest.mark.parametrize('start, target, release', [
    ((1, 2), (2, 1), None), ((1, 13), (0, 1), 14), ((0, 1), (0, 2), 15), ((0, 2), (0, 3), 16),
])
def test_public_query_rechecks_real_coordinate_and_keeps_anchor_receipt(queue, start, target, release):
    checked = catalog(*(numbered_edition() if release else series(1, (2, 2))))
    discovery = service(queue)
    body, targets, tasks = actual(queue, checked, start)
    current = tasks[0]
    key = discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'])
    job = discovery.claim()
    result, queries = lookup(job, checked, episode(checked, target, 'b')[1])
    assert result['state'] == 'SOURCE_PROVED_NOT_CLOUD_READY'
    assert [(q['season'], q['ep']) for q in queries if q['t'] == ['tvsearch']] == [
        ([str(target[0])], [str(target[1])])]
    assert [q['q'][0] for q in queries if q['t'] == ['search']] == (
        ['series ' + str(release)] if release else [])
    assert result['request']['media_id'] == 'tmdb:tv:{}:s{}:e{}'.format(checked['id'], *target)
    assert result['request']['version_key'] == current['version_key']
    assert result['selection']['work_identity'].get('release_number') == release
    assert discovery.complete(job, result)['state'] == 'queued'
    assert discovery.jobs.get(key)['state'] == 'prepared'
    proof = project(queue.db, body, dict(tasks=tasks))
    assert proof['anchor']['selected'] == body['selected']
    assert proof['following'] == targets[0][1]['work_identity']['following']
    assert proof['next']['video_context']['media_id'] == result['request']['media_id']
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2


@pytest.mark.parametrize('wrong', ['season', 'episode', 'group', 'duplicate', 'pretend_special'])
def test_fresh_metadata_rejects_wrong_or_ambiguous_specials(queue, wrong):
    checked = catalog(*numbered_edition())
    discovery = service(queue)
    body, _, tasks = actual(queue, checked, (1, 13))
    current, = tasks
    discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'])
    job = discovery.claim()
    pair = {'season': (1, 1), 'episode': (0, 2)}.get(wrong, (0, 1))
    metadata = episode(checked, pair, 'b', 'Other' if wrong == 'group' else 'Team')[1]
    row = metadata['file_stats'][0]
    if wrong == 'duplicate':
        metadata['file_stats'].append(dict(row, id=99, path='Alt/' + row['path']))
    elif wrong == 'pretend_special':
        row['path'] = row['path'].replace('S00E01', '- 14')
    result, _ = lookup(job, checked, metadata)
    assert result['state'] == 'UNAVAILABLE'
    assert result['evidence']['probes'][0]['state'] == 'FILE_OR_RELEASE_PROOF_REJECTED'
    assert project(queue.db, body, dict(tasks=tasks))['next'] is None
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


def test_earlier_second_position_only_becomes_adjacent_after_real_cross_season_advance(queue):
    checked = catalog(*series(1, (1, 2)))
    discovery = service(queue)
    first, _, tasks = actual(queue, checked, (1, 1))
    current, = tasks
    discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'], 2)
    job = discovery.claim()
    result, _ = lookup(job, checked, episode(checked, (2, 2), 'b')[1])
    discovery.complete(job, result)
    assert project(queue.db, first, dict(tasks=tasks))['next'] is None
    second, _, tasks = actual(queue, checked, (2, 1), 'c')
    proof = project(queue.db, second, dict(tasks=tasks))
    assert proof['next']['video_context']['media_id'] == 'tmdb:tv:1:s2:e2'
    payload = job['payload']
    payload['selection']['work_identity']['following'] = [[1, 2], [1, 3]]
    queue.db.execute('UPDATE next_discovery_jobs SET payload=?', (json.dumps(payload),))
    assert project(queue.db, second, dict(tasks=tasks))['next'] is None


@pytest.mark.parametrize('state', ['truncated', 'gap', 'different_order', 'ended'])
def test_old_jobs_cannot_search_past_a_fresh_gap_or_end(queue, state):
    discovery = service(queue)
    _, job, _ = anchored_job(queue, 1)
    details, pages = series(1, (3,) if state in ('truncated', 'gap') else (1, 2) if state == 'different_order' else (1,))
    if state == 'truncated':
        pages.clear()
    if state == 'gap':
        pages[1]['episodes'].pop(1)
    def unexpected(*a, **kw):
        pytest.fail('No IO before fresh adjacency')
    result = discover(job, catalog(details, pages), SimpleNamespace(search_tv=unexpected), unexpected, selector)
    assert result['state'] == ('END_OF_SEQUENCE' if state == 'ended' else 'UNAVAILABLE')
    assert not result['evidence']['searched']
    discovery.complete(job, result)
    assert discovery.jobs.get(job['id'])['state'] == ('superseded' if state == 'ended' else 'waiting')


def test_confirmed_end_and_unknown_special_have_distinct_proofs_and_no_queries(queue):
    discovery = service(queue)
    for checked, number, token, ended in (
        (catalog(*numbered_edition()), 3, 'a', True),
        (catalog(*series(1, (2,), specials=2)), 1, 'c', False),
    ):
        body, targets, tasks = actual(queue, checked, (0, number), token)
        assert discovery.after_intent(targets, tasks) == []
        proof = project(queue.db, body, dict(tasks=tasks))
        assert proof['next'] is None
        assert proof.get('following') == ([] if ended else None)
    assert jobs(queue) == []


@pytest.mark.parametrize('change', ['obsolete_regular', 'release_number', 'sequence_sha256'])
def test_old_or_conflicting_release_orders_never_query_a_fictitious_episode(queue, change):
    checked = catalog(*numbered_edition())
    body, metadata = episode(checked, (1, 13))
    at_intake = dict(CATALOG, id=checked['id']) if change == 'obsolete_regular' else checked
    targets = verified_intents(body, metadata, 'account', '/115open/inbox', select_exact_file, at_intake)
    work = targets[0][1]['work_identity']
    if change != 'obsolete_regular':
        work[change] = 12 if change == 'release_number' else '0' * 64
    current, = admit(queue, targets)
    discovery = service(queue)
    discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'])
    job = discovery.claim()
    result, queries = lookup(job, checked, episode(checked, (0, 1), 'b')[1])
    assert queries == [] and not result['evidence']['searched']
    assert result['state'] == 'UNAVAILABLE'


@pytest.mark.parametrize('season, provenance', [(False, 'tmdb-release-sequence'), (0, None), (0, 'anibridge-v3-anidb-regular')])
def test_special_search_requires_a_verified_release_mapping(season, provenance):
    searcher = JackettProtocol('http://127.0.0.1:9117', 'fixture')
    searcher._request = lambda *a: pytest.fail('Unexpected Jackett request')
    binding = AbsoluteEpisodeQuery('series', 'tmdb:1', 0, 1, 14, 'a' * 40, provenance, 'b' * 64)
    with pytest.raises(JackettProtocolError):
        searcher.search_tv('series', 1, season, 1, absolute_query=binding if provenance else None)


@pytest.mark.parametrize('pack, anchor_id, next_id', [('kamigami', 39, 42), ('dbd', 40, 43)])
def test_numbered_special_in_a_public_pack_requires_its_own_regular_anchor(queue, pack, anchor_id, next_id):
    from test_anime_pack_track_labels import DETAILS, observed_pack
    from test_series_release_identity import intent, pack_metadata
    metadata = observed_pack() if pack == 'kamigami' else pack_metadata()
    current = next(row for row in metadata['file_stats'] if row['id'] == anchor_id)
    body, checked = intent(DETAILS, 13, metadata['title'], current)
    checked.update(episode_sequence=build_sequence(*numbered_edition()))
    targets = verified_intents(body, metadata, 'account', '/115open/inbox', select_exact_file,
                               checked, include_next=False)
    task, = admit(queue, targets)
    discovery = service(queue)
    discovery.jobs.schedule(task['task_id'], task['media_id'], task['version_key'])
    job = discovery.claim()
    candidate = dict(metadata, hash='b' * 40, file_stats=list(reversed(metadata['file_stats'])))
    result, _ = lookup(job, checked, candidate)
    assert result['request']['media_id'] == 'tmdb:tv:34121:s0:e1'
    assert result['selection']['file']['id'] == next_id
    candidate['file_stats'].remove(current)
    rejected, _ = lookup(job, checked, candidate)
    assert rejected['state'] == 'UNAVAILABLE'


def test_replayed_current_refreshes_only_the_waiting_owner_after_cancellation(queue):
    discovery, old, _ = anchored_job(queue, 1)
    assert discovery.defer(old['id'], old['nonce'], 'CANCELLED')
    replay = source()
    replay[0]['request_id'] = '9' * 32
    current, = admit(queue, prove(replay))
    key = discovery.schedule(current['task_id'], current['media_id'], current['version_key'])
    assert key == old['id']
    live = discovery.claim()
    assert live['payload']['anchor']['request_id'] == replay[0]['request_id']
    assert live['payload']['selection']['request_id'] == replay[0]['request_id']
    assert live['nonce'] != old['nonce'] and live['attempts'] == old['attempts'] + 1


def test_replaced_anchor_cannot_commit_a_late_proposal(queue):
    discovery, job, _ = anchored_job(queue, 1)
    result = perform(job, source((2,), current=2, source_hash='b' * 40)[1], [])
    replay = source()
    replay[0]['request_id'] = '9' * 32
    admit(queue, prove(replay))
    with pytest.raises(ValueError):
        discovery.accept(job['id'], job['nonce'], result['request'], result['selection'])
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


def test_retaining_a_file_after_task_removal_does_not_authorize_new_transfers(queue):
    discovery, job, targets = anchored_job(queue, 1)
    proposal = perform(job, source((2,), current=2, source_hash='b' * 40)[1], [])
    current = targets[0][0]
    task = job['payload']['task']
    queue.db.execute("UPDATE tasks SET state='ready',payload=json_set(payload,'$._removed_from_cloud',1) WHERE id=?",
                     (task,))
    with pytest.raises(ValueError):
        discovery.accept(job['id'], job['nonce'], proposal['request'], proposal['selection'])
    with pytest.raises(ValueError):
        discovery.schedule(task, current['media_id'], current['version_key'], 2)
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


@pytest.mark.parametrize('change', ['receipt', 'duplicate', 'missing_proof', 'different_admission'])
def test_malformed_sibling_cannot_remove_current_order_or_bypass_its_receipt(queue, change):
    body, _, tasks = anchored(queue, [[1, 2]], value=source((1, 2)))
    if change == 'receipt':
        tasks[1]['version_key'] = '9' * 64
    elif change == 'duplicate':
        tasks.append(dict(tasks[1], version_key='9' * 64))
    elif change == 'missing_proof':
        queue.db.execute("UPDATE preparation_targets SET payload='{}' WHERE media_id=?", (tasks[1]['media_id'],))
    else:
        queue.db.execute("UPDATE preparation_targets SET payload=json_set(payload,'$._selection.request_id',?) WHERE media_id=?",
                         ('9' * 32, tasks.pop()['media_id']))
    proof = project(queue.db, body, dict(tasks=tasks))
    assert proof['next'] is None
    assert proof['following'] == [[1, 2]]


@pytest.mark.parametrize('revoked', ['search', 'rejected_probe', 'metadata', 'cache', None])
def test_owner_is_rechecked_at_public_search_and_transfer_boundaries(queue, revoked):
    discovery = service(queue)
    _, job, _ = anchored_job(queue, 1)
    active, calls, now = [True], [], [0.]
    metadata = source((2,), current=2, source_hash='b' * 40)[1]
    def stage(name, value):
        calls.append(name)
        if revoked == name:
            active[0] = False
        if name == 'cache':
            now[0] += 2
        return value
    def search(*a, **kw):
        sources = ['b' * 40, 'c' * 40] if revoked == 'rejected_probe' else ['b' * 40]
        candidates = [SimpleNamespace(title='Series S01E02', key=digest, indexer='nyaasi',
            info_hash=digest, link='magnet:?xt=urn:btih:' + digest) for digest in sources]
        return stage('search', SimpleNamespace(candidates=candidates, complete=True, errors=[],
                                               state='CANDIDATES_ONLY_NOT_READY'))
    def probe(digest, **kw):
        if revoked == 'rejected_probe' and digest == metadata['hash']:
            return stage('rejected_probe', dict(metadata, file_stats=[]))
        return stage('metadata', dict(metadata, hash=digest))
    discovery.may_discover = lambda job: active[0]
    discovery.clock = lambda: now[0]
    discovery.catalog = SimpleNamespace(lookup=lambda media: CATALOG)
    discovery.searcher = SimpleNamespace(search_tv=search)
    discovery.metadata_provider = probe
    discovery.cache = SimpleNamespace(load=lambda source: None, store=lambda data: stage('cache', True))
    result = discovery.perform(job)
    discovery.complete(job, result)
    expected = ['search', 'rejected_probe'] if revoked == 'rejected_probe' else ['search', 'metadata', 'cache']
    if revoked:
        assert result['reason'] == 'CANCELLED'
        assert calls == expected[:expected.index(revoked) + 1]
    else:
        assert result['state'] == 'SOURCE_PROVED_NOT_CLOUD_READY' and calls == expected
    assert queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == (1 if revoked else 2)


@pytest.mark.parametrize('still_playing', [False, True])
def test_host_rechecks_finished_io_outside_account_commit_before_queueing(setup, monkeypatch, still_playing):
    from bobbi_core.preparation_host import Lease, Session
    from bobbi_platform.instance_lock import InstanceLock
    config = dict(setup.config, jackett_endpoint='http://127.0.0.1:9117',
                  jackett_api_key_file=setup.config['cd2_token_file'])
    lease = Lease(setup.accounts, setup.scope)
    held, observations = [], []
    commit = lease.commit
    def guarded(operation):
        held.append(True)
        try:
            return commit(operation)
        finally:
            held.pop()
    def owner(body):
        observations.append((body['operation'], bool(held)))
        return dict(allowed=still_playing)
    session = Session(setup.root, config, lease, lambda: True, lambda _: None, lock_factory=InstanceLock,
                      owner_call=owner, subtitle_exporter=lambda *args: None)
    try:
        monkeypatch.setattr(lease, 'commit', guarded)
        monkeypatch.setattr(session.readiness, 'begin', lambda: False)
        session.protection_lane.due = float('inf')
        targets = verified_intents(*source(), config['account'], config['destination'], selector, CATALOG)
        current, = admit(session.queue, targets)
        discovery = session.discovery
        key = discovery.jobs.schedule(current['task_id'], current['media_id'], current['version_key'])
        job = discovery.claim()
        proposal = perform(job, source((2,), current=2, source_hash='b' * 40)[1], [])
        assert proposal['state'] == 'SOURCE_PROVED_NOT_CLOUD_READY'
        session.future, session.owner = Future(), ('discovery', job)
        session.future.set_result(proposal)
        # Even an IO result that arrived before the user switched still has
        # to match the foreground owner at delivery.
        session.tick()
        assert observations == [('discovery_guard', False)]
        assert discovery.jobs.get(key)['state'] == ('prepared' if still_playing else 'waiting')
        assert session.queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == (2 if still_playing else 1)
    finally:
        session.close()
