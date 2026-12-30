"""Preparation's existing catalog lane obtains and caches only requested pages."""
from copy import deepcopy

import pytest

from bobbi_core.catalog_identity import Catalog, prove_work, release_context
from bobbi_core.episode_sequence import (
    catalog_coordinates, catalog_episode, catalog_following, release_coordinate, release_number,
)
from test_episode_sequence import numbered_edition, series


class Source:
    def __init__(self, fixture, *, embedded=True):
        self.details, self.pages = fixture
        self.identifier = self.details['id']
        self.details.update(name='Example', first_air_date='2007-07-27')
        self.embedded = embedded
        self.requests = []
        self.groups, self.docs = [], {}
        self.catalog = Catalog(None, 'fixture')
        self.catalog._get = self.fetch
        self.unavailable = set()

    def fetch(self, path, params):
        prefix = 'tv/{}/'.format(self.identifier)
        self.requests.append((path, params))
        assert params['language'] == 'en-US'
        if path in self.unavailable:
            raise TimeoutError()
        if path == 'search/tv':
            return dict(total_pages=1, results=[]), 'b' * 64
        if path == prefix + 'episode_groups':
            return dict(id=self.identifier, results=self.groups), 'c' * 64
        if path.startswith('tv/episode_group/'):
            return self.docs[path.split('/')[-1]], 'd' * 64
        if path.startswith(prefix + 'season/'):
            return self.pages[int(path.split('/')[-1])], 'e' * 64
        assert path == prefix[:-1]
        value = deepcopy(self.details)
        for key in params['append_to_response'].split(','):
            if self.embedded and key.startswith('season/'):
                value[key] = self.pages[int(key.split('/')[-1])]
            if self.embedded and key == 'episode_groups':
                value[key] = dict(results=self.groups)
        return value, 'a' * 64

    def lookup(self, season, episode, anime=False):
        return self.catalog.lookup(dict(tmdb_id=self.identifier, kind='tv', anime=anime,
                                        season=season, episode=episode))

    def adaptation(self, *, anime=True, genre=16, page_count=1, **version):
        self.details.update(name='The Apothecary Diaries', first_air_date='2023-10-22',
                            genres=[dict(id=genre)], alternative_titles=dict(
                                results=[dict(title='Kusuriya no Hitorigoto', type='Romaji')]))
        original = dict(name=self.details['name'], id=self.identifier,
                        first_air_date='2023-10-22', genre_ids=[16, 9648, 18])
        adaptation = dict(original, id=333686, first_air_date='', genre_ids=[18, 9648])
        adaptation.update(version)
        search = dict(results=[original, adaptation], total_pages=page_count)
        self.catalog._get = lambda path, args: ((search, 'b' * 64) if path == 'search/tv' else
                                                self.fetch(path, args))
        return self.lookup(1, 1, anime=anime)

    def paths(self):
        return [path for path, _ in self.requests]

    def add_absolute(self, group_id='a' * 24):
        episodes = self.pages[1]['episodes'] + self.pages[0]['episodes']
        summary = dict(id=group_id, type=2, group_count=1, episode_count=len(episodes))
        self.groups.append(summary)
        numbered = [dict(item, order=i) for i, item in enumerate(episodes)]
        self.docs[group_id] = dict(summary, groups=[dict(order=1, episodes=numbered[::-1])])
        return self.docs[group_id]


@pytest.mark.parametrize('other', [
    {}, dict(genre_ids=[16, 9648]), dict(first_air_date='2024-01-01'), dict(first_air_date=None),
    dict(genre_ids=None), dict(genre_ids=[]), dict(genre_ids=['18']), dict(id=None),
    dict(page_count=2), dict(genre=18), dict(anime=False),
])
def test_aired_anime_and_same_name_announced_adaptation(other):
    source = Source(series(220542, (24,)))
    catalog = source.adaptation(**other)
    name = '[Group] Kusuriya no Hitorigoto [01][Ma10p_1080p][x265_flac_aac].mkv'
    media = dict(tmdb_id=220542, kind='tv', season=1, episode=1, anime=True)
    if other:
        with pytest.raises(ValueError, match='verified release year'):
            prove_work(media, name, catalog)
    else:
        assert prove_work(media, name, catalog)['following'] == [[1, 2], [1, 3]]
        with pytest.raises(ValueError):
            prove_work(media, name.replace('Hitorigoto', 'Hitorigoto Movie'), catalog)


def test_embedded_pages_cover_edition_and_never_refetch_per_episode():
    source = Source(numbered_edition())
    first = source.lookup(1, 1, True)
    assert len(catalog_coordinates(first)) == 16
    assert catalog_following(source.lookup(1, 13, True), 1, 13) == [[0, 1], [0, 2]]
    assert release_number(source.lookup(0, 1, True), 0, 1) == 14
    assert catalog_following(source.lookup(0, 3, True), 0, 3) == []
    assert source.paths() == ['tv/34121', 'search/tv']
    assert set(source.requests[0][1]['append_to_response'].split(',')) == {
        'alternative_titles', 'translations', 'episode_groups', 'season/1', 'season/0'}


def test_embedded_season_without_numeric_id_and_independent_absolute_order():
    # TMDb's show details include numeric IDs on the summaries and only a
    # string _id on the appended pages. The absolute group numbers from zero.
    source = Source(numbered_edition())
    for row, identifier in zip(source.details['seasons'], (100156, 44921)):
        row['id'] = identifier
        source.pages[row['season_number']]['_id'] = 'unrelated-document-id'
    source.add_absolute()
    checked = source.lookup(1, 1, True)
    assert not checked['episode_sequence_pending']
    assert len(catalog_coordinates(checked)) == 16
    media = dict(kind='tv', tmdb_id=34121, season=1, episode=1)
    assert prove_work(media, 'Example.S01E01.mkv', checked)['following'] == [[1, 2], [1, 3]]
    assert catalog_following(checked, 1, 13) == [[0, 1], [0, 2]]
    assert release_coordinate(source.lookup(0, 3, True), 16) == (0, 3)
    assert catalog_following(checked, 0, 3) == []
    assert source.paths() == ['tv/34121', 'search/tv', 'tv/episode_group/' + 'a' * 24]


@pytest.mark.parametrize('identifier,counts,anime', [
    (220542, (24, 24), True), (250307, (15,), False), (224377, (8,), False),
])
def test_embedded_regular_season_keeps_its_binding_when_the_next_page_is_fetched(identifier, counts, anime):
    source = Source(series(identifier, counts))
    for summary in source.details['seasons']:
        season = summary['season_number']
        summary['id'] = 100 + season
        if season > 1:  # Standalone page returned later at the boundary.
            source.pages[season]['id'] = summary['id']
    first = source.lookup(1, 1, anime)
    assert not first['episode_sequence_pending']
    assert len(catalog_coordinates(first)) == counts[0]
    assert catalog_following(first, 1, 1) == [[1, 2], [1, 3]]
    last = source.lookup(1, counts[0], anime)
    assert catalog_following(last, 1, counts[0]) == ([[2, 1], [2, 2]] if len(counts) > 1 else [])
    requests = ['tv/' + str(identifier), 'search/tv']
    if len(counts) > 1:
        requests.append('tv/{}/season/2'.format(identifier))
    assert source.paths() == requests


@pytest.mark.parametrize('damage', [
    lambda page: page.update(id=78), lambda page: page.update(id='77'),
    lambda page: page.update(id=True), lambda page: page.update(id=None),
    lambda page: page.update(season_number=0), lambda page: page.update(show_id=99),
    lambda page: page['episodes'].pop(), lambda page: page['episodes'][0].pop('show_id'),
    lambda page: page['episodes'][1].update(show_id=95),
    lambda page: page['episodes'][1].update(season_number=0),
    lambda page: page['episodes'][1].update(id=1101),
])
def test_same_response_never_repairs_a_conflict_or_unbound_page(damage):
    source = Source(series(counts=(3,)))
    source.details['seasons'][0]['id'] = 77
    damage(source.pages[1])
    checked = source.lookup(1, 1)
    assert checked['episode_sequence_pending']
    assert catalog_coordinates(checked) == ()
    assert source.paths() == ['tv/84', 'search/tv']


def test_standalone_page_cannot_claim_to_be_embedded():
    source = Source(series(counts=(3,)), embedded=False)
    source.details['seasons'][0]['id'] = 77
    source.pages[1].update(_embedded=True, _id='77')
    assert source.lookup(1, 1)['episode_sequence_pending']
    source.pages[1]['id'] = 77
    assert catalog_following(source.lookup(1, 1), 1, 1) == [[1, 2], [1, 3]]


def test_missing_appends_use_the_same_read_only_lane_and_exact_paths():
    source = Source(numbered_edition(), embedded=False)
    assert release_coordinate(source.lookup(0, 2, True), 15) == (0, 2)
    assert source.paths() == ['tv/34121', 'search/tv', 'tv/34121/episode_groups',
                              'tv/34121/season/1', 'tv/34121/season/0']
    assert catalog_episode(source.lookup(1, 1, True), 1, 14) is False
    assert len(source.requests) == 5


def test_crossing_is_loaded_only_near_boundary_and_keeps_original_lookup_immutable():
    source = Source(series(counts=(8, 5, 10)))
    early = source.lookup(1, 2)
    assert source.paths() == ['tv/84', 'search/tv']
    assert catalog_following(early, 1, 8) is None
    assert catalog_following(source.lookup(1, 7), 1, 7) == [[1, 8], [2, 1]]
    assert catalog_following(source.lookup(1, 8), 1, 8) == [[2, 1], [2, 2]]
    assert catalog_following(source.lookup(2, 1), 2, 1) == [[2, 2], [2, 3]]
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84/season/2']
    assert catalog_following(early, 1, 8) is None
    assert catalog_following(source.lookup(2, 5), 2, 5) == [[3, 1], [3, 2]]
    assert source.paths()[-1] == 'tv/84/season/3'


def test_two_one_episode_boundaries_never_expand_beyond_window():
    source = Source(series(counts=(1, 1, 1, 1)))
    assert catalog_following(source.lookup(1, 1), 1, 1) == [[2, 1], [3, 1]]
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84/season/2', 'tv/84/season/3']


def test_optional_timeout_preserves_current_proof_and_retries_only_missing_page():
    source = Source(series())
    source.unavailable.add('tv/84/season/2')
    partial = source.lookup(1, 3)
    assert 'episode_sequence' in partial
    assert catalog_following(partial, 1, 3) is None
    media = dict(kind='tv', tmdb_id=84, season=1, episode=3)
    assert 'following' not in prove_work(media, 'Example.S01E03.mkv', partial)
    source.unavailable.clear()
    recovered = source.lookup(1, 3)
    assert catalog_following(recovered, 1, 3) == [[2, 1], [2, 2]]
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84/season/2', 'tv/84/season/2']


def test_missing_special_page_does_not_invent_release_number_or_finale():
    source = Source(numbered_edition(), embedded=False)
    source.unavailable.add('tv/34121/season/0')
    checked = source.lookup(1, 13)
    assert catalog_episode(checked, 1, 13)
    assert release_number(checked, 0, 1) is None
    assert catalog_following(checked, 1, 13) is None
    source.unavailable.clear()
    assert release_number(source.lookup(1, 13), 0, 1) == 14


def test_provider_absolute_order_is_listed_and_cross_checked_by_episode_ids():
    source = Source(series(counts=(3,), specials=2))
    source.add_absolute()
    checked = source.lookup(1, 2, True)
    assert catalog_following(checked, 1, 3) == [[0, 1], [0, 2]]
    assert release_number(checked, 0, 1) == 4
    assert release_coordinate(checked, 5) == (0, 2)
    assert source.paths() == ['tv/84', 'search/tv', 'tv/episode_group/' + 'a' * 24, 'tv/84/season/0']


@pytest.mark.parametrize('damage', [
    lambda source, doc: source.add_absolute('b' * 24),
    lambda source, doc: source.groups[0].update(type=3),
    lambda source, doc: source.groups[0].update(episode_count=4),
    lambda source, doc: doc.update(id='b' * 24),
    lambda source, doc: doc.update(type=3),
    lambda source, doc: doc['groups'][0]['episodes'][0].update(show_id=12),
    lambda source, doc: doc['groups'][0]['episodes'][0].update(id=99),
    lambda source, doc: doc['groups'][0]['episodes'][0].update(order=0),
    lambda source, doc: doc['groups'][0]['episodes'][0].update(episode_number=1),
    lambda source, doc: doc['groups'][0]['episodes'].pop(),
])
def test_no_ambiguous_unlisted_incomplete_or_conflicting_absolute_order(damage):
    source = Source(series(counts=(3,), specials=2))
    damage(source, source.add_absolute())
    checked = source.lookup(1, 3)
    assert release_coordinate(checked, 4) is None
    assert catalog_following(checked, 1, 3) in (None, [])
    assert catalog_following(checked, 0, 1) is None


def test_catalog_order_conflicting_with_bundled_order_is_not_silently_ignored():
    source = Source(numbered_edition())
    source.add_absolute()['groups'][0]['episodes'][0]['id'] = 999
    checked = source.lookup(1, 13)
    assert release_coordinate(checked, 14) is None
    assert catalog_following(checked, 1, 13) is None


def test_listed_group_timeout_remains_unknown_until_provider_recovers():
    source = Source(series(counts=(3,), specials=2))
    source.add_absolute()
    source.unavailable.add('tv/episode_group/' + 'a' * 24)
    checked = source.lookup(1, 3)
    assert catalog_following(checked, 1, 3) is None
    source.unavailable.clear()
    assert catalog_following(source.lookup(1, 3), 1, 3) == [[0, 1], [0, 2]]
    assert source.paths().count('tv/84') == 1


def test_regular_production_group_stays_separate_from_explicit_or_numbered_specials():
    source = Source(numbered_edition())
    source.groups.append(dict(id='b' * 24, type=6, group_count=2, episode_count=13))
    episodes = source.pages[1]['episodes']
    groups = [dict(order=n, name='Season %d' % n, episodes=[
        dict(item, order=i) for i, item in enumerate(rows)])
        for n, rows in enumerate((episodes[:7], episodes[7:]), 1)]
    source.docs['b' * 24] = dict(source.groups[0], groups=groups)
    checked = source.lookup(1, 8, True)
    media = dict(kind='tv', tmdb_id=34121, season=1, episode=8)
    pair = release_context(media, checked)
    assert (pair['season'], pair['episode'], pair['absolute_episode']) == (2, 1, 8)
    assert release_coordinate(checked, 14) == (0, 1)
    assert release_context(dict(media, season=0, episode=1), checked) is None
    with pytest.raises(ValueError):
        release_context(dict(media, season=0, episode=4), checked)


def test_oversized_appended_response_falls_back_without_losing_work_identity():
    source = Source(series())
    def limited(path, params):
        if 'season/1' in params.get('append_to_response', ''):
            raise ValueError('Catalog identity response budget exceeded')
        return source.fetch(path, params)
    source.catalog._get = limited
    checked = source.lookup(1, 1)
    assert checked['aliases'] == ['Example']
    assert catalog_following(checked, 1, 1) == [[1, 2], [1, 3]]
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84/season/1']


def test_malformed_special_page_does_not_hide_independent_regular_episodes():
    source = Source(numbered_edition())
    source.pages[0]['episodes'][0]['season_number'] = 1
    checked = source.lookup(1, 1)
    assert catalog_following(checked, 1, 12) == [[1, 13]]
    assert catalog_following(checked, 1, 13) is None
    assert catalog_episode(checked, 0, 1) is None
    assert release_coordinate(checked, 14) is None
    source.pages[0]['episodes'][0]['season_number'] = 0
    assert release_coordinate(source.lookup(1, 13), 14) == (0, 1)
    assert source.paths() == ['tv/34121', 'search/tv', 'tv/34121/season/0']


def test_truncated_page_does_not_stay_in_the_hour_long_work_cache():
    source = Source(series())
    missing = source.pages[1]['episodes'].pop(1)
    partial = source.lookup(1, 3)
    assert catalog_following(partial, 1, 3) is None
    source.pages[1]['episodes'].append(missing)
    assert catalog_following(source.lookup(1, 3), 1, 3) == [[2, 1], [2, 2]]
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84/season/2', 'tv/84/season/1']


def test_foreign_page_and_inconsistent_work_details_are_retryable():
    source = Source(series())
    source.details['number_of_seasons'] = 1
    assert source.lookup(1, 1)['episode_sequence'] is None
    source.details['number_of_seasons'] = 2
    source.pages[1]['show_id'] = 10
    assert catalog_episode(source.lookup(1, 1), 1, 1) is None
    source.pages[1]['show_id'] = 84
    assert catalog_episode(source.lookup(1, 1), 1, 1)
    assert source.paths() == ['tv/84', 'search/tv', 'tv/84', 'search/tv', 'tv/84/season/1']


@pytest.mark.parametrize('case', ['click', 'expired', 'different'])
def test_picker_reuses_its_own_identity_once_even_with_missing_season_pages(case, monkeypatch):
    source = Source(series(counts=(3,)), embedded=False)
    source.unavailable.add('tv/84/season/1')
    clock = [50.]
    monkeypatch.setattr('bobbi_core.catalog_identity.time.monotonic', lambda: clock[0])
    source.catalog.prefetch(dict(kind='tv', tmdb_id=84, season=1, episode=1, anime=False))
    initial = source.paths()
    assert initial == ['tv/84', 'search/tv', 'tv/84/season/1']
    source.unavailable.clear()
    if case == 'expired':
        clock[0] += 31
    clicked = source.lookup(1, 2 if case == 'different' else 1)
    if case == 'click':
        assert clicked['episode_sequence_pending'] and source.paths() == initial
        clicked = source.lookup(1, 1)
    assert not clicked['episode_sequence_pending']
    assert len(source.paths()) > len(initial)
