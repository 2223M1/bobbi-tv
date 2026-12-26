"""PMS wire-level directory, original playback and conditional progress tests."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_platform.emby_dynamic import projection
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.server_plex import Client, notification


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
                            before=lambda path: None)

    class Handler(BaseHTTPRequestHandler):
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
            value, status, raw = None, 200, b''
            if path == '/identity':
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
            elif path == '/library/metadata/3/children':
                row = dict(video('4', 'episode'), grandparentTitle='Story', parentIndex=1, index=2,
                           parentRatingKey='3', grandparentRatingKey='2', grandparentGuid='tmdb://425')
                value = dict(size=1, Metadata=[row])
            elif path == '/hubs/continueWatching':
                value = dict(Hub=[
                    dict(hubIdentifier='home.continue', Metadata=[video(), video(), dict(video('91'), source='commercial')]),
                    dict(hubIdentifier='home.ondeck', Metadata=[video('43', 'episode')]),
                    dict(hubIdentifier='ad', Metadata=[video('44')])])
            elif path == '/hubs/search':
                value = dict(Hub=[dict(Metadata=[video(), dict(video('45'), key='https://wrong.invalid/')]),
                                  dict(Directory=[dict(ratingKey='7', type='show', title='Series')])])
            elif path == '/library/metadata/42/similar':
                value = dict(Metadata=[video('56')])
            elif path == '/library/parts/84/735/file.mkv':
                assert self.headers.get('Range') == 'bytes=0-0'
                raw, status = b'x', 206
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
            if status == 206:
                self.send_header('Content-Range', 'bytes 0-0/' + str(state.size))
                self.send_header('Content-Type', 'video/x-matroska')
                self.send_header('ETag', '"edition1"')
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


def test_exact_part_selection_tracks_and_segments(pms):
    detail = pms.client._item('42')
    assert pms.calls[-1][2] == dict(includeMarkers=['1'], includeChapters=['1'])
    assert detail['RunTimeTicks'] == 1000000000
    assert detail['IntroEndPositionTicks'] == 52000000 and detail['CreditsStartPositionTicks'] == 900000000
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
    opened = pms.client.open_playback_session('42', '84')
    assert opened['url'] == pms.base + '/library/parts/84/735/file.mkv'
    assert opened['size'] == 100 and opened['if_match'] == '"edition1"'
    assert opened['identity_mode'] == 'strong_etag' and 'fixture-secret' not in str(opened)
    for invalid in ('42', '82', '85'):
        with pytest.raises(PanError, match='FILE_CHANGED'):
            pms.client.open_playback_session('42', invalid)
    pms.size += 1
    with pytest.raises(PanError, match='FILE_CHANGED'):
        pms.client.open_playback_session('42', '84')
    parts = pms.item['Media'][0]['Part']
    parts.append(dict(parts[0], id=85, key='/library/parts/85/735/file.mkv'))
    detail = pms.client._item('42')
    assert len(detail['MediaSources']) == 2 and 'Chapters' not in detail and 'Markers' not in detail


def _body(pms):
    opened = pms.client.open_playback_session('42', '84')
    return dict(ItemId='42', MediaSourceId='84', PlaySessionId=opened['play_session_id'],
                Baseline=dict(PlaybackPositionTicks=420000000, Played=False), PositionTicks=470001111)


def test_timeline_posts_only_confirmed_ms_and_uses_session_header(pms):
    body = _body(pms)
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
    assert notification(event('paused'), '7') == ('UserDataChanged', ['42'])
    assert notification(event('stopped', '8'), '7') is None
    assert notification(event('playing'), '7') is None
    assert notification(dict(NotificationContainer=dict(type='timeline',
        TimelineEntry=[dict(itemID=9, state=5), dict(itemID=9, state=9)])), '7') == ('LibraryChanged', ['9'])
    assert notification(dict(NotificationContainer=dict(type='timeline',
        TimelineEntry=[dict(itemID='bad/id', state=5)])), '7') is None
