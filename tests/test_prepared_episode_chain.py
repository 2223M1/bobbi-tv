"""Reopen a qualified pack, then exercise the stock continuation adapter.

Catalogue pages, file listings and the completed cloud observation are fixtures.
No player, quota, mounted filesystem or network is used.
"""
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core.capabilities import descriptor
from bobbi_core.ledger import Ledger
from bobbi_core.next_source import project
from bobbi_core.preparation import PreparationQueue
from bobbi_core.prepared_index import MOUNT_ROOT, publish
from bobbi_core.prepared_resolver import PreparedResolver
from bobbi_core.prepared_transport import project_verified
from bobbi_core.source_intent import iter_pack_intents, verified_intents
from bobbi_core.torrent_selection import select_exact_file
from bobbi_platform.prepared_sessions import PreparedSession
from test_anime_pack_track_labels import DETAILS, TITLE, observed_pack
from test_episode_sequence import catalog, numbered_edition
from test_series_release_identity import PACK, intent, pack_metadata
from test_standard_product import product


ACCOUNT = dict(account_id='115:' + 'a' * 64, epoch=3, authenticated=True)
ROOT = '/115open/inbox'


def _edition(offset, episode):
    info = pack_metadata() if offset else observed_pack()
    source = info['hash'] = str(offset + 1) * 40
    info['file_stats'].reverse()
    by_id = {file['id']: file for file in info['file_stats']}
    # The two empirical tables differ in sidecar order and include numbered menus.
    numbers = range(1, 17)
    expected = [3 * n + 1 for n in numbers] if offset else [3 * n - 1 if n <= 9 else 3 * n for n in numbers]
    files = [by_id[file_id] for file_id in expected]
    body, work = intent(DETAILS, episode, PACK if offset else TITLE, files[episode - 1])
    body['request_id'] = source[:32]
    body['selected']['source_info_hash'] = source
    work.update(episode_sequence=catalog(*numbered_edition())['episode_sequence'])
    return body, info, work, files


def _completed_pack(queue, offset):
    """Project one existing task without a new offline submission."""
    request, info, work, files = _edition(offset, 12)
    request['purpose'] = 'manual'
    account, source = ACCOUNT['account_id'], info['hash']
    root_id = 'root-%d' % offset
    directory, task = {}, None
    targets = iter_pack_intents(request, info, account, ROOT, select_exact_file, work, include_current=True)
    for body, selection in targets:
        file, version = selection['file'], body['version_key']
        receipt = queue.request(body, selection)
        if task is None:
            task = receipt['task_id']
            queue.observe(task, dict(account=account, destination=ROOT, source_info_hash=source,
                state='finished', file_id=root_id, parent_id='dest'), existing=True)
        else:
            assert receipt['existing'] and receipt['task_id'] == task
        cloud_id = 'file-%d-%d' % (offset, file['id'])
        path = ROOT + '/' + file['path']
        directory[file['id']] = dict(file_id=cloud_id, path=path, bytes=file['length'])
        resource = queue.ledger.register(dict(provider='115', account=account, file_id=cloud_id,
            cloud_path=path, bytes=file['length'], kind='video', media_id=body['media_id'],
            version_key=version), managed=False, identity_verified=True)
        queue.ledger.mark_ready(resource, dict(file_id=cloud_id, bytes=file['length'], version_key=version,
            source_binding=True, read_bytes=500, probe_sha256='d' * 64, duration=1400, video_codec='hevc'))
        queue.publish(task, resource, dict(source_info_hash=source, cloud_root_id=root_id, cloud_file_id=cloud_id,
            cloud_path=path, torrent_path=file['path'], torrent_file_id=file['id'], bytes=file['length']))
    assert set(directory) == {row['id'] for row in files}
    return source, directory, files


@pytest.mark.parametrize('offset', [0, 1], ids=['kamigami', 'dbd'])
@pytest.mark.parametrize('mounted', [False, True])
@pytest.mark.parametrize('reverse', [False, True], ids=['forward', 'back'])
def test_reopened_edition_visits_real_coordinates_under_fresh_file_proofs(
        product, monkeypatch, tmp_path, offset, mounted, reverse):
    from lib.utils.player import continuity
    monkeypatch.setattr(continuity, 'specials_visible', lambda: True)
    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        editions = [_completed_pack(queue, number) for number in (0, 1)]
    source, directory, files = editions[offset]

    account = ACCOUNT['account_id']
    def url(row):
        return 'http://127.0.0.1:19798/static/exact/' + row['file_id']

    def listed(parent):
        return [row for _, rows, _ in editions for row in rows.values() if row['path'].rpartition('/')[0] == parent]

    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        provider = SimpleNamespace(account_scope=lambda: account, identified_files=listed)
        resolver = PreparedResolver(queue, account, provider, address=None if mounted else lambda _, row: url(row))
        checks = []
        def call(action, message, **kwargs):
            if action == 'account_status':
                return dict(ACCOUNT)
            assert action == 'preparation' and message['account'] == ACCOUNT
            body = message['body']
            if message['method'] == 'status':
                return dict(state='absent', request_id=body['request_id'], component=descriptor())
            assert message['method'] == 'resolve'  # A continuation must never submit a task.
            plan = resolver.plan(body)
            checks.append(body)
            return dict(resolver.finish(plan, resolver.perform(plan)), component=descriptor())
        session = PreparedSession(tmp_path, call, ACCOUNT, lambda: True)
        publish(queue, session.index_path, account, ACCOUNT)
        view = session.load_index()
        rows = view['titles'][0]['sources']
        assert len(rows) == len({row['video_context']['key'] for row in rows}) == 32
        assert len({row['prepared_version_key'] for row in rows}) == 2
        entries = {(row['season'], row['episode']): row for row in rows if row['prepared_source_info_hash'] == source}
        pairs = [(1, n) for n in range(1, 14)] + [(0, n) for n in range(1, 4)]
        assert set(entries) == set(pairs)
        if reverse:
            pairs.reverse()
            files.reverse()
        first = entries[pairs[0]]
        current = dict(request_id='e' * 32, mode='anime', ids={'tmdb_id': 34121}, title='永生之酒',
                       tv_data=dict(season=first['season'], episode=first['episode'], name='Old title'),
                       selection_policy='exact',
                       prepared_resource_id=first['key'], prepared_source_info_hash=source,
                       prepared_version_key=first['prepared_version_key'], _account=ACCOUNT)
        project_verified(current, MOUNT_ROOT, session.resolve_entry(current, view, first))
        for i, pair in enumerate(pairs):
            current.update(subtitles_path=['/old.ass'], _manual_subtitles=True,
                           episode_title_zh='Old title', progress=99, current_time=1399, total_time=1400,
                           _resume_offset_seconds=123, stream_subtitles=['old'])
            handoff = EpisodeHandoff.start(current, final=True, direction=-1 if reverse else None)
            result = product.module.next_data(handoff, lambda: False, session=session)
            if reverse:
                assert handoff.reply.order is None
            else:
                assert handoff.reply.order == [list(p) for p in pairs[i + 1:i + 3]]
            if pair == pairs[-1]:
                assert result is None
                assert handoff.reply.failure.outcome == 'confirmed_end'
                if reverse:
                    assert handoff.reply.failure.detail == 'first_episode'
                break
            target, file = pairs[i + 1], files[i + 1]
            assert result['tv_data'] == dict(season=target[0], episode=target[1])
            assert result['video_context'] == entries[target]['video_context']
            assert result['_torrent']['file'] == file and handoff.reply.proof.verified
            assert result['source_title'] == PurePosixPath(file['path']).name
            assert result['request_id'] != current['request_id'] and result['_account'] == ACCOUNT
            item = directory[file['id']]
            assert result['url'] == (MOUNT_ROOT + item['path'] if mounted else url(item))
            assert not result['subtitles_path'] and 'Old title' not in str(result)
            assert not {'_manual_subtitles', 'progress', 'current_time', 'total_time', 'stream_subtitles',
                        '_resume_offset_seconds', 'following', '_continuation_order', '_continuation_direction',
                        '_continuation_result'} & set(result)
            current = result
        assert len(checks) == len({row['verification_id'] for row in checks}) == len(pairs)
        assert [row['media_id'] for row in checks] == ['tmdb:tv:34121:s%d:e%d' % pair for pair in pairs]
        assert all(row['qualification'] == entries[pair]['prepared_qualification'] for row, pair in zip(checks, pairs))
        assert 'http://' not in session.index_path.read_text(encoding='utf-8')
        assert ledger.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2


@pytest.mark.parametrize('offset', [0, 1], ids=['kamigami', 'dbd'])
def test_bt_status_takes_the_same_real_special_before_any_cloud_publication(
        product, monkeypatch, tmp_path, offset):
    from lib.utils.player import bt_continuity, continuity
    monkeypatch.setattr(continuity, 'specials_visible', lambda: True)
    request, info, work, files = _edition(offset, 13)
    source, selected = info['hash'], files[12]
    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        tasks = []
        for body, selection in verified_intents(request, info, ACCOUNT['account_id'], ROOT, select_exact_file, work):
            receipt = queue.request(body, selection)
            tasks.append(dict(task_id=receipt['task_id'], media_id=body['media_id'], version_key=body['version_key']))
        proof = project(ledger.db, request, dict(tasks=tasks))
        assert proof['following'] == [[0, 1], [0, 2]]
        assert proof['next']['video_context']['selected']['torrent_file_id'] == files[13]['id']
        assert not queue.generation()

    def call(action, message, **kwargs):
        if action == 'account_status':
            return dict(ACCOUNT)
        assert action == 'preparation' and message['method'] == 'status'
        assert message['body'] == {'request_id': request['request_id']}
        return dict(request_id=request['request_id'], state='accepted', result=dict(source_proof=proof),
                    component=descriptor())

    session = PreparedSession(tmp_path, call, ACCOUNT, lambda: True)
    current = dict(request_id=request['request_id'], mode='anime', ids={'tmdb_id': 34121}, title='永生之酒',
                   tv_data=dict(season=1, episode=13), selection_policy='exact', _account=ACCOUNT,
                   resolved_backend='local_torrserver', file_evidence='AUTO_VERIFIED_FILE', info_hash=source,
                   file_id=selected['id'], torrent_path=selected['path'], _torrent=dict(info_hash=source, file=selected))
    handoff = EpisodeHandoff.start(current, final=True)
    candidate = bt_continuity.choose_next(handoff, {'titles': []}, fresh=True, session=session)
    assert candidate['tv_data'] == dict(season=0, episode=1) and handoff.reply.proof.transport == 'bt'

    def resolve(info_hash, *, choose_file, **options):
        assert info_hash == source and options['budget'] == 8
        file = choose_file([SimpleNamespace(id=row['id'], path=row['path'], size=row['length'])
                            for row in info['file_stats']])
        return dict(info_hash=info_hash, file_id=file.id, file_path=file.path, size=file.size,
                    url='http://127.0.0.1:8090/selected')
    result = bt_continuity.resolve_standard(candidate, lambda: False, SimpleNamespace(select_source=resolve), proof=handoff.reply.proof)
    assert result['_torrent'] == dict(info_hash=source, file=files[13])
    assert result['video_context']['media_id'] == 'tmdb:tv:34121:s0:e1'


@pytest.mark.parametrize('replaced', [False, True])
def test_explicit_other_release_rechecks_only_its_own_115_member(product, tmp_path, replaced):
    from bobbi_core.prepared_index import document
    from lib.utils.player import bt_continuity
    with Ledger(tmp_path / 'versions.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        original, _, _ = _completed_pack(queue, 0)
        alternative, directory, files = _completed_pack(queue, 1)
        account = ACCOUNT['account_id']
        view = document(queue, account, ACCOUNT)
        rows = view['titles'][0]['sources']
        entries = {(r['season'], r['episode']): r for r in rows if r['prepared_source_info_hash'] == original}
        first = entries[1, 12]
        rows.remove(entries[1, 13])
        current = dict(request_id='a' * 32, mode='anime', ids={'tmdb_id': 34121}, title='Series',
                       selection_policy='exact', tv_data=dict(season=1, episode=12), _account=ACCOUNT,
                       prepared_resource_id=first['key'], prepared_source_info_hash=original,
                       prepared_version_key=first['prepared_version_key'], video_context=first['video_context'],
                       subtitles_path=['/old.ass'])
        reads = []
        provider = SimpleNamespace(account_scope=lambda: account, identified_files=lambda _: directory.values())
        resolver = PreparedResolver(queue, account, provider)
        def call(action, message, **kwargs):
            if action == 'account_status':
                return dict(ACCOUNT)
            if message['method'] == 'status':
                return dict(state='absent', component=descriptor())
            assert message['method'] == 'resolve'
            plan = resolver.plan(message['body'])
            reads.append(plan['file']['file_id'])
            return dict(resolver.finish(plan, resolver.perform(plan)), component=descriptor())
        session = PreparedSession(tmp_path, call, ACCOUNT, lambda: True)
        target = directory[files[12]['id']]
        before = target['file_id']
        def pick(labels):
            assert not reads and len(labels) == 1 and 'S01E13' in labels[0]
            if replaced:
                target['file_id'] = 'replacement'
            return 0
        handoff = EpisodeHandoff.start(current, final=True, direction=1)
        result = bt_continuity.choose_next(handoff, view, fresh=True, session=session, pick_version=pick)
        assert reads == [before] and ledger.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2
        if replaced:
            assert result is None
        else:
            assert result['prepared_source_info_hash'] == alternative and handoff.reply.proof.verified
            assert result['url'] == MOUNT_ROOT + target['path'] and not result['subtitles_path']
            assert result['_torrent']['file'] == files[12]


@pytest.mark.parametrize('damage', ['none', 'order', 'table', 'request', 'missing', 'version'])
def test_bt_back_requires_an_admitted_predecessor_in_the_same_file_table(product, tmp_path, damage):
    from lib.utils.player import bt_continuity
    from bobbi_core.preparation_host import Session
    from bobbi_core.preparation_intake import Intake
    request, info, work, files = _edition(0, 13)
    source, selected = info['hash'], files[12]
    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        queue, intake = PreparationQueue(ledger), Intake(ledger)
        host = Session.__new__(Session)
        host.lease, host.intake = SimpleNamespace(check=lambda: None), intake
        intake.accept(request)
        assert intake.take() == request
        tasks = []
        for body, selection in verified_intents(request, info, ACCOUNT['account_id'], ROOT, select_exact_file, work):
            receipt = queue.request(body, selection)
            tasks.append(dict(task_id=receipt['task_id'], media_id=body['media_id'], version_key=body['version_key']))
        intake.finish(request['request_id'], dict(tasks=tasks), True)
        if damage != 'missing':
            body, selection = next((b, s) for b, s in iter_pack_intents(
                request, info, ACCOUNT['account_id'], ROOT, select_exact_file, work) if s['file'] == files[11])
            if damage == 'order':
                selection['work_identity']['following'] = []
            if damage == 'table':
                selection['metadata_sha256'] = 'a' * 64
            if damage == 'request':
                selection['request_id'] = 'b' * 32
            if damage == 'version':
                body['version_key'] = 'c' * 64
            queue.request(body, selection)
        def call(action, message, **kwargs):
            if action == 'account_status':
                return dict(ACCOUNT)
            assert action == 'preparation' and message['method'] == 'status'
            assert message['body'] == dict(request_id=request['request_id'], previous=True)
            answer = host.dispatch('status', message['body'])
            return dict(answer, component=descriptor())
        session = PreparedSession(tmp_path, call, ACCOUNT, lambda: True)
        current = dict(request_id=request['request_id'], mode='anime', ids={'tmdb_id': 34121},
                       tv_data=dict(season=1, episode=13), selection_policy='exact', _account=ACCOUNT,
                       resolved_backend='local_torrserver', file_evidence='AUTO_VERIFIED_FILE', info_hash=source,
                       file_id=selected['id'], torrent_path=selected['path'], _torrent=dict(info_hash=source, file=selected))
        handoff = EpisodeHandoff.start(current, final=True, direction=-1)
        candidate = bt_continuity.choose_next(handoff, {'titles': []}, fresh=True, session=session)
        if damage == 'none':
            assert candidate['tv_data'] == dict(season=1, episode=12)
            assert handoff.reply.proof.transport == 'bt'
            assert handoff.reply.proof.selected['torrent_file_id'] == files[11]['id']
        else:
            assert candidate is None
        assert handoff.reply.order is None
        assert ledger.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
