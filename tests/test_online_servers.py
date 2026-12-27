"""Public directory, loopback origin and playback reporter for both server protocols."""
from contextlib import closing
from dataclasses import replace
import json
from time import monotonic, sleep
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, urlopen

import pytest

from bobbi_platform import emby_dynamic
from bobbi_platform.owned_playback import emby_source_scope
from bobbi_platform.emby_session import EmbyInvalidationHub, EmbySessionReporter, TICKS_PER_SECOND
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.server_emby import Client
from bobbi_platform.server_online import connection
from test_emby_playback_closed_loop import emby_env
from test_emby_primary_artwork import PNG
from test_library_plugin import plugin

pytestmark = pytest.mark.parametrize('emby_env', ('emby', 'jellyfin'), indirect=True)


def params(url):
    return dict(parse_qsl(urlsplit(url).query))


def open_page(plugin, env, route):
    plugin.rows.clear()
    before = len(plugin.ended)
    plugin.module._dispatch(17, route)
    assert not env.dialogs
    assert len(plugin.ended) == before + 1 and plugin.ended[-1][1] == dict(succeeded=True, cacheToDisc=False)
    for target, row, folder in plugin.rows:
        assert target.startswith('plugin://plugin.video.bobbi.library/?')
        assert env.srv.base not in target and 'token-' not in target
        assert 'token-' not in repr(row.art)
        assert folder or row.properties['IsPlayable'] == 'true'
    return [(params(url), row, folder) for url, row, folder in plugin.rows]


def test_browse_library_sections_and_pinned_page_without_index(plugin, emby_env, monkeypatch):
    env = emby_env
    provider = env.src_a.metadata['provider']
    env.srv.items['ua', '1001']['ImageTags'] = {'Primary': 'poster_v1'}
    monkeypatch.setattr(plugin.module.xbmcgui.ListItem, 'addContextMenuItems',
                        lambda self, items: setattr(self, 'menu', items), raising=False)
    plugin.module.execute(17, dict(kind='media_server'))
    target, _, folder = next(row for row in plugin.rows if row[1].label == env.src_a.name)
    start = params(target)
    assert folder and start['revision'] == env.rev_a and len(start['profile']) == 64
    assert 'token-' not in target and env.srv.base not in target
    rows = open_page(plugin, env, dict(start, visit='c' * 32))
    links = {route.get('parent'): route for route, _, _ in rows}
    assert {'recent', 'resume', 'nextup', 'favorites', 'genres', 'collections', 'folder:films'} <= links.keys()
    for section, path, key, value in (
        ('nextup', '/Shows/NextUp', 'UserId', 'ua'), ('favorites', '/Users/ua/Items', 'Filters', 'IsFavorite'),
        ('collections', '/Users/ua/Items', 'IncludeItemTypes', 'BoxSet'),
        ('folder:films', '/Users/ua/Items', 'ParentId', 'films'),
    ):
        before = len(env.srv.queries)
        open_page(plugin, env, links[section])
        assert len(env.srv.queries) == before + 3
        endpoint, args = env.srv.queries[-1]
        assert endpoint == path and args[key] == [value] and args['Limit'] == ['20']
    genre, _, folder = open_page(plugin, env, links['genres'])[0]
    assert folder and genre['parent'] == 'genre:drama'
    movie, card, _ = open_page(plugin, env, genre)[0]
    assert env.srv.queries[-1][1]['GenreIds'] == ['drama']
    assert movie['source'] == env.src_a.id and movie['id'] == '1001'
    assert card.properties['Bobbi.Emby.Authority'] == provider + '_server'
    similar = next(action for _, action in card.menu if 'similar%3A' in action)
    open_page(plugin, env, params(similar.split('"')[1]))
    assert env.srv.queries[-1][0] == '/Items/1001/Similar'
    # An explicitly selected non-default connection gets its own posters.
    with urlopen(card.art['poster'], timeout=3) as image:
        assert image.read() == PNG
    assert all(token == 'token-a' for _, _, token, _ in env.srv.calls)

    with closing(Registry(plugin.path)) as store:
        assert emby_dynamic.libraries(store, env.src_a) == (('films', 'Films'),)
        with pytest.raises(PanError, match='ACCOUNT_CHANGED'):
            emby_dynamic.libraries(store, env.src_a, current=lambda: False)
    plugin.props['Bobbi.Rail.Revision.pinned_1'] = '1'
    pin = dict(provider=provider, source=env.src_a.id, rail='pinned_1', revision='1',
               section='library', library='films')
    plugin.rows.clear()
    emby_dynamic.execute_home_rail(17, pin)
    assert len(plugin.rows) == 2 and plugin.rows[0][1].label == 'Shared Movie (ua)'
    count = len(env.srv.calls)
    plugin.rows.clear()
    emby_dynamic.execute_home_rail(17, pin)
    assert len(plugin.rows) == 2 and len(env.srv.calls) == count
    # Retarget the same slot without changing revision. Its cache key still changes.
    plugin.rows.clear()
    emby_dynamic.execute_home_rail(17, dict(pin, library='season2'))
    assert [row.label for _, row, _ in plugin.rows] == ['Episode 3', 'Episode 4']
    assert len(env.srv.calls) == count + 3
    assert not (env.tmp_path / 'media-index.sqlite3').exists()
    assert not list(env.tmp_path.rglob('MyVideos*.db'))


def test_exact_disc_gateway_and_sibling_validation(plugin, emby_env):
    env = emby_env
    movie = env.srv.items['ua', '1001']
    first, second = movie['MediaSources']
    first.update(VideoType='Iso', Path='/movie.iso')
    second.update(VideoType='BluRay', Path='/movie/BDMV/STREAM/00001.m2ts')
    movie['MediaSources'].append(dict(second, Id='folder', Path='/movie/BDMV/index.bdmv'))
    env.srv.media_etags.update(v4k='"iso"', v1080='"m2ts"')
    client = Client(env.src_a.metadata['provider'], connection(env.src_a))
    scanned = client.list_files('item:1001')
    assert [row['name'] for row in scanned['items']] == ['movie.iso', '00001.m2ts']
    assert scanned['excluded_versions'] == {'unsupported': 1}
    for index, suffix in enumerate(('.iso', '.m2ts')):
        env.picks[:] = [index]
        count = len(env.srv.media_requests)
        plugin.module._dispatch(17, dict(action='emby_play', id='1001', source=env.src_a.id,
                                         revision=env.rev_a))
        _, ok, item = plugin.resolved[-1]
        assert ok and not env.dialogs
        assert env.srv.media_requests[count:] == [((first, second)[index]['Id'], 'bytes=0-0', None)]
        assert item.path.startswith('http://127.0.0.1:') and item.path.endswith(suffix)
        assert 'token-' not in item.path and '|' not in item.path
        with urlopen(Request(item.path, headers={'Range': 'bytes=1-3'}), timeout=4) as reply:
            assert reply.status == 206 and reply.read() == b'xxx'
        rid = item.properties['bobbi.standard.request']
        data = env.host.owned_tracks[rid]['data']
        assert data['_owned_source']['provider'] == env.src_a.metadata['provider']
        assert data['_owned_source']['media_source_id'] == (first, second)[index]['Id']
        assert all(token == 'token-a' for _, _, token, _ in env.srv.calls)
    with pytest.raises(PanError, match='UNSUPPORTED'):
        client.open_playback_session('1001', 'folder', authenticated=True)


def test_progress_rechecks_live_user_state_and_never_blindly_overwrites(plugin, emby_env):
    env = emby_env
    user = env.srv.items['ua', '1001']['UserData']
    current = [True]
    meta = dict(provider=env.src_a.metadata['provider'], server_id='srv1', user_id='ua',
                source_id=env.src_a.id, source_generation=env.rev_a, item_id='1001',
                media_source_id='v4k', initial_ticks=str(user['PlaybackPositionTicks']), initial_played='0')
    hub = EmbyInvalidationHub(env.tmp_path)
    reporter = EmbySessionReporter(env.tmp_path, hub, start_worker=False, current=lambda: current[0])

    def event(request, kind, position):
        assert reporter.on_playback_event(dict(event=kind, request_id=request, duration=3600, position=position,
            observed_clock=True, reason='STOP', data={'_owned_source': meta.copy()}))
        reporter.drain_once()

    def writes():
        return [path for method, path, _, _ in env.srv.calls if method == 'POST']

    try:
        mismatched = emby_source_scope(provider=meta['provider'], source_id=env.src_b.id,
            generation=env.rev_b, server_id='srv1', user_id='ub')
        assert not reporter.on_playback_event(dict(event='AV_START', request_id='first', position=900,
            data={'_account': mismatched, '_owned_source': meta}))
        assert not reporter.on_playback_event(dict(event='AV_START', request_id='first', position=900,
            data={'request_id': 'different', '_owned_source': meta}))
        assert not reporter.on_playback_event(dict(event='AV_START', request_id='first',
            data={'_owned_source': meta}))
        for invalid in (-1, float('nan'), float('inf'), True, None):
            assert not reporter.on_playback_event(dict(event='AV_START', request_id='first',
                position=invalid, data={'_owned_source': meta}))
        assert not env.srv.calls
        event('first', 'AV_START', 905)
        event('first', 'PROGRESS', 180)  # A genuine backward seek is permitted.
        assert user['PlaybackPositionTicks'] == 180 * TICKS_PER_SECOND
        user.update(Played=False, PlaybackPositionTicks=0)  # Reset on another client.
        event('first', 'PROGRESS', 240)
        event('first', 'TERMINAL', 260)
        assert user['PlaybackPositionTicks'] == 0
        assert writes() == ['/Sessions/Playing', '/Sessions/Playing/Progress']
        event('stale', 'AV_START', 30)
        assert len(writes()) == 2  # Already changed between selection and AV_START.
        meta.update(initial_ticks='0')
        event('new', 'AV_START', 0)
        current[0] = False
        event('new', 'TERMINAL', 531)
        assert len(writes()) == 3
        assert all(token == 'token-a' for _, _, token, _ in env.srv.calls)
        assert not env.srv.items['ub', '1001']['UserData']['Played']
    finally:
        reporter.close()
        hub.close()


def test_two_users_share_one_socket_worker_and_only_positive_index_hints(plugin, emby_env, monkeypatch):
    from types import SimpleNamespace
    from bobbi_platform import emby_ws_client

    select = emby_ws_client.select.select
    waits = []

    def watch(read, write, exceptional, timeout):
        waits.append((len(read), timeout))
        return select(read, write, exceptional, timeout)

    monkeypatch.setattr(emby_ws_client, 'select', SimpleNamespace(select=watch))
    env = emby_env
    hints = []
    hub = EmbyInvalidationHub(env.tmp_path, observe_server=lambda *args: hints.append(args))
    a = env.src_a.id, env.rev_a
    b = env.src_b.id, env.rev_b

    def wait_for(predicate):
        deadline = monotonic() + 4
        while not predicate() and monotonic() < deadline:
            sleep(.01)
        assert predicate()

    try:
        for key in (a, b):
            hub.ensure_ws_listener(*key)
        wait_for(lambda: all(hub.snapshot(*key)['ws_connected'] for key in (a, b)))
        start = [hub.snapshot(*key)['revision'] for key in (a, b)]
        env.srv.push_ws_json({'MessageType': 'UserDataChanged', 'Data': {'UserId': 'ub', 'UserDataList': []}})
        wait_for(lambda: hub.snapshot(*b)['revision'] > start[1])
        assert hub.snapshot(*a)['revision'] == start[0] and not hints
        env.srv.push_ws_json({'MessageType': 'LibraryChanged', 'Data': {'ItemsUpdated': ['abc'], 'ItemsRemoved': ['def']}})
        wait_for(lambda: len(hints) == 2)
        assert set(hints) == {(*a, ('abc',), ()), (*b, ('abc',), ())}
        assert len({entry[1] for entry in hub._ws_workers.values()}) == 1
        assert any(count == 2 and timeout >= 1 for count, timeout in waits)
        hub.retain_ws_listeners({b})
        wait_for(lambda: not hub.snapshot(*a)['ws_connected'])
        assert hub.snapshot(*b)['ws_connected']
        assert len(env.srv.calls) == 2  # No periodic HTTP metadata probes.
    finally:
        assert hub.close()


def test_force_keepalive_replies_over_the_same_socket_without_a_poll(emby_env):
    env = emby_env
    clock = [10.]
    hub = EmbyInvalidationHub(env.tmp_path, clock=lambda: clock[0])
    key = env.src_a.id, env.rev_a
    try:
        hub.ensure_ws_listener(*key)
        deadline = monotonic() + 4
        while not env.srv.ws_sockets and monotonic() < deadline:
            sleep(.01)
        sock = env.srv.ws_sockets[0]
        sock.settimeout(3)

        def receive(length):
            data = b''
            while len(data) < length:
                part = sock.recv(length - len(data))
                assert part
                data += part
            return data

        def expect_heartbeat():
            first, size = receive(2)
            assert first == 0x81 and size & 0x80
            mask, payload = receive(4), receive(size & 127)
            raw = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            assert json.loads(raw) == {'MessageType': 'KeepAlive'}

        env.srv.push_ws_json(dict(MessageType='ForceKeepAlive', Data=30))
        expect_heartbeat()
        clock[0] += 15
        expect_heartbeat()
        assert len(env.srv.calls) == 1
    finally:
        assert hub.close()


def test_stale_actions_fail_before_network_but_admitted_player_stays_bound(plugin, emby_env):
    env = emby_env
    provider = env.src_a.metadata['provider']
    with closing(Registry(plugin.path)) as store:
        store.save(env.src_a, activate_server=store.server_binding(provider)[1])
        rev = store.source_snapshot(env.src_a.id)[1]
        scope = emby_source_scope(provider=provider, source_id=env.src_a.id, generation=rev,
                                  server_id='srv1', user_id='ua')
        route = dict(source=env.src_a.id, revision=rev)
        emby_dynamic.execute(17, dict(route, action='emby_play', id='1001'), store, plugin.module.item)
        assert plugin.resolved[-1][1]
        path = plugin.resolved[-1][2].path
        for source in (env.src_b, env.src_a):
            store.save(source, activate_server=store.server_binding(provider)[1])
        count = len(env.srv.calls)
        for stale in (dict(action='emby_page', parent='recent'), dict(action='emby_play', id='1001'),
                      dict(action='emby_mark', op='favorite', id='1001')):
            emby_dynamic.execute(17, dict(route, **stale), store, plugin.module.item)
        assert len(env.dialogs) == 3 and not plugin.resolved[-1][1] and not plugin.ended[-1][1]['succeeded']
        with pytest.raises(PanError, match='ACCOUNT_CHANGED'):
            env.host.dispatch('emby_user_state', dict(source_scope=scope, operation='played', item_id='1001'))
        assert len(env.srv.calls) == count
        with urlopen(Request(path, headers={'Range': 'bytes=1-2'}), timeout=3) as reply:
            assert reply.read() == b'xx'
        assert env.srv.calls[-1][2] == 'token-a'
        fresh = dict(route, revision=store.source_snapshot(env.src_a.id)[1])
        emby_dynamic.execute(17, dict(fresh, action='emby_mark', op='favorite', id='1001'), store,
                             plugin.module.item)
        assert env.srv.items['ua', '1001']['UserData']['IsFavorite']
        assert not env.srv.items['ub', '1001']['UserData']['IsFavorite']


def test_changed_credentials_after_read_before_write_cancel_the_post(plugin, emby_env, monkeypatch):
    env = emby_env
    meta = dict(provider=env.src_a.metadata['provider'], server_id='srv1', user_id='ua',
                source_id=env.src_a.id, source_generation=env.rev_a, item_id='1001',
                media_source_id='v4k', initial_ticks=str(900 * TICKS_PER_SECOND), initial_played='0')
    fetch = Client._item

    def rotate_after_response(client, item):
        detail = fetch(client, item)
        with closing(Registry(plugin.path)) as store:
            store.save(replace(env.src_a, password='new-credential'))
        return detail

    monkeypatch.setattr(Client, '_item', rotate_after_response)
    hub = EmbyInvalidationHub(env.tmp_path)
    reporter = EmbySessionReporter(env.tmp_path, hub, start_worker=False)
    try:
        assert reporter.on_playback_event(dict(event='AV_START', request_id='read-switch', duration=3600,
            position=913, observed_clock=True, data={'_owned_source': meta}))
        reporter.drain_once()
        assert [(method, path) for method, path, _, _ in env.srv.calls] == [('GET', '/Users/ua/Items/1001')]
    finally:
        reporter.close()
        hub.close()


def test_initial_socket_is_not_a_content_change_but_rejoining_after_a_gap_is(emby_env):
    hub = EmbyInvalidationHub(emby_env.tmp_path)
    key = emby_env.src_a.id, emby_env.rev_a

    def wait_for(predicate):
        deadline = monotonic() + 4
        while not predicate() and monotonic() < deadline:
            sleep(.01)
        assert predicate()

    try:
        hub.ensure_ws_listener(*key)
        wait_for(lambda: hub.snapshot(*key)['ws_connected'])
        baseline = hub.snapshot(*key)
        assert baseline['revision'] == 1 and baseline['sync_state'] == 'idle'
        hub.retain_ws_listeners(set())
        wait_for(lambda: not hub.snapshot(*key)['ws_connected'])
        hub.ensure_ws_listener(*key, force=True)
        wait_for(lambda: hub.snapshot(*key)['ws_connected'])
        resumed = hub.snapshot(*key)
        assert resumed['revision'] == 2 and resumed['sync_state'] == 'dirty'
    finally:
        assert hub.close()


def test_slow_handshake_does_not_delay_connected_socket(emby_env):
    from threading import Event, current_thread
    blocked, release, delivered = Event(), Event(), Event()
    env = emby_env
    hub = EmbyInvalidationHub(env.tmp_path, observe_server=lambda *_: delivered.set())
    fast, slow = (env.src_a.id, env.rev_a), (env.src_b.id, env.rev_b)
    def stalled(*args):
        assert current_thread().name != 'bobbi-server-ws'
        blocked.set()
        release.wait(3)
        raise OSError('late handshake')
    try:
        hub.ensure_ws_listener(*fast)
        deadline = monotonic() + 3
        while not hub.snapshot(*fast)['ws_connected'] and monotonic() < deadline:
            sleep(.01)
        assert hub.snapshot(*fast)['ws_connected']
        hub.ensure_ws_listener(*slow, connect_fn=stalled)
        assert blocked.wait(2)
        env.srv.push_ws_json({'MessageType':'LibraryChanged', 'Data':{'ItemsUpdated':['item']}})
        assert delivered.wait(1) and not release.is_set()
        assert hub.snapshot(*fast)['ws_connected'] and not hub.snapshot(*slow)['ws_connected']
    finally:
        release.set()
        assert hub.close()


@pytest.mark.parametrize('enabled', (True, False))
def test_only_selected_playback_reads_segments_using_the_captured_account(plugin, emby_env, enabled):
    from uuid import UUID
    env = emby_env
    uid, item = 'ua', 'a' * 32
    detail = dict(env.srv.items[uid, 'ep3'], Id=item)
    if env.src_a.metadata['provider'] == 'emby':
        detail['HasMediaSegments'] = True
    env.srv.items[uid, item] = detail
    if enabled:
        env.srv.segments[uid, item] = [
            dict(ItemId=str(UUID(item)), Type='Intro', StartTicks=0, EndTicks=105_000_000),
            dict(ItemId=item, Type=4, StartTicks=10_000_000_000, EndTicks=11_000_000_000),
            dict(ItemId='b' * 32, Type='Intro', StartTicks=0, EndTicks=140_000_000),
            dict(Type=4, StartTicks=5, EndTicks=500_000)]
    client = Client(env.src_a.metadata['provider'], connection(env.src_a))
    client.list_files('item:' + item)
    client._item(item)
    assert not any(path.startswith('/MediaSegments/') for _, path, *_ in env.srv.calls)
    from fake_kodi_host import standard_handoff
    session = standard_handoff(env.host, plugin.module.execute, 17,
                               dict(action='emby_play', id=item, source=env.src_a.id, revision=env.rev_a))
    _, ok, li = plugin.resolved[-1]
    assert ok and not env.dialogs
    assert session.current['request_id'] == li.properties['bobbi.standard.request']
    data = session.current['data']
    expected = dict(intro=0, after_intro=10500, credits=1000000, after_credits=1100000)
    assert data['_osd']['markers'] == (expected if enabled else {})
    assert [r for r in env.srv.calls if r[1].startswith('/MediaSegments/')] == [
        ('GET', '/MediaSegments/' + item, 'token-a', None)]
