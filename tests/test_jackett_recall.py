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
def test_movie_recall_through_catalog_and_stable_picker(chain, catalog_filter, slots):
    anime = False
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
