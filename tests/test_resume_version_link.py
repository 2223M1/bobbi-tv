"""Open Home cards through the actual stock playback resolver and loopback server."""
from contextlib import closing
from urllib.parse import parse_qsl, urlsplit

import pytest

from bobbi_platform import emby_dynamic
from bobbi_platform.emby_session import TICKS_PER_SECOND
from bobbi_platform.host import Host
from bobbi_platform.paths import ProfileBinding
from test_emby_playback_closed_loop import emby_env
from test_library_plugin import plugin
from test_plex_dynamic import pms, registered


def _cached_resume(plugin):
    origin = ProfileBinding()
    window = plugin.module.xbmcgui.Window(10000)
    def request(scope=''):
        return emby_dynamic.ResumePage(origin, window, lambda: False, expected=scope)
    with closing(request()) as foreground:
        foreground.read()
        assert foreground.outcome == 'cold' and not foreground.rows
        key = foreground.scope()
    with closing(request(key)) as warm:
        warm.read()
        assert warm.current() and warm.cache.written
    with closing(request()) as hot:
        hot.read()
        assert hot.current() and hot.cache.expires is not None
        return [(entry.work, entry.when, entry.payload()) for entry in hot.rows]


@pytest.mark.parametrize('emby_env', ['emby', 'jellyfin'], indirect=True)
def test_real_api_resume_dtos_keep_series_and_movie_evidence_through_the_signed_cache(plugin, emby_env):
    server = emby_env.srv
    feature = server.items['ua', '1001']
    feature['ProviderIds'] = {'Tmdb': '1729'}
    feature['UserData']['LastPlayedDate'] = '2026-12-25T02:03:04.1000000Z'
    episode = server.items['ua', 'ep3']
    episode['ProviderIds'] = {'Tmdb': '404'}
    episode['SeriesProviderIds'] = {'Tmdb': '1984'}
    episode['UserData'].update(LastPlayedDate='2026-12-25T02:03:04.200+00:00',
                               PlaybackPositionTicks=75*TICKS_PER_SECOND, Played=False)
    records = {work: (when, row) for work, when, row in _cached_resume(plugin)}
    movie, movie_row = records['movie', 1729]
    stamp, series_row = records['tv', 1984, 2, 3]
    assert stamp == pytest.approx(movie + .1, abs=.0001)
    assert dict(parse_qsl(urlsplit(movie_row[0]).query))['resume_mode'] == 'resume'  # Recheck the chosen cut.
    params = dict(parse_qsl(urlsplit(series_row[0]).query))
    assert params['id'] == 'ep3' and params['source'] == emby_env.src_a.id
    assert not {'user_id', 'position', 'token'} & params.keys()
    assert not plugin.rows and not plugin.ended
    assert sum(path.endswith('/Items/Resume') for _, path, *_ in server.calls) == 2


def test_real_plex_resume_hub_keeps_timestamp_and_single_part_identity(plugin, registered, tmp_path):
    with closing(Host(tmp_path)) as host:
        host.start()
        [(work, stamp, row)] = _cached_resume(plugin)
        assert (work, stamp) == (('movie', 234), 1700000000)
        assert row[1].properties['PercentPlayed'] == '42'
        assert 'resume_cut=' in row[0] and 'fixture-secret' not in row[0]
        assert not plugin.rows and not plugin.ended


@pytest.mark.parametrize('change', ['same', 'replaced', 'now_multiple'])
def test_card_binds_one_cut_but_reads_the_current_account_position_on_selection(plugin, emby_env, change):
    server = emby_env.srv
    detail = server.items['ua', '1001']
    first, second = detail['MediaSources']
    detail['MediaSources'] = [second]
    row, _ = emby_dynamic._home_card(
        detail, emby_dynamic.projection(detail), emby_env.src_a, emby_env.rev_a,
        emby_dynamic._profile_tag(plugin.path.parent), lambda *_: '', resume=True, multi_source=False)
    url, card, folder = row
    assert not folder and card.properties['PercentPlayed'] == '25'
    params = dict(parse_qsl(urlsplit(url).query))
    assert 'v1080' not in url and '900' not in params.values() and params['resume_mode'] == 'resume'
    if change == 'replaced':
        detail['MediaSources'] = [first]
    elif change == 'now_multiple':
        detail['MediaSources'] = [first, second]
    detail['UserData']['PlaybackPositionTicks'] = 1200 * TICKS_PER_SECOND
    plugin.module.execute(17, params)
    handle, success, result = plugin.resolved[-1]
    assert handle == 17 and success is (change == 'same')
    assert not emby_env.selections
    playback = [call for call in server.calls if call[1] == '/Items/1001/PlaybackInfo']
    if change == 'same':
        assert len(playback) == 1 and float(result.properties['StartOffset']) == 1200
        request = result.properties['bobbi.standard.request']
        assert emby_env.host.owned_tracks[request]['data']['_owned_source']['play_session_id'] == 'ps-ua-1001-v1080'
    else:
        assert not playback
        assert all(row['cancelled'] and row['data'] is None for row in emby_env.host.owned_tracks.values())
