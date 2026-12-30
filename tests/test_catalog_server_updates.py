"""A server notification reuses verified scan access. Only the wire is simulated."""
from collections import deque
from contextlib import closing
from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bobbi_platform.emby_ws_client import EmbyInvalidationHub
from bobbi_core.media_library_index import MAX_JOBS
from bobbi_platform.catalog_service import CatalogService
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


@pytest.mark.parametrize('action,method,args', [
    ('catalog_sources', 'source_observation', {}),
    ('catalog_jobs', 'jobs', {}),
    ('catalog_items', 'items', {}),
    ('catalog_query', 'query', {'query': {'view': 'works'}}),
])
def test_index_reads_yield_to_server_edits_and_discard_late_results(scene, monkeypatch, action, method, args):
    scan(scene)
    read = getattr(scene.index, method)
    changed = []

    def replace_account(*a, **kw):
        result = read(*a, **kw)
        with closing(Registry(scene.pans.servers.path, timeout=0)) as writer:
            src = writer.get(scene.expected['source_id'])
            writer.save(replace(src, name='Changed during read'))
        changed.append(True)
        return result

    monkeypatch.setattr(scene.index, method, replace_account)
    with pytest.raises(ValueError, match='PAN_ACCOUNT_CHANGED'):
        scene.service.dispatch(action, dict(args, expected=scene.expected))
    assert changed == [True] and not scene.pans.play_tickets


def test_unavailable_registry_during_failure_reporting_never_leaves_a_running_job(scene, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError('busy')

    monkeypatch.setattr(NativePort, 'page', unavailable)
    monkeypatch.setattr(scene.pans.accounts, 'is_current', unavailable)
    task = scene.service.start_scan(scene.expected, scene.directory['id'])['task_id']
    drain(scene)
    result = scene.index._scan(task)
    assert (result['state'], result['reason']) == ('failed', 'SCAN_UNAVAILABLE')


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


def new_film(scene, *, registered=True, nested=False):
    """Only the wire changes. Scan one real directory, then announce a second movie."""
    plex = scene.provider == 'plex'
    parent = 'section:1:movie' if plex else 'folder:library1'
    with closing(Registry(scene.root / 'libraries.sqlite3')) as store:
        scene.directory = store.save_directory('Films', scene.expected, parent)
    item = '10' if plex else 'item2'
    path = '/library/metadata/10' if plex else '/Users/user1/Items/item2'
    request = scene.wire.request

    def respond(endpoint, **kwargs):
        if endpoint not in (path, '/Items/item2/Ancestors'):
            return request(endpoint, **kwargs)
        scene.wire.calls.append((endpoint, kwargs))
        scene.wire.operation.consume_request()
        if plex:
            part = dict(id='789', key='/library/parts/789/7/file.mkv', size=20, file='/video/Film.mkv')
            row = dict(ratingKey=item, type='movie', title='New Movie', year=2024,
                       Media=[dict(id='17', Part=[part])], Guid=[dict(id='tmdb://70')])
            return dict(MediaContainer=dict(librarySectionID=1 if registered else 2, Metadata=[row]))
        if endpoint.endswith('/Ancestors'):
            assert kwargs['query'] == {'UserId': 'user1'}
            return [dict(IsFolder=True, Id='library1' if registered else 'library2', ServerId='server1')]
        parent_id = 'nested' if nested else 'library1' if registered else 'library2'
        return dict(Id=item, ParentId=parent_id, Type='Movie', Name='New Movie', ProductionYear=2024,
                    MediaSources=[dict(Id='v2', Protocol='File', Path='/video/Film.mkv', Size=20)],
                    ProviderIds=dict(Tmdb='70'))

    scene.wire.request = respond
    return item, path


def push(scene, item, *, kind='add', listener=None):
    account = scene.expected
    if scene.provider == 'plex':
        user = '77'
        frame = dict(NotificationContainer=dict(type='timeline', TimelineEntry=[
            dict(itemID=item, state={'add': 5, 'update': 1, 'remove': 9}[kind], type=1)]))
    else:
        user = 'user1'
        field = {'add': 'ItemsAdded', 'update': 'ItemsUpdated', 'remove': 'ItemsRemoved'}[kind]
        frame = dict(MessageType='LibraryChanged', Data={field: [item], 'UserId': user})
    with closing(EmbyInvalidationHub(scene.root, observe_server=listener or scene.service.observe_server)) as hub:
        assert hub.ingest_ws_message(account['source_id'], account['generation'], user,
                                     json.dumps(frame), provider=scene.provider)


def test_added_movie_requires_a_complete_registered_scan_and_fresh_server_proof(scene):
    item, path = new_film(scene, nested=True)
    push(scene, item)
    drain(scene)
    assert not any(endpoint == path for endpoint, _ in scene.wire.calls)
    scan(scene)
    jobs = scene.index.jobs(scene.expected)
    before = scene.index.scope_revision(scene.expected)
    push(scene, item, kind='update')
    drain(scene)
    assert all(endpoint != path for endpoint, _ in scene.wire.calls)
    push(scene, item)
    drain(scene)
    cards = scene.service.dispatch('catalog_wall', {})['items']
    assert {card['metadata_key'] for card in cards} == {'tmdb:movie:42', 'tmdb:movie:70'}
    assert scene.index.scope_revision(scene.expected) == before + 1
    assert scene.index.jobs(scene.expected) == jobs
    assert not scene.pans.play_tickets
    after = authority(scene.index)
    push(scene, item)
    drain(scene)
    count = len(scene.wire.calls)
    push(scene, item, kind='remove')
    assert authority(scene.index) == after and len(scene.wire.calls) == count
    assert scene.index.scope_revision(scene.expected) == before + 1
    scan(scene)  # A complete traversal is still allowed to withdraw it.
    assert len(scene.service.dispatch('catalog_wall', {})['items']) == 1


@pytest.mark.parametrize('partial', [False, True])
def test_directory_proof_outlives_jobs_but_not_a_new_attempt_or_registration(scene, partial):
    item, path = new_film(scene, nested=True)
    source = scene.directory['id']
    task = scan(scene)
    if partial:
        task = scene.index.start_resumable(source, scene.expected, scene.directory['parent'])
        scene.index.begin(task)
        scene.index.finish(task, 'interrupted', 'SCAN_ITEMS_SKIPPED')
    other = 'b' * 32
    scope = dict(reference_kind='local_path', source_id=other, namespace='c'*64, generation='b'*64)
    for _ in range(MAX_JOBS):
        scene.index.finish(scene.index.start(other, scope), 'completed')
    assert not scene.index.jobs(scene.expected)['items']
    assert scene.index.db.execute('SELECT count(*) FROM scans').fetchone()[0] == MAX_JOBS
    state = scene.index.source_observation(scene.expected, source)
    assert state['latest_job']['task_id'] == task and state['indexed_count'] == 1
    assert state['coverage'] == ('partial' if partial else 'complete')
    for _ in range(2):
        before = len(scene.wire.calls)
        push(scene, item)
        drain(scene)
        assert any(p == path for p, _ in scene.wire.calls[before:]) is (not partial)
        cards = scene.service.dispatch('catalog_wall', {})['items']
        assert sorted((r['metadata_key'], r['variant_count']) for r in cards) == (
            [('tmdb:movie:42', 1)] if partial else [('tmdb:movie:42', 1), ('tmdb:movie:70', 1)])
    scene.service.dispatch('catalog_remove', dict(expected=scene.expected, source_id=source))
    scene.service.dispatch('catalog_add', dict(expected=scene.expected, name='Again', parent=scene.directory['parent']))
    scene.service._reconcile_sources()
    assert scene.index.source_observation(scene.expected, source)['recheck_required']
    assert not scene.index.completed_server_scans(scene.expected, [source])
    assert not scene.pans.play_tickets


@pytest.mark.parametrize('reason', ['other_library', 'removed', 'late_profile', 'late_reset'])
def test_added_movie_cannot_escape_directory_and_profile_fences(scene, reason, monkeypatch):
    item, path = new_film(scene, registered=reason != 'other_library')
    scan(scene)
    before = authority(scene.index)
    original = NativePort.page

    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        if reason == 'late_profile':
            scene.active[0] = False
        elif reason in ('removed', 'late_reset'):
            with closing(Registry(scene.root / 'libraries.sqlite3')) as store:
                if reason == 'removed':
                    store.remove_directory(scene.directory['id'])
                else:
                    source = store.get(scene.expected['source_id'])
                    store.save(replace(source, name='Different'))
                    store.save(source)
        return result

    monkeypatch.setattr(NativePort, 'page', change)
    push(scene, item)
    drain(scene)
    assert any(endpoint == path for endpoint, _ in scene.wire.calls)
    assert authority(scene.index) == before


def test_listener_only_queues_events_while_playing_and_coalesces_into_one_lookup(scene):
    item, path = new_film(scene)
    scan(scene)
    host = SimpleNamespace(stopping=Event(), server_inbox=deque(maxlen=64), catalog=scene.service,
                           playing=True, idle_probe=lambda: True, idle_check=0, refresh=None, idle=False)
    scene.service.playing = lambda: host.playing
    for kind in ('add', 'update', 'add', 'update'):
        push(scene, item, kind=kind, listener=lambda *args: Host._observe_server(host, *args))
    Host._tick_catalog(host)
    assert len(host.server_inbox) == 4 and not any(endpoint == path for endpoint, _ in scene.wire.calls)
    host.playing, host.idle_check = False, 0
    Host._tick_catalog(host)
    drain(scene)
    assert not host.server_inbox
    assert sum(endpoint == path for endpoint, _ in scene.wire.calls) == 1
    assert len(scene.service.dispatch('catalog_wall', {})['items']) == 2


def idle_turn(service):
    service.updates.flush(idle=True)
    if service.worker:
        service.worker.join(5)
        assert not service.worker.is_alive()


def offline_addition(scene):
    item, endpoint = new_film(scene, nested=True)
    scan(scene)
    request = scene.wire.request

    def include_new(path, **kwargs):
        data = request(path, **kwargs)
        if path == '/library/sections/1/all':
            page = data['MediaContainer']
            page['Metadata'][0].update(type='movie')
            page['Metadata'].insert(0, dict(ratingKey=item, title='New Movie', type='movie'))
            page['totalSize'] = 2
        elif path == '/Users/user1/Items':
            data['Items'][0].update(Type='Movie')
            data['Items'].insert(0, dict(Id=item, Name='New Movie', IsFolder=False, Type='Movie'))
            data['TotalRecordCount'] = 2
        return data

    scene.wire.request = include_new
    return endpoint


@pytest.mark.parametrize('event', ['push', 'idle', 'replacement', 'canceled'])
def test_changed_browsing_default_does_not_forget_a_synced_library(scene, event):
    endpoint = offline_addition(scene)
    original, directory = scene.expected, scene.directory['id']
    message = '10' if scene.provider == 'plex' else 'item2'
    if event == 'canceled':
        task = scene.index.start(directory, original)
        scene.index.finish(task, 'canceled', 'CANCEL_CONFIRMED')
    with closing(Registry(scene.pans.servers.path)) as store:
        server = store.get(original['source_id'])
        # Different server, same display name. Only switch the browsing default.
        other = replace(server, id='c'*32, metadata=dict(server.metadata, server_id='server2'))
        store.save(other, activate_server=store.server_binding(scene.provider)[1])
        if event == 'replacement':
            store.save(replace(server, name='Replaced'))
            store.save(server)
        _, revision = store.source_snapshot(server.id)
    current = scene.accounts.activate_server(server.id, revision, scene.accounts.snapshot(scene.provider))
    assert current != original and current == dict(original, generation=current['generation'])
    assert scene.accounts.is_session_current(original) == (event != 'replacement')
    scene.wire.calls.clear()
    push(scene, message)  # An old WS listener never gets to publish.
    drain(scene)
    assert not scene.wire.calls
    scene.expected = current
    rows = scene.service.dispatch('catalog_sources', dict(expected=current))['items']
    obs = next(row['observation'] for row in rows if row['id'] == directory)
    allowed = event in ('push', 'idle')
    assert (obs['coverage'] == 'complete') == allowed
    prior = scene.index.jobs(current)
    if event == 'idle':
        for _ in range(4):
            idle_turn(scene.service)
    else:
        push(scene, message)
        drain(scene)
    assert sum(path == endpoint for path, _ in scene.wire.calls) == int(allowed)
    assert len(scene.service.dispatch('catalog_wall', {})['items']) == 1 + allowed
    assert scene.index.jobs(current) == prior and not scene.pans.play_tickets


def test_idle_reopen_finds_a_missed_notification_without_rescanning_or_refreshing_known_items(scene):
    endpoint = offline_addition(scene)
    jobs = scene.index.jobs(scene.expected)
    scene.service.close()
    scene.wire.calls.clear()
    host = Host(scene.root)
    host._pans = lambda: scene.pans
    host.idle_probe = lambda: True
    try:
        host._tick_catalog()  # A player still owns the screen.
        assert host.index_worker is None and not scene.wire.calls
        host.playing = False
        for _ in range(4):
            host.idle_check = 0
            host._tick_catalog()
            for worker in (host.index_worker, host.catalog and host.catalog.worker):
                if worker:
                    worker.join(5)
                    assert not worker.is_alive()
        owner = host.catalog
        cards = owner.dispatch('catalog_wall', {})['items']
        assert sorted(r['metadata_key'] for r in cards) == ['tmdb:movie:42', 'tmdb:movie:70']
        assert owner.index.jobs(scene.expected) == jobs
        paths = [path for path, _ in scene.wire.calls]
        assert paths.count(endpoint) == 1
        assert '/library/metadata/9' not in paths and '/Users/user1/Items/item1' not in paths
        queries = [args['query'] for path, args in scene.wire.calls
                   if path in ('/Users/user1/Items', '/library/sections/1/all')]
        assert len(queries) == 1
        if scene.provider == 'plex':
            assert queries[0]['type'] == 1 and queries[0]['sort'] == 'addedAt:desc'
        else:
            assert queries[0]['ParentId'] == 'library1' and queries[0]['Recursive'] == 'true'
        assert not scene.pans.play_tickets
    finally:
        host.close()


@pytest.mark.parametrize('change', ['continue', 'cancel', 'remove', 'logout'])
def test_second_confirmed_scan_has_one_persistent_job_until_idle_or_revocation(scene, monkeypatch, change):
    service, expected = scene.service, scene.expected
    first = scene.directory['id']
    new_film(scene)
    second = scene.directory['id']
    started, release = Event(), Event()
    page = NativePort.page

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return page(*args, **kwargs)

    monkeypatch.setattr(NativePort, 'page', blocked)
    service.start_scan(expected, first)
    try:
        assert started.wait(5)
        body = dict(expected=expected, source_id=second)
        task = service.dispatch('catalog_scan', body)['task_id']
        assert service.dispatch('catalog_scan', body)['task_id'] == task
        assert service.index.waiting_scan() == (task, second, expected)
        if change == 'cancel':
            assert service.dispatch('catalog_cancel', dict(expected=expected, task_id=task))['state'] == 'canceled'
    finally:
        release.set()
        drain(scene)
    if change == 'remove':
        service.dispatch('catalog_remove', dict(expected=expected, source_id=second))
    elif change == 'logout':
        scene.accounts.logout(expected)
    service.close()
    scene.wire.calls.clear()
    with closing(CatalogService(scene.root, scene.pans)) as owner:
        idle_turn(owner)
        assert owner.index.waiting_scan() is None
        row, = owner.index.jobs(expected, task=task)['items']
        if change == 'continue':
            assert row['state'] == 'completed' and row['counts']['discovered'] == 1
        else:
            assert row['state'] in ('canceled', 'interrupted') and not scene.wire.calls


def test_idle_rechecks_a_legacy_directory_after_its_only_proof_was_evicted(scene):
    endpoint = offline_addition(scene)
    index = scene.index
    with index.transaction():
        index.db.execute('DELETE FROM scans')
        index.db.execute('DELETE FROM scan_results')
    scene.wire.calls.clear()
    idle_turn(scene.service)
    assert not scene.wire.calls
    idle_turn(scene.service)
    row, = index.jobs(scene.expected)['items']
    assert row['state'] == 'completed' and row['counts']['discovered'] == 2
    assert any(path == endpoint for path, _ in scene.wire.calls)
    assert len(scene.service.dispatch('catalog_wall', {})['items']) == 2


def test_idle_batch_yields_when_leaving_and_a_live_notification_can_promote_one_item(scene):
    endpoint = offline_addition(scene)
    idle_turn(scene.service)
    assert scene.service.updates.pending
    scene.service.updates.flush(idle=False)
    drain(scene)
    assert not any(path == endpoint for path, _ in scene.wire.calls)
    push(scene, endpoint.rsplit('/', 1)[-1])
    drain(scene)
    assert sum(path == endpoint for path, _ in scene.wire.calls) == 1
    assert not scene.service.updates.pending


def test_known_page_after_restart_does_not_hide_the_next_pending_page(scene):
    new_film(scene)
    task = scan(scene)
    source = scene.directory['id']
    assert scene.index.continue_recent(source, task, 1, added=True, more=True)
    scene.service.close()
    with closing(CatalogService(scene.root, scene.pans)) as owner:
        assert owner.index.continue_recent(source, task, 1, added=False, more=True)
        assert not owner.index.continue_recent(source, task, 2, added=False, more=False)
        assert not owner.index.continue_recent(source, task, 1, added=False, more=True)


def test_cold_notification_cannot_create_an_index_or_block_the_socket_reader(tmp_path):
    host = Host(tmp_path)
    try:
        host.idle_probe = lambda: True
        host.playing = False
        host._observe_server('a'*32, 'b'*64, ('x',), ('x',))
        assert host.index_worker is None
        host._tick_catalog()
        host.index_worker.join(2)
        assert not host.index_worker.is_alive() and not host.server_inbox
        assert host.catalog is None and not (tmp_path / 'media-index.sqlite3').exists()
    finally:
        host.close()


@pytest.mark.parametrize('provider', ['emby', 'jellyfin'])
def test_only_a_bound_positive_event_can_admit_a_new_item(tmp_path, provider):
    observed = []
    with closing(EmbyInvalidationHub(tmp_path, observe_server=lambda *args: observed.append(args))) as hub:
        def send(data):
            raw = json.dumps(dict(MessageType='LibraryChanged', Data=data))
            return hub.ingest_ws_message('a'*32, 'b'*64, 'user1', raw, provider=provider)
        assert not send(dict(UserId='user2', ItemsAdded=['x']))
        assert send(dict(ItemsAdded=['removed', 'a', 'a', '../path'], ItemsUpdated=['b'], ItemsRemoved=['removed']))
        assert observed == [('a'*32, 'b'*64, ('a', 'b'), ('a',))]
