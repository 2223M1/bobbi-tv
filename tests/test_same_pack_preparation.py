"""Real Session/SQLite/qualification/atomic projection, with local provider replies."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import PurePosixPath

import pytest

from bobbi_core import prepared_index, torrent_metadata
from bobbi_core.catalog_identity import Catalog
from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.metadata_cache import SELECTED_BACKEND, normalized
from bobbi_core.preparation import verified_pack_origin
from bobbi_core.preparation_host import Lease, Session
from bobbi_core.preparation_worker import PreparationWorker
from bobbi_core.prepared_qualification import qualification_token
from bobbi_platform.instance_lock import InstanceLock
from test_accounts import credential, logged_in
from test_anime_pack_track_labels import DETAILS, TITLE, observed_pack
from test_series_release_identity import PACK, intent, pack_metadata


ACCOUNT = 'b' * 64
DESTINATION = '/115open/fixture'
COORDINATES = [(1, i) for i in range(1, 14)] + [(0, i) for i in range(1, 4)]
_LOOKUP = Catalog.lookup


def edition(group, episode):
    """Preserve the observed file-ID namespace while reversing the file table."""
    from bobbi_core.episode_sequence import build_sequence
    from test_episode_sequence import numbered_edition
    if group == 'kamigami':
        info, release, key = observed_pack(), TITLE, 'c'
        videos = [row for row in info['file_stats'] if row['path'].lower().endswith('.mkv')]
    else:
        info, release, key = pack_metadata(), PACK, 'd'
        videos = info['file_stats'][3:51:3]
    selected = videos[episode - 1]
    body, catalog = intent(DETAILS, episode, release, selected)
    catalog['episode_sequence'] = build_sequence(*numbered_edition())
    info['file_stats'].reverse()
    info['hash'] = key * 40
    body.update(request_id=key * 32, purpose='manual')
    body['selected']['source_info_hash'] = info['hash']
    metadata = dict(normalized(info)[0], backend=SELECTED_BACKEND)
    return body, metadata, videos, catalog


class Cloud:
    session = None

    def __init__(self):
        self.account = ACCOUNT
        self.jobs, self.files, self.probes, self.adds = [], {}, [], []
        self.folders = {'/115open': [dict(file_id='destination', path=DESTINATION, directory=True)],
                        DESTINATION: []}
        self.blocked = set()
        self.lookups = 0

    def add(self, metadata):
        source = metadata['hash']
        root_name = metadata['file_stats'][0]['path'].split('/')[0]
        root = DESTINATION + '/' + root_name
        self.jobs.append(dict(info_hash=source, status=2, file_id=source, parent_id='destination'))
        self.folders[DESTINATION].append(dict(file_id=source, name=root_name, path=root, directory=True))
        for row in metadata['file_stats']:
            key = source + '-' + str(row['id'])
            path = PurePosixPath(DESTINATION) / row['path']
            item = dict(file_id=key, name=path.name, path=str(path), directory=False, bytes=row['length'])
            self.files[key] = item
            self.folders.setdefault(str(path.parent), []).append(item)

    def account_scope(self):
        return self.account

    def offline_tasks(self, destination):
        assert destination == DESTINATION
        self.lookups += 1
        return deepcopy(self.jobs)

    def identified_files(self, path):
        return self.folders[path]

    def add_offline(self, *args):
        self.adds.append(args)
        pytest.fail('A completed pack cannot authorize another cloud submission')

    def url(self, provider, item):
        self.probes.append(item['file_id'])
        if item['file_id'] in self.blocked:
            raise TimeoutError('private-provider-detail')
        return 'http://127.0.0.1:19798/fixture'


class Harness:
    """Drive the real single IO lane. Only the clock and network are replaced."""

    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path
        self.accounts, self.scope = logged_in(tmp_path)
        self.now, self.playing, self.current = 1000., True, True
        self.cloud = Cloud()
        self.metadata, self.lookups, self.reports = {}, [], []
        token, key = tmp_path / 'token', tmp_path / 'tmdb'
        token.write_text('fixture')
        key.write_text('fixture')
        self.config = dict(account=ACCOUNT, destination=DESTINATION,
            cd2_endpoint='http://127.0.0.1:19798', torrserver_endpoint='http://127.0.0.1:8090',
            cd2_token_file=str(token), tmdb_api_key_file=str(key),
            download_capability='GetDownloadUrlPath')
        monkeypatch.setattr(torrent_metadata, 'registered_metadata', self.registered)
        monkeypatch.setattr(Catalog, 'lookup', lambda _, media: self.catalog)
        self.open()

    def registered(self, client, endpoint, source, cancelled, *, selected, **kwargs):
        if cancelled():
            raise TimeoutError('Metadata recovery paused')
        self.lookups.append((source, selected))
        if not selected:
            raise ValueError('Ordinary automatic preparation must reject MatriX.147')
        return deepcopy(self.metadata[source])

    def open(self):
        lease = Lease(self.accounts, self.scope, lambda: self.current)
        s = self.service = Session(self.root, self.config, lease, lambda: self.playing, self.reports.append,
            lock_factory=InstanceLock, owner_call=lambda _: None, subtitle_exporter=lambda *_: None)
        self.queue, self.db = s.queue, s.queue.db
        s.queue.now = s.intake.now = s.ledger.now = lambda: self.now
        s.provider = s.packs.provider = self.cloud
        qualifier = CloudQualifier(None, self.config['cd2_endpoint'], 'GetDownloadUrlPath',
            inspect=lambda *_: dict(duration=1500, read_bytes=200, probe_sha256='f' * 64,
                                    streams=[dict(codec_type='video', codec_name='hevc')]))
        qualifier.download_url = self.cloud.url
        s.worker = PreparationWorker(self.queue, self.cloud, qualifier)
        s.readiness.begin()
        s.readiness.complete(account=ACCOUNT)
        s.subtitles.next_action = s.direct_queue.next_action = s.profile_work.next_action = lambda: None

    def restart(self):
        self.service.close()
        self.open()

    def tick(self):
        s = self.service
        if s.future is not None:
            s.future.exception(timeout=5)
        s.next_work = s.next_publish = 0
        s.tick()
        self.now += 1

    def until(self, done):
        for _ in range(80):
            self.tick()
            if done():
                return
        pytest.fail('No expected owner result: ' + repr(self.reports))

    def drain(self):
        self.until(lambda: self.service.future is None)

    def count(self):
        return self.db.execute('SELECT COUNT(*) FROM prepared_bindings').fetchone()[0]

    def published(self):
        value = prepared_index.load(self.service.snapshot_path, account_current=self.accounts.is_current)
        return [source for title in value['titles'] for source in title['sources']]

    def select(self, group='kamigami', episode=1):
        body, table, videos, self.catalog = edition(group, episode)
        source = table['hash']
        self.metadata[source] = table
        self.cloud.add(table)
        before = self.count()
        assert self.service.dispatch('prepare_selected', body)['state'] == 'queued'
        self.until(lambda: self.count() > before)
        receipt = self.service.intake.status(body['request_id'])
        task, = receipt['result']['tasks']
        assert task['media_id'] == f'tmdb:tv:34121:s1:e{episode}'
        assert len(self.published()) == before + 1
        assert self.cloud.probes[-1] == source + '-' + str(videos[episode - 1]['id'])
        assert self.service.dispatch('prepare_selected', body) == receipt
        return task['task_id'], source, videos, body


@pytest.fixture
def rig(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    try:
        yield h
    finally:
        h.service.close()


@pytest.mark.parametrize('backend', ['MatriX.144.1', SELECTED_BACKEND])
def test_reselecting_another_episode_survives_a_localised_torrent_label(rig, backend):
    first, table, videos, rig.catalog = edition('dbd', 1)
    if backend != SELECTED_BACKEND:
        table.pop('backend')
    rig.metadata[table['hash']] = table
    rig.cloud.add(table)
    assert rig.service.dispatch('prepare_selected', first)['state'] == 'queued'
    rig.until(lambda: rig.count() == 1)
    cache = rig.service.metadata_cache
    path = cache.root / (table['hash'] + ('.147.json' if backend == SELECTED_BACKEND else '.json'))
    original = path.read_bytes()
    # The title is assigned by the indexer. Selecting the same torrent from
    # a different locale must preserve the first subtitle release receipt.
    second, _, _, _ = edition('dbd', 2)
    second['request_id'] = 'e' * 32
    table['title'] = PACK
    assert table['title'] != json.loads(original)['metadata']['title']
    assert rig.service.dispatch('prepare_selected', second)['state'] == 'queued'
    rig.drain()
    result = rig.service.intake.status(second['request_id'])
    assert result['state'] == 'accepted', result
    assert result['result']['tasks'][0]['media_id'] == 'tmdb:tv:34121:s1:e2'
    assert not rig.cloud.adds and len(rig.cloud.jobs) == 1
    assert path.read_bytes() == original
    assert cache.load_release(table['hash'], json.loads(original)['sha256'])['file_stats'] == table['file_stats']
    e2, = [item for item in rig.published() if item['episode'] == 2]
    assert e2['video_context']['selected']['torrent_file_id'] == videos[1]['id']


def test_two_completed_packs_select_first_then_neighbours_then_idle_with_no_add(rig):
    original, tables = {}, {}
    for group, anchor in (('kamigami', 1), ('dbd', 13)):
        task, source, videos, body = rig.select(group, anchor)
        original[source] = body
        tables[source] = videos
        rig.drain()
        assert rig.count() == 3 * len(original)
        assert rig.cloud.probes[-3:] == [source + '-' + str(row['id']) for row in videos[anchor - 1:anchor + 2]]
        assert len(rig.service.intake.status(body['request_id'])['result']['tasks']) == 1
        assert rig.queue.status(task)['reserved_bytes'] == sum(row['length'] for row in rig.metadata[source]['file_stats'])
        assert rig.service.metadata_cache.load(source) is None
    initial = {item['key']: item['prepared_qualification'] for item in rig.published()}
    rig.playing = False
    rig.until(lambda: rig.count() >= 10)
    rig.restart()
    rig.drain()
    assert not rig.reports
    sources = rig.published()
    assert rig.count() == len(sources) == len(set(rig.cloud.probes)) == 32
    assert len(set(item['video_context']['key'] for item in sources)) == 32
    assert len(set(item['prepared_version_key'] for item in sources)) == 2
    assert all(not item['managed'] for item in rig.queue.ledger.records())
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2
    assert not rig.cloud.adds and len(rig.lookups) == 2
    for item in sources:
        source = item['prepared_source_info_hash']
        episode = COORDINATES.index((item['season'], item['episode']))
        file = tables[source][episode]
        assert item['video_context']['selected'] == dict(source_info_hash=source, torrent_file_id=file['id'],
            torrent_path=file['path'], torrent_file_bytes=file['length'])
        assert item['prepared_qualification'] == initial.get(item['key'], item['prepared_qualification'])
        record = rig.queue.ledger.get(item['key'])
        assert qualification_token(rig.queue, record, source) == item['prepared_qualification']
        task = rig.db.execute('SELECT task FROM prepared_bindings WHERE resource=?', (item['key'],)).fetchone()[0]
        assert verified_pack_origin(rig.db, task, record['media_id'], record['version_key']) == original[source]
        proof = json.loads(rig.db.execute('SELECT payload FROM preparation_targets WHERE task=? AND media_id=?',
                                          (task, record['media_id'])).fetchone()[0])['_selection']
        assert proof['work_identity']['following'] == [list(row) for row in COORDINATES[episode + 1:episode + 3]]
        assert item['following'] == proof['work_identity']['following']
        assert '_selection' not in item and 'work_identity' not in item
        assert rig.service.subtitles._target(item['key'], rig.queue.status(task)) == (
            proof['metadata_sha256'], True, SELECTED_BACKEND)


@pytest.mark.parametrize('failure', ['timeout', 'changed_size'])
def test_a_single_backoff_survives_restart_without_blocking_the_next_file(rig, failure):
    task, source, videos, _ = rig.select()
    second = source + '-' + str(videos[1]['id'])
    if failure == 'timeout':
        rig.cloud.blocked.add(second)
    else:
        rig.cloud.files[second]['bytes'] += 1
    rig.until(lambda: rig.db.execute('SELECT 1 FROM preparation_target_schedule WHERE retry_at>0').fetchone())
    retry = rig.db.execute('SELECT MAX(retry_at) FROM preparation_target_schedule').fetchone()[0]
    rig.restart()
    rig.drain()
    assert rig.now < retry and [r['episode'] for r in rig.published()] == [1, 3]
    assert rig.queue.status(task)['state'] == 'mapping'
    rig.cloud.blocked.clear()
    rig.cloud.files[second]['bytes'] = videos[1]['length']
    rig.now = retry
    rig.drain()
    assert sorted(r['episode'] for r in rig.published()) == [1, 2, 3]
    assert not rig.cloud.adds
    assert 'private-provider-detail' not in str(rig.reports)


@pytest.mark.parametrize('cache', ['present', 'registered', 'changed'])
def test_old_manual_ledger_reconstructs_only_the_accepted_file_table(rig, cache):
    task, source, videos, _ = rig.select('dbd', 13)
    # Stop after the single foreground publication. Discard uncommitted IO.
    rig.service.future.result(timeout=5)
    rig.db.executescript("""DROP TABLE preparation_pack_jobs;
        DROP TABLE preparation_target_schedule;
        DELETE FROM settings WHERE key='extension:preparation-pack:schema';""")
    database = rig.queue.ledger.path
    previous = set(database.parent.glob(database.name + '.pre-extension-*'))
    rig.db.execute("""UPDATE preparation_targets SET payload=json_remove(payload,
        '$._selection.metadata_backend','$._selection.work_identity.following',
        '$._selection.work_identity.sequence_sha256','$._selection.work_identity.release_number')""")
    if cache != 'present':
        (rig.service.metadata_cache.root / (source + '.147.json')).unlink()
    if cache == 'changed':
        rig.metadata[source]['file_stats'][0]['length'] += 1
    rig.playing = False
    rig.restart()
    backup, = set(database.parent.glob(database.name + '.pre-extension-*')) - previous
    assert backup.stat().st_size > 0 and rig.db.execute('PRAGMA foreign_key_check').fetchall() == []
    rig.drain()
    assert rig.count() == (1 if cache == 'changed' else 16)
    assert rig.lookups == [(source, True)] * (1 if cache == 'present' else 2)
    assert rig.service.metadata_cache.load(source) is None
    assert not rig.cloud.adds and rig.queue.status(task)['attempts'] == 0
    if cache != 'changed':
        proof = json.loads(rig.db.execute("SELECT payload FROM preparation_targets WHERE media_id LIKE '%:s1:e13'")
                           .fetchone()[0])['_selection']
        assert proof['work_identity']['following'] == [[0, 1], [0, 2]]
        assert proof['file'] == videos[12]


@pytest.mark.parametrize('late', ['delete', 'delete_with_files', 'account', 'profile', 'digest', 'root'])
def test_outstanding_page_cannot_survive_revocation_or_a_changed_task(rig, late):
    task, source, _, _ = rig.select()
    s = rig.service
    assert s.owner[0] == 'pack' and s.future.result(timeout=5)['targets']
    if late.startswith('delete'):
        rig.queue.retire_offline(ACCOUNT, DESTINATION, source, late == 'delete_with_files')
    elif late == 'account':
        old = rig.scope
        rig.scope = rig.accounts.install(credential(), rig.accounts.logout(old))
        assert not rig.accounts.is_current(old)
    elif late == 'profile':
        rig.current = False
        assert not s.lease.valid()
        rig.current = True
    elif late == 'digest':
        rig.db.execute("UPDATE preparation_targets SET payload=json_set(payload,'$._selection.metadata_sha256',?)",
                       ('f' * 64,))
    else:
        rig.db.execute("UPDATE tasks SET payload=json_set(payload,'$.provider_observation.file_id','another')")
    if late in ('account', 'profile'):
        with pytest.raises(RuntimeError, match='REVOKED'):
            rig.tick()
    else:
        rig.tick()
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 1
    assert not rig.cloud.adds
    if late == 'account':
        assert not rig.published()
        rig.restart()
        rig.drain()
        assert rig.count() == 0


@pytest.mark.parametrize('changed', ['source', 'account', 'destination', 'hash', 'root', 'parent', 'duplicate', 'missing'])
def test_old_completion_requires_a_fresh_unique_cloud_task(rig, changed):
    task, _, _, _ = rig.select()
    rig.restart()
    if changed == 'source':
        rig.db.execute("UPDATE tasks SET payload=json_set(payload,'$.provider_observation.source_info_hash',?)",
                       ('e' * 40,))
    elif changed == 'account':
        rig.cloud.account = 'e' * 64
    elif changed == 'destination':
        rig.db.execute("UPDATE tasks SET destination='/115open/other'")
    elif changed == 'missing':
        rig.cloud.jobs.clear()
    elif changed == 'duplicate':
        rig.cloud.jobs *= 2
    else:
        field = {'hash': 'info_hash', 'root': 'file_id', 'parent': 'parent_id'}[changed]
        rig.cloud.jobs[0][field] = 'different'
    rig.drain()
    assert rig.count() == 1
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 1
    assert not rig.cloud.adds and rig.queue.status(task)['attempts'] == 0


def test_foreground_timeout_still_allows_different_files_to_be_verified(rig):
    body, table, videos, rig.catalog = edition('kamigami', 1)
    source = table['hash']
    rig.metadata[source] = table
    rig.cloud.add(table)
    rig.cloud.blocked.add(source + '-' + str(videos[0]['id']))
    rig.service.dispatch('prepare_selected', body)
    rig.drain()
    assert [row['episode'] for row in rig.published()] == [2, 3]
    assert rig.cloud.probes == [source + '-' + str(row['id']) for row in videos[:3]]
    rig.playing = False
    rig.drain()
    assert rig.count() == 15 and len(set(rig.cloud.probes)) == 16
    assert rig.now < rig.db.execute('SELECT MAX(retry_at) FROM preparation_target_schedule').fetchone()[0]
    assert not rig.cloud.adds


def test_idle_page_yields_to_playback_and_resumes_without_skipping_after_restart(rig):
    rig.select()
    rig.drain()
    assert rig.count() == 3
    rig.playing = False
    rig.tick()
    assert rig.service.owner[0] == 'pack'
    assert len(rig.service.future.result(timeout=5)['targets']) == 4
    rig.playing = True
    rig.drain()
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 3
    rig.restart()
    rig.playing = False
    rig.drain()
    assert rig.count() == len(rig.cloud.probes) == 16 and not rig.cloud.adds


def test_new_click_and_its_neighbours_lead_an_older_partly_harvested_pack(rig):
    rig.select('kamigami')
    rig.drain()
    rig.playing = False
    rig.tick()
    assert rig.service.owner[0] == 'pack'
    assert rig.service.future.result(timeout=5)['targets']
    _, source, videos, _ = rig.select('dbd', 13)
    rig.until(lambda: rig.count() == 6)
    assert rig.cloud.probes[3:6] == [source + '-' + str(row['id']) for row in videos[12:15]]
    assert not rig.cloud.adds


def test_provider_account_changed_during_a_probe_cannot_publish_that_file(rig):
    rig.select()
    s = rig.service
    read = s.worker.qualifier.inspect
    def changed(*args):
        rig.cloud.account = 'f' * 64
        return read(*args)
    s.worker.qualifier.inspect = changed
    rig.drain()
    assert rig.count() == 1 and len(list(rig.queue.ledger.records())) == 1
    assert not rig.cloud.adds


@pytest.mark.parametrize('phase', ['queued', 'validating'])
def test_an_older_click_cannot_reopen_a_task_after_confirmed_deletion(rig, phase):
    task, source, _, body = rig.select()
    s = rig.service
    request = dict(body, request_id='a' * 32)
    assert s.dispatch('prepare_selected', request)['state'] == 'queued'
    if phase == 'validating':
        rig.until(lambda: s.owner and s.owner[0] == 'intent')
        assert s.future.result(timeout=5)
    rig.queue.retire_offline(ACCOUNT, DESTINATION, source, True)
    rig.drain()
    assert s.intake.status(request['request_id'])['state'] == 'failed'
    assert rig.queue.status(task)['state'] == 'suppressed'
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
    assert not rig.count() and not rig.cloud.adds


def test_full_metadata_cache_retains_only_this_live_manual_table(rig, monkeypatch):
    monkeypatch.setattr(rig.service.metadata_cache, 'store', lambda _: False)
    task, source, _, body = rig.select()
    rig.drain()
    assert rig.count() == 3 and rig.lookups == [(source, True)]
    assert rig.service.packs.held_table(body['request_id']) == rig.metadata[source]
    assert rig.service.packs.held_table('e' * 32) is None
    assert rig.service.metadata_cache.load(source, backend=SELECTED_BACKEND) is None
    assert rig.reports == ['PREPARATION_METADATA_CACHE_PINNED']
    assert rig.queue.status(task)['attempts'] == 0


def test_playback_does_not_reactivate_cold_metadata_or_consume_the_idle_attempts(rig):
    _, source, _, _ = rig.select()
    rig.service.future.result(timeout=5)
    (rig.service.metadata_cache.root / (source + '.147.json')).unlink()
    rig.restart()
    rig.drain()
    assert rig.count() == 1 and len(rig.lookups) == 1
    for _ in range(4):
        rig.now += 600
        rig.drain()
    assert rig.count() == 1 and len(rig.lookups) == 1
    rig.playing = False
    rig.drain()
    assert rig.count() == 16 and len(rig.lookups) == 2
    assert not rig.cloud.adds


def test_147_proof_cannot_downgrade_even_to_an_identical_144_file_table(rig, monkeypatch):
    _, source, _, _ = rig.select()
    rig.service.future.result(timeout=5)
    (rig.service.metadata_cache.root / (source + '.147.json')).unlink()
    table = deepcopy(rig.metadata[source])
    table.pop('backend')
    assert rig.service.metadata_cache.store(table)
    rig.playing = False
    rig.restart()
    monkeypatch.setattr(torrent_metadata, 'registered_metadata', lambda *a, **k: table)
    rig.drain()
    assert rig.count() == 1
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 1
    assert rig.service.metadata_cache.load(source) == table


def test_a_conflicting_special_page_cannot_produce_regular_fourteen_or_bare_specials(rig):
    from bobbi_core.episode_sequence import build_sequence
    from test_episode_sequence import numbered_edition
    rig.select('dbd', 13)
    rig.service.future.result(timeout=5)
    details, pages = numbered_edition()
    pages[0]['episodes'][0]['id'] += 200
    rig.catalog['episode_sequence'] = build_sequence(details, pages)
    rig.playing = False
    rig.restart()
    rig.until(lambda: rig.db.execute("SELECT 1 FROM preparation_pack_jobs WHERE retry_at<0").fetchone())
    rig.drain()
    assert sorted((r['season'], r['episode']) for r in rig.published()) == COORDINATES[:13]
    assert not rig.cloud.adds


@pytest.mark.parametrize('case', ['same_file', 'same_path', 'version', 'bytes', 'table', 'task'])
def test_append_cannot_reuse_another_episode_or_create_a_task(rig, case):
    task, _, _, _ = rig.select()
    result = rig.service.future.result(timeout=5)
    request, selected, rank = deepcopy(result['targets'][0])
    old = json.loads(rig.db.execute('SELECT payload FROM preparation_targets').fetchone()[0])
    if case == 'same_file':
        selected['file']['id'] = old['_selection']['file']['id']
    elif case == 'same_path':
        selected['file']['path'] = old['_selection']['file']['path']
    elif case == 'version':
        request = dict(old)
        selected = request.pop('_selection')
        request['version_key'] = 'e' * 64
    elif case == 'bytes':
        request['bytes_required'] += 1
    elif case == 'table':
        selected['metadata_sha256'] = 'e' * 64
    else:
        task = 'f' * 32
    with pytest.raises(ValueError):
        rig.queue.request(request, selected, existing_task=task, target_rank=rank)
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_targets').fetchone()[0] == 1
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1


def test_missing_original_receipt_cannot_authorize_147_sibling_subtitles(rig):
    task, _, _, body = rig.select()
    rig.drain()
    sibling = next(row for row in rig.published() if row['episode'] == 2)
    record = rig.queue.ledger.get(sibling['key'])
    rig.db.execute("UPDATE preparation_intents SET result='{}' WHERE id=?", (body['request_id'],))
    assert not verified_pack_origin(rig.db, task, record['media_id'], record['version_key'])
    with pytest.raises(ValueError):
        rig.service.subtitles._target(sibling['key'], rig.queue.status(task))


@pytest.mark.parametrize('missing', [False, True])
def test_147_sibling_subtitle_cannot_substitute_an_identical_table_from_144(rig, missing):
    from bobbi_core.subtitle_preparation import SubtitlePreparation
    _, source, _, _ = rig.select()
    rig.drain()
    worker, cache = rig.service.subtitles, rig.service.metadata_cache
    first, second, _ = rig.published()
    worker._record(first['key'], first['video_context']['key'], 'MANUAL_SELECTION', 0, {})
    other = dict(rig.metadata[source], title='Other release label')
    other.pop('backend')
    assert cache.store(other)
    if missing:
        (cache.root / (source + '.147.json')).unlink()
    action = SubtitlePreparation.next_action(worker)
    assert action['resource'] == second['key']
    if not missing:
        expected = sha256(normalized(rig.metadata[source])[1]).hexdigest()
        assert action['selection']['metadata_sha256'] == expected
    else:
        assert action['kind'] == 'metadata_recovery' and action['backend'] == SELECTED_BACKEND
        assert worker.complete(action, dict(state='METADATA', metadata=other))
        row = rig.db.execute('SELECT state,detail FROM subtitle_preparation WHERE resource=?', (second['key'],)).fetchone()
        assert row['state'] == 'METADATA_UNAVAILABLE'
        assert json.loads(row['detail'])['reason'] == 'REGISTERED_METADATA_CHANGED'


@pytest.mark.parametrize('video_count', [1, 2])
def test_sparse_catalogue_does_not_poll_the_cloud_for_each_absent_episode(rig, video_count):
    from bobbi_core.episode_sequence import build_sequence
    from test_episode_sequence import series
    from test_selected_115_preparation import FILES
    details, pages = series(84, (800,))
    details.update(name='Series', first_air_date='2020-01-01')
    body, rig.catalog = intent(details, 1, 'Series [Group]', FILES[0])
    rig.catalog['episode_sequence'] = build_sequence(details, pages)
    source = body['selected']['source_info_hash']
    rows = FILES[:video_count] + [dict(id=99, path='Series/Series S01E01.zh.ass', length=5000)]
    table = dict(hash=source, title='Series', backend=SELECTED_BACKEND, file_stats=rows)
    rig.metadata[source] = table
    rig.cloud.add(table)
    rig.playing = False
    rig.service.dispatch('prepare_selected', dict(body, purpose='manual'))
    rig.until(lambda: rig.db.execute("SELECT 1 FROM preparation_pack_jobs WHERE retry_at<0").fetchone())
    assert rig.count() == video_count
    assert rig.cloud.lookups <= 5 and not rig.cloud.adds


def test_old_unbound_window_recovers_receipt_order_across_the_tenth_episode(rig):
    body, table, videos, rig.catalog = edition('kamigami', 8)
    table.pop('backend')
    source = table['hash']
    rig.cloud.add(table)
    s = rig.service
    assert s.metadata_cache.store(table)
    assert s.dispatch('prepare', dict(body, purpose='current'))['state'] == 'queued'
    current = s.intake.take()
    s._complete('intent', current, s._validate(current))
    task = s.intake.status(body['request_id'])['result']['tasks'][0]['task_id']
    assert rig.queue.begin_submission(task, 10 ** 12, 10 ** 12)
    rig.queue.submitted(task, True)
    rig.queue.observe(task, dict(account=ACCOUNT, destination=DESTINATION, source_info_hash=source,
                                 state='finished', file_id=source, parent_id='destination'))
    rig.db.execute('DELETE FROM preparation_pack_jobs')
    rig.db.execute('DELETE FROM preparation_target_schedule')
    rig.now += 20
    rig.restart()
    rig.drain()
    assert rig.cloud.probes == [source + '-' + str(row['id']) for row in videos[7:10]]
    assert rig.queue.status(task)['attempts'] == 1
    assert not rig.cloud.adds and all(row['managed'] for row in rig.queue.ledger.records())


def test_a_late_media_probe_cannot_publish_a_replaced_target(rig):
    task, _, _, _ = rig.select()
    rig.tick()
    s = rig.service
    assert s.owner[0] == 'worker' and s.owner[1].kind == 'qualify'
    assert s.future.result(timeout=5)['qualified']
    rig.db.execute("""UPDATE preparation_targets SET payload=json_set(payload,'$._selection.request_id',?)
        WHERE task=? AND media_id LIKE '%:e2'""", ('a' * 32, task))
    rig.tick()
    assert rig.count() == 1 and len(rig.published()) == 1 and not rig.cloud.adds


@pytest.mark.parametrize('purpose, expected', [('current', 3), ('next', 1)])
def test_new_ledger_reuses_an_external_series_task_before_any_capacity_or_submission(rig, purpose, expected):
    body, table, _, rig.catalog = edition('kamigami', 1)
    table.pop('backend')
    rig.cloud.add(table)
    assert rig.service.metadata_cache.store(table)
    assert rig.service.dispatch('prepare', dict(body, purpose=purpose))['state'] == 'queued'
    rig.drain()
    assert rig.count() == expected and all(not item['managed'] for item in rig.queue.ledger.records())
    assert rig.cloud.lookups == 1 + expected  # One admission check, one fresh mapping per published file.
    assert not rig.cloud.adds and not rig.reports
    task, = rig.db.execute('SELECT id FROM tasks')
    assert rig.queue.status(task[0])['attempts'] == 0


@pytest.mark.parametrize('fault', ['timeout', 'ambiguous', 'changed_account'])
def test_failed_existing_task_check_cannot_fall_through_to_submit(rig, fault, monkeypatch):
    body, table, _, rig.catalog = edition('kamigami', 1)
    table.pop('backend')
    rig.cloud.add(table)
    assert rig.service.metadata_cache.store(table)
    if fault == 'timeout':
        def unavailable(*_):
            raise TimeoutError('private')
        monkeypatch.setattr(rig.cloud, 'offline_tasks', unavailable)
    elif fault == 'ambiguous':
        rig.cloud.jobs *= 2
    else:
        rig.cloud.account = 'f' * 64
    monkeypatch.setattr(rig.cloud, 'space', lambda *_: pytest.fail('No confirmed absence'), raising=False)
    rig.service.dispatch('prepare', dict(body, purpose='current'))
    rig.drain()
    assert rig.count() == 0 and not rig.cloud.adds
    assert rig.db.execute('SELECT attempts FROM tasks').fetchone()[0] == 0


def protect_playback(rig, index, fault=None):
    """The ordinary resident resource sample, never an advance IPC message."""
    entry, = [row for row in rig.published() if (row['season'], row['episode']) == COORDINATES[index - 1]]
    s = rig.service
    lane = s.protection_lane
    resource = entry['key']
    request = format(index, '032x')
    url = 'http://127.0.0.1:19798/session-' + request
    if fault != 'unarmed':
        lane.protection.arm(dict(
            body=dict(request_id=request, source_info_hash=entry['prepared_source_info_hash']),
            file=s.ledger.get(resource)), playback_url=url)
    snapshot = dict(state='playing', request_id=request, resource_id=resource,
                    url_sha256=sha256(url.encode()).hexdigest())
    if fault == 'unknown':
        snapshot = dict(state='unknown')
    elif fault in ('request_id', 'resource_id', 'url_sha256'):
        snapshot[fault] = 'other'
    def owner(operation):
        assert operation == {'operation': 'resource_snapshot'}
        return snapshot
    if lane.future:
        lane.future.result(timeout=5)
        lane.tick()
    s.owner_call = owner
    lane.due = 0
    lane.tick()
    lane.future.result(timeout=5)
    lane.tick()
    if fault == 'expired':
        now = lane.clock()
        lane.clock = lambda: now + 11
        lane.due = now + 16
    return request, resource


@pytest.mark.parametrize('group', ['kamigami', 'dbd'])
def test_continuous_opt_out_playback_rolls_only_the_existing_pack_through_all_specials(rig, group):
    task, source, videos, body = rig.select(group)
    rig.drain()
    for n in range(1, 17):
        if n in (7, 14):
            rig.restart()
            rig.drain()
        active = protect_playback(rig, n)
        assert rig.service.protection_lane.active_file() == active
        rig.drain()
        assert rig.count() == min(n + 2, 16)
        assert rig.db.execute('SELECT COUNT(*) FROM preparation_intents').fetchone()[0] == 1
        assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
    assert rig.cloud.probes == [source + '-' + str(row['id']) for row in videos]
    assert len(rig.service.intake.status(body['request_id'])['result']['tasks']) == 1
    assert not rig.cloud.adds and not rig.queue.status(task)['attempts'] and not rig.reports
    assert rig.lookups == [(source, True)] and rig.playing
    lookups, generation = rig.cloud.lookups, rig.queue.generation()
    rig.playing = False
    rig.drain()
    assert rig.cloud.lookups == lookups and rig.queue.generation() == generation


@pytest.mark.parametrize('fault', ['unknown', 'unarmed', 'request_id', 'resource_id', 'url_sha256', 'expired'])
def test_unconfirmed_player_never_advances_an_opt_out_pack(rig, fault):
    rig.select()
    rig.drain()
    before = rig.cloud.lookups
    protect_playback(rig, 2, fault)
    rig.drain()
    assert rig.service.protection_lane.active_file() is None
    assert rig.count() == 3 and rig.cloud.lookups == before and not rig.cloud.adds


def test_replaced_playback_rejects_a_late_opt_out_window(rig):
    rig.select()
    rig.drain()
    protect_playback(rig, 2)
    rig.tick()
    assert rig.service.owner[0] == 'pack' and rig.service.future.result(timeout=5)['targets']
    protect_playback(rig, 1)
    rig.drain()
    assert rig.count() == 3 and not rig.cloud.adds


def test_transient_failure_rechecks_only_the_still_playing_window_after_backoff(rig):
    rig.select()
    rig.drain()
    protect_playback(rig, 2)
    row = rig.cloud.jobs.pop()
    rig.drain()
    assert rig.count() == 3
    rig.cloud.jobs.append(row)
    rig.drain()
    assert rig.count() == 3
    rig.now += 60
    protect_playback(rig, 2)
    rig.drain()
    assert rig.count() == 4 and not rig.cloud.adds


def test_a_real_in_pack_handoff_can_promote_an_idle_member_without_advancing_the_cursor(rig):
    rig.select()
    rig.drain()
    rig.playing = False
    rig.tick()
    rig.tick()
    assert rig.service.owner[0] == 'worker'
    rig.playing = True
    rig.drain()
    assert rig.count() == 4
    position = rig.db.execute('SELECT position FROM preparation_pack_jobs').fetchone()[0]
    assert position == 4
    protect_playback(rig, 3)
    rig.drain()
    assert rig.count() == 5 and rig.db.execute('SELECT position FROM preparation_pack_jobs').fetchone()[0] == position
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_intents').fetchone()[0] == 1
    assert not rig.cloud.adds


@pytest.mark.parametrize('current', [1, 8])
@pytest.mark.parametrize('restart', [False, True])
def test_older_automatic_window_cannot_demote_a_click_during_download(rig, monkeypatch, current, restart):
    auto, table, videos, rig.catalog = edition('kamigami', current)
    table.pop('backend')
    auto['purpose'] = 'current'
    manual = dict(edition('kamigami', 8)[0], request_id='a' * 32)
    monkeypatch.setattr(torrent_metadata, 'registered_metadata', lambda *a, **kw: deepcopy(table))
    rig.cloud.add(table)
    rig.cloud.jobs[0]['status'] = 1
    rig.service.dispatch('prepare', auto)
    rig.service.dispatch('prepare_selected', manual)
    rig.until(lambda: rig.service.intake.status(auto['request_id'])['state'] == 'accepted')
    if restart:
        rig.restart()
    target = 'tmdb:tv:34121:s1:e8'
    anchor = rig.db.execute('SELECT request_id,media_id FROM preparation_pack_jobs').fetchone()
    assert tuple(anchor) == (manual['request_id'], target)
    # Even an older writer's persisted idle rank cannot override a live click.
    rig.db.execute('UPDATE preparation_target_schedule SET priority=3 WHERE media_id=?', (target,))
    rig.cloud.jobs[0]['status'] = 2
    rig.now += 5
    rig.drain()
    assert rig.cloud.probes[0] == table['hash'] + '-' + str(videos[7]['id'])
    assert any(row['episode'] == 8 for row in rig.published()) and not rig.cloud.adds


@pytest.mark.parametrize('damage', ['special', 'truncated', 'partial', 'missing', 'gap'])
def test_catalogue_recovers_the_real_missing_window_without_reprobing_ready_files(rig, monkeypatch, damage):
    from test_catalog_episode_sequence import Source
    from test_episode_sequence import numbered_edition
    source = Source(numbered_edition(), embedded=False)
    source.details.update({key: value for key, value in DETAILS.items() if key != 'seasons'})
    monkeypatch.setattr(Catalog, 'lookup', _LOOKUP)
    monkeypatch.setattr(Catalog, '_get', lambda _, *args: source.fetch(*args))
    if damage == 'missing':
        source.unavailable.add('tv/34121/season/1')
    elif damage == 'gap':
        source.pages[1]['episodes'].pop(4)
    else:
        source.unavailable.add('tv/34121/season/0')
        if damage != 'special':
            count = 1 if damage == 'truncated' else 5
            source.pages[1]['episodes'] = source.pages[1]['episodes'][:count]
    anchor = 13 if damage == 'special' else 1
    task, _, _, _ = rig.select('dbd' if damage == 'special' else 'kamigami', anchor)
    rig.drain()
    rig.playing = False
    if damage != 'special':
        rig.until(lambda: rig.db.execute('SELECT attempts FROM preparation_pack_jobs').fetchone()[0] > 0)
        rig.drain()
        assert rig.count() < 16
        if damage == 'missing':
            for _ in range(5):
                rig.now += 150
                rig.drain()
        assert rig.db.execute('SELECT retry_at FROM preparation_pack_jobs').fetchone()[0] > 0
    source.unavailable.clear()
    source.pages = numbered_edition()[1]
    rig.now += 7200
    rig.restart()
    rig.drain()
    assert rig.count() == len(set(rig.cloud.probes)) == len(rig.cloud.probes) == 16
    assert not rig.cloud.adds and rig.queue.status(task)['attempts'] == 0
    for item in rig.published():
        offset = COORDINATES.index((item['season'], item['episode']))
        assert item['following'] == [list(pair) for pair in COORDINATES[offset + 1:offset + 3]]
    assert rig.db.execute('SELECT retry_at FROM preparation_pack_jobs').fetchone()[0] == -1


@pytest.mark.parametrize('count', [16, 128])
def test_replaying_a_covered_pack_does_not_reharvest_pages_or_rewrite_all_priorities(rig, count, monkeypatch):
    from bobbi_core.pack_selection import PackFiles
    from test_pack_source_intent import show
    body, table, _, _, _, rig.catalog = show((count,), (1, 1), title='Atlas S01')
    for file in table['file_stats']:
        file['path'] = file['path'].replace('Season 1/', '')
    body['selected']['torrent_path'] = table['file_stats'][0]['path']
    table['backend'] = SELECTED_BACKEND
    rig.metadata[table['hash']] = table
    rig.cloud.add(table)
    rig.playing = False
    rig.service.dispatch('prepare_selected', dict(body, purpose='manual'))
    for _ in range(count * 3):
        rig.tick()
        if rig.count() == count:
            break
    rig.drain()
    assert rig.count() == count
    scans = []
    original = PackFiles.__init__
    def counted(obj, videos, *args):
        scans.append(len(videos))
        original(obj, videos, *args)
    monkeypatch.setattr(PackFiles, '__init__', counted)
    first = next(row for row in rig.published() if row['episode'] == 1)
    before = rig.cloud.lookups, rig.queue.generation(), rig.db.total_changes
    rig.playing = True
    message = dict(request_id='b' * 32, resource_id=first['key'], media_id=first['video_context']['media_id'],
        version_key=first['prepared_version_key'], source_info_hash=table['hash'],
        qualification=first['prepared_qualification'])
    assert rig.service.dispatch('advance', message)['state'] == 'queued'
    rig.drain()
    rig.playing = False
    rig.until(lambda: rig.db.execute('SELECT retry_at FROM preparation_pack_jobs').fetchone()[0] < 0)
    assert scans == [count]
    assert not rig.cloud.adds and rig.cloud.lookups == before[0] and rig.queue.generation() == before[1]
    assert rig.db.total_changes - before[2] < 24
