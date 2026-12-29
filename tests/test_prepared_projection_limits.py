"""Bounded publication through the real owner, ledger and account-scoped reader."""
import json

import pytest

from bobbi_core import prepared_index
from bobbi_core.ledger import encode
from bobbi_core.prepared_continuity import episode_step
from bobbi_core.prepared_qualification import qualification_token
from bobbi_core.video_context import video_identity
from test_same_pack_preparation import ACCOUNT, COORDINATES, DESTINATION, edition, protect_playback, rig


def snapshot(rig):
    return prepared_index.load(rig.service.snapshot_path, account_current=rig.accounts.is_current)


def coordinates(rig):
    return {(entry['season'], entry['episode']) for entry in rig.published()}


def test_same_qualification_reselection_replaces_a_partial_view_after_restart(rig, monkeypatch):
    _, source, _, _ = rig.select()
    rig.drain()
    path = rig.service.snapshot_path
    monkeypatch.setattr(prepared_index, 'MAX_BYTES', path.stat().st_size + 64)
    rig.playing = False
    rig.drain()
    assert snapshot(rig)['truncated'] and rig.count() == 16
    assert coordinates(rig) == set(COORDINATES[:3])
    old_stamp = prepared_index.read_generation(path)
    generation = rig.queue.generation()
    rig.playing = True
    manual = dict(edition('kamigami', 13)[0], request_id='e' * 32)
    assert rig.service.dispatch('prepare_selected', manual)['state'] == 'queued'
    rig.drain()
    assert rig.queue.generation() == generation and prepared_index.read_generation(path) != old_stamp
    assert coordinates(rig) == set(COORDINATES[12:15])
    rig.restart()
    rig.drain()
    assert rig.count() == 16 and len(rig.cloud.probes) == 16 and not rig.cloud.adds
    assert coordinates(rig) == set(COORDINATES[12:15])
    for entry in rig.published():
        record = rig.queue.ledger.get(entry['key'])
        assert qualification_token(rig.queue, record, source) == entry['prepared_qualification']
    assert not prepared_index.load(path, account_current=lambda _: False)['titles']


def test_confirmed_playback_refocuses_without_ledger_generation_or_opt_in(rig, monkeypatch):
    rig.select()
    rig.playing = False
    monkeypatch.setattr(prepared_index, 'MAX_SOURCES', 4)
    rig.drain()
    generation = rig.queue.generation()
    assert rig.count() == 16 and len(rig.published()) == 4
    assert set(COORDINATES[:3]) <= coordinates(rig)
    assert (0, 3) in coordinates(rig)  # Most recently qualified archive member.
    rig.playing = True
    protect_playback(rig, 3)
    rig.drain()
    assert set(COORDINATES[2:5]) <= coordinates(rig)
    assert rig.queue.generation() == generation and len(rig.cloud.probes) == 16
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_intents').fetchone()[0] == 1


def test_crowded_episode_keeps_the_selected_pack_without_granting_cross_pack_autoplay(rig, monkeypatch):
    for group in ('kamigami', 'dbd'):
        rig.select(group)
        rig.drain()
    assert rig.count() == 6
    monkeypatch.setattr(prepared_index, 'MAX_SOURCES', 3)
    with pytest.raises(ValueError, match='source budget'):
        prepared_index.document(rig.queue, ACCOUNT)
    rig.restart()
    rig.drain()
    view = snapshot(rig)
    assert view['truncated'] and view['same_pack_only']
    assert coordinates(rig) == set(COORDINATES[:3])
    assert {row['prepared_source_info_hash'] for row in rig.published()} == {'d' * 40}
    first, second, _ = rig.published()
    video = first['video_context']
    current = dict(mode='tv', selection_policy='exact', _account=rig.scope, ids=dict(tmdb_id=34121),
        tv_data=dict(season=1, episode=1), prepared_source_info_hash=first['prepared_source_info_hash'],
        prepared_version_key=first['prepared_version_key'], prepared_resource_id=first['key'], video_context=video)
    assert episode_step(current, view).cloud == second
    # A different BT mirror may have the same version. The limited projection
    # cannot prove it has no other equally ranked cross-pack candidates.
    other = 'a' * 40
    anchor = video_identity(video['media_id'], video['release_key'], dict(video['selected'], source_info_hash=other))
    mirror = dict(current, prepared_source_info_hash=other, prepared_resource_id=None, video_context=anchor)
    proof = dict(anchor=anchor, account=ACCOUNT)
    assert episode_step(mirror, view, proof=proof).cloud is None
    assert episode_step(mirror, dict(view, same_pack_only=False), proof=proof).cloud == second


def test_same_hash_competitors_are_never_split_even_in_the_focused_view(rig, monkeypatch):
    task, source, _, _ = rig.select()
    rig.drain()
    second = rig.published()[1]
    old = rig.queue.ledger.get(second['key'])
    file = {k: old[k] for k in ('account', 'provider', 'kind', 'media_id', 'version_key', 'bytes', 'cloud_path')}
    resource = rig.queue.ledger.register(dict(file, file_id='alternate'), identity_verified=True)
    proof = dict(old['qualification'], file_id='alternate')
    proof.pop('at')
    rig.queue.ledger.mark_ready(resource, proof)
    evidence = rig.db.execute('SELECT evidence FROM prepared_bindings WHERE resource=?', (second['key'],)).fetchone()
    rig.queue.publish(task, resource, dict(json.loads(evidence[0]), cloud_file_id='alternate'))
    monkeypatch.setattr(prepared_index, 'MAX_SOURCES', 2)
    rig.restart()
    rig.drain()
    assert rig.count() == 4 and snapshot(rig)['truncated']
    assert coordinates(rig) == {(1, 1)}
    data = dict(mode='tv', info_hash=source, ids=dict(tmdb_id=34121), tv_data=dict(season=1, episode=2))
    assert prepared_index.selected_cloud(data, snapshot(rig)) is None


def test_new_subtitle_can_cross_the_exact_byte_limit_and_later_restore_the_full_view(rig, monkeypatch):
    rig.select()
    rig.drain()
    path = rig.service.snapshot_path
    limit = path.stat().st_size
    monkeypatch.setattr(prepared_index, 'MAX_BYTES', limit)
    rig.restart()
    rig.drain()
    assert not snapshot(rig).get('truncated') and path.stat().st_size == limit
    first = next(entry for entry in rig.published() if entry['episode'] == 1)
    video = first['video_context']
    digest, binding = '3' * 64, '4' * 64
    subtitle = dict(video=video, chinese_ready=True, full_dialogue=True, forced=False,
                    manual_intent=0, extension='.ass', subtitle_sha256=digest, fonts_ready=True)
    with rig.queue.ledger.transaction():
        rig.db.execute("INSERT INTO subtitle_objects VALUES(?,1000,'.ass')", (digest,))
        seq = rig.db.execute('''INSERT INTO subtitle_revisions(binding_key,video_key,subtitle_sha256,payload,at)
            VALUES(?,?,?,?,?)''', (binding, video['key'], digest, encode(subtitle), rig.now)).lastrowid
        rig.db.execute('INSERT INTO subtitle_current VALUES(?,?,?)', (binding, video['key'], seq))
        rig.db.execute("INSERT OR REPLACE INTO settings VALUES('subtitle_generation','1')")
    rig.drain()
    assert snapshot(rig)['truncated'] and path.stat().st_size <= limit
    assert coordinates(rig) == {(1, 1), (1, 2)} and rig.count() == 3
    current = next(entry for entry in rig.published() if entry['episode'] == 1)
    assert current['prepared_subtitle']['subtitle_sha256'] == digest
    assert current['prepared_qualification'] == first['prepared_qualification']
    rig.db.execute('DELETE FROM subtitle_current')
    rig.db.execute("UPDATE settings SET value='2' WHERE key='subtitle_generation'")
    rig.drain()
    assert not snapshot(rig).get('truncated') and path.stat().st_size == limit
    assert coordinates(rig) == set(COORDINATES[:3])


def test_oversized_and_malformed_inputs_stay_rejected(rig, monkeypatch):
    rig.select()
    rig.drain()
    path = rig.service.snapshot_path
    old = path.read_bytes()
    bad = rig.root / 'oversized.json'
    bad.write_bytes(old + b' ' * (prepared_index.MAX_BYTES + 1 - len(old)))
    with pytest.raises(ValueError, match='byte budget'):
        prepared_index.load(bad)
    for fields in (dict(truncated=1), dict(same_pack_only=True), dict(truncated=True, same_pack_only=1)):
        bad.write_text(json.dumps(dict(snapshot(rig), **fields)), encoding='utf-8')
        with pytest.raises(ValueError, match='Invalid prepared snapshot'):
            prepared_index.load(bad)
    with monkeypatch.context() as limits:
        limits.setattr(prepared_index, 'MAX_BYTES', 512)
        with pytest.raises(ValueError, match='byte budget'):
            prepared_index.publish(rig.queue, path, ACCOUNT, rig.scope)
        assert path.read_bytes() == old
    rig.db.execute("UPDATE prepared_bindings SET evidence='{}' WHERE media_id LIKE '%:e2'")
    with pytest.raises(ValueError, match='binding'):
        prepared_index.publish(rig.queue, path, ACCOUNT, rig.scope)
    assert path.read_bytes() == old


def test_full_size_ledger_keeps_new_selection_and_successors_across_restart(rig, monkeypatch):
    """Exercise the shipping 4 MiB limit with distinct media and real binding tokens."""
    queue = rig.queue
    version = '9' * 64
    # A multibyte folder path occurs in both the source tuple and the cloud path.
    folder = '/'.join(['史' * 130] * 7)
    count = 688
    for n in range(1, count + 1):
        digest = '{:040x}'.format((n - 1) // 16)
        media = 'tmdb:tv:123:s1:e{}'.format(n)
        name = 'Archive.S01E{:03}.mkv'.format(n)
        file = dict(id=n, path=folder + '/' + name, length=1000)
        proof = dict(file=file, title='Archive', release_title=name, anime=False,
                     request_id='7' * 32, metadata_sha256='6' * 64, work_identity={})
        request = dict(provider='115', account=ACCOUNT, destination=DESTINATION, source_info_hash=digest,
                       media_id=media, version_key=version, bytes_required=16 * 1000, purpose='next')
        task = queue.request(request, proof)['task_id']
        if n % 16 == 1:
            queue.observe(task, dict(account=ACCOUNT, destination=DESTINATION, source_info_hash=digest,
                          state='finished', file_id='archive', parent_id='destination'), existing=True)
        path, cloud = DESTINATION + '/' + file['path'], 'archive-' + str(n)
        resource = queue.ledger.register(dict(provider='115', account=ACCOUNT, file_id=cloud, cloud_path=path,
            kind='video', media_id=media, version_key=version, bytes=1000), identity_verified=True)
        queue.ledger.mark_ready(resource, dict(file_id=cloud, bytes=1000, source_binding=True,
            version_key=version, duration=1200, video_codec='hevc', read_bytes=100, probe_sha256='5' * 64))
        queue.publish(task, resource, dict(source_info_hash=digest, cloud_root_id='archive', cloud_file_id=cloud,
            cloud_path=path, torrent_path=file['path'], torrent_file_id=n, bytes=1000))
        rig.now += .01
    with pytest.raises(ValueError, match='byte budget'):
        prepared_index.document(queue, ACCOUNT)
    body, table, _, rig.catalog = edition('kamigami', 1)
    rig.metadata[table['hash']] = table
    rig.cloud.add(table)
    assert rig.service.dispatch('prepare_selected', body)['state'] == 'queued'
    rig.drain()
    for restarted in (False, True):
        if restarted:
            rig.restart()
            rig.drain()
        view = snapshot(rig)
        assert view['truncated'] and rig.service.snapshot_path.stat().st_size <= 4 * 1024 * 1024
        assert rig.count() == count + 3 and len(rig.published()) < rig.count()
        entries = {title['tmdb_id']: title['sources'] for title in view['titles']}
        assert {row['episode'] for row in entries['34121']} == {1, 2, 3}
        assert count in {row['episode'] for row in entries['123']}
        assert not rig.reports and not rig.cloud.adds
    monkeypatch.setattr(prepared_index, 'MAX_TITLES', 1)
    with pytest.raises(ValueError, match='title budget'):
        prepared_index.document(rig.queue, ACCOUNT)
    rig.restart()
    rig.drain()
    assert snapshot(rig)['truncated'] and coordinates(rig) == set(COORDINATES[:3])
    assert rig.count() == count + 3
