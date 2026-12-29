"""Catalogue-checked library tags keep the actual media tuple unchanged."""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.core/lib'))
from bobbi_core.catalog_identity import Catalog, prove_work
from bobbi_core.movie_identity import make_binding
from bobbi_core.movie_years import MovieYears
from bobbi_core.source_intent import verified_intents
from bobbi_core.torrent_selection import select_exact_file

PATH = ('Nightcrawler (2014) {imdb-tt2872718}/Nightcrawler (2014) '
        '{imdb-tt2872718} 2160p Bluray Remux h265 DV HDR10 Atmos 7.1.mkv')
MEDIA = dict(tmdb_id=242582, kind='movie', season=0, episode=0, anime=False,
             title='Nightcrawler', release_title='Nightcrawler (2014) 2160p Bluray Remux h265 DV HDR10 Atmos 7.1')
CATALOG = dict(provider='tmdb', id=242582, kind='movie', aliases=['Nightcrawler'],
               year=2014, ambiguous=False, response_sha256='c' * 64, imdb_id='tt2872718')


@pytest.mark.parametrize('title, year, name', [
    ('The Menu', 2022, 'The.Menu.2022.1080p.WEB-DL.DDP5.1.H.264-GROUP.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.AMZN.WEB-DL.DDP5.1.H.264-GROUP.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.BluRay.x264.AAC5.1-GROUP.mp4'),
    ('Shang-Chi and the Legend of the Ten Rings', 2021,
     'Shang-Chi.And.The.Legend.Of.The.Ten.Rings.2021.1080p.BluRay.x264.AAC5.1-[YTS.MX].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.BluRay.x264.AAC5.1-[Scene2.org].mp4'),
    ('Dune Part Two', 2024, 'Dune.Part.Two.2024.2160p.MAX.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX.mkv'),
    ('1917', 2019, '1917.2019.1080p.BluRay.x264-GROUP.mkv'),
    ('2001: A Space Odyssey', 1968, '2001.A.Space.Odyssey.1968.1080p.BluRay.x264-GROUP.mkv'),
    ('Your Name', 2016, '[Group] Your Name (2016) [1080p][BDRip][HEVC-10bit][FLAC].mkv'),
])
def test_movie_resolver_and_fresh_preparation_agree_on_title_year_and_exact_file(title, year, name):
    from bobbi_core.candidate_titles import matches
    from bobbi_core.catalog_identity import normalized
    from test_bobbi_torrent_adapter import Clock, FakeOwner, HASH, RID, select_file

    catalog = dict(provider='tmdb', id=7777, kind='movie', aliases=[title], year=year,
                   response_sha256='c' * 64, ambiguous=False)
    media = dict(MEDIA, title=title, release_title=name, tmdb_id=7777)
    source = 'transport:' + 'e' * 64
    binding = make_binding(MovieYears(7777, year, (year,)), 7777, [title], RID, source)
    request = dict(request_id=RID, release_title=name, movie_binding=json.dumps(binding))
    row = dict(id=7, path=name, length=1234567)
    info = dict(hash=HASH, title=name, name=name, file_stats=[row])
    assert matches(name, [title], 'movies')
    assert select_file(info, request, HASH, {}, FakeOwner(Clock(), selected=source).protocol) == row
    body = dict(request_id=RID, purpose='manual', media=media, selected=dict(
        source_info_hash=HASH, torrent_file_id=7, torrent_path=name, torrent_file_bytes=row['length']))
    (_, selection), = verified_intents(body, info, 'fixture', '/fixture', select_exact_file, catalog)
    assert selection['file'] == row
    assert selection['work_identity']['matched_title'] == normalized(title)
    assert selection['work_identity']['release_year'] == year


@pytest.mark.parametrize('title, year, name', [
    ('The Menu', 2022, 'The.Menu.2021.1080p.AMZN.WEB-DL.DDP5.1.H.264-GROUP.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.AMZN.WEB-DL.DDP5.1.H.264-2021.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.Unknown.WEB-DL.DDP5.1.H.264-GROUP.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.MAX.BluRay.x264.AAC5.1-GROUP.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.WEB-DL.DDP5.1.Other.Title.H.264.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.WEB-DL.DDP5.1E02.H.264.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.WEB-DL.DDP5.1.H.264-S01E02.mkv'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.BluRay.x264.AAC5.1-[S01E02.MX].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.BluRay.x264.AAC5.1-[2019.ORG].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.Other.Title.x264-[Group.TV].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.x264-[Other.Title].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.x264.[Group.TV].mp4'),
    ('The Menu', 2022, 'The.Menu.2022.1080p.WEB-DL.AAC5.9.H.264.mkv'),
    ('1917', 2019, '1917.1080p.WEB-DL.DDP5.1.mkv'),
    ('1917', 2019, '1917.1917.1080p.BluRay.x264.mkv'),
    ('1917', 2019, '1917.2018.2019.1080p.BluRay.x264.mkv'),
    ('A Space Odyssey', 1968, '2001.A.Space.Odyssey.1968.1080p.BluRay.x264.mkv'),
    ('2001: A Space Odyssey', 1968, '2001.A.Space.Odyssey.2001.1080p.BluRay.x264.mkv'),
])
def test_movie_technical_labels_do_not_override_an_unknown_word_or_conflicting_year(title, year, name):
    with pytest.raises(ValueError):
        prove_work(dict(MEDIA, title=title, release_title=name), name, dict(CATALOG, aliases=[title], year=year))


def test_actual_basename_annotation_does_not_block_verified_preparation():
    file = dict(id=2, path=PATH, length=83084010252)
    body = dict(request_id='f' * 32, purpose='current', media=MEDIA,
        selected=dict(source_info_hash='a' * 40, torrent_file_id=2, torrent_path=PATH,
                      torrent_file_bytes=file['length']))
    metadata = dict(hash='a' * 40, title=MEDIA['release_title'],
                    name='Nightcrawler (2014) {imdb-tt2872718}', file_stats=[file])
    before = deepcopy((body, metadata))
    result = verified_intents(body, metadata, 'account', '/115open/cinema', select_exact_file, CATALOG)
    assert len(result) == 1
    assert result[0][1]['file'] == file
    assert result[0][1]['work_identity']['matched_title'] == 'nightcrawler'
    assert (body, metadata) == before


@pytest.mark.parametrize('path', [
    PATH.replace('tt2872718', 'tt0000001'),
    PATH.replace('2014', '2015'),
    PATH.replace('Nightcrawler', 'Another Movie'),
    PATH.replace('{imdb-tt2872718}', '{imdb-tt2872718 Unknown Arc}'),
    PATH.replace('{imdb-tt2872718}', '{Unknown Arc}'),
    PATH.replace('{imdb-tt2872718}', '{imdb-tt2872718} {imdb-tt0000001}'),
    PATH.replace('{imdb-tt2872718}', '{imdb-tt2872718} Unknown Arc'),
])
def test_library_tag_does_not_override_other_identity_fields(path):
    with pytest.raises(ValueError):
        prove_work(MEDIA, path, CATALOG)


@pytest.mark.parametrize('identity', [None, '', True, 'tt0000001', 'tt2872718 extra'])
def test_no_self_claimed_external_identity(identity):
    with pytest.raises(ValueError):
        prove_work(MEDIA, PATH, dict(CATALOG, imdb_id=identity))


def test_untagged_file_keeps_existing_path_without_external_id():
    assert prove_work(MEDIA, PATH.replace('{imdb-tt2872718}', ''),
                      dict(CATALOG, imdb_id=None))['id'] == 242582


@pytest.mark.parametrize('identity,retained', [('tt2872718', True), (None, False),
                                            ('tt2872718 extra', False), (True, False)])
def test_catalogue_retains_id_from_existing_details_without_extra_request(identity, retained):
    catalogue = Catalog(None, 'fixture-key')
    calls = []
    def fetch(path, params):
        calls.append(path)
        if path.startswith('search/'):
            return dict(total_pages=1, results=[]), 'd' * 64
        return dict(id=242582, title='Nightcrawler', original_title='Nightcrawler',
            release_date='2014-10-31', runtime=118, imdb_id=identity), 'e' * 64
    catalogue._get = fetch
    result = catalogue.lookup(MEDIA)
    assert ('imdb_id' in result) is retained
    assert calls == ['movie/242582']
    assert result['response_sha256'] == 'e' * 64
    assert prove_work(MEDIA, 'Nightcrawler.2014.1080p.mkv', result)['release_year'] == 2014
    for unverified in ('Nightcrawler.1080p.mkv', 'Nightcrawler.2018.1080p.mkv'):
        with pytest.raises(ValueError):
            prove_work(MEDIA, unverified, result)
