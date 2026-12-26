"""Manual alternatives require proof of the adjacent aired episode."""
from types import SimpleNamespace as NS

import pytest

from lib.utils.player import next_source_picker as picker


def current(**extra):
    return dict(mode='tv', ids={'tmdb_id': 123}, tv_data={'season': 1, 'episode': 1},
        title='Fixture', selection_policy='exact', cinema_continuity=True, **extra)


def episode(number, air='2020-01-01'):
    return NS(episode_number=number, name='Episode ' + str(number), air_date=air)


@pytest.fixture
def metadata(monkeypatch):
    from lib.clients.tmdb.utils import utils
    rows = {1: [episode(1), episode(2)], 2: [episode(1)]}
    calls = []
    def get(kind, value):
        calls.append((kind, value))
        return (NS(episodes=rows.get(value['season'], [])) if kind == 'season_details'
                else NS(seasons=[NS(season_number=s) for s in rows]))
    monkeypatch.setattr(utils, 'tmdb_get', get)
    return NS(rows=rows, calls=calls)


@pytest.mark.parametrize('boundary', [False, True])
def test_target_is_exact_adjacent_episode_without_previous_file_state(metadata, boundary):
    data = current(url='previous', source_title='previous', _share={'secret': 'no'},
        subtitles_path=['old'], resume_time=77, _selection_context={'epoch': 7},
        _account={'account_id': 'fixture', 'epoch': 1})
    if boundary:
        data['tv_data']['episode'] = 2
    result = picker.target_episode(data, lambda: False)
    assert result['ids'] == {'tmdb_id': 123}
    assert (result['tv_data']['season'], result['tv_data']['episode']) == ((2, 1) if boundary else (1, 2))
    assert not result['autoplay'] and result['_account'] == data['_account']
    assert not set(result).intersection({'url', 'source_title', '_share', 'subtitles_path',
        'resume_time', '_selection_context', '_ui_reserved_request'})


@pytest.mark.parametrize('change', ['future', 'no-date', 'bad-date', 'duplicate', 'gap',
    'past-end', 'series-end', 'missing-next-season', 'cancel', 'wrong-mode'])
def test_uncertain_or_nonadjacent_target_never_searches(metadata, change):
    data = current()
    if change == 'future': metadata.rows[1][1].air_date = '2999-01-01'
    elif change == 'no-date': metadata.rows[1][1].air_date = None
    elif change == 'bad-date': metadata.rows[1][1].air_date = 'bad'
    elif change == 'duplicate': metadata.rows[1].append(episode(2))
    elif change == 'gap': metadata.rows[1] = [episode(1), episode(3)]
    elif change == 'past-end': data['tv_data']['episode'] = 99
    elif change == 'series-end': data['tv_data'] = {'season': 2, 'episode': 1}
    elif change == 'missing-next-season':
        data['tv_data']['episode'] = 2
        metadata.rows[3] = metadata.rows.pop(2)
    elif change == 'wrong-mode': data['mode'] = 'movies'
    assert picker.target_episode(data, lambda: change == 'cancel') is None
