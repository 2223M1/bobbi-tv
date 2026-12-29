"""The season browser already owns a lean, validated catalogue page.

At EOF the old unqualified details key refetched artwork/credits even when the
episode directory had previously proved the exact adjacent aired episode.
"""
from types import SimpleNamespace

import pytest

from lib.clients.tmdb.utils import utils as tmdb
from lib.utils.player.next_source_picker import target_episode
from lib.utils.views import shows


@pytest.mark.parametrize('as_dict', [False, True])
def test_eof_can_reuse_a_page_populated_by_the_episode_browser(monkeypatch, as_dict):
    def record(**fields):
        return fields if as_dict else SimpleNamespace(**fields)

    pages = {}
    def browse(kind, args):
        page = record(episodes=[record(episode_number=i, name='Episode', air_date='2020-05-12')
                                for i in (1, 2)])
        pages[(kind, tuple(sorted(args.items())))] = page
        return page
    monkeypatch.setattr(shows, 'tmdb_get', browse)
    shows._fetch_localized_season_pages(123, 1)

    attempts = []
    def offline(kind, args):
        key = (kind, tuple(sorted(args.items())))
        attempts.append(key)
        return pages.get(key)  # New metadata requests cannot reach the network.
    monkeypatch.setattr(tmdb, 'tmdb_get', offline)
    current = dict(mode='tv', ids={'tmdb_id':123}, tv_data=dict(season=1, episode=1),
                   title='Series', url='parent-file', selection_policy='exact')
    next_item = target_episode(current, lambda: False)
    assert next_item is not None
    assert next_item['tv_data'] == dict(season=1, episode=2, name='Episode')
    assert next_item['autoplay'] is False and 'url' not in next_item
    assert len(attempts) == 1 and attempts[0] in pages


@pytest.mark.parametrize('start,target', [((1, 2), (2, 1)), ((1, 2), (0, 1)), ((0, 1), (0, 2))])
def test_proven_picker_target_uses_real_season_and_only_its_episode_name(monkeypatch, start, target):
    from lib.utils.kodi import utils
    monkeypatch.setattr(utils, 'get_setting', lambda key, default: key == 'include_tvshow_specials')
    pages = []
    def page(kind, args):
        assert kind == 'season_details' and args['append_to_response'] == ''
        season = args['season']
        pages.append(season)
        return dict(season_number=season, episodes=[dict(episode_number=n, season_number=season,
            show_id=123, name=f'{season}-{n}', air_date='2020-01-01') for n in (2, 1)])
    monkeypatch.setattr(tmdb, 'tmdb_get', page)
    current = dict(mode='tv', ids={'tmdb_id': 123}, tv_data=dict(season=start[0], episode=start[1], name='old'),
                   title='Series', url='old', progress=98, subtitles_path=['old.ass'], following=[])
    data = target_episode(current, lambda: False, evidence={'following': [list(target)]})
    assert data['tv_data'] == dict(season=target[0], episode=target[1], name='%d-%d' % target)
    assert not data['autoplay'] and 'old' not in str(data)
    assert pages == ([start[0], target[0]] if start[0] != target[0] else [start[0]])


@pytest.mark.parametrize('order', [[], [[0, 1]], [[1, 3]], [[1, True]], [[2, 2]], None])
def test_hidden_empty_or_unusable_first_target_never_substitutes_a_new_season(monkeypatch, order):
    from lib.utils.kodi import utils
    monkeypatch.setattr(utils, 'get_setting', lambda *_: False)
    def page(kind, args):
        assert order == [[1, 3]] and kind == 'season_details' and args['season'] == 1
        return dict(episodes=[dict(episode_number=n, air_date='2020-01-01') for n in (1, 2)])
    monkeypatch.setattr(tmdb, 'tmdb_get', page)
    current = dict(mode='tv', ids={'tmdb_id': 123}, tv_data=dict(season=1, episode=2))
    assert target_episode(current, lambda: False, evidence={'following': order}) is None
    current['tv_data'] = dict(season=0, episode=1)
    current['following'] = [[0, 2]]
    assert target_episode(current, lambda: False) is None


@pytest.mark.parametrize('change', ['truncated', 'duplicate', 'wrong-season', 'wrong-work', 'gap', 'cancel'])
def test_legacy_picker_rejects_conflicting_boundary_evidence(monkeypatch, change):
    cancelled = [False]
    def get(kind, args):
        if kind == 'tv_details':
            return dict(id=123, seasons=[dict(season_number=1, episode_count=3 if change == 'truncated' else 2),
                                         dict(season_number=2, episode_count=1)])
        season = args['season']
        rows = [dict(episode_number=n, season_number=season, show_id=123, air_date='2020-01-01')
                for n in ((1, 2) if season == 1 else (1,))]
        if season == 1:
            if change == 'duplicate':
                rows.append(dict(rows[0]))
            if change == 'gap':
                rows.pop(0)
        else:
            if change == 'wrong-season':
                rows[0]['season_number'] = 3
            if change == 'wrong-work':
                rows[0]['show_id'] = 456
            if change == 'cancel':
                cancelled[0] = True
        return dict(season_number=season, episodes=rows)
    monkeypatch.setattr(tmdb, 'tmdb_get', get)
    current = dict(mode='tv', ids={'tmdb_id': 123}, tv_data=dict(season=1, episode=2))
    assert target_episode(current, lambda: cancelled[0]) is None
