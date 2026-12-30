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


@pytest.mark.parametrize('rows, index, expected', [
    ([], None, ('', '')),
    ([dict(codec='truehd', channels=8)], 0, ('Atmos · TrueHD 8ch', '')),
    ([dict(codec='dtshd_ma_x', channels=8)], 0, ('DTS:X 8ch', 'DTS:X')),
    ([dict(codec='dca', name='DTS:X', channels=6)], False, ('DTS:X · DTS 6ch', '')),
    ([dict(codec='aac', name='Atmos', channels=2)] * 3, 1, ('AAC 2ch', '')),
    ([dict(codec='flac', channels=True), dict(codec='pcm_s24le', channels=0)], 0, ('FLAC · PCM', '')),
    ([dict(codec='https://host/token/Atmos'), dict(codec='[B]Atmos[/B]')], 1, ('', '')),
])
def test_process_audio_never_promotes_an_edition_hint_to_the_active_track(rows, index, expected):
    seen = dict(rows=[dict(row, index=i) for i, row in enumerate(rows)], current=index)
    assert osd_media.process_audio(seen, dict(audio=['Atmos', 'https://host/secret'])) == expected


def test_process_audio_limits_source_text_but_checks_the_full_table_for_the_selection():
    rows = [dict(index=i, codec='flac', channels=i + 1) for i in range(64)]
    rows.append(dict(index=64, codec='truehd_atmos'))
    source, current = osd_media.process_audio(dict(rows=rows, current=64), None)
    assert current == 'Atmos' and source == 'Atmos · FLAC 1ch · FLAC 2ch · …'


@pytest.mark.parametrize('plot_size,with_titles', [(24, True), (13500, False)])
def test_chapters_are_optional_but_the_selected_file_is_not(plot_size, with_titles):
    observed = []
    def call(action, body):
        if body['operation'] == 'current':
            return {'current': True}
        observed.append(body['data'])
        assert len(encode_message(dict(action=action, body=body))) <= MAX_MESSAGE_BYTES
        return {'accepted': True}

    reservation = OwnedPlaybackReservation(binding=None, host_call=call,
        adapter='standard', request_id='1' * 32, account_scope={})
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


def test_native_chapter_ranges_use_the_marks_shown_by_stock_kodi():
    marks = osd_media.chapter_marks
    # Observed on Omega 21.3: the demuxer said chapter 02 while the displayed
    # frame was still at 2.918 seconds. Only the timeline was position based.
    assert marks('0.00000,41.63024', '02', 24.021) == (10000,)
    assert marks('0.00000,20.00000,20.00000,70.00000', '03', 100.) == (20000,70000)
    assert marks('0.00000,20.00000,20.00000,70.00000', '02', 100.) == (20000,70000)


@pytest.mark.parametrize('label,count,total', [
    ('','00',24.), ('0.0,40','02',0), ('0.0,40','02',float('nan')), ('0.0,40','02',float('inf')),
    ('0,0','02',100), ('0,100','02',100), ('0,41.12345','35',24.),
    ('-1,10','02',10), ('0,10,20','03',100), ('0,10,11,30','03',100), ('0,10,10,9','03',100),
    ('0,20,20,20','03',100), ('0,10.0x','02',100), ('0,NaN','02',100), ('0,inf','02',100),
    ('0,20','1.00',100), ('0,20','-2',100), ('0,20','01',False), ('0,4'*3000,'02',100),
    (None, '02',1), ('0,10',None,24.), ('0,10','00',24.),
])
def test_missing_or_untrustworthy_chapter_ranges_do_not_authorize_a_seek(label,count,total):
    assert not osd_media.chapter_marks(label,count,total)


def test_segment_hints_require_an_unambiguous_clock_and_version():
    intro = dict(Type=5, StartTicks=1_000_000, EndTicks=20_000_000)
    credits = dict(Type='Outro', StartPositionTicks=40_000_000, EndPositionTicks=55_000_000)
    rows = [intro, dict(intro, MediaSourceId='b'), dict(credits, MediaSourceId='a'),
            dict(intro, Type='Recap'), dict(intro, ItemId='other'), dict(intro, Type=[]),
            dict(intro, EndTicks=True), dict(intro, StartTicks=-1)]
    detail = dict(Id='movie', MediaSources=[dict(Id='a'), dict(Id='b')], MediaSegments=rows)
    assert osd_media.server_projection(detail, 'a')['markers'] == dict(credits=4000, after_credits=5500)
    assert osd_media.server_projection(detail, 'b')['markers'] == dict(intro=100, after_intro=2000)
    rows.append(dict(intro, MediaSourceId='b', EndTicks=300_000_000))
    assert not osd_media.server_projection(detail, 'b')['markers']
    detail['MediaSources'][1]['MediaSegments'] = dict(Items=[credits])
    assert osd_media.server_projection(detail, 'b')['markers'] == dict(credits=4000, after_credits=5500)


def test_old_emby_never_pays_for_an_unadvertised_endpoint_or_another_versions_timeline():
    from bobbi_platform.server_emby import Client
    from bobbi_platform.server_online import playback_projection
    client = Client('emby', {}, session=object())
    detail = dict(Id='42', Type='Episode', MediaSources=[dict(Id='a')])
    assert not playback_projection(client, detail, 'a')['markers']
    detail['HasMediaSegments'] = True
    detail['MediaSources'].append(dict(Id='b'))
    assert not playback_projection(client, detail, 'b')['markers']
    detail['MediaSources'].pop()
    detail['MediaSegments'] = [dict(Type='Intro', StartTicks=0, EndTicks=80_000_000)]
    assert playback_projection(client, detail, 'a')['markers'] == dict(intro=0, after_intro=8000)
