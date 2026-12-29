"""Recover a temporary order outage while only the selected file is playing."""
import json

import pytest

from bobbi_core.catalog_identity import Catalog
from test_anime_pack_track_labels import DETAILS
from test_catalog_episode_sequence import Source
from test_episode_sequence import numbered_edition
from test_same_pack_preparation import COORDINATES, _LOOKUP, protect_playback, rig


def job(rig, task):
    return rig.db.execute('SELECT position,retry_at,attempts FROM preparation_pack_jobs WHERE task=?',
                          (task,)).fetchone()


def missing_page(rig, monkeypatch, *, anchor=1, truncated=False):
    source = Source(numbered_edition(), embedded=False)
    source.details.update({k: v for k, v in DETAILS.items() if k != 'seasons'})
    monkeypatch.setattr(Catalog, 'lookup', _LOOKUP)
    monkeypatch.setattr(Catalog, '_get', lambda _, *args: source.fetch(*args))
    if truncated:
        source.pages[1]['episodes'] = source.pages[1]['episodes'][:1]
    else:
        source.unavailable.add('tv/34121/season/0' if anchor == 13 else 'tv/34121/season/1')
    task, _, _, origin = rig.select('dbd', anchor)
    rig.drain()
    assert rig.count() == 1 and 'following' not in rig.published()[0]
    return source, task, origin


@pytest.mark.parametrize('anchor,truncated', [(1, False), (1, True), (13, False)])
def test_active_protected_episode_recovers_across_a_catalogue_timeout(rig, monkeypatch, anchor, truncated):
    source, task, origin = missing_page(rig, monkeypatch, anchor=anchor, truncated=truncated)
    initial = rig.published()[0]
    if anchor == 1 and not truncated:
        current = job(rig, task)
        assert (current['position'], current['attempts']) == (-1, 1)
        rig.now = current['retry_at'] - 38
    before = list(source.paths())
    protect_playback(rig, anchor)
    rig.drain()
    if anchor == 1:
        assert source.paths() == before
    source.unavailable.clear()
    source.pages = numbered_edition()[1]
    rig.now = job(rig, task)['retry_at'] + 7 if anchor == 1 and not truncated else rig.now + 70
    protect_playback(rig, anchor)
    rig.drain()
    assert rig.playing and rig.count() == len(rig.cloud.probes) == 3
    now = next(row for row in rig.published() if row['key'] == initial['key'])
    assert now['video_context'] == initial['video_context']
    assert now['following'] == [list(p) for p in COORDINATES[anchor:anchor + 2]]
    assert now['prepared_qualification'] != initial['prepared_qualification']
    assert len(rig.service.intake.status(origin['request_id'])['result']['tasks']) == 1
    assert rig.db.execute('SELECT COUNT(*) FROM preparation_intents').fetchone()[0] == 1
    assert not rig.cloud.adds and not rig.queue.status(task)['attempts'] and len(rig.lookups) == 1
    rig.playing = False
    rig.drain()
    assert rig.count() == len(rig.cloud.probes) == 16


@pytest.mark.parametrize('fault', ['unknown', 'unarmed', 'expired', 'request_id', 'resource_id', 'url_sha256'])
def test_due_retry_is_not_permission_to_read_without_a_current_protected_file(rig, monkeypatch, fault):
    source, task, _ = missing_page(rig, monkeypatch)
    source.unavailable.clear()
    rig.now = job(rig, task)['retry_at'] + 7
    before = list(source.paths()), rig.cloud.lookups
    protect_playback(rig, 1, fault)
    rig.drain()
    assert (source.paths(), rig.cloud.lookups) == before and rig.count() == 1
    assert not rig.cloud.adds


def test_playing_member_without_order_rechecks_the_same_file_and_preserves_its_role(rig):
    task, _, _, _ = rig.select('dbd')
    rig.drain()
    key = 'tmdb:tv:34121:s1:e2'
    rig.db.execute("""UPDATE preparation_targets SET payload=json_remove(payload,
        '$._selection.work_identity.following', '$._selection.work_identity.release_number',
        '$._selection.work_identity.sequence_sha256') WHERE media_id=?""", (key,))
    full = rig.catalog
    rig.catalog = dict(full, episode_sequence=None, episode_sequence_pending=True)
    protect_playback(rig, 2)
    rig.drain()
    assert rig.count() == 3
    rig.catalog = full
    rig.now += 70
    protect_playback(rig, 2)
    rig.drain()
    assert rig.count() == 4 and not rig.cloud.adds
    row = json.loads(rig.db.execute('SELECT payload FROM preparation_targets WHERE media_id=?', (key,)).fetchone()[0])
    assert row['purpose'] == 'next' and row['_selection']['work_identity']['following'] == [[1, 3], [1, 4]]
    assert job(rig, task)['position'] == 0


def test_late_recovery_does_not_survive_replacing_the_protected_file(rig, monkeypatch):
    source, task, _ = missing_page(rig, monkeypatch)
    source.unavailable.clear()
    rig.now = job(rig, task)['retry_at'] + 7
    protect_playback(rig, 1)
    rig.tick()
    assert rig.service.owner[0] == 'pack' and rig.service.future.result(timeout=5)['targets']
    protect_playback(rig, 1, 'unknown')
    rig.drain()
    assert rig.count() == 1 and not rig.cloud.adds
    assert 'following' not in rig.published()[0]


def test_a_long_outage_is_bounded_per_protected_player_request(rig, monkeypatch):
    source, task, _ = missing_page(rig, monkeypatch)
    before = len(source.paths())
    rig.now = job(rig, task)['retry_at'] + 7
    for _ in range(10):
        protect_playback(rig, 1)
        rig.drain()
        rig.now += 180
    assert len(source.paths()) - before == 3
    assert rig.count() == 1 and not rig.cloud.adds


def test_retry_with_an_evicted_table_waits_for_idle_without_reactivating_the_torrent(rig, monkeypatch):
    source, task, body = missing_page(rig, monkeypatch)
    source.unavailable.clear()
    key = body['selected']['source_info_hash']
    (rig.service.metadata_cache.root / (key + '.147.json')).unlink()
    rig.now = job(rig, task)['retry_at'] + 7
    before = len(rig.lookups), rig.cloud.lookups
    protect_playback(rig, 1)
    rig.drain()
    assert rig.count() == 1 and before == (len(rig.lookups), rig.cloud.lookups)
    rig.playing = False
    rig.drain()
    assert rig.count() == 16 and not rig.cloud.adds


def test_older_due_window_does_not_run_for_a_different_active_pack(rig, monkeypatch):
    source, task, original = missing_page(rig, monkeypatch)
    source.unavailable.clear()
    rig.select('kamigami', 5)
    rig.drain()
    rig.now = job(rig, task)['retry_at'] + 7
    protect_playback(rig, 6)
    rig.drain()
    keys = [row['prepared_source_info_hash'] for row in rig.published()]
    assert keys.count(original['selected']['source_info_hash']) == 1
    assert len(keys) == 5 and not rig.cloud.adds


@pytest.mark.parametrize('exception', [TimeoutError, ConnectionError])
def test_transient_provider_read_recovers_after_the_first_probe_without_a_second_add(rig, monkeypatch, exception):
    read = rig.cloud.offline_tasks
    calls = []
    def once(destination):
        calls.append(destination)
        if len(calls) == 3:  # Existing transfer, E1 mapping, then pack confirmation.
            raise exception('unavailable')
        return read(destination)
    monkeypatch.setattr(rig.cloud, 'offline_tasks', once)
    task, _, _, _ = rig.select('dbd')
    rig.drain()
    assert rig.count() == 1 and job(rig, task)['attempts'] == 1
    protect_playback(rig, 1)
    rig.drain()
    assert len(calls) == 3
    rig.now += 70
    protect_playback(rig, 1)
    rig.drain()
    assert rig.count() == 3 and len(rig.cloud.probes) == 3
    assert job(rig, task)['position'] == 0 and not job(rig, task)['attempts']
    assert not rig.cloud.adds


def test_due_recovery_yields_to_an_explicit_selection(rig, monkeypatch):
    source, task, _ = missing_page(rig, monkeypatch)
    source.unavailable.clear()
    rig.now = job(rig, task)['retry_at'] + 7
    protect_playback(rig, 1)
    _, digest, videos, _ = rig.select('kamigami', 5)
    assert rig.cloud.probes[1] == digest + '-' + str(videos[4]['id'])
    assert not rig.cloud.adds
