"""Read-only season and edition evidence; no playback or preparation needed."""
from datetime import date
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.core/lib'))
from bobbi_core.catalog_identity import prove_work
from bobbi_core.episode_sequence import (
    build_sequence, catalog_coordinates, catalog_episode, catalog_following,
    following, release_anchor, release_coordinate, release_number, sequence_digest,
)


def series(identifier=84, counts=(3, 2), specials=0):
    pages, summaries = {}, []
    for season, count in enumerate((specials,) + counts):
        if count:
            summaries.append(dict(season_number=season, episode_count=count))
            pages[season] = dict(season_number=season, episodes=[
                dict(id=1000 + season * 100 + n, show_id=identifier, season_number=season,
                     episode_number=n, air_date='2020-01-01') for n in range(1, count + 1)])
    return dict(id=identifier, seasons=summaries, number_of_seasons=len(counts)), pages


def numbered_edition():
    details, pages = series(34121, (13,), specials=3)
    for i, row in enumerate(pages[1]['episodes']):
        row.update(id=782441 + i, air_date='2007-07-27')
    for i, row in enumerate(pages[0]['episodes']):
        row.update(id=1445623 + i, air_date=('2008-02-27', '2008-04-23', '2008-05-28')[i])
    return details, pages


def catalog(details, pages):
    return dict(id=details['id'], provider='tmdb', kind='tv', year=2007, aliases=['Example'],
                response_sha256='d' * 64,
                episode_sequence=build_sequence(details, pages, today=date(2024, 1, 1)))


def test_reversible_release_ids_and_eof_survive_permuted_pages():
    details, pages = numbered_edition()
    original = catalog(details, pages)
    for page in pages.values():
        page['episodes'].reverse()
    checked = catalog(details, pages)
    expected = [(1, n) for n in range(1, 14)] + [(0, n) for n in range(1, 4)]
    assert catalog_coordinates(checked) == tuple(expected)
    assert sequence_digest(original) == sequence_digest(checked)
    assert len(sequence_digest(checked)) == 64
    assert release_anchor(checked) == (1, 13)
    for i, pair in enumerate(expected):
        assert catalog_episode(checked, *pair)
        assert release_number(checked, *pair) == i + 1
        assert release_coordinate(checked, i + 1) == pair
        assert catalog_following(checked, *pair) == [list(p) for p in expected[i + 1:i + 3]]
    assert catalog_episode(checked, 1, 14) is False
    assert catalog_following(checked, 1, 14) is None
    assert release_coordinate(checked, 17) is None
    assert release_coordinate(checked, True) is None
    assert release_number(checked, 1, 14) is None
    assert release_number(checked, 0, False) is None
    assert catalog_coordinates(dict(checked, id=1)) == ()
    assert release_anchor(dict(checked, kind='movie')) is None


@pytest.mark.parametrize(('pair', 'number', 'window'), [
    ((1, 13), 13, [[0, 1], [0, 2]]), ((0, 1), 14, [[0, 2], [0, 3]]), ((0, 3), 16, []),
])
def test_work_identity_keeps_real_episode_and_projects_only_this_window(pair, number, window):
    checked = catalog(*numbered_edition())
    media = dict(kind='tv', tmdb_id=34121, season=pair[0], episode=pair[1])
    work = prove_work(media, 'Example.S%02dE%02d.mkv' % pair, checked)
    assert work['following'] == window
    assert work['release_number'] == number and work['sequence_sha256'] == sequence_digest(checked)
    assert following(*pair, work) == window
    work['following'].clear()
    assert catalog_following(checked, *pair) == window


@pytest.mark.parametrize('damage', [
    lambda d, p: p[0]['episodes'][1].update(id=99),
    lambda d, p: p[1]['episodes'][-1].update(id=99),
    lambda d, p: p[0]['episodes'][0].update(id=782443),
    lambda d, p: p[0]['episodes'][2].update(episode_number=2),
    lambda d, p: p[0]['episodes'][2].update(air_date='2028-05-28'),
    lambda d, p: p[0]['episodes'][2].update(air_date=None),
    lambda d, p: p[0]['episodes'][2].update(show_id=123),
    lambda d, p: p[0]['episodes'][2].update(season_number=1),
    lambda d, p: p[0].update(season_number=1),
    lambda d, p: p[0]['episodes'].pop(),
    lambda d, p: p.pop(0),
    lambda d, p: d['seasons'][0].update(episode_count=4),
])
def test_any_special_or_anchor_conflict_withholds_entire_extension(damage):
    details, pages = numbered_edition()
    damage(details, pages)
    checked = catalog(details, pages)
    assert release_number(checked, 0, 1) is None
    assert release_coordinate(checked, 14) is None
    assert catalog_following(checked, 1, 13) is None
    assert catalog_following(checked, 0, 2) is None
    assert catalog_following(checked, 0, 3) is None


def test_regular_boundary_and_unknown_specials_are_separate_decisions():
    details, pages = series(specials=2)
    checked = catalog(details, pages)
    assert catalog_following(checked, 1, 2) == [[1, 3], [2, 1]]
    assert catalog_following(checked, 1, 3) == [[2, 1], [2, 2]]
    assert catalog_following(checked, 2, 2) == []
    assert catalog_episode(checked, 0, 1)
    assert catalog_following(checked, 0, 1) is None
    assert release_number(checked, 0, 1) is None
    assert catalog_episode(checked, 3, 1) is None
    pages.pop(2)
    assert catalog_following(catalog(details, pages), 1, 3) is None


@pytest.mark.parametrize('damage', [
    lambda d, p: p[1]['episodes'].pop(1),
    lambda d, p: p[1]['episodes'][1].update(air_date='2024-01-02'),
    lambda d, p: p[1]['episodes'][1].update(air_date='2023-02-29'),
    lambda d, p: p[1]['episodes'][1].update(air_date=None),
    lambda d, p: p[1]['episodes'][1].update(season_number=True),
    lambda d, p: p[1]['episodes'][1].update(episode_number=True),
    lambda d, p: p[1]['episodes'][1].update(episode_number=3),
    lambda d, p: p[1]['episodes'][1].pop('show_id'),
    lambda d, p: p[1]['episodes'][1].update(id=1103),
    lambda d, p: p[1]['episodes'][1].update(id=0),
    lambda d, p: p[2]['episodes'][0].update(id=1103),
    lambda d, p: p[2]['episodes'][0].update(air_date='2030-01-01'),
    lambda d, p: d.update(number_of_seasons=3),
    lambda d, p: d['seasons'][0].update(episode_count=4),
    lambda d, p: d['seasons'].append(d['seasons'][0]),
])
def test_no_unproved_season_boundary(damage):
    details, pages = series()
    damage(details, pages)
    checked = catalog(details, pages)
    assert catalog_following(checked, 1, 3) is None


def test_gaps_are_not_ends_and_in_production_does_not_prove_series_end():
    details, pages = series(counts=(4,))
    details['in_production'] = True
    assert catalog_following(catalog(details, pages), 1, 4) is None
    pages[1]['episodes'].pop(2)
    checked = catalog(details, pages)
    assert catalog_following(checked, 1, 1) == [[1, 2]]
    assert catalog_following(checked, 1, 2) is None
    assert catalog_following(checked, 1, 4) is None


def test_conflicting_regular_count_cannot_manufacture_the_first_extra_as_regular():
    details, pages = numbered_edition()
    details['seasons'][1]['episode_count'] += 1
    pages[1]['episodes'].append(dict(pages[1]['episodes'][-1], episode_number=14, id=999))
    checked = catalog(details, pages)
    assert not catalog_episode(checked, 1, 14)
    assert catalog_following(checked, 1, 13) is None
    assert release_coordinate(checked, 14) is None


@pytest.mark.parametrize('signal', [
    dict(in_production=None), dict(status='Returning Series'), dict(next_episode_to_air={'episode_number': 4}),
])
def test_an_unfinished_show_is_not_a_confirmed_end(signal):
    details, pages = series(counts=(3,))
    assert catalog_following(catalog(dict(details, **signal), pages), 1, 3) is None


def test_supplied_season_id_must_match_the_exact_series_listing():
    details, pages = series()
    details['seasons'][0]['id'] = 77
    pages[1]['id'] = 78
    assert catalog_following(catalog(details, pages), 1, 3) is None
    pages[1]['id'] = 77
    assert catalog_following(catalog(details, pages), 1, 3) == [[2, 1], [2, 2]]


def test_legacy_and_confirmed_terminal_are_distinguishable():
    assert following(1, 2) == [[1, 3], [1, 4]]
    assert following(1, 2, {}) == [[1, 3], [1, 4]]
    assert following(1, 2, dict(following=[])) == []
    assert following(0, 2) == []
    assert following(1, 2, dict(following=[[1, 3], [2, 1]])) == [[1, 3], [2, 1]]


@pytest.mark.parametrize('window', [
    None, (), [[1, 2], [1, 3], [1, 4]], [1, 2], [[1, True]], [[False, 1]],
    [[1, 1]], [[1, 3]], [[1, 2], [1, 2]], [[2, 2]], [[3, 1]], [[0, 1], [1, 1]],
])
def test_malformed_window_does_not_reenable_legacy_math(window):
    with pytest.raises(ValueError):
        following(1, 1, dict(following=window))
