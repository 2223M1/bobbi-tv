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
