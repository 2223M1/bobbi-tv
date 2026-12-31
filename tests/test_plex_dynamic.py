"""PMS wire-level directory, original playback and conditional progress tests."""
from copy import deepcopy
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from threading import Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, parse_qsl, urlsplit

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core.library_contract import LibraryError, Source
from bobbi_platform.emby_dynamic import execute, execute_home_rail, projection
from bobbi_platform.emby_session import EmbyInvalidationHub, EmbySessionReporter
from bobbi_platform.emby_ws_client import ws_accept_digest
from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.server_plex import Client, notification
from bobbi_platform.source_streams import SourceStreams, local_media_url
from fake_kodi_host import standard_handoff
from test_emby_primary_artwork import PNG
from test_library_plugin import plugin


def video(key='42', kind='movie'):
    tracks = [
        dict(streamType=1, index=0, codec='hevc', DOVIPresent=True, DOVIProfile=7, width=3840, height=2160),
        dict(streamType=2, index=1, codec='truehd', channels=8, languageCode='eng', displayTitle='Atmos'),
        dict(streamType=3, index=2, codec='srt', languageCode='zho', forced=True, key='/library/streams/3'),
    ]
    part = dict(id=84, key='/library/parts/84/735/file.mkv', size=100, file='/private/movie.mkv', Stream=tracks)
    return dict(ratingKey=key, type=kind, title='Movie', year=2025, summary='Test', duration=100000,
                viewOffset=42000, viewCount=0, lastViewedAt=1700000000,
                thumb=f'/library/metadata/{key}/thumb/741', Genre=[dict(tag='History')],
                Guid=[dict(id='tmdb://234')], Media=[dict(id=82, container='mkv', Part=[part])],
                Chapter=[dict(startTimeOffset=0, title='Chapter 1')],
                Marker=[dict(type='intro', startTimeOffset=1000, endTimeOffset=5200),
                        dict(type='credits', startTimeOffset=90000, endTimeOffset=99999)])


@pytest.fixture
def pms():
    state = SimpleNamespace(calls=[], writes=[], item=video(), size=100, sid='pms1', invalid_offset=False,
                            headers_only=False, mixed_hub=False,
                            before=lambda path: None)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def handle_request(self):
            parsed = urlsplit(self.path)
            path, args = parsed.path, parse_qs(parsed.query)
            state.calls.append((self.command, path, args, self.headers))
            state.before(path)
            assert 'fixture-secret' not in self.path
            assert self.headers.get('X-Plex-Token') == (None if path == '/identity' else 'fixture-secret')
            assert self.headers.get('X-Plex-Client-Identifier') == 'a' * 32
            value, status, raw, pagination = None, 200, b'', {}
            if path == '/:/websocket/notifications':
                assert not args and self.headers.get('Upgrade') == 'websocket'
                self.send_response(101)
                self.send_header('Connection', 'Upgrade')
                self.send_header('Upgrade', 'websocket')
                self.send_header('Sec-WebSocket-Accept', ws_accept_digest(self.headers['Sec-WebSocket-Key']))
                self.end_headers()
                msg = b'{"NotificationContainer":{"type":"timeline","TimelineEntry":[{"itemID":42,"state":5}]}}'
                self.wfile.write(bytes([0x81, len(msg)]) + msg)
                return
            if path == '/library/metadata/42/thumb/741':
                raw = PNG
            elif path == '/identity':
                value = dict(machineIdentifier=state.sid)
            elif path == '/library/metadata/42':
                value = dict(Metadata=[state.item])
            elif path == '/library/sections':
                value = dict(Directory=[dict(key='1', title='Cinema', type='movie'),
                                        dict(key='2', title='Audio', type='artist')])
            elif path in ('/library/sections/1/all', '/library/recentlyAdded', '/library/all'):
                start, size = [int(args['X-Plex-Container-' + field][0]) for field in ('Start', 'Size')]
                items = [video(str(key)) for key in range(start, min(start + size, 41))]
                if path == '/library/all':
                    assert args['type'] == ['18']
                    for row in items:
                        row['type'] = 'collection'
                value = dict(librarySectionID=1, totalSize=41, offset=start + int(state.invalid_offset), Metadata=items)
                pagination = {'X-Plex-Container-Start': start, 'X-Plex-Container-Total-Size': 41}
                if state.headers_only:
                    value = dict(librarySectionID=1, size=len(items), Metadata=items)
            elif path == '/library/metadata/3/children':
                row = dict(video('4', 'episode'), grandparentTitle='Story', parentIndex=1, index=2,
                           parentRatingKey='3', grandparentRatingKey='2', grandparentGuid='tmdb://425')
                episodes = getattr(state, 'episodes', [row])
                value = dict(size=len(episodes), Metadata=episodes)
                if getattr(state, 'expired', False):
                    status = 401
            elif path == '/hubs/continueWatching':
                value = dict(Hub=[
                    dict(hubIdentifier='home.continue', Metadata=[
                        dict(video(), source='server://pms1/com.plexapp.plugins.library'),
                        dict(video('91'), source='provider://tv.plex.vod'),
                        dict(video('92'), source='server://other/com.plexapp.plugins.library')]),
                    dict(hubIdentifier='home.ondeck', Metadata=[video('43', 'episode')]),
                    dict(hubIdentifier='ad', Metadata=[video('44')])])
                if state.mixed_hub:
                    value['Hub'].pop(1)
                    value['Hub'][0]['Metadata'].extend([video('45', 'episode'), dict(video('46', 'episode'), viewOffset=0)])
            elif path == '/hubs/search':
                value = dict(Hub=[dict(Metadata=[video(), dict(video('45'), key='https://wrong.invalid/')]),
                                  dict(Directory=[dict(ratingKey='7', type='show', title='Series')])])
            elif path == '/library/metadata/42/similar':
                value = dict(Metadata=[video('56')])
            elif path in ('/library/parts/84/735/file.mkv','/library/parts/86/735/file.mkv'):
                requested = re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers.get('Range'))
                start, end = map(int, requested.groups())
                raw, status = bytes(range(start, end + 1)), 206
            elif path == '/:/timeline':
                state.writes.append((self.command, args))
                state.item['viewOffset'] = int(args['time'][0])
            elif path in ('/:/scrobble', '/:/unscrobble'):
                state.writes.append((self.command, args))
            else:
                status = 404
            if value is not None:
                raw = json.dumps(dict(MediaContainer=value)).encode()
            self.send_response(status)
            for key, val in pagination.items():
                self.send_header(key, str(val))
            if status == 206:
                self.send_header('Content-Range', f'bytes {start}-{end}/{state.size}')
                self.send_header('Content-Type', 'video/x-matroska')
                self.send_header('ETag', '"edition1"')
            if raw == PNG:
                self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = handle_request

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        thread.start()
        state.base = f'http://127.0.0.1:{server.server_port}'
        state.client = Client(dict(provider='plex', token='fixture-secret', server_id='pms1',
                                   location=state.base, user_id='1', device_id='a' * 32))
        try:
            yield state
        finally:
            server.shutdown()
            thread.join(1)


@pytest.fixture
def registered(tmp_path, pms):
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        source = Source('a' * 32, 'Cinema', 'media_server', pms.base, password='fixture-secret',
                        metadata=dict(schema=2, provider='plex', server_id='pms1', user_id='1'))
        store.save(source, activate_server=store.server_binding('plex')[1])
        pms.store, pms.source = store, source
        pms.generation = store.source_snapshot(source.id)[1]
        yield pms


def test_gateway_serves_real_range_and_revokes_the_old_address(tmp_path, registered):
    pms = registered
    body = dict(request_id='b' * 32, source_id=pms.source.id, generation=pms.generation,
                selection=dict(kind='emby_file', server_id='pms1', user_id='1', item_id='42',
                               media_source_id='84', open_session=True))
    with closing(SourceStreams(tmp_path, lambda: True)) as gateway:
        result = gateway.open(body)
        assert [h.get('Range') for _, path, _, h in pms.calls if '/library/parts/' in path] == ['bytes=0-0']
        pms.size += 1
        assert gateway.open(dict(body, request_id='d' * 32))['size'] == pms.size
        pms.size += 65536
        with pytest.raises(LibraryError, match='SOURCE_STREAM_CHANGED'):
            gateway.open(dict(body, request_id='c' * 32))
        pms.size -= 65537
        url = local_media_url(result)
        assert 'fixture-secret' not in str(result) and pms.base not in str(result)
        assert result['identity_mode'] == 'strong_etag' and url.endswith('video.mkv')
        request = Request(url, headers={'Range': 'bytes=4-7'})
        with urlopen(request, timeout=3) as response:
            assert response.status == 206 and response.read() == bytes(range(4, 8))
        assert pms.calls[-1][-1].get('If-Match') == '"edition1"'
        pms.store.save(replace(pms.source, password='new-secret'))
        with pytest.raises(HTTPError):
            urlopen(request, timeout=3)


def test_previous_episode_opens_the_first_plex_part_and_rechecks_the_current_selection(tmp_path, registered):
    from bobbi_platform.owned_playback import emby_source_scope, resolve_owned_next_result
    pms = registered
    group = dict(parentIndex=1, parentRatingKey='3', grandparentRatingKey='2')
    pms.item = dict(video('42', 'episode'), index=1, **group)
    second = dict(video('43', 'episode'), index=2, **group)
    second['Media'][0]['Part'][0].update(id=85, key='/library/parts/85/735/second.mkv')
    pms.episodes = [pms.item, second]
    scope = emby_source_scope(provider='plex', server_id='pms1', user_id='1',
                              source_id=pms.source.id, generation=pms.generation)
    data = dict(_account=scope, _owned_source=dict(
        provider='plex', server_id='pms1', user_id='1', source_id=pms.source.id,
        source_generation=pms.generation, item_id='43', media_source_id='85'))
    spec = dict(resolver='emby_same_season', profile_root=str(tmp_path), series_id='2',
                season_id='3', season=1, episode=2)
    split = dict(id=86, size=100, key='/library/parts/86/735/file.mkv')
    with closing(SourceStreams(tmp_path, lambda: True)) as gateway:
        def previous():
            return resolve_owned_next_result(data, spec, lambda: False, intent=EpisodeIntent(final=True,direction=-1),
                host_call=lambda _, body, timeout: gateway.open(body), pick_version=lambda _: 0)
        result = previous()
        assert result.outcome == 'candidate' and result.candidate['_owned_source']['media_source_id'] == '84'
        assert result.candidate['_owned_source']['item_id'] == '42'
        assert 'fixture-secret' not in str(result) and not pms.writes
        pms.item['Media'][0]['Part'].append(split)
        first = previous()
        assert first.outcome == 'candidate' and first.candidate['_owned_next']['part_number'] == 1
        assert first.candidate['_owned_source']['media_source_id'] == '84'
        second_part = resolve_owned_next_result(first.candidate, first.candidate['_owned_next'], lambda:False,
                host_call=lambda _, body, timeout: gateway.open(body))
        assert second_part.candidate['_owned_source']['media_source_id'] == '86'
        pms.item['Media'][0]['Part'].pop()
        second['Media'][0]['Part'].append(split)
        assert previous().detail == 'multi_part'
        pms.expired = True
        assert previous().outcome == 'auth'
        assert len([path for _, path, *_ in pms.calls if '/library/parts/' in path]) == 3


@pytest.mark.parametrize('change', ['none', 'away', 'revoked', 'missing', 'multi'])
def test_reporter_commits_or_stops_at_the_last_verified_user_state(tmp_path, registered, change):
    pms = registered
    meta = dict(provider='plex', server_id='pms1', user_id='1', source_id=pms.source.id,
                source_generation=pms.generation, item_id='42', media_source_id='84',
                play_session_id=_body(pms)['PlaySessionId'], initial_ticks='420000000', initial_played='0')
    if change == 'missing':
        meta.pop('initial_ticks')
    if change == 'multi':
        pms.item['Media'].append(dict(id='83', Part=[dict(id='87', size=100, key='/library/parts/87/735/file.mkv')]))
    with closing(EmbyInvalidationHub(tmp_path)) as hub, closing(EmbySessionReporter(tmp_path, hub, start_worker=False)) as reporter:
        def emit(event, position):
            assert reporter.on_playback_event(dict(request_id='b' * 32, event=event, data={'_owned_source': meta},
                duration=100., position=position, observed_clock=True, reason='STOP', paused=event == 'PROGRESS'))
            reporter.drain_once()
        emit('AV_START', 42.12345)
        if change == 'away':
            pms.item['viewOffset'] = 68000
        if change == 'revoked':
            def revoke(path):
                if path == '/library/metadata/42':
                    pms.before = lambda _: None
                    with closing(Registry(pms.store.path)) as other:
                        other.remove(pms.source.id)
            pms.before = revoke
        emit('PROGRESS', 57.349)
        emit('TERMINAL', 61.123)
    states = [q['state'][0] for _, q in pms.writes]
    if change in ('none', 'multi'):
        assert states == ['playing', 'paused', 'stopped'] and pms.item['viewOffset'] == 61123
    elif change == 'away':
        assert states == ['playing'] and pms.item['viewOffset'] == 68000
    elif change == 'revoked':
        assert states == ['playing']
    else:
        assert not states


def test_notifications_fall_back_after_404_and_invalidate_on_the_shared_socket(tmp_path, registered):
    pms = registered
    changed = []
    with closing(EmbyInvalidationHub(tmp_path, observe_server=lambda *args: changed.append(args))) as hub:
        hub.ensure_ws_listener(pms.source.id, pms.generation)
        deadline = time.monotonic() + 2
        while not changed and time.monotonic() < deadline:
            time.sleep(.01)
    assert [p for _, p, *_ in pms.calls] == ['/:/websockets/notifications', '/:/websocket/notifications']
    assert changed == [(pms.source.id, pms.generation, ('42',), ('42',))]
    assert not pms.writes


def test_signed_poster_is_scoped_and_revoked_on_edit(tmp_path, registered):
    from bobbi_core.image_cache import ImageService
    from bobbi_platform.emby_artwork import reader, poster_factory
    from bobbi_platform.runtime import Runtime
    pms = registered
    with closing(Runtime(lambda *_: None, tmp_path / 'runtime.json')) as runtime:
        runtime.start()
        with closing(ImageService(tmp_path, private_art=reader(tmp_path, lambda: True))) as images:
            images.start()
            poster = poster_factory(tmp_path, pms.source.id, pms.generation, pms.store)('42', '741')
            assert 'fixture-secret' not in poster and pms.base not in poster and not pms.calls
            with urlopen(poster, timeout=3) as response:
                assert response.read() == PNG and 'no-store' in response.headers['Cache-Control']
            pms.store.remove(pms.source.id)
            with pytest.raises(HTTPError):
                urlopen(poster, timeout=3)


def test_kodi_directory_to_pinned_library_and_hub_resume_uses_only_local_routes(plugin, registered, tmp_path):
    pms = registered
    with closing(Host(tmp_path)) as host:
        host.start()

        def listing(action):
            plugin.rows.clear()
            action()
            assert plugin.ended[-1][1] == {'succeeded': True, 'cacheToDisc': False}
            for url, row, _ in plugin.rows:
                assert 'fixture-' not in url + str(row.art) and pms.base not in url + str(row.art)
            return [(dict(parse_qsl(urlsplit(url).query)), row, folder) for url, row, folder in plugin.rows]

        root = listing(lambda: execute(17, dict(action='browse', source=pms.source.id), pms.store, plugin.module.item))
        assert len(root) == 6 and all(folder for _, _, folder in root)
        library = root[-1][0]
        assert library['parent'] == 'folder:section_1'
        first = listing(lambda: plugin.module.execute(17, library))
        assert len(first) == 21 and first[-1][0]['page'] == '2' and first[-1][2]
        second = listing(lambda: plugin.module.execute(17, first[-1][0]))
        assert second[0][0]['id'] == '20' and second[0][1].info['year'] == 2025
        pinned = listing(lambda: execute_home_rail(17, dict(section='library', provider='plex',
                                                           source=pms.source.id, library='section_1')))
        assert len(pinned) == 20 and pinned[0][0]['id'] == '0'
        [(params, card, is_folder)] = listing(lambda: execute_home_rail(17, dict(section='resume', provider='plex')))
        assert not is_folder and params['id'] == '42' and params['resume_mode'] == 'resume'
        assert card.properties['IsPlayable'] == 'true' and card.properties['PercentPlayed'] == '42'
        assert not any('/library/metadata/42' in path for _, path, *_ in pms.calls)
        session = standard_handoff(host, plugin.module.execute, 17, params)
        assert plugin.resolved[-1][:2] == (17, True)
        played = plugin.resolved[-1][2]
        assert '/stream/' in played.path and 'fixture-' not in played.path and '|' not in played.path
        assert float(played.properties['StartOffset']) == 42
        assert session.current.request_id == played.properties['bobbi.standard.request']
        data = session.current.data
        assert data['_owned_source']['provider'] == 'plex' and data['_owned_source']['media_source_id'] == '84'
        assert data['_osd']['chapters'] == [[0, 'Chapter 1']]
        markers = data['_osd']['markers']
        assert (markers['intro'], markers['after_intro'], markers['credits']) == (1000, 5200, 90000)
        if 'after_credits' in markers:
            assert markers['after_credits'] == 99999
        assert data['_osd']['audio'] == ['Atmos']
        assert '/private' not in str(data) and 'fixture-secret' not in str(data)
        assert not pms.writes and not (tmp_path / 'media-index.sqlite3').exists()
        assert not list(tmp_path.rglob('MyVideos*.db'))


def test_switching_back_does_not_revive_old_plex_page_play_or_mark_urls(plugin, registered):
    pms = registered
    for source in (replace(pms.source, id='c' * 32, metadata=dict(pms.source.metadata, user_id='2')), pms.source):
        pms.store.save(source, activate_server=pms.store.server_binding('plex')[1])
    assert pms.store.source_snapshot(pms.source.id)[1] != pms.generation
    for route in (dict(action='emby_page', parent='folder:section_1'), dict(action='emby_play', id='42'),
                  dict(action='emby_mark', id='42', op='played')):
        plugin.module.execute(17, dict(route, source=pms.source.id, revision=pms.generation))
    assert not pms.calls and not plugin.rows and not any(ok for _, ok, _ in plugin.resolved)


def test_standard_directory_cards_one_read_per_page_and_safe_art(pms):
    client = pms.client
    client._identity(user_scoped_read=True)
    root, total = client.page_rows('root', 1, 20)
    assert total == 1 and projection(root[0])[:3] == ('section_1', 'Cinema', True)
    page, total = client.page_rows('folder:section_1', 3, 20, display=True)
    assert len(pms.calls) == 3 and total == 41 and len(page) == 1
    assert projection(page[0])[:3] == ('40', 'Movie', False)
    assert projection(page[0])[4] == '741' and page[0]['MediaSources'] == [{'Id': '84'}]
    assert page[0]['ProviderIds'] == {'Tmdb': '234'}
    assert page[0]['UserData']['LastPlayedDate'].startswith('2023-11-14')
    assert 'fixture-secret' not in str(page) and '/private' not in str(page)
    [episode], _ = client.season_episode_page('3', 1, 20)
    assert episode['SeasonId'] == '3' and episode['SeriesId'] == '2'
    assert episode['SeriesProviderIds'] == {'Tmdb': '425'} and 'ProviderIds' not in episode
    assert projection(episode)[3]['episode'] == 2
    rows, _ = client.page_rows('view:recent', 1, 20)
    assert len(rows) == 20
    rows, _ = client.page_rows('view:collections', 1, 20)
    assert all(row['Type'] == 'BoxSet' for row in rows)
    pms.invalid_offset = True
    with pytest.raises(PanError, match='REPLY_INVALID'):
        client.page_rows('folder:section_1', 2, 20)
    pms.headers_only = True
    page, total = client.page_rows('folder:section_1', 2, 20)
    assert total == 41 and page[0]['Id'] == '20' and page[-1]['Id'] == '39'


def test_only_local_hubs_and_no_detail_requests(pms):
    views = {'view:resume': ['42'], 'view:nextup': ['43'], 'view:search:Example': ['42', '7'],
             'view:similar:42': ['56']}
    for view, expected in views.items():
        cards, total = pms.client.page_rows(view, 1, 20, display=True)
        assert [c['Id'] for c in cards] == expected and total == len(expected)
    assert len(pms.calls) == len(views)
    assert pms.calls[2][2]['query'] == ['Example']
    for parent in ('folder:../invalid', 'view:similar:42?key=unexpected', 'view:favorites'):
        with pytest.raises(PanError):
            pms.client.page_rows(parent, 1, 20)
    assert len(pms.calls) == len(views)
    pms.mixed_hub = True
    [next_episode], total = pms.client.page_rows('view:nextup', 1, 20)
    assert total == 1 and next_episode['Id'] == '46'


def test_exact_part_selection_tracks_and_segments(pms):
    detail = pms.client._item('42')
    assert pms.calls[-1][2] == dict(includeMarkers=['1'], includeChapters=['1'], includeGuids=['1'])
    assert detail['RunTimeTicks'] == 1000000000
    assert detail['IntroEndPositionTicks'] == 52000000 and detail['CreditsStartPositionTicks'] == 900000000
    assert detail['CreditsEndPositionTicks'] == 999990000
    assert detail['Chapters'] == [dict(StartPositionTicks=0, Name='Chapter 1')]
    one, = detail['MediaSources']
    assert one['Id'] == '84' and one['Name'] == 'movie.mkv'
    assert 'private' not in str(detail) and '/library/streams' not in str(detail)
    video_track, audio, sub = one['MediaStreams']
    assert video_track['DOVIProfile'] == 7 and video_track['VideoRangeType'] == 'DOVI'
    assert audio['DisplayTitle'] == 'Atmos' and audio['Channels'] == 8
    assert sub['Language'] == 'zho' and sub['IsExternal'] and sub['IsForced']
    grant = pms.client.prepare_playback('42', '84')
    assert grant['size'] == 100 and not any('/library/parts/' in call[1] for call in pms.calls)
    assert grant['url'] == pms.base + '/library/parts/84/735/file.mkv' and 'fixture-secret' not in str(grant)
    for invalid in ('42', '82', '85'):
        with pytest.raises(PanError, match='FILE_CHANGED'):
            pms.client.prepare_playback('42', invalid)
    parts = pms.item['Media'][0]['Part']
    parts.append(dict(parts[0], id=85, key='/library/parts/85/735/file.mkv'))
    detail = pms.client._item('42')
    assert len(detail['MediaSources']) == 2 and 'Chapters' not in detail and 'Markers' not in detail


def _body(pms):
    opened = pms.client.prepare_playback('42', '84')
    return dict(ItemId='42', MediaSourceId='84', PlaySessionId=opened['play_session_id'],
                Baseline=dict(PlaybackPositionTicks=420000000, Played=False), PositionTicks=470001111)


def test_timeline_posts_only_confirmed_ms_and_uses_session_header(pms):
    body = _body(pms)
    with pytest.raises(PanError, match='PAN_ACCOUNT_CHANGED'):
        pms.client.report_playback('start', body)
    assert not pms.writes
    pms.client.before_write = lambda: None
    for ev, state in [('start', 'playing'), ('progress', 'paused'), ('stop', 'stopped')]:
        pms.client.report_playback(ev, dict(body, IsPaused=ev == 'progress'))
        method, query = pms.writes[-1]
        assert method == 'POST' and query == dict(key=['/library/metadata/42'], ratingKey=['42'],
            duration=['100000'], state=[state], time=[str(body['PositionTicks'] // 10000)])
        assert pms.calls[-1][3].get('X-Plex-Session-Identifier') == body['PlaySessionId']
        body['Baseline']['PlaybackPositionTicks'] = body['PositionTicks']
        body['PositionTicks'] += 30000000
    assert len(pms.writes) == 3
    pms.client.set_played('42', True)
    pms.client.set_played('42', False)
    assert [pms.calls[i][1] for i in (-3, -1)] == ['/:/scrobble', '/:/unscrobble']
    assert all(m == 'PUT' and q == dict(identifier=['com.plexapp.plugins.library'], key=['42'])
               for m, q in pms.writes[-2:])


@pytest.mark.parametrize('change', ['other-device', 'played', 'user-unknown', 'machine', 'media', 'key',
                                    'multi', 'cancel', 'origin', 'missing-session', 'no-clock', 'wrong-duration'])
def test_no_write_after_conflict_or_untrusted_selection(pms, change):
    body = _body(pms)
    pms.client.before_write = lambda: pytest.fail('Invalid playback reached the write fence')
    item = pms.item
    if change == 'other-device':
        item['viewOffset'] += 1000
    elif change == 'played':
        item.update(viewOffset=0, viewCount=1)
    elif change == 'user-unknown':
        item.pop('viewOffset')
        item.pop('viewCount')
        body['Baseline']['PlaybackPositionTicks'] = 0
    elif change == 'machine':
        pms.sid = 'changed'
    elif change == 'media':
        item['Media'][0]['id'] += 1
    elif change == 'key':
        item['Media'][0]['Part'][0]['key'] = '/library/parts/84/736/file.mkv'
    elif change == 'multi':
        item['Media'].append(deepcopy(item['Media'][0]))
    elif change == 'cancel':
        def changed():
            raise PanError('PAN_ACCOUNT_CHANGED')
        pms.client.before_write = changed
    elif change == 'origin':
        item['Media'][0]['Part'][0]['key'] = 'https://elsewhere.invalid/library/parts/84/735/file.mkv'
    elif change == 'missing-session':
        body.pop('PlaySessionId')
    elif change == 'no-clock':
        body['PositionTicks'] = True
    elif change == 'wrong-duration':
        body['PositionTicks'] = 10000000000000
    with pytest.raises(PanError):
        pms.client.report_playback('stop', body)
    assert not pms.writes


def test_notifications_are_invalidations_only_and_avoid_playing_chatter():
    def event(state, user='7'):
        return dict(NotificationContainer=dict(type='playing',
            PlaySessionStateNotification=[dict(ratingKey='42', userID=user, state=state)]))
    assert notification(event('paused'), '7') == ('UserDataChanged', ('42',), (), ())
    assert notification(event('stopped', '8'), '7') is None
    assert notification(event('playing'), '7') is None
    assert notification(dict(NotificationContainer=dict(type='timeline',
        TimelineEntry=[dict(itemID=9, state=5), dict(itemID=9, state=9)])), '7') == ('LibraryRemoved', ('9',), (), ())
    assert notification(dict(NotificationContainer=dict(type='timeline',
        TimelineEntry=[dict(itemID=9, state=5)])), '7') == ('LibraryChanged', ('9',), ('9',), ('9',))
    assert notification(dict(NotificationContainer=dict(type='timeline',
        TimelineEntry=[dict(itemID='bad/id', state=5)])), '7') is None


def test_timeline_follows_only_the_selected_second_edition_even_if_media_are_reordered(pms):
    pms.client.before_write = lambda: None
    second = dict(id=85, duration=120000, Part=[dict(id=86, size=93, key='/library/parts/86/735/file.mkv')])
    pms.item['Media'].append(second)
    grant = pms.client.prepare_playback('42', '86')
    msg = dict(ItemId='42', MediaSourceId='86', PlaySessionId=grant['play_session_id'],
               Baseline=dict(PlaybackPositionTicks=420000000, Played=False), PositionTicks=510000000)
    pms.item['Media'].reverse()
    pms.client.report_playback('start', msg)
    assert pms.writes[-1][1]['duration'] == ['120000']
    msg['Baseline']['PlaybackPositionTicks'] = msg['PositionTicks']
    with pytest.raises(PanError):
        pms.client.report_playback('progress', dict(msg, MediaSourceId='84'))
    second['id'] = 89
    with pytest.raises(PanError):
        pms.client.report_playback('progress', msg)
    assert len(pms.writes) == 1


@pytest.mark.parametrize('case', ['finish', 'already', 'newer', 'explicit_stop', 'replacement'])
def test_plex_scrobbles_natural_completion_once_only_after_stop_readback(tmp_path, registered, case):
    pms = registered
    pms.item['Media'].append(dict(id=83, Part=[dict(id=87, size=100, key='/library/parts/87/735/file.mkv')]))
    meta = dict(provider='plex', server_id='pms1', user_id='1', source_id=pms.source.id,
                source_generation=pms.generation, item_id='42', media_source_id='84',
                play_session_id=_body(pms)['PlaySessionId'], initial_ticks='420000000', initial_played='0')
    def concurrent_state(path):
        if path == '/library/metadata/42' and pms.writes and pms.writes[-1][1].get('state') == ['stopped']:
            if case == 'already':
                pms.item.update(viewOffset=0, viewCount=1)
            if case == 'newer':
                pms.item.update(viewOffset=6000)
            if case == 'replacement':
                pms.item['Media'].pop(0)
    pms.before = concurrent_state
    with closing(EmbyInvalidationHub(tmp_path)) as hub, closing(EmbySessionReporter(tmp_path, hub, start_worker=False)) as reporter:
        for event, position in [('AV_START', 42.), ('TERMINAL', 99.99985)]:
            assert reporter.on_playback_event(dict(request_id='f'*32, event=event, data={'_owned_source':meta},
                duration=100., position=position, observed_clock=True, paused=False,
                reason='STOP' if case=='explicit_stop' else 'NATURAL_EOF'))
            reporter.drain_once()
    assert [record[1]['state'] for record in pms.writes[:2]] == [['playing'], ['stopped']]
    assert pms.writes[2:] == ([('PUT', dict(identifier=['com.plexapp.plugins.library'], key=['42']))]
                              if case == 'finish' else [])


def test_plex_split_timeline_offsets_and_only_last_part_can_finish(tmp_path, registered):
    from bobbi_platform.owned_playback import first_parts, resume_part
    from bobbi_platform.server_progress import resume_seconds
    pms=registered
    pms.item['viewOffset']=42000
    parts=pms.item['Media'][0]['Part']
    parts[0]['duration']=40000
    parts.append(dict(id=86,duration=60000,size=100,key='/library/parts/86/735/file.mkv'))
    detail=pms.client._item('42')
    [first]=first_parts(detail)
    selected=resume_part(detail,first)
    assert selected['Id']=='86'
    meta=dict(provider='plex',server_id='pms1',user_id='1',source_id=pms.source.id,
              source_generation=pms.generation,item_id='42',initial_ticks='420000000',initial_played='0')
    assert resume_seconds(detail,selected,meta)==2
    with closing(EmbyInvalidationHub(tmp_path)) as hub, closing(EmbySessionReporter(tmp_path,hub,start_worker=False)) as reporter:
        for i,(pid,duration) in enumerate([('84',40),('86',60)]):
            grant=pms.client.prepare_playback('42',pid)
            owned=dict(meta,media_source_id=pid,play_session_id=grant['play_session_id'])
            owned['initial_ticks']=str(pms.item['viewOffset'] * 10000)
            for event,position in [('AV_START',1),('TERMINAL',duration)]:
                assert reporter.on_playback_event(dict(request_id=str(i)*32,event=event,data={'_owned_source':owned},
                    duration=duration,position=position,observed_clock=True,paused=False,reason='NATURAL_EOF'))
                reporter.drain_once()
            assert pms.writes[2*i][1]['time']==[str(1000+40000*i)]
            assert pms.writes[2*i][1]['duration']==['100000']
            if not i:
                assert len(pms.writes)==2 and pms.writes[1][1]['time']==['40000']
    assert pms.writes[-1][0]=='PUT' and len(pms.writes)==5
