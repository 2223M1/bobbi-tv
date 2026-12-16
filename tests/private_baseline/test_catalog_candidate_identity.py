"""Media facts consumed by ranking and deduplication stay independent of both."""
from types import SimpleNamespace

import pytest

from lib.domain.torrent import catalog_identity, catalog_identity_matches


@pytest.mark.parametrize('mode,season,episode,expected', [
    ('tv', 0, 1, True), ('tv', 0, '1', True), ('tv', 1, 1, False),
    ('tv', 0, 2, False), ('tv', None, 1, False), ('movies', None, None, False),
])
def test_catalog_evidence_requires_the_requested_work_and_episode(mode, season, episode, expected):
    identity = catalog_identity(42, 'tv', 0, 1)
    assert identity == dict(tmdb_id='42', mode='tv', season=0, episode=1)
    context = dict(mode=mode, ids={'tmdb_id': '42'}, tv_data=dict(season=season, episode=episode))
    assert catalog_identity_matches(SimpleNamespace(catalogIdentity=identity), context) is expected


def test_catalog_projection_has_no_reverse_dependency_on_ranking(monkeypatch):
    import sys
    from lib.utils.general import cinema_source_dedupe
    movie = SimpleNamespace(type='Direct', catalogIdentity=catalog_identity(42, 'movies', None, None),
                            size=120, indexer='自选源库 · 115', guid='sharelib:test',
                            url='am6bsharelib://fixture', verifiedShareFile=True)
    monkeypatch.setitem(sys.modules, 'lib.utils.general.cinema_source_rank', None)
    assert cinema_source_dedupe._is_115_copy(movie, {'mode': 'movies', 'ids': {'tmdb_id': 42}})
    assert not cinema_source_dedupe._is_115_copy(movie, {'mode': 'movies', 'ids': {'tmdb_id': 43}})
    assert not cinema_source_dedupe._is_115_copy(movie, {'mode': 'movies', 'ids': {}})
