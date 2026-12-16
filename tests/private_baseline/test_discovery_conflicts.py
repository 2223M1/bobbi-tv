"""Conflicting discovery evidence must survive until the requested work is known."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_core.movie_years import MovieYears
from bobbi_core.provider_cache import ProviderResultCache
from bobbi_core.search_completion import SearchCompletion, SearchResults
from bobbi_core.source_list_session import SourceListSession
from lib.domain.torrent import TorrentStream
from lib.utils.general.cinema_source_rank import rank_sources, source_preference
from lib.utils.general.processors import PreProcessBuilder, explicit_episode_conflict
from test_search_filter_settings import configuration, entry_filters, pipeline


def magnet(token):
    return 'magnet:?xt=urn:btih:' + token * 40


@pytest.mark.parametrize('path', ['batch', 'split', 'cache'])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('problem', ['year', 'title', 'magnet'])
def test_same_hash_conflicts(entry_filters, monkeypatch, path, reverse, problem):
    fx = entry_filters
    settings = configuration()
    settings['indexers_total_results'] = '1'
    fx.write('A', settings)
    catalog = dict(tmdb_id=42, aliases=['Fixture'], evidence=MovieYears(42, 2024, (2024,)))
    monkeypatch.setattr(fx.pipeline.search, '_movie_catalog_context', lambda *args: catalog)
    session, pump = fx.create(mode='movies', ids={'tmdb_id': 42})
    good = fx.pipeline.row('a', 'Fixture 2024 1080p WEB-DL', url=magnet('a'), seeders=5)
    good.indexer = 'Other'
    bad = deepcopy(good)
    if problem == 'magnet':
        bad.url = magnet('b')
    elif problem == 'year':
        bad.title = 'Fixture 1980 2160p WEB-DL'
    else:
        bad.title = 'Other Film 2024 2160p WEB-DL'
    a, b = (good, bad) if reverse else (bad, good)
    batches = [[a], [b]] if path == 'split' else [[a, b]]
    if path == 'cache':
        values = {}
        backend = SimpleNamespace(get=values.get, set=lambda k, v, ttl: values.__setitem__(k, v))
        cache = ProviderResultCache(backend, 'search', hours=1, retain_titles=True)
        cache.put('provider', 'query', [a])
        cache.put('provider', 'query', SearchResults([b], SearchCompletion(2, succeeded=1, timed_out=1)))
        batches = [cache.get('provider', 'query')]
    for i, batch in enumerate(batches):
        transformed = pump.transform(batch)
        assert len(transformed) <= 1
        assert session.publish(session.epoch, str(i), transformed)
        snapshot = session.snapshot()
    assert snapshot['entries']
    key, row = snapshot['entries'][0]
    assert (row.title, row.url) == (good.title, good.url)
    assert session.capture(session.epoch, key).url == good.url


def test_contradictory_magnet_is_not_automatically_eligible():
    row = TorrentStream(type='Torrent', title='Fixture 2024 1080p', infoHash='a'*40,
                        url=magnet('b'), seeders=5)
    assert source_preference(row, dict(mode='movies', query='Fixture'))['caution']


def test_uhd_release_suffix_is_a_work_boundary_without_a_scan_claim():
    row = TorrentStream(type='Torrent', title='Fixture.UHD.BluRay.REMUX.mkv', seeders=5)
    assert not source_preference(row, dict(mode='movies', query='Fixture'))['caution']


@pytest.mark.parametrize('token', ['S1E1', 'S01E001', 'S001E0001', 'S01 E01', '1x1', '01x001'])
def test_episode_number_width_is_not_identity(token):
    name = 'Fixture ' + token + ' 1080p WEB-DL'
    row = TorrentStream(type='Torrent', title=name)
    builder = PreProcessBuilder([row], settings_getter=lambda *args: False)
    assert builder.filter_sources('', 1, 1).get_results() == [row]
    assert explicit_episode_conflict(name, 1, 2)
    assert explicit_episode_conflict(name, 2, 1)


@pytest.mark.parametrize('reverse', [False, True])
def test_strict_proof_survives_different_titles_and_stale_keys(reverse):
    ctx = dict(mode='movies', query='Fixture')
    pool = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx))
    good = TorrentStream(type='Torrent', infoHash='a'*40, title='Fixture 2024 1080p', seeders=5)
    bad = TorrentStream(type='Torrent', infoHash='a'*40, title='Different 2024 2160p',
                        requiresCatalogEpisodeProof=True, seeders=5)
    early, late = (good, bad) if reverse else (bad, good)
    pool.publish(pool.epoch, 'early', [early])
    pool.focus(pool.key(early), 0)
    pool.publish(pool.epoch, 'late', [late])
    assert pool.capture(pool.epoch, pool.key(bad)) is None
    captured = pool.capture(pool.epoch, pool.key(good))
    assert captured.title == good.title and captured.requiresCatalogEpisodeProof
    assert not good.requiresCatalogEpisodeProof


@pytest.mark.parametrize('same_title', [False, True])
def test_confirmed_claim_is_immutable_and_reopen_applies_stricter_evidence(same_title):
    ctx = dict(mode='tv', query='Fixture')
    pool = SourceListSession(ctx, lambda rows: rank_sources(rows, ctx), limit=1, capacity=2)
    good = TorrentStream(type='Torrent', infoHash='a'*40, title='Fixture S01E01', seeders=5)
    pool.publish(pool.epoch, 'early', [good])
    key = pool.key(good)
    captured = pool.capture(pool.epoch, key, collect_siblings=True)
    late = deepcopy(good)
    if not same_title:
        late.title = 'Other S01E01'
    late.requiresCatalogEpisodeProof = True
    pool.publish(pool.epoch, 'late', [late])
    assert not pool.entries[key].requiresCatalogEpisodeProof
    pool.reopen()
    assert pool.entries[key].requiresCatalogEpisodeProof
    late.title = 'Extra S01E01'
    if same_title:
        pool.publish(pool.epoch, 'sibling', [deepcopy(late)])
        late.title = 'One more S01E01'
    pool.publish(pool.epoch, 'overflow', [late])
    assert pool.providers['overflow']['error'] == 'CANDIDATE_CAPACITY_EXCEEDED'
    assert pool.capture(pool.epoch, key).requiresCatalogEpisodeProof
    assert not captured.requiresCatalogEpisodeProof


@pytest.mark.parametrize('marker', ['S001E0010', 'S001E0002-E0008', 'S002E0001', '01x010', '1920x1080'])
def test_prefixes_ranges_and_dimensions_cannot_admit_another_episode(marker):
    row = TorrentStream(title='Fixture ' + marker + ' WEB-DL')
    assert not PreProcessBuilder([row], settings_getter=lambda *args: False).filter_sources('', 1, 1).get_results()


@pytest.mark.parametrize('adapter', ['custom', 'garden'])
def test_alias_pages_keep_conflicting_titles_until_admission(monkeypatch, adapter):
    import json
    from time import monotonic
    from threading import Event
    from lib.clients import animegarden_provider, jackett, jackett_fanout
    titles = ['Other S01E01 2160p', 'Fixture S01E01 1080p', 'Fixture S01E01 1080p']
    resources = [dict(type='动画', title=name, size=10**9, provider='mikan', magnet=magnet('a'))
                 for name in titles]
    page = json.dumps(dict(status='OK', resources=resources,
                           pagination=dict(page=1, pageSize=100, complete=True))).encode()
    response = SimpleNamespace(status_code=200, content=page)
    monkeypatch.setattr(jackett_fanout, 'fetch_independent',
                        lambda *a, **kw: SearchResults([response], SearchCompletion(1, succeeded=1)))
    if adapter == 'custom':
        def parse(self, response):
            return [TorrentStream(title=name, type='Torrent', url=magnet('a'), infoHash='a'*40)
                    for name in titles]
        monkeypatch.setattr(jackett.Jackett, 'parse_response', parse)
        rows = jackett.Jackett.search_custom_torznab({'url': 'https://fixture.invalid/api'},
                                                     'Fixture', 'tv', 1, 1)
    else:
        monkeypatch.setattr(animegarden_provider, '_network_proxy', lambda path: None)
        rows = animegarden_provider.find_sources({'tmdb_id': 42}, 'tv', [('zh-CN', '测试作品')],
                                                 monotonic()+10, Event())
    assert [r.title for r in rows] == titles[:2]
    assert rows.completion.complete
