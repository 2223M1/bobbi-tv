"""As seen by progressive movie source selection; year labels alone never authorize playback."""
import pytest
from bobbi_core.movie_identity import binding_status, evidence_status
from bobbi_core.movie_years import from_details
from lib.domain.torrent import TorrentStream
from lib.search import _filter_movie_year_candidates
from lib.utils.general.cinema_source_rank import rank_sources, source_preference

TARGET = 438631
def catalog(name='Dune'):
    detail = dict(id=TARGET, release_date='2021-10-01', title=name, release_dates={'results': [
        {'release_dates': [{'type': 1, 'release_date': '2020-12-31'}]}]})
    return dict(tmdb_id=TARGET, evidence=from_details(detail,TARGET), aliases=[name])
def source(name, kind='Direct'):
    return TorrentStream(title=name, guid=name, type=kind, seeders=10, size=3*1024**3)

@pytest.mark.parametrize('size',['1920×1080', '1920 x 1080', '2048 X 858'])
def test_release_dimensions_neither_remove_valid_torrent_nor_mask_wrong_year(size):
    ctx=catalog()
    rows=[source('Dune.'+s, 'Torrent') for s in (size+'.mkv','2021.'+size+'.mkv','1984.'+size+'.mkv','1920.1080p.mkv')]
    assert _filter_movie_year_candidates(rows, ctx)==rows[:2]
    # Same filename contract in the picker and final bound file check.
    assert binding_status({'years':[2020,2021],'aliases':['Dune']},[rows[2].title])['status']=='conflict'

def test_numeric_title_and_padded_raster_do_not_declare_a_release_year():
    ctx=catalog('1917')
    assert evidence_status(['1917.1922 × 1080.mkv'],['1917'],ctx['evidence'],TARGET)['status']=='unknown'
    assert evidence_status(['1917.1917.1922 × 1080.mkv'],['1917'],ctx['evidence'],TARGET)['status']=='conflict'

def test_cross_provider_remake_cannot_win_on_4k_but_remains_selectable():
    ctx=dict(mode='movies',title='Dune',ids={'tmdb_id':str(TARGET)})
    old=source('Dune.1984.2160p.BluRay.REMUX.DV.mkv','Stremio')
    correct=source('Dune.2020.1080p.WEB-DL.mkv')
    rows=rank_sources([old,correct],ctx,movie_years=catalog()['evidence'])
    assert rows==[correct,old]
    flagged=source('Dune.2021.720p.AV01.mkv')
    assert rank_sources([old,flagged],ctx,movie_years=catalog()['evidence'])==[flagged,old]
    assert '年份' in source_preference(old,ctx,movie_years=catalog()['evidence'])['reason']
    assert not source_preference(correct,ctx,movie_years=catalog()['evidence'])['caution']

@pytest.mark.parametrize('evidence', [None, {'tmdb_id':TARGET,'years':[2021]},
    from_details({'id':99,'release_date':'2021-01-01'},99)])
def test_no_demotion_without_same_work_process_evidence(evidence):
    s=source('Dune.1984.2160p.WEB-DL.mkv')
    ctx=dict(mode='movies',title='Dune',ids={'tmdb_id':TARGET})
    assert not source_preference(s,ctx,movie_years=evidence)['caution']

def test_known_file_or_ambiguous_markings_do_not_gain_a_new_playback_restriction():
    ctx=dict(mode='movies', title='Dune', ids={'tmdb_id':TARGET})
    for row in [source('Dune.1984.2021.2160p.mkv'),source('Dune.1920×1080.mkv'),
                source('Dune.2160p.1984.Restoration.mkv'),source('Dune.1920 × 1080.1984.Restoration.mkv')]:
        assert not source_preference(row,ctx,movie_years=catalog()['evidence'])['caution']
    bound=source('Dune.1984.2160p.mkv')
    bound.catalogIdentity={'mode':'movies','tmdb_id':TARGET}
    assert not source_preference(bound,ctx,movie_years=catalog()['evidence'])['caution']

