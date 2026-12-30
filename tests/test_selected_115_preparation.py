"""Explicit stock BT selection through the real admission, ledger and readiness checks."""
from copy import deepcopy
import json
from pathlib import Path
from queue import Queue
import time
from types import SimpleNamespace

import pytest

from bobbi_core.account_readiness import AccountReadiness
from bobbi_core.capabilities import descriptor
from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.ledger import Ledger
from bobbi_core.metadata_cache import MetadataCache
from bobbi_core.preparation import PreparationQueue
from bobbi_core.preparation_client import source_intent
from bobbi_core.preparation_host import IntentValidationError, Lease, Session
from bobbi_core.preparation_intake import Intake
from bobbi_core.preparation_worker import PreparationWorker
from bobbi_core.prepared_index import publish
from bobbi_core.prepared_resolver import PreparedResolver
from bobbi_core.prepared_retry import ReadyProbe
from bobbi_core.resolve_lane import ResolveLane
from bobbi_core.torrent_selection import select_exact_file
from bobbi_platform.host import Host
from bobbi_platform.prepared_sessions import PreparedSession
from bobbi_platform.runtime import _ownership_request
from bobbi_platform.standard_session import StandardSession
from test_accounts import credential, logged_in


RID, HASH = 'd' * 32, 'e' * 40
ACCOUNT, DEST = 'b' * 64, '/115open/inbox'
FILES = [dict(id=n, path=f'Series/Series S01E{n:02} [Group].mkv', length=10000 + n) for n in (1, 2, 3)]


class LocalTorrent:
    version = 'MatriX.144.1'

    @staticmethod
    def response(content):
        from contextlib import nullcontext
        return nullcontext(SimpleNamespace(status_code=200, iter_content=lambda size: [content]))

    def get(self, url, **options):
        assert url.endswith('/echo')
        return self.response(self.version.encode())

    def post(self, url, **options):
        assert url.endswith('/torrents') and options['json'] == dict(action='get', hash=HASH)
        return self.response(json.dumps(dict(hash=HASH, title='Series', file_stats=FILES)).encode())


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'))
    from lib.services.standard_playback import HistoryWriter, StandardPlayback
    accounts, scope = logged_in(tmp_path)
    host = Host(tmp_path / 'host', plugin_root=tmp_path)
    host.accounts = accounts
    player = object.__new__(StandardPlayback)
    player.host, player.session, player.closed = host, StandardSession(accounts), False
    player.history = HistoryWriter(host.report, profile_root=tmp_path)
    player.av_generation = player.stream_revision = 0
    player.last_seek = (0, None)
    player.events = Queue(maxsize=64)
    player.next_display = SimpleNamespace(publish=lambda _: None)
    player.clear_subtitle_state = lambda: None
    host._owner_request = player.dispatch
    clock = [100.]
    with Ledger(tmp_path / 'ledger.sqlite', now=lambda: clock[0]) as ledger:
        service = object.__new__(Session)
        service.lease = Lease(accounts, scope)
        service.intake, service.queue = Intake(ledger), PreparationQueue(ledger)
        service.config = dict(account=ACCOUNT, destination=DEST, torrserver_endpoint='http://127.0.0.1:8090')
        service.metadata_cache = MetadataCache(tmp_path / 'files')
        service.torrent_session = LocalTorrent()
        service.selector = select_exact_file
        service.catalog = SimpleNamespace(lookup=lambda media: dict(provider='tmdb', id=1,
            kind='tv', aliases=['Series'], year=2026, response_sha256='c' * 64, ambiguous=False))
        service.discovery = SimpleNamespace(after_intent=lambda *a: pytest.fail('no next episode discovery'))
        service.readiness = AccountReadiness(ACCOUNT)
        service.readiness.begin()
        service.readiness.complete(account=ACCOUNT)
        def request(method, body, account):
            assert account == scope
            if method == 'resolve':
                service.resolve_lane.tick()
            answer = service.dispatch(method, body)
            if method == 'resolve':
                service.resolve_lane.tick()
            return dict(component=descriptor(), **answer)
        host.preparation = SimpleNamespace(request=request)
        client = PreparedSession(tmp_path, lambda a, b, **kw: host.dispatch(a, b), scope, host.check_profile)
        media = dict(request_id=RID, _account=scope, mode='tv', selection_policy='exact', is_torrent=True,
            ids=dict(tmdb_id=1), tv_data=dict(season=1, episode=1), title='Series',
            source_title='Series [Group]', info_hash=HASH)
        intent = source_intent(media, dict(request_id=RID, session=RID, source_info_hash=HASH,
            torrent_file_id=1, torrent_path=FILES[0]['path'], torrent_file_bytes=FILES[0]['length']))
        intent['purpose'] = 'manual'
        def select(consent=True, identity='bt:' + HASH, request=RID):
            body = dict(operation='select', request_id=request, account=scope)
            if consent is not None:
                body['offline_115'] = consent
            assert _ownership_request('standard_playback', body) == (consent is None or consent is True)
            assert player.dispatch(body)['request_id'] == request
            if identity:
                assert player.dispatch(dict(operation='torrent_reserve', request_id=request,
                    selection_identity=identity))['selection_identity'] == identity
        try:
            yield SimpleNamespace(select=select, service=service, accounts=accounts, scope=scope,
                player=player, client=client, media=media, intent=intent, clock=clock)
        finally:
            player.session.close()
            player.history.close()
            if hasattr(service, 'resolve_lane'):
                service.resolve_lane.close()


@pytest.mark.parametrize('case', ['ordinary', 'numeric', 'no_reservation', 'other_hash', 'url',
                                  'other_request', 'purpose', 'zero_id', 'cancel', 'newer', 'submitted'])
def test_only_confirmed_current_hash_is_admitted(scene, case):
    s = scene
    s.select(consent={'ordinary': None, 'numeric': 1}.get(case, True),
             identity={'no_reservation': None, 'other_hash': 'bt:' + '1' * 40,
                       'url': 'transport:' + '1' * 64}.get(case, 'bt:' + HASH))
    if case == 'other_request':
        s.intent['request_id'] = 'f' * 32
    elif case == 'purpose':
        s.intent['purpose'] = 'current'
    elif case == 'zero_id':
        s.intent['selected']['torrent_file_id'] = 0
    elif case == 'cancel':
        s.player.session.retire('CANCELLED')
    elif case == 'newer':
        s.select(request='f' * 32)
    elif case == 'submitted':
        s.player.session.current.state = 'submitted'
    with pytest.raises(ValueError, match='PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED'):
        s.client.call('prepare_selected', s.intent)
    assert s.service.intake.take() is None


def test_guest_and_changed_account_never_adopt_offline_consent(scene):
    s = scene
    s.select()
    guest = s.accounts.logout(s.scope)
    with pytest.raises(RuntimeError):
        s.player.dispatch(dict(operation='select', request_id=RID, account=guest, offline_115=True))
    s.accounts.install(credential(), guest)
    with pytest.raises(RuntimeError):
        s.client.call('prepare_selected', s.intent)
    assert s.service.intake.take() is None


def test_manual_admission_does_not_bypass_automatic_gate_or_queue_when_cd2_is_unavailable(scene):
    s = scene
    s.select()
    assert s.player.session.current.preparation.state == 'closed'
    for method in ('prepare', 'advance'):
        with pytest.raises(ValueError, match='PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED'):
            s.client.call(method, dict(s.intent, purpose='current'))
    s.service.readiness.state = 'ACCOUNT_MISMATCH'
    assert s.client.call('prepare_selected', s.intent)['state'] == 'unavailable'
    assert s.service.intake.take() is None


@pytest.mark.parametrize('field', ['torrent_file_id', 'torrent_file_bytes', 'torrent_path'])
def test_one_binding_per_request_and_live_metadata_recheck(scene, field):
    s = scene
    s.select()
    changed = deepcopy(s.intent)
    changed['selected'][field] = 'wrong.mkv' if field == 'torrent_path' else 99
    assert s.client.call('prepare_selected', changed)['state'] == 'queued'
    with pytest.raises(ValueError, match='PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED'):
        s.client.call('prepare_selected', s.intent)
    with pytest.raises(IntentValidationError) as error:
        s.service._validate(s.service.intake.take())
    assert error.value.stage == 'identity' and not s.service.queue.due()


def test_unknown_backend_fails_even_with_a_matching_cached_file(scene):
    scene.service.metadata_cache.store(dict(hash=HASH, title='Series', file_stats=FILES))
    scene.service.torrent_session.version = 'MatriX.unknown'
    with pytest.raises(IntentValidationError) as error:
        scene.service._validate(scene.intent)
    assert error.value.stage == 'metadata'


def test_live_147_support_is_not_automatic_preparation_cache_permission(scene):
    scene.service.torrent_session.version = 'MatriX.147'
    with pytest.raises(IntentValidationError) as error:
        scene.service._validate(dict(scene.intent, purpose='current'))
    assert error.value.stage == 'metadata'
    assert scene.service.metadata_cache.load(HASH) is None


def test_repeat_selection_of_uncertain_transfer_never_reissues_cloud_mutation(scene):
    s, service = scene, scene.service
    sent = []
    def lost(*args):
        sent.append(args)
        raise TimeoutError('provider receipt lost')
    provider = SimpleNamespace(account_scope=lambda: ACCOUNT, add_offline=lost, offline_tasks=lambda _: [],
        space=lambda _: dict(total=1000000, free=900000))
    worker = PreparationWorker(service.queue, provider, lambda *a: pytest.fail('not qualified'))
    for rid in (RID, 'f' * 32):
        s.select(request=rid)
        assert s.client.call('prepare_selected', dict(s.intent, request_id=rid))['state'] == 'queued'
        intent = service.intake.take()
        service._complete('intent', intent, service._validate(intent))
        if rid == RID:
            for kind in ('capacity', 'submit'):
                action = worker.next_action()
                assert action.kind == kind
                worker.complete(action, worker.perform(action))
        task, = s.client.call('status', dict(request_id=rid))['result']['tasks']
        assert task['state'] == 'uncertain' and task['existing'] == (rid != RID)
    s.clock[0] += 120
    assert worker.next_action().kind == 'poll'
    assert sent == [('magnet:?xt=urn:btih:' + HASH, DEST)]


@pytest.mark.parametrize('version,native', [('MatriX.144.1', False), ('MatriX.147', False), ('MatriX.147', True)])
@pytest.mark.parametrize('existing', [False, True])
def test_single_transfer_exact_episode_becomes_ready_before_kodi_handoff(scene, version, native, existing):
    s, service = scene, scene.service
    service.torrent_session.version = version
    s.select()
    for _ in range(2):
        assert s.client.call('prepare_selected', s.intent)['state'] == 'queued'
    intent = service.intake.take()
    assert service.intake.take() is None
    targets = service._validate(intent)
    assert [r['media_id'] for r, _ in targets] == ['tmdb:tv:1:s1:e1']
    assert targets[0][0]['bytes_required'] == sum(f['length'] for f in FILES)
    assert bool(service.metadata_cache.load(HASH)) == (version == 'MatriX.144.1')
    service._complete('intent', intent, targets)
    sent = []
    def submit(magnet, destination):
        sent.append((magnet, destination))
        return dict(status='ACCEPTED_NOT_VERIFIED')
    root = DEST + '/Series'
    directories = {
        '/115open': [dict(file_id='dest', path=DEST, directory=True)],
        DEST: [dict(file_id='root', path=root, name='Series', directory=True)],
        root: [dict(file_id='video', name=FILES[0]['path'].split('/')[-1], path=DEST + '/' + FILES[0]['path'],
                    bytes=FILES[0]['length'], directory=False)],
    }
    provider = SimpleNamespace(account_scope=lambda: ACCOUNT, session=None, add_offline=submit,
        space=lambda _: dict(total=1000000, free=900000), identified_files=directories.__getitem__,
        offline_tasks=lambda _: [dict(status=2, info_hash=HASH, file_id='root', parent_id='dest')] if existing or sent else [])
    qualifier = CloudQualifier('fixture', 'http://127.0.0.1:19798', 'GetDownloadUrlPath',
        inspect=lambda *a: dict(duration=1900, read_bytes=200, probe_sha256='f' * 64,
                               streams=[dict(codec_type='video', codec_name='hevc')]))
    if native:
        from bobbi_core import matroska_qualification as mkv, media_probe
        from test_matroska_qualification import audio_track, dolby_mapping, elem, head, info, track
        from test_ce_cloud_ebml_directory import Response
        size = FILES[0]['length']
        video = track(b'V_MPEGH/ISO/HEVC', 3840, 2160, dolby_mapping())
        metadata = info(1900) + elem(mkv.TRACKS, video + audio_track())
        prefix = elem(mkv.EBML, elem(0x4282, b'matroska')) + mkv.SEGMENT.to_bytes(4, 'big') + b'\xff'
        raw = (prefix + metadata + head(mkv.CLUSTER, 1024)).ljust(size, b'\0')

        def get(url, **kwargs):
            assert kwargs['headers']['Range'] == 'bytes=0-{}'.format(size - 1)
            return Response(0, size - 1, data=raw)

        provider.session = SimpleNamespace(get=get)
        qualifier = CloudQualifier(None, 'http://127.0.0.1:19798', 'GetDownloadUrlPath',
                                   inspect=media_probe.qualification_probe)
    qualifier.download_url = lambda *a: 'http://127.0.0.1:19798/fixture'
    worker = PreparationWorker(service.queue, provider, qualifier)
    steps = [('capacity', 'mapping')] if existing else [('capacity', 'submitting'), ('submit', 'submitted'), ('poll', 'mapping')]
    for step, state in steps + [('qualify', 'ready')]:
        if step == 'poll':
            s.clock[0] += 5
        action = worker.next_action()
        assert action.kind == step
        assert worker.complete(action, worker.perform(action))
        reply = s.client.call('status', dict(request_id=RID))
        assert reply['state'] == 'accepted' and reply['result']['tasks'][0]['state'] == state
    assert s.client.call('prepare_selected', intent)['state'] == 'accepted'
    assert service.intake.take() is None and not worker.next_action()
    assert sent == ([] if existing else [('magnet:?xt=urn:btih:' + HASH, DEST)])
    assert next(service.queue.ledger.records())['managed'] is not existing
    if native:
        record, = service.queue.ledger.records()
        evidence = record['qualification']
        assert evidence['probe_method'] == 'matroska_container_header'
        assert evidence['video_codec'] == 'hevc' and evidence['duration'] == 1900
        assert 'media_profile' not in evidence
    publish(service.queue, s.client.index_path, ACCOUNT, account_scope=s.scope)
    service.resolve_lane = ResolveLane(PreparedResolver(service.queue, ACCOUNT, provider))
    probe = ReadyProbe(s.media, verify=s.client.verified_entry)
    assert probe.poll(HASH, FILES[0], lambda: False, time.monotonic() + 3)
    assert probe.ready[1]['video_context']['selected'] == intent['selected']
    assert probe.ready[2]['state'] == 'selected'
    # The account still owns the cloud file after task-only deletion.
    before = service.queue.generation()
    service.queue.retire_offline(ACCOUNT, DEST, HASH, False)
    assert service.queue.generation() == before
    assert service.queue.db.execute('SELECT COUNT(*) FROM prepared_bindings').fetchone()[0] == 1
    service.queue.retire_offline(ACCOUNT, DEST, HASH, True)
    assert service.queue.generation() == before + 1
    assert not service.queue.db.execute('SELECT 1 FROM prepared_bindings').fetchone()


def test_retire_acknowledged_task_releases_slot_and_ignores_late_poll(scene):
    s = scene
    s.select()
    s.client.call('prepare_selected', s.intent)
    intent = s.service.intake.take()
    targets = s.service._validate(intent)
    s.service._complete('intent', intent, targets)
    queue = s.service.queue
    task, = queue.due()
    assert queue.begin_submission(task['id'], 1000000, 900000)
    queue.submitted(task['id'], True)
    s.clock[0] += 6
    worker = PreparationWorker(queue, None, lambda *_: None)
    pending = worker.next_action()
    assert pending.kind == 'poll'
    queue.retire_offline(ACCOUNT, DEST, 'f'*40, True)
    assert queue.status(task['id'])['state'] == 'submitted'
    queue.retire_offline(ACCOUNT, DEST, HASH, False)
    assert not worker.complete(pending, {'ok': True})
    assert queue.status(task['id'])['state'] == 'suppressed'
    assert not list(queue.due())
    request, selection = targets[0]
    with pytest.raises(ValueError):
        queue.request(dict(request, purpose='current'), selection)
    fresh = queue.request(request, dict(selection, request_id='f'*32))
    assert not fresh['existing'] and fresh['task_id'] != task['id']
