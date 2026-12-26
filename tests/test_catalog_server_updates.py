"""A server notification reuses verified scan access. Only the wire is simulated."""
from contextlib import closing
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry
from bobbi_platform.scan_sources import NativePort
from test_media_library_index import command
from test_server_descriptions import scene, scan, files, claims, authority


def notify(scene, *items, generation=None):
    expected = scene.expected
    return scene.service.observe_server(expected['source_id'], generation or expected['generation'],
                                        items or (scene.item_id,))


def drain(scene):
    scene.service.worker.join(5)
    assert not scene.service.worker.is_alive()


def test_bounded_updates_refresh_known_ids_only_and_do_not_start_another_scan(scene):
    before = len(scene.wire.calls)
    assert notify(scene)
    drain(scene)
    assert len(scene.wire.calls) == before
    scan(scene)
    old_jobs = scene.index.jobs(scene.expected)
    old_version = scene.index.scope_revision(scene.expected)
    if scene.provider == 'plex':
        scene.wire.media.append(dict(id='13', Part=[dict(id='124', key='/library/parts/124/456/file.mkv',
            size=8, file='/movies/Other.mkv')]))
    else:
        scene.wire.media.append(dict(Id='version2', Protocol='File', Path='/movies/Other.mkv', Size=8))
    claims(scene)
    assert notify(scene, 'unknown', scene.item_id, scene.item_id)
    drain(scene)
    card, = scene.service.dispatch('catalog_wall', {})['items']
    assert card['display_title'] == 'Changed source' and card['metadata_key'] == 'tmdb:movie:999'
    assert card['variant_count'] == 1 and card['review_state'] == 'auto_matched'
    assert all('unknown' not in path for path, _ in scene.wire.calls)
    assert scene.index.scope_revision(scene.expected) == old_version + 1
    assert scene.index.jobs(scene.expected) == old_jobs
    assert notify(scene)
    drain(scene)
    assert scene.index.scope_revision(scene.expected) == old_version + 1
    assert not scene.pans.play_tickets


def test_no_unknown_or_unregistered_item_causes_network_access(scene):
    scan(scene)
    before = len(scene.wire.calls)
    assert notify(scene, 'unknown')
    drain(scene)
    assert notify(scene, generation='0' * 64)
    drain(scene)
    assert not notify(scene, '../foreign/path') and not notify(scene, *(['valid'] * 17))
    with closing(Registry(scene.root / 'libraries.sqlite3')) as store:
        store.remove_directory(scene.directory['id'])
    assert notify(scene)
    drain(scene)
    assert len(scene.wire.calls) == before


def test_playback_coalesces_events_until_idle_on_existing_host_tick(scene):
    scan(scene)
    before = len(scene.wire.calls)
    host = SimpleNamespace(catalog=scene.service, playing=True, idle_probe=lambda: True,
                           idle_check=0, refresh=None, idle=False)
    scene.service.playing = lambda: host.playing
    previous = scene.service.worker
    claims(scene)
    for _ in range(12):
        assert notify(scene)
    Host._tick_catalog(host)
    assert scene.service.worker is previous and len(scene.wire.calls) == before
    host.playing, host.idle_check = False, 0
    Host._tick_catalog(host)
    drain(scene)
    assert len(scene.wire.calls) - before in (2, 3)
    assert scene.index.query(scene.expected)['items'][0]['display_title'] == 'Changed source'
    assert not scene.service.updates.pending


def test_offline_server_and_late_playback_cannot_infer_absence_or_replace_an_observation(scene, monkeypatch):
    scan(scene)
    before = authority(scene.index)
    claims(scene)
    original = NativePort.page
    def offline(*args, **kwargs):
        raise OSError('remote transport unavailable')
    monkeypatch.setattr(NativePort, 'page', offline)
    assert notify(scene)
    drain(scene)
    assert authority(scene.index) == before
    def begin_playing(*args, **kwargs):
        result = original(*args, **kwargs)
        scene.service.playing = lambda: True
        return result
    monkeypatch.setattr(NativePort, 'page', begin_playing)
    assert notify(scene)
    drain(scene)
    assert authority(scene.index) == before and scene.service.updates.pending
    scene.service.playing = lambda: False
    monkeypatch.setattr(NativePort, 'page', original)
    scene.service.updates.flush()
    drain(scene)
    assert scene.index.query(scene.expected)['items'][0]['display_title'] == 'Changed source'


@pytest.mark.parametrize('change', ['profile', 'source', 'account', 'manual', 'membership'])
def test_late_reply_cannot_overwrite_a_correction_or_publish_into_a_revoked_owner(scene, monkeypatch, change):
    scan(scene)
    first = files(scene)[0]
    before = authority(scene.index)
    claims(scene)
    ready, release = Event(), Event()
    original = NativePort.page
    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        ready.set()
        assert release.wait(4)
        return result
    monkeypatch.setattr(NativePort, 'page', delayed)
    assert notify(scene)
    try:
        assert ready.wait(3)
        if change == 'account':
            scene.accounts.logout(scene.expected)
        elif change == 'profile':
            scene.active[0] = False
        elif change == 'manual':
            scene.index.apply(scene.expected, uuid4().hex, [command(first, title='My correction')])
        else:
            with closing(Registry(scene.root / 'libraries.sqlite3')) as registry:
                if change == 'membership':
                    registry.remove_directory(scene.directory['id'])
                else:
                    source = registry.get(scene.expected['source_id'])
                    registry.save(replace(source, name='Temporary'))
                    registry.save(source)
    finally:
        release.set()
        drain(scene)
    if change == 'manual':
        card, = scene.index.query(scene.expected)['items']
        assert card['display_title'] == 'My correction' and card['metadata_key'] is None
        record = scene.index.item(scene.expected, first['id'])
        assert record['provenance'] == 'manual' and record['revision'] == 1
        assert record['candidates'][-1]['description']['title'] == 'Changed source'
    else:
        assert authority(scene.index) == before
