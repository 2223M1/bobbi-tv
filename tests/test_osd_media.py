"""Raw server response -> selected media hints -> actual stock admission payload."""
from copy import deepcopy

import pytest

from bobbi_platform import osd_media
from bobbi_platform.owned_playback import OwnedPlaybackReservation
from bobbi_platform.runtime import MAX_MESSAGE_BYTES, encode_message


@pytest.mark.parametrize('codec,label,expected', [
    ('TrueHD', 'Dolby Atmos', 'Atmos'), ('dca', 'DTS:X', 'DTS:X'),
    ('DTS-HD MA', 'Atmos', ''), ('AAC', 'Atmos', ''), ('eac3', '7.1', ''),
    ('truehd_atmos', '', 'Atmos'), ('dtshd_ma_x', '', 'DTS:X')])
def test_label_must_match_the_actual_track(codec, label, expected):
    assert osd_media.track_format(codec, label) == expected


@pytest.mark.parametrize('plot_size,with_titles', [(24, True), (13500, False)])
def test_chapters_are_optional_but_the_selected_file_is_not(plot_size, with_titles):
    observed = []
    def call(action, body):
        if body['operation'] == 'current':
            return {'current': True}
        observed.append(body['data'])
        assert len(encode_message(dict(action=action, body=body))) <= MAX_MESSAGE_BYTES
        return {'accepted': True}

    reservation = OwnedPlaybackReservation(binding=None, playback_client=None, host_call=call,
        adapter='standard', request_id='1' * 32, selection_identity='item', account_scope={})
    media = dict(Id='A', RunTimeTicks=60_000_000_000,
                 Chapters=[dict(Name='字' * 55, StartPositionTicks=i * 100_000_000) for i in range(80)])
    hints = osd_media.server_projection(dict(MediaSources=[media, dict(Id='B')]), 'A')
    before = deepcopy(hints)
    reservation.submit(-1, '/movie.mkv', title='Movie', source_meta={'media_source_id': 'A'},
                       osd=hints, info={'plot': 'p' * plot_size}, resolve_fn=lambda *a: None,
                       play_fn=lambda *a: None, item_factory=lambda *a: object())
    assert observed[0]['_owned_source']['media_source_id'] == 'A' and hints == before
    assert observed[0]['_osd']['versions'] == 2
    assert bool(observed[0]['_osd'].get('chapters')) is with_titles


def test_episode_search_uses_series_ids_and_never_promotes_episode_ids():
    detail = dict(Type='Episode', MediaSources=[{'Id': 'A'}], ProviderIds={'Tmdb': '100', 'Imdb': 'tt00001'})
    assert 'tmdb' not in osd_media.server_projection(detail, 'A')
    detail['SeriesProviderIds'] = {'Tmdb': '200', 'Imdb': 'tt00002'}
    hints = osd_media.server_projection(detail, 'A')
    assert hints['tmdb'] == 200 and hints['imdb'] == 'tt00002'


def test_credits_do_not_cover_a_post_credit_scene_or_erase_its_chapter_title():
    detail = dict(MediaSources=[{'Id': 'A'}],
        Chapters=[dict(Name='End', StartPositionTicks=900000000)],
        Markers=[dict(Type='Credits', StartPositionTicks=900000000, EndPositionTicks=950000000)])
    hints = osd_media.server_projection(detail, 'A')
    rows, _, intervals = osd_media.timeline(hints, 100)
    assert rows == [(90000, 'credits', 'End')]
    assert intervals == '90.00000,95.00000'


@pytest.mark.parametrize('issue', ['none', 'missing', 'reversed', 'ambiguous', 'name_only'])
def test_emby_chapter_marker_types_are_file_scoped_and_not_localized_guesses(issue):
    chapters = [
        dict(MarkerType='Chapter', Name='IntroStart', StartPositionTicks=0),
        dict(MarkerType='IntroStart', StartPositionTicks=20_000_000),
        dict(MarkerType='IntroEnd', StartPositionTicks=152_500_000),
        dict(MarkerType='CreditsStart', StartPositionTicks=910_000_000)]
    if issue == 'missing':
        chapters.pop(2)
    if issue == 'reversed':
        chapters[2]['StartPositionTicks'] = 1
    if issue == 'ambiguous':
        chapters.append(dict(MarkerType='IntroEnd', StartPositionTicks=360_000_000))
    if issue == 'name_only':
        chapters = [chapters[0], chapters[-1]]
    detail = dict(MediaSources=[{'Id': 'file'}], Chapters=chapters)
    hints = osd_media.server_projection(detail, 'file')
    assert hints['chapters'] == [[0, 'IntroStart']]
    if issue == 'none':
        assert hints['markers'] == dict(intro=2000, after_intro=15250, credits=91000)
    else:
        assert hints['markers'] == dict(credits=91000)
    detail['MediaSources'].append({'Id': 'other-cut'})
    assert not osd_media.server_projection(detail, 'other-cut')['markers']
