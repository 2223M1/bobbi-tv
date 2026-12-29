"""Real account cache, intake and IO owner. No Kodi, cloud or BT traffic."""
import hashlib
import json
from pathlib import Path
from threading import Event, get_ident

import pytest

from bobbi_core import metadata_cache as cache_module, torrent_metadata
from bobbi_core.metadata_cache import BACKEND, SELECTED_BACKEND, MetadataCache, file_table_digest
from bobbi_core.preparation_host import IntentValidationError
from test_ce2035_preparation_metadata import complete_intent, intent, offline_session
from test_selected_115_preparation import FILES, HASH, scene


def table(n, *, backend=BACKEND, first=1):
    value = dict(hash=f'{n:040x}', title='示例',
                 file_stats=[dict(id=first, path='Series/示例.mkv', length=200),
                             dict(id=first + 1, path='Series/示例.chs.srt', length=50)])
    if backend != BACKEND:
        value['backend'] = backend
    return value


def test_65th_table_evicts_the_least_recent_unpinned_entry_and_reuses_the_index(tmp_path, monkeypatch):
    root = tmp_path / 'metadata'
    scan = cache_module.os.scandir
    calls = []
    def observed(path):
        if Path(path) == root:
            calls.append(path)
        return scan(path)
    monkeypatch.setattr(cache_module.os, 'scandir', observed)
    cache = MetadataCache(root)
    for n in range(64):
        assert cache.store(table(n))
    assert cache.full
    cache.set_pins({table(1)['hash']})
    assert cache.load(table(0)['hash']) == table(0)
    assert cache.store(table(64))
    assert cache.load(table(2)['hash']) is None
    assert cache.load(table(1)['hash']) == table(1)
    for n in range(65, 126):
        assert cache.store(table(n))
    assert cache.load(table(0)['hash']) == table(0)
    assert cache.load(table(125)['hash']) == table(125)
    assert calls == [root]
    assert len(list(root.glob('*.json'))) == 64 and not list(root.glob('*.partial'))
    assert len(cache.take_available()) <= 64


@pytest.mark.parametrize('change', ['id', 'length', 'path', 'order', 'missing'])
def test_new_label_cannot_replace_a_different_file_table(tmp_path, change):
    cache = MetadataCache(tmp_path)
    assert cache.store(table(1))
    replacement = dict(table(1), title='Translated title')
    files = replacement['file_stats']
    if change == 'order':
        files.reverse()
    elif change == 'missing':
        files.pop()
    else:
        files[0][change] = {'id': 9, 'length': 210, 'path': 'Series/different.mkv'}[change]
    with pytest.raises(ValueError, match='immutable'):
        cache.store(replacement)
    assert cache.load(replacement['hash']) == table(1)


def test_successful_read_refreshes_lru_across_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(1)) and cache.store(table(2))
    before = (tmp_path / (table(1)['hash'] + '.json')).read_bytes()
    assert cache.load(table(1)['hash']) == table(1)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(3))
    assert cache.load(table(2)['hash']) is None
    assert (tmp_path / (table(1)['hash'] + '.json')).read_bytes() == before


def test_new_write_after_a_read_survives_clock_skew_and_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(2)) and cache.store(table(3))
    # Filesystem creation times can tie or lag a just-recorded access.
    later = cache_module.time.time_ns() + 60_000_000_000
    monkeypatch.setattr(cache_module.time, 'time_ns', lambda: later)
    assert cache.load(table(2)['hash']) == table(2)
    assert cache.store(table(1))
    cache.close()
    cache = MetadataCache(tmp_path)
    assert cache.store(table(4))
    assert cache.load(table(2)['hash']) is None
    assert cache.load(table(1)['hash']) == table(1)


def test_close_flushes_coalesced_recency_and_reads_do_not_trust_file_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    for n in (1, 2):
        assert cache.store(table(n))
    for n in (1, 2, 1):
        assert cache.load(table(n)['hash']) == table(n)
    cache.close()
    cache = MetadataCache(tmp_path)
    assert cache.store(table(3))
    assert cache.load(table(2)['hash']) is None
    assert cache.load(table(1)['hash']) == table(1)
    path = tmp_path / (table(1)['hash'] + '.json')
    stamp = path.stat().st_mtime_ns
    raw = path.read_bytes()
    changed = raw.replace(b'"length":200', b'"length":201')
    assert changed != raw
    path.write_bytes(changed)
    cache_module.os.utime(path, ns=(stamp, stamp))
    with pytest.raises(ValueError):
        cache.load(table(1)['hash'])


def test_full_pinned_cache_refuses_without_overflow_then_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    for n in (1, 2):
        assert cache.store(table(n))
    cache.set_pins({table(n)['hash'] for n in (1, 2)})
    assert not cache.store(table(3))
    assert len(list(tmp_path.iterdir())) == 2
    assert all(cache.load(table(n)['hash']) == table(n) for n in (1, 2))
    cache.set_pins({table(2)['hash']})
    assert cache.store(table(3))
    assert cache.load(table(1)['hash']) is None
    assert cache.load(table(2)['hash']) == table(2)


def test_namespaces_share_one_budget_without_renumbering_or_granting_automatic_use(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    old, selected = table(1, first=0), table(1, first=7, backend=SELECTED_BACKEND)
    assert cache.store(old) and cache.store(selected)
    sha = file_table_digest(selected['file_stats'])
    # Prior service receipts use JSON's ASCII escaping even for CJK paths.
    assert sha == hashlib.sha256(json.dumps(selected['file_stats'], sort_keys=True,
                                          separators=(',', ':')).encode()).hexdigest()
    assert cache.full and cache.load(old['hash']) == old
    assert cache.load_selected(old['hash'], sha, manual=False) is None
    assert cache.load_selected(old['hash'], sha, manual=True) == selected
    assert cache.store(table(2))
    assert cache.load(old['hash']) is None
    assert cache.load(old['hash'], backend=SELECTED_BACKEND) == selected
    with pytest.raises(ValueError):
        cache.store(table(1, first=9, backend=SELECTED_BACKEND))
    with pytest.raises(ValueError):
        cache.store(table(5, first=0, backend=SELECTED_BACKEND))
    with pytest.raises(ValueError):
        cache.store(table(6, backend='unreviewed'))
    assert len(list(tmp_path.glob('*.json'))) == 2


@pytest.mark.parametrize('size', [1, 2])
def test_new_backend_never_displaces_same_hash_in_the_original_namespace(tmp_path, monkeypatch, size):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', size)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(1))
    if size == 2:
        assert cache.store(table(2))
    selected = table(1, first=7, backend=SELECTED_BACKEND)
    assert cache.store(selected) == (size == 2)
    assert cache.load(selected['hash']) == table(1)
    assert cache.load(table(2)['hash']) is None
    assert len(list(tmp_path.glob('*.json'))) == size


def test_pin_arriving_during_fsync_changes_victim(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(1)) and cache.store(table(2))
    sync = cache_module.os.fsync
    def admitted(fd):
        cache.pin(table(1)['hash'])
        sync(fd)
    monkeypatch.setattr(cache_module.os, 'fsync', admitted)
    assert cache.store(table(3))
    assert cache.load(table(1)['hash']) == table(1)
    assert cache.load(table(2)['hash']) is None


@pytest.mark.parametrize('invalid', ['hash', 'digest', 'backend', 'hardlink', 'malformed'])
def test_never_evict_or_adopt_unproved_documents_or_unrelated_files(tmp_path, monkeypatch, invalid):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    cache = MetadataCache(tmp_path)
    foreign = tmp_path / 'other.json'
    foreign.write_text('not cache data')
    path = tmp_path / (table(1)['hash'] + '.json')
    assert cache.store(table(1))
    doc = json.loads(path.read_bytes())
    if invalid == 'hardlink':
        (tmp_path / 'external').hardlink_to(path)
    elif invalid == 'malformed':
        path.write_text('[1]')
    else:
        if invalid == 'hash':
            doc['metadata']['hash'] = 'a' * 40
        elif invalid == 'backend':
            doc['backend'] = SELECTED_BACKEND
        else:
            doc['sha256'] = 'f' * 64
        path.write_text(json.dumps(doc))
    original = path.read_bytes()
    with pytest.raises(ValueError):
        cache.load(table(1)['hash'])
    assert cache.store(table(2)) and cache.store(table(3))
    assert path.read_bytes() == original
    assert foreign.read_text() == 'not cache data'
    assert cache.load(table(2)['hash']) is None


@pytest.mark.parametrize('step', ['fsync', 'replace', 'cleanup'])
def test_full_cache_retains_valid_files_if_durable_stage_fails(tmp_path, monkeypatch, step):
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 1)
    cache = MetadataCache(tmp_path)
    assert cache.store(table(1))
    def fail(*args):
        raise OSError('disk full')
    if step == 'cleanup':
        remove = Path.unlink
        def fail_cleanup(path, *args, **kwargs):
            if path.suffix == '.retired':
                fail()
            remove(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'unlink', fail_cleanup)
    else:
        monkeypatch.setattr(cache_module.os, step, fail)
    with pytest.raises(OSError):
        cache.store(table(2))
    assert cache.load(table(1)['hash']) == table(1)
    assert cache.load(table(2)['hash']) is None
    assert len(list(tmp_path.iterdir())) == 1


def test_live_147_admission_caches_only_for_the_exact_manual_target(scene):
    service = scene.service
    service.torrent_session.version = SELECTED_BACKEND
    (_, selection), = service._validate(scene.intent)
    assert service.metadata_cache.load(HASH) is None
    table = service.metadata_cache.load_selected(HASH, selection['metadata_sha256'], manual=True)
    assert table == dict(hash=HASH, title='Series', file_stats=FILES, backend=SELECTED_BACKEND)
    with pytest.raises(IntentValidationError):
        service._validate(dict(scene.intent, purpose='current'))


def test_registered_recovery_has_no_add_or_stream_and_stops_on_playback_or_revocation(scene, monkeypatch):
    service, calls = scene.service, []
    service.playing = False
    service.torrent_session.version = SELECTED_BACKEND
    get, post = service.torrent_session.get, service.torrent_session.post
    def echo(url, **options):
        calls.append(('echo', options['timeout'][0]))
        return get(url, **options)
    def lookup(url, **options):
        calls.append((options['json'], options['timeout'][0]))
        return post(url, **options)
    monkeypatch.setattr(service.torrent_session, 'get', echo)
    monkeypatch.setattr(service.torrent_session, 'post', lookup)
    assert service._recover_subtitle_metadata(HASH, selected=True)['file_stats'] == FILES
    assert [kind for kind, _ in calls] == ['echo', dict(action='get', hash=HASH)]
    assert all(0 < budget <= 2 for _, budget in calls)
    service.playing = True
    with pytest.raises(TimeoutError):
        service._recover_subtitle_metadata(HASH, selected=True)
    service.playing = False
    service.lease.revoked.set()
    with pytest.raises(TimeoutError):
        service._recover_subtitle_metadata(HASH, selected=True)
    assert len(calls) == 2


def test_owner_pins_active_tasks_before_dispatching_new_ledger_free_validation(offline_session, monkeypatch):
    session, _, _, _, _, reports = offline_session
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    def registered(_client, _endpoint, source, *args, **kwargs):
        return dict(hash=source, title='Fixture.2025',
                    file_stats=[dict(id=1, path='Fixture.2025.mkv', length=1000)])
    monkeypatch.setattr(torrent_metadata, 'registered_metadata', registered)
    def accept(letter):
        body = intent(letter * 32)
        body['selected']['source_info_hash'] = letter * 40
        assert complete_intent(session, body)['state'] == 'accepted'
    accept('b')
    assert session.metadata_cache.store(table(1))
    accept('c')
    assert session.metadata_cache.load(table(1)['hash']) is None
    accept('d')
    assert all(session.metadata_cache.load(letter * 40) for letter in 'bc')
    assert session.metadata_cache.load('d' * 40) is None
    assert 'PREPARATION_METADATA_CACHE_PINNED' in reports
    assert session.queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 3
    session.queue.db.execute("UPDATE tasks SET state='failed' WHERE source_hash=?", ('b' * 40,))
    accept('e')
    assert session.metadata_cache.load('b' * 40) is None
    assert all(session.metadata_cache.load(letter * 40) for letter in 'ce')


def test_request_queued_during_other_torrent_lookup_is_pinned_before_eviction(offline_session, monkeypatch):
    session = offline_session[0]
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 2)
    entered, release = Event(), Event()
    first = dict(hash='b' * 40, title='Fixture.2025',
                 file_stats=[dict(id=1, path='Fixture.2025.mkv', length=1000)])
    assert session.metadata_cache.store(first) and session.metadata_cache.store(table(2))
    def other(_client, _endpoint, source, *args, **kwargs):
        entered.set()
        assert release.wait(3)
        return dict(first, hash=source)
    monkeypatch.setattr(torrent_metadata, 'registered_metadata', other)
    older = intent('c' * 32)
    older['selected']['source_info_hash'] = 'c' * 40
    session.dispatch('prepare', older)
    session.tick()
    try:
        assert entered.wait(2)
        assert session.dispatch('prepare', intent())['state'] == 'queued'
    finally:
        release.set()
    session.future.result(timeout=3)
    assert session.metadata_cache.load('b' * 40) == first
    assert session.metadata_cache.load('c' * 40)
    assert session.metadata_cache.load(table(2)['hash']) is None


@pytest.mark.parametrize('revoke', [False, True])
def test_real_owner_recovers_retired_table_only_on_idle_io_then_rechecks_account(
        offline_session, monkeypatch, revoke):
    session, _, provider_calls, accounts, scope, _ = offline_session
    monkeypatch.setattr(cache_module, 'MAX_ENTRIES', 1)
    body, owner, calls = intent(), get_ident(), []
    accepted = complete_intent(session, body)['result']['tasks'][0]
    queue, ledger = session.queue, session.ledger
    account, destination = session.config['account'], session.config['destination']
    task, source = accepted['task_id'], body['selected']['source_info_hash']
    assert queue.begin_submission(task, 1000000, 900000)
    queue.submitted(task, True)
    queue.observe(task, dict(account=account, destination=destination, source_info_hash=source,
                             state='finished', file_id='root', parent_id='dest'))
    item = dict(account=account, provider='115', file_id='video', bytes=1000, kind='video',
                cloud_path=destination + '/Fixture.2025.mkv', media_id=accepted['media_id'],
                version_key=accepted['version_key'])
    resource = ledger.register(item, managed=True, identity_verified=True)
    ledger.mark_ready(resource, dict(file_id='video', bytes=1000, version_key=item['version_key'],
        source_binding=True, read_bytes=100, probe_sha256='f' * 64, duration=6000, video_codec='hevc'))
    queue.publish(task, resource, dict(source_info_hash=source, cloud_root_id='root', cloud_file_id='video',
        cloud_path=item['cloud_path'], torrent_path='Fixture.2025.mkv', torrent_file_id=1, bytes=1000))
    original = session.metadata_cache.load(source)
    assert session.metadata_cache.store(table(1))  # Simulate an older installation missing the target.
    def registered(_client, _endpoint, target, cancelled, *, budget, selected):
        calls.append(get_ident())
        assert target == source and not selected and budget <= 2 and not cancelled()
        return original
    monkeypatch.setattr(torrent_metadata, 'registered_metadata', registered)
    monkeypatch.setattr(session.direct_queue, 'next_action', lambda: None)
    monkeypatch.setattr(session.profile_work, 'next_action', lambda: None)
    session.readiness.state, session.readiness.verified, session.readiness.next_check = 'READY', True, float('inf')
    session.next_work = 0
    session.tick()
    assert session.future is None and not calls  # The fixture starts during playback.
    session.playing_probe = lambda: False
    session.tick()
    assert session.owner[0] == 'subtitle' and session.owner[1]['kind'] == 'metadata_recovery'
    assert session.future.result(timeout=2)['state'] == 'METADATA'
    assert len(calls) == 1 and calls[0] != owner
    assert session.metadata_cache.load(source) is None and not provider_calls
    if revoke:
        accounts.logout(scope)
        with pytest.raises(RuntimeError, match='REVOKED'):
            session.tick()
        assert session.metadata_cache.load(source) is None
        assert not queue.db.execute('SELECT * FROM subtitle_preparation').fetchall()
    else:
        session.tick()
        assert session.metadata_cache.load(source) == original
        # This verified torrent has just one video. Absence is now proved.
        assert queue.db.execute('SELECT state FROM subtitle_preparation').fetchone()[0] == 'NO_EXACT_SIDECAR'
    assert not provider_calls
