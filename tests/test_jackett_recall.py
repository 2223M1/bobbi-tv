"""Fixed synthetic Torznab plans. RSS rows are candidates, never playback proof."""
from collections import Counter
from threading import BoundedSemaphore
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from test_ce2075_search_recall import backend, catalog_filter
from test_provider_streaming import Response, chain


TITLES = [('en', 'Cloud Lantern'), ('native', '星空灯火'), ('zh-CN', '云端灯火')]
STATIONS = ('a', 'b', 'c', 'd', 'e')
GOOD = set(range(1, 81))


def feed(anime, start):
    if not start:
        return Response()
    title = 'Cloud Lantern - 04' if anime else 'Cloud Lantern 2024'
    # Duplicate a valid hash and mix in another work and a conflicting episode.
    claims = [(n, title) for n in range(start, start + 20)] + [(start, title), (91, 'Other Work')]
    if anime:
        claims.extend([(92, 'Cloud Lantern - 05'), (93, 'Cloud Lantern S02E04')])
    items = ''.join(
        f'<item><title>{name} [1080p][CHS]</title><size>{500000000 + n}</size>'
        f'<link>magnet:?xt=urn:btih:{n:040x}</link>'
        f'<torznab:attr name="infohash" value="{n:040x}"/></item>' for n, name in claims)
    return Response(('<rss xmlns:torznab="urn:fixture"><channel>' + items + '</channel></rss>').encode())


def replay(chain, catalog_filter, anime, slots, *, cache=None, wait=lambda seconds: None):
    from bobbi_core.source_list_session import SourceListSession
    from lib.utils.general.cinema_source_rank import rank_sources

    available = BoundedSemaphore(slots)
    starts, kept, first = Counter(), [], []
    mode = 'tv' if anime else 'movies'
    context = dict(mode=mode, query=TITLES[0][1], genre_ids=[16] if anime else [])
    picker = SourceListSession(context, lambda rows: rank_sources(rows, context))

    def slot(key):
        if available.acquire(blocking=False):
            return SimpleNamespace(release=available.release)

    def get(url, *, timeout, **options):
        parsed = urlsplit(url)
        station = parsed.path.split('/')[-4]
        params = parse_qs(parsed.query)
        kind = params['t'][0]
        starts[station] += 1
        delay, start = .01, None
        if station == 'e':
            delay = 10  # Dead across all query categories.
        elif anime:
            if station == 'd' and kind == 'search' and params['q'][0].startswith(TITLES[0][1]):
                delay = 6  # The same station's exact / pack TV queries do work.
            elif kind == 'tvsearch' and params['q'][0] == TITLES[0][1]:
                start = dict(a=1, b=21, d=41 if 'ep' in params else 61).get(station)
        elif params['q'][0].endswith(' 2024'):
            delay, start = dict(a=(.08, 1), b=(.11, None), c=(2.45, 41), d=(3.35, 61))[station]
        elif station == 'b':
            delay, start = 1.35, 21
        wait(min(delay, timeout[1]))
        if delay > timeout[1]:
            raise requests.Timeout()
        return feed(anime, start)

    def publish(rows):
        accepted = catalog_filter(rows, [title for _, title in TITLES], mode,
                                  1 if anime else None, 4 if anime else None, anime=anime)
        kept.extend(accepted)
        assert picker.publish(picker.epoch, 'fixture', accepted, 'RUNNING')
        if accepted and not first and picker.snapshot()['entries']:
            first.append(time.perf_counter() - began)

    client = chain.jackett.Jackett('http://fixture.invalid', '', '9117', None,
        session=SimpleNamespace(headers={}, get=get), disabled_indexers=(),
        settings_getter=lambda key, default=None: 25 if key == 'jackett_timeout' else True)
    client._configured_indexers = list(STATIONS)
    client._indexer_anime_caps = {key: {'tv-search': {'q', 'season', 'ep'}} for key in STATIONS}
    began = time.perf_counter()
    result = client._search_cinema(TITLES[0][1], mode, 1, 4, None, None, 2024, '',
        anime_title_queries=TITLES if anime else (), publish=publish, query_cache=cache,
        slot_factory=slot)
    displayed = [int(row.infoHash, 16) for _, row in picker.snapshot()['entries']]
    return SimpleNamespace(completion=result.completion, starts=starts, parsed=len(result),
        kept=len(kept), displayed=displayed, first=first, elapsed=time.perf_counter() - began)


def test_cold_budget_divides_the_first_provider_wave_only(chain, monkeypatch):
    monkeypatch.setattr(chain.jackett, 'time', SimpleNamespace(monotonic=lambda: 1))
    timeout = chain.jackett.Jackett._first_wave_timeout
    urls = [f'http://fixture.invalid/{provider}?q={n}' for provider in STATIONS for n in range(12)]
    assert timeout(urls, 9) == pytest.approx(3.6)
    assert timeout(urls, 26) == 4
    assert timeout(urls[:12], 9) == 4


@pytest.mark.parametrize('slots', [1, 4])
@pytest.mark.parametrize('anime', [False, True])
def test_recall_through_catalog_and_stable_picker(chain, catalog_filter, slots, anime):
    from bobbi_core.provider_cache import ProviderResultCache
    cache = ProviderResultCache(backend(), 'scope', hours=.5, retain_titles=True)
    cold, warm = (replay(chain, catalog_filter, anime, slots, cache=cache) for _ in range(2))
    for run in (cold, warm):
        assert run.completion.planned == (60 if anime else 10)
        assert len(run.displayed) == len(set(run.displayed))
        assert set(run.displayed) == GOOD
        assert run.kept > len(GOOD) and run.parsed > run.kept
        assert run.first and not run.completion.complete
        assert run.starts['e'] <= (3 if anime else 2)
    assert set(cold.starts) == set(STATIONS)
    assert sum(warm.starts.values()) < sum(cold.starts.values())


def test_shared_exhaustion_and_unstarted_urls_do_not_blame_stations(chain):
    from threading import Event
    unblock = Event()
    late = Response(gate=unblock)
    session = SimpleNamespace(get=lambda *a, **kw: late)
    slot = BoundedSemaphore(1)
    urls = [f'http://fixture.invalid/api/v2.0/indexers/{name}/results/torznab/api?q=1'
            for name in ('nyaasi', 'mikan')]
    try:
        result = chain.fanout.fetch_independent(session, urls, budget=.1,
            slot_factory=lambda key: SimpleNamespace(release=slot.release) if slot.acquire(False) else None)
        assert result.completion.timed_out == 1 and result.completion.skipped == 1
        assert result.completion.failed_stations == ()
        records = result.fanout_receipt.snapshot('transport_complete')['records']
        assert [r['reason'] for r in records] == ['shared_deadline', 'budget_before_start']
    finally:
        unblock.set()
        assert slot.acquire(timeout=1)


def test_read_outliving_only_its_own_budget_is_a_request_timeout(chain):
    class SlowBody(Response):
        def iter_content(self, size):
            time.sleep(.065)
            yield self.raw
    session = SimpleNamespace(get=lambda *a, **kw: SlowBody())
    result = chain.fanout.fetch_independent(session,
        ['http://fixture.invalid/api/v2.0/indexers/mikan/results/torznab/api?q=1'],
        request_timeout=.025, budget=1)
    assert result.completion.timed_out == 1 and result.completion.failed_stations == ('mikan',)
    records = result.fanout_receipt.snapshot('transport_complete')['records']
    assert records[0]['reason'] == 'request_timeout'


@pytest.mark.parametrize('recovery', [True, False])
def test_probe_holds_same_shape_aliases_until_a_different_query_finishes(chain, recovery):
    base = 'http://fixture.invalid/api/v2.0/indexers/mikan/results/torznab/api?'
    urls = [base + 'q=' + str(i) for i in range(4)] + [base + 'q=1&season=1&ep=4']
    slot = BoundedSemaphore(1)
    order = []

    def get(url, **kw):
        ordinal = urls.index(url)
        order.append(ordinal)
        if ordinal < 2:
            raise requests.Timeout()
        return Response(status=200 if recovery else 503)

    result = chain.fanout.fetch_independent(SimpleNamespace(get=get), urls,
        slot_factory=lambda key: SimpleNamespace(release=slot.release) if slot.acquire(False) else None)
    assert order == ([0, 1, 4, 2, 3] if recovery else [0, 1, 4])
    assert result.completion.skipped == (0 if recovery else 2)
    assert result.completion.timed_out == 2
    assert result.completion.succeeded == (3 if recovery else 0)


def test_slow_station_cannot_fill_all_four_slots(chain):
    from threading import Event
    sibling = Event()
    base = 'http://fixture.invalid/api/v2.0/indexers/'
    urls = [base + 'a/results/torznab/api?q=' + str(i) for i in range(6)]
    urls.append(base + 'b/results/torznab/api?q=1')

    def get(url, **kw):
        if url == urls[-1]:
            sibling.set()
        elif not sibling.wait(1):
            raise requests.Timeout()
        return Response()

    result = chain.fanout.fetch_independent(SimpleNamespace(get=get), urls)
    assert sibling.is_set() and result.completion.complete


def test_one_slot_defers_a_timeout_by_one_round_without_starving_recovery(chain, monkeypatch):
    # Consume each completion before dispatching again, even for an instant response.
    monkeypatch.setattr(chain.http, 'WORKERS', 1)
    base = 'http://fixture.invalid/api/v2.0/indexers/'
    urls = [base + name + '/results/torznab/api?q=' + str(i) for i in range(5) for name in ('a', 'b')]
    slot, starts = BoundedSemaphore(1), []

    def get(url, **kw):
        starts.append(urls.index(url))
        if url == urls[0]:
            raise requests.Timeout()
        return Response()

    result = chain.fanout.fetch_independent(SimpleNamespace(get=get), urls,
        slot_factory=lambda key: SimpleNamespace(release=slot.release) if slot.acquire(False) else None)
    assert starts[:4] == [0, 1, 3, 2]
    assert result.completion.succeeded == 9


def test_first_cached_query_reaches_picker_before_later_cache_reads(chain):
    from test_provider_streaming import client, search
    from bobbi_core.search_completion import SearchCompletion, SearchResults
    urls = ['http://fixture.invalid/' + str(i) for i in range(4)]
    read, seen = [], []

    def get(provider, key):
        read.append(key)
        ordinal = urls.index(key)
        rows = [SimpleNamespace(number=ordinal)] if ordinal else []
        return SearchResults(rows, SearchCompletion(1, succeeded=1, snapshot_age=ordinal))

    def publish(rows):
        seen.append((len(read), [row.number for row in rows], rows.completion))

    result = search(client(chain, urls), query_cache=SimpleNamespace(get=get), publish=publish)
    assert [(at, batch) for at, batch, _ in seen] == [(2, [1]), (4, [2, 3])]
    assert sum(receipt.planned for _, _, receipt in seen) == result.completion.planned == 4
    assert [row.number for row in result] == [1, 2, 3]
    assert result.completion.snapshot_age >= 3 and result.completion.complete


def test_cancelled_cinema_request_cannot_fall_through_to_legacy_search(chain, monkeypatch):
    from test_provider_streaming import client
    value = client(chain, [])
    monkeypatch.setattr(chain.jackett.xbmc, 'getSkinDir', lambda: 'skin.estuary')
    value.search_indexer = lambda *args, **kw: pytest.fail('legacy network after withdrawal')
    result = value.search('Fixture', 'movies', cancelled=lambda: True)
    assert not result and result.completion.skipped == 1


def test_account_change_cannot_reuse_credentials_from_a_query_or_io_slot(chain):
    from bobbi_core.provider_cache import ProviderResultCache
    from test_provider_streaming import rss
    url = 'http://fixture.invalid/api'
    cache = ProviderResultCache(backend(), 'fixture', hours=.5)
    calls = []

    def request(endpoint, **options):
        account = parse_qs(urlsplit(endpoint).query)['apikey'][0]
        calls.append(account)
        return Response(rss(account))

    for account in ('one', 'two'):
        value = chain.jackett.Jackett('http://fixture.invalid', account, '9117', None,
            session=SimpleNamespace(headers={}, get=request), disabled_indexers=())
        value._configured_indexers = ['a']
        result = value.search('Fixture', 'movies', query_cache=cache)
        assert [row.title for row in result] == [account]
    assert calls == ['one', 'two']
    with requests.Session() as transport:
        transport.auth = ('name', 'one')
        first = chain.http._request_key(transport, url)
        transport.auth = ('name', 'two')
        assert first and first != chain.http._request_key(transport, url)


def test_wrapped_torznab_error_does_not_restore_station_or_cache_empty_success(chain):
    from bobbi_core.provider_cache import ProviderResultCache
    from test_provider_streaming import client, search
    url = 'http://fixture.invalid/wrapped'
    value = client(chain, {url: Response(b'<rss><channel><error code="900"/></channel></rss>')})
    cache = ProviderResultCache(backend(), 'scope', hours=.5)
    result = search(value, query_cache=cache)
    assert not result and result.completion.failed == 1
    assert cache.get('jackett-query', url) is None


@pytest.mark.parametrize('withdraw', [False, True])
def test_first_live_batch_precedes_cache_writes_without_caching_picker_changes(chain, withdraw):
    from test_provider_streaming import client, rss, search
    from threading import Event
    calls, cancelled = [], Event()

    def request(url, **unused):
        if 't=indexers' in url:
            response = Response(b'<indexers><indexer id="a" configured="true"/></indexers>')
            response.raise_for_status = lambda: None
            return response
        return Response(rss('Original'))

    def save(kind, key, rows):
        calls.append(kind)
        if kind == 'jackett-query':
            assert rows[0].title == 'Original'

    def publish(rows):
        calls.append('publish')
        rows[0].title = 'Picker display'
        if withdraw:
            cancelled.set()

    value = client(chain, ['http://fixture.invalid/item'], request)
    value._configured_indexers = None
    cache = SimpleNamespace(get=lambda *a: None, put=save)
    result = search(value, publish=publish, query_cache=cache, cancelled=cancelled.is_set)
    if withdraw:
        assert not result and calls == ['publish']
    else:
        assert [row.title for row in result] == ['Original']
        assert calls == ['publish', 'jackett-inventory', 'jackett-query']
