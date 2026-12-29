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


@pytest.mark.parametrize('outcome', ['succeeded', 'timed_out', 'failed', 'cancelled', 'budget'])
def test_text_only_probe_cools_down_without_blocking_another_station(chain, monkeypatch, outcome):
    # With one worker the sibling needs the slot the probe would take.
    monkeypatch.setattr(chain.http, 'WORKERS', 1)
    clock = [10.]
    for module in (chain.http, chain.fanout):
        monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    base = 'http://fixture.invalid/api/v2.0/indexers/'
    urls = [base + 'mikan/results/torznab/api?t=search&q=' + q
            for q in ('Original+04', 'Original', 'Alternative+04', 'Alternative')]
    urls.append(base + 'nyaasi/results/torznab/api?t=search&q=Other')
    order = []
    withdrawn = False
    guard = time.monotonic() + 2

    def get(url, **kw):
        nonlocal withdrawn
        ordinal = urls.index(url)
        order.append(ordinal)
        if ordinal < 2 or (ordinal == 2 and outcome == 'timed_out'):
            raise requests.Timeout()
        if ordinal == 4:
            withdrawn = outcome == 'cancelled'
            if outcome != 'budget':
                clock[0] += .25
        return Response(status=503 if ordinal == 2 and outcome == 'failed' else 200)

    result = chain.fanout.fetch_independent(SimpleNamespace(get=get), urls,
        budget=.125 if outcome == 'budget' else 1, cancelled=lambda: withdrawn or time.monotonic() > guard)
    assert time.monotonic() < guard
    assert order[:3] == [0, 1, 4]
    if outcome in ('budget', 'cancelled'):
        assert len(order) == 3 and result.completion.skipped >= 2
    else:
        assert order[3:] == ([2, 3] if outcome == 'succeeded' else [2])
        assert result.completion.skipped == int(outcome != 'succeeded')
        assert result.completion.timed_out == 2 + int(outcome == 'timed_out')
        assert result.completion.failed == int(outcome == 'failed')


def test_generic_movie_station_recovers_with_an_existing_alias_and_publishes_it(chain, monkeypatch):
    from test_provider_streaming import rss
    monkeypatch.setattr(chain.http, 'WORKERS', 1)
    started, published = [], []

    def get(url, **kw):
        text = parse_qs(urlsplit(url).query)['q'][0]
        started.append(text)
        if len(started) <= 2:
            raise requests.Timeout()
        return Response(rss(text)) if len(started) == 3 else Response()

    client = chain.jackett.Jackett('http://fixture.invalid', '', '9117', None,
        session=SimpleNamespace(headers={}, get=get), disabled_indexers=())
    client._configured_indexers = ['mikan']
    result = client.search('Fixture', 'movies', year=2020, title_queries=('Other',), publish=published.extend)
    assert started == ['Fixture 2020', 'Fixture', 'Other 2020', 'Other']
    assert [row.title for row in result] == [row.title for row in published] == ['Other 2020']
    assert result.completion.planned == 4 and result.completion.timed_out == 2
    assert result.completion.succeeded == 2 and not result.completion.complete


def test_text_recovery_rejects_the_same_terms_and_empty_queries(chain):
    base = 'http://fixture.invalid/api/v2.0/indexers/mikan/results/torznab/api?t=search&'
    urls = [base + query for query in ('q=One+Two', 'q=Three', 'q=ONE%20%20two', 'q=three+', 'q=', 'cat=1')]
    called = []

    def get(url, **kw):
        called.append(url)
        raise requests.Timeout()

    result = chain.fanout.fetch_independent(SimpleNamespace(get=get), urls)
    assert set(called) == set(urls[:2]) and result.completion.skipped == 4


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


@pytest.fixture
def primed_jackett(chain, monkeypatch):
    from bobbi_core import provider_cache
    from test_provider_streaming import rss
    clock, calls = [1000], []
    monkeypatch.setattr(provider_cache, 'time', lambda: clock[0])
    cache = provider_cache.ProviderResultCache(backend(), 'scope', hours=.5, retain_titles=True)

    def request(url, **options):
        fields = parse_qs(urlsplit(url).query)
        if fields['t'] == ['indexers']:
            calls.append('inventory')
            result = Response(b'<indexers><indexer id="a" configured="true"/></indexers>')
            result.raise_for_status = lambda: None
            return result
        if fields['q'][0].startswith('Other'):
            calls.append('alias')
            return Response()
        dated = fields['q'] == ['Fixture 2020']
        calls.append('dated' if dated else 'broad')
        return Response(rss(fields['apikey'][0])) if dated else Response()

    def client(*, key='first', disabled=(), module=chain.jackett, injected=True):
        session = SimpleNamespace(headers={}, get=request) if injected else None
        return module.Jackett('http://fixture.invalid', key, '9117', None, session=session,
                              disabled_indexers=disabled)

    def search(value, **options):
        return value.search('Fixture', 'movies', year=2020, query_cache=cache, **options)

    assert search(client()).completion.complete and sorted(calls) == ['broad', 'dated', 'inventory']
    calls.clear()
    return SimpleNamespace(client=client, search=search, calls=calls, clock=clock, cache=cache)


def test_warm_plan_still_checks_inventory_and_queries_without_http_imports(chain, primed_jackett, monkeypatch):
    import builtins
    from test_provider_streaming import LIB
    case = primed_jackett
    case.clock[0] += 7
    loaded, seen = builtins.__import__, []

    def guard(name, globals=None, locals=None, fromlist=(), level=0):
        if (name.split('.')[0] in ('requests', 'urllib3', 'chardet') or name == 'lib.clients.jackett_fanout'
                or (name == 'lib.clients' and 'jackett_fanout' in (fromlist or ()))):
            pytest.fail('unexpected transport import during warm lookup: ' + name)
        return loaded(name, globals, locals, fromlist, level)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, '__import__', guard)
        chain.load('lib.clients.base', LIB / 'clients/base.py')
        module = chain.load('lib.clients.jackett', LIB / 'clients/jackett.py')
        result = case.search(case.client(module=module, injected=False), publish=seen.extend)
        disabled = case.search(case.client(module=module, injected=False, disabled=('a',)))
        stop = []
        case.clock[0] += 31
        revoked = case.search(case.client(module=module, injected=False),
                              publish=stop.extend, cancelled=lambda: bool(stop))
    assert not case.calls and not disabled and disabled.completion.planned == 0
    assert stop and not revoked and revoked.completion.skipped == 2
    assert [row.title for row in seen] == [row.title for row in result] == ['first']
    assert result.completion.succeeded == result.completion.planned == 2
    assert result.completion.snapshot_age >= 7 and result.fanout_diagnostic_ref


@pytest.mark.parametrize('change,expected', [
    ('expired-empty', ['broad']), ('inventory', ['inventory']),
    ('alias', ['alias', 'alias']),
    ('account', ['broad', 'dated', 'inventory']), ('refresh', ['broad', 'dated', 'inventory']),
])
def test_cached_rows_never_substitute_for_a_required_request(primed_jackett, change, expected):
    case = primed_jackett
    key = 'second' if change == 'account' else 'first'
    value = case.client(key=key)
    if change == 'expired-empty':
        case.clock[0] += 31
    elif change == 'inventory':
        case.cache.put('jackett-inventory', value.base_url + '&t=indexers&configured=true', [{}])
    elif change == 'refresh':
        case.cache.refresh = True
    result = case.search(value, title_queries=('Other',) if change == 'alias' else ())
    assert sorted(case.calls) == expected
    assert result.completion.complete and [row.title for row in result] == [key]


@pytest.mark.parametrize('caller,expected', [(None, 10.5), (5, 5)])
def test_first_adapter_load_keeps_the_original_provider_and_caller_budgets(chain, monkeypatch, caller, expected):
    from bobbi_core.search_completion import SearchCompletion, SearchResults
    clock, opened, budgets = [1.0], [], []

    def session():
        clock[0] += 1.5
        opened.append(SimpleNamespace(headers={}))
        return opened[-1]

    def inventory(http, url, deadline, cancelled):
        budgets.append(deadline)
        return SearchResults([], SearchCompletion(1, timed_out=1))

    monkeypatch.setattr(requests, 'Session', session)
    monkeypatch.setattr(chain.jackett, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(chain.fanout, 'fetch_inventory', inventory)
    client = chain.jackett.Jackett('http://fixture.invalid', '', '9117', None)
    assert not opened
    result = client.search('Fixture', 'movies', deadline=caller)
    assert result.completion.timed_out == 1 and budgets == [expected]
    assert len(opened) == 1 and client.session is opened[0]


def test_lazy_jackett_session_keeps_existing_adapter_and_injection_contracts(chain, monkeypatch):
    class OtherClient(chain.jackett.BaseClient):
        def search(self):
            pass

        def parse_response(self):
            pass

    monkeypatch.setattr(chain.jackett, 'USER_AGENT_HEADER', {'User-Agent': 'Fixture'})
    default = chain.jackett.Jackett('http://fixture.invalid', '', '9117', None)
    with OtherClient('http://fixture.invalid', None).session as other, default.session as direct:
        assert direct is default.session and direct is not other
        assert direct.headers['User-Agent'] == 'Fixture'
        assert direct.verify is other.verify is True
        assert other.adapters['https://'].max_retries.total == 2
        assert direct.adapters['https://'].max_retries.total == 0
    with requests.Session() as supplied:
        supplied.headers['X-Existing'] = 'retained'
        borrowed = chain.jackett.Jackett('http://fixture.invalid', '', '9117', None, session=supplied)
        assert borrowed.session is supplied and supplied.headers['X-Existing'] == 'retained'
        assert supplied.headers['User-Agent'] == 'Fixture'
