"""Single-file WEB labels with an independently catalogued possessive TV alias."""
import json
from types import SimpleNamespace

import pytest

from bobbi_core.candidate_titles import matches
from bobbi_core.catalog_identity import Catalog, normalized, prove_work
from bobbi_core.episode_scope import release_scope
from bobbi_core.metadata_cache import MetadataCache, SELECTED_BACKEND
from bobbi_core.preparation_host import Session
from bobbi_core.torrent_selection import select_exact_file
from episode_request_fixture import produced_request
from test_bobbi_torrent_adapter import BackendError, Clock, FakeOwner, HASH, RID, Response, select_file
from test_series_release_identity import intent, prepare
from bobbi_torrent.resolver import manual_candidates


FULL = "Harry Potter and the Philosopher's Stone"
NAME = 'Harry.Potter.And.The.Philosophers.Stone.S01E02.AD.MULTi.VFF.2160p.DV.HDR.WEB-FRQC.mkv'
DETAILS = dict(id=224377, name='哈利·波特', original_name='Harry Potter', first_air_date='2026-12-25',
    alternative_titles={'results': [dict(title=FULL)]},
    seasons=[dict(season_number=1, episode_count=3, name=FULL, air_date='2026-12-25')])


def case(name=NAME, details=DETAILS):
    query = produced_request(RID, HASH, 1, 2, name, details=details)
    row = dict(id=1, path=name, length=8253909049)
    return query, dict(hash=HASH, name=name, title=name, file_stats=[row]), FakeOwner(Clock()).protocol


def test_full_cached_alias_and_service_catalogue_keep_the_exact_source_and_episode(tmp_path):
    query, info, protocol = case()
    aliases = json.loads(query['episode_binding'])['catalog_aliases']
    assert FULL in aliases and matches(NAME, aliases, 'tv', 1)
    row = info['file_stats'][0]
    assert select_file(info, query, HASH, {}, protocol) == row
    assert manual_candidates(info, query, HASH, {}, protocol) == [row]
    body, _ = intent(DETAILS, 2, NAME, row)
    body['purpose'] = 'manual'
    source = Catalog(None, 'fixture')
    page = dict(season_number=1, episodes=[
        dict(id=100+n, episode_number=n, season_number=1, show_id=224377, air_date='2026-12-25')
        for n in (1, 2, 3)])
    replies = {'tv/224377': dict(DETAILS, **{'season/1': page}), 'search/tv': dict(results=[])}
    source._get = lambda key, params: (replies[key], 'a' * 64)
    service = SimpleNamespace(lease=SimpleNamespace(check=lambda: None, valid=lambda: True, commit=lambda fn: fn()),
        metadata_cache=MetadataCache(tmp_path), selector=select_exact_file, catalog=source,
        config=dict(account='fixture', destination='/fixture', torrserver_endpoint='http://127.0.0.1:8090'),
        torrent_session=SimpleNamespace(get=lambda *a, **kw: Response(b'MatriX.147'),
                                        post=lambda *a, **kw: Response(info)))
    (job, selected), = Session._validate(service, body)
    assert job['media_id'] == 'tmdb:tv:224377:s1:e2' and selected['file'] == row
    assert selected['work_identity']['id'] == 224377
    assert selected['work_identity']['matched_title'] == normalized(FULL)
    assert service.metadata_cache.load(HASH, backend=SELECTED_BACKEND)['file_stats'] == [row]


@pytest.mark.parametrize('apostrophe', ["'", '’'])
@pytest.mark.parametrize('tail', [
    'AD.MULTi.VFF.2160p.DV.HDR.WEB-Group',
    'AD.MULTi.VFF.2160p.DV.HDR10+.WEB',
    'MULTi.2160p.AMZN.WEB.DV.HDR10+-Group',
    'MULTi.2160p.WEB-DL.DD+5.1.H265-Group',
    'MULTi.VFF.1080p.WEB-Group',
    '1080p.NF.WEB-DL.DDP5.1.H.264-Group',
])
def test_possessive_is_a_catalogue_spelling_not_a_new_work(apostrophe, tail):
    title = 'The King' + apostrophe + 's Road'
    details = dict(DETAILS, id=987654, name=title, original_name=title, alternative_titles={})
    name = 'The.Kings.Road.S01E02.' + tail + '.mkv'
    query, info, protocol = case(name, details)
    selected = select_file(info, query, HASH, {}, protocol)
    assert prepare(details, 2, name, info, selected)[0][1]['file'] == selected


@pytest.mark.parametrize('old, new', [
    ('Philosophers', 'Philosopher'), ('Philosophers', 'Another'), ('And.The', 'AndThe'),
    ('Stone.S01', 'Stone.Movie.S01'), ('Stone.S01', 'Stone.2001.S01'),
    ('S01E02', 'S02E02'), ('S01E02', 'S01E03'), ('S01E02', 'S01E02-E03'),
    ('AD.MULTi', 'AD.Special.MULTi'), ('VFF', 'VFF.Unknown'), ('VFF', 'VFF2'),
    ('DV.HDR', 'DV.Other.HDR'), ('WEB-FRQC', 'WEB-FRQC.E03'), ('WEB-FRQC', 'WEB-Movie'),
])
def test_web_labels_do_not_hide_an_unbound_work_or_an_episode_conflict(old, new):
    query, info, protocol = case()
    info['file_stats'][0]['path'] = NAME.replace(old, new)
    with pytest.raises(BackendError):
        select_file(info, query, HASH, {}, protocol)
    with pytest.raises(ValueError):
        prepare(DETAILS, 2, NAME, info, info['file_stats'][0])


@pytest.mark.parametrize('suffix', ['[EZTVx.to]', '[TGx]', '[1337x.to]'])
@pytest.mark.parametrize('technical', ['1080p WEB H264-CAKES', '1080p HEVC x265-MeGusta'])
def test_release_group_can_carry_a_final_site_tag_without_changing_the_real_file(technical, suffix):
    label = 'Harry Potter and the Philosophers Stone S01E02 ' + technical
    query, info, protocol = case(label)
    actual = label.lower().replace(' ', '.') + suffix + '.mkv'
    info['name'] = info['file_stats'][0]['path'] = actual
    assert select_file(info, query, HASH, {}, protocol)['path'] == actual
    assert prepare(DETAILS, 2, label, info, info['file_stats'][0])[0][1]['file']['path'] == actual


@pytest.mark.parametrize('tag', ['S01E03.to', 'E03.group', 'Movie.tv', 'cut.tv', 'sample.to',
                                 'other cut', 'example.com][S02E02', 'other', '2021.to'])
def test_site_suffix_cannot_hide_a_second_episode_or_edition(tag):
    label = 'Harry Potter and the Philosophers Stone S01E02 1080p WEB H264-CAKES'
    query, info, protocol = case(label)
    info['file_stats'][0]['path'] = label.replace(' ', '.') + '[' + tag + '].mkv'
    with pytest.raises(BackendError):
        select_file(info, query, HASH, {}, protocol)


def test_release_or_season_title_alone_cannot_supply_a_missing_work_alias():
    details = dict(DETAILS, alternative_titles={})
    query, info, protocol = case(details=details)
    with pytest.raises(BackendError):
        select_file(info, query, HASH, {}, protocol)
    assert manual_candidates(info, query, HASH, {}, protocol) == []
    with pytest.raises(ValueError):
        prepare(details, 2, NAME, info, info['file_stats'][0])


def test_season_title_corroborates_a_late_alias_before_the_bounded_episode_handoff():
    # A real television detail contained 56 different names. The season's
    # full English alias followed 18 alternatives and translations.
    other = [dict(title='Other spelling %d' % i) for i in range(22)]
    details = dict(DETAILS, alternative_titles=dict(results=other + [dict(title=FULL)]))
    request, info, protocol = case(details=details)
    aliases = json.loads(request['episode_binding'])['catalog_aliases']
    assert aliases[:2] == ['哈利·波特', 'Harry Potter'] and FULL in aliases
    assert len(aliases) == 16 and len(request['episode_binding'].encode()) <= 2048
    assert select_file(info, request, HASH, {}, protocol) == info['file_stats'][0]
    # A different season or a name absent from the catalogue must not
    # displace any of the independently known names.
    details['seasons'] = [dict(season_number=2, name=FULL)]
    wrong, _, _ = case(details=details)
    assert FULL not in json.loads(wrong['episode_binding'])['catalog_aliases']
    with pytest.raises(BackendError):
        select_file(info, wrong, HASH, {}, protocol)


def test_a_range_from_the_wrong_season_returns_a_recoverable_error_to_the_picker():
    with pytest.raises(RuntimeError, match='range requires a current exact TV request'):
        produced_request(RID, HASH, 2, 2, NAME, details=DETAILS, restricted_range=True)


@pytest.mark.parametrize('alias, compact', [
    ("O'Brien Road", 'OBrien.Road'), ("We Can't Stop", 'We.Cant.Stop'),
    ('King S Road', 'Kings.Road'), ('King-S Road', 'Kings.Road'),
])
def test_no_general_punctuation_deletion(alias, compact):
    name = compact + '.S01E02.AD.MULTi.VFF.1080p.DV.HDR.WEB-Test.mkv'
    assert release_scope(name, [alias], 1, 2026) != 'matched'
    with pytest.raises(ValueError):
        prove_work(dict(tmdb_id=1, kind='tv', season=1, episode=2), name,
                   dict(id=1, kind='tv', provider='tmdb', aliases=[alias], year=2026, response_sha256='b' * 64))


def test_omitted_possessive_does_not_disambiguate_a_remake_or_change_movie_matching():
    body, catalog = intent(DETAILS, 2, NAME, case()[1]['file_stats'][0])
    with pytest.raises(ValueError):
        prove_work(body['media'], NAME, dict(catalog, ambiguous=True))
    with pytest.raises(ValueError):
        prove_work(body['media'], NAME.split('.S01')[0] + ' - 02 [1080p].mkv', catalog)
    with pytest.raises(ValueError):
        prove_work(dict(body['media'], kind='movie', season=0, episode=0),
                   NAME.split('.S01')[0] + '.2026.1080p.mkv', dict(catalog, kind='movie'))


def test_second_catalogue_work_with_the_joined_spelling_still_needs_a_year():
    source = Catalog(None, 'fixture')
    other = dict(id=42, name=FULL.replace("'", ''), first_air_date='2001-01-01')
    replies = {'tv/224377': dict(DETAILS, seasons=[]), 'search/tv': dict(results=[other])}
    source._get = lambda key, params: (replies[key], 'a' * 64)
    body, _ = intent(DETAILS, 2, NAME, case()[1]['file_stats'][0])
    catalog = source.lookup(body['media'])
    assert catalog['ambiguous']
    with pytest.raises(ValueError, match='verified release year'):
        prove_work(body['media'], NAME, catalog)
    dated = NAME.replace('Stone.S01', 'Stone.2026.S01')
    assert prove_work(body['media'], dated, catalog)['release_year'] == 2026


@pytest.mark.parametrize('location', ['name', 'title', 'release_title'])
def test_conflicting_single_episode_cannot_override_the_file(location):
    query, info, protocol = case()
    (query if location == 'release_title' else info)[location] = NAME.replace('E02', 'E01')
    with pytest.raises(BackendError):
        select_file(info, query, HASH, {}, protocol)
    assert manual_candidates(info, query, HASH, {}, protocol) == []


@pytest.mark.parametrize('episode', ['-The-Long-Road-', ' - The Long Road - ', '—The Long Road—', '-'])
def test_dash_delimited_episode_prose_ends_at_a_real_web_spec(episode):
    label = 'Harry Potter and the Philosophers Stone S01E02 1080p WEB H264-CAKES'
    query, info, protocol = case(label)
    actual = 'Harry.Potter.And.The.Philosophers.Stone.S01E02' + episode + '1080p.WEB.H264-CAKES[TGx].mkv'
    info['name'] = info['file_stats'][0]['path'] = actual
    assert select_file(info, query, HASH, {}, protocol)['path'] == actual
    assert prepare(DETAILS, 2, label, info, info['file_stats'][0])[0][1]['file']['path'] == actual


@pytest.mark.parametrize('tail', ['-Episode-03-', '-Special-', '-S02E02-', '-E03-', '-Part-Two-', '-Movie-', '-Trailer-', '-Cut-'])
def test_dashes_cannot_hide_another_episode_or_edition(tail):
    name = 'Harry.Potter.S01E02' + tail + '1080p.WEB.H264-CAKES[TGx].mkv'
    assert release_scope(name, ['Harry Potter'], 1, 2026, allow_pack=False, filename=True) != 'matched'
