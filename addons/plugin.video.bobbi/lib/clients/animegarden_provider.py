"""Optional raw anime-release search, not ANI-RSS subscription/episode selection.

These are untrusted BT candidates. The caller MUST run the ordinary catalogue,
season/episode, ranking and selected-file gates. A Bangumi subject ID or fansub
label is never promoted to TMDb identity, playable readiness or subtitle proof.
"""
import base64
import json
import math
import re
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from lib.cinema import _shared  # load the declared shared-core dependency
from bobbi_core.search_completion import SearchCompletion, SearchResults
from bobbi_core.public_torrent import source_origin
from bobbi_core.torrent_trackers import public_magnet, public_trackers
from lib.domain.torrent import TorrentStream


ENDPOINT = 'https://api.animes.garden/resources'
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ROWS = 200
BUDGET_SECONDS = 4.0
# AnimeGarden's public API providers (packages/client/src/constants.ts).
# Never extend this decision to user-configured indexers with similar labels.
_PUBLIC_ORIGINS = frozenset(('dmhy', 'moe', 'mikan', 'ani'))


def _network_proxy(path=None):
    """Optional device-local route, never a public server or global proxy."""
    try:
        if path is None:
            return None
        path = Path(path)
        if path.stat().st_size > 2048:
            return None
        config = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(config, dict) or config.get('schema') != 1:
            return None
        value = config.get('animegarden_proxy')
        if not isinstance(value, str):
            return None
        parsed = urlsplit(value)
        if (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1')
                and parsed.port and not parsed.username and not parsed.password
                and parsed.path in ('', '/') and not parsed.query and not parsed.fragment):
            return value
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return None


def query_plan(anime_queries):
    """Two ID-bound catalogue aliases; no per-fansub slots or title guessing."""
    if not isinstance(anime_queries, (list, tuple)):
        return []
    slots = {}
    for entry in anime_queries[:4]:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            continue
        language, title = entry
        if (language not in ('zh-CN', 'zh-TW', 'native', 'en', 'unknown')
                or not isinstance(title, str) or not 2 <= len(title.strip()) <= 512
                or any(ord(char) < 32 or ord(char) == 127 for char in title)):
            continue
        slots.setdefault(language, title.strip())
    ordered = []
    # Chinese-group releases often carry a different Taiwan/HK title and a
    # romanised name, but no native Japanese string. Do not spend their second
    # bounded slot on the native name while a trusted Chinese alias is missing.
    for language in ('zh-CN', 'zh-TW', 'native', 'en', 'unknown'):
        title = slots.get(language)
        if title and title.casefold() not in [value.casefold() for value in ordered]:
            ordered.append(title)
    if not ordered:
        return []
    return [ENDPOINT + '?' + urlencode(dict(search=title, page=1,
            pageSize=MAX_ROWS, duplicate='true')) for title in ordered[:2]]


def _public_trackers(entry, pairs):
    """Only the fixed HTTPS feed can establish public origin, before caching."""
    if (entry['provider'] not in _PUBLIC_ORIGINS
            or any(entry.get(k, False) is not False for k in ('private', 'isPrivate', 'is_private'))
            or any(entry.get(k, True) is not True for k in ('public', 'isPublic', 'is_public'))
            or any(entry.get(k, 'public') != 'public' for k in ('access', 'visibility', 'privacy'))
            or any(k in entry for k in ('passkey', 'token', 'auth', 'password'))):
        return None
    trackers = []
    for key, value in pairs:
        if key.lower() == 'tr':
            trackers.append(value)
        elif key.lower() == 'dn' or (key.lower() == 'xt' and value.lower().startswith('urn:btih:')):
            continue
        else:
            return None  # Private marker, secondary locator or unknown field.
    # AnimeGarden may split '&tr=...' into a sibling field. It cannot supply
    # another identity or extend the original magnet's field/size budget.
    suffix = entry.get('tracker', '')
    if suffix != '':
        if (not isinstance(suffix, str) or not suffix.startswith('&tr=')
                or len(suffix) + len(entry['magnet']) > 8192):
            return None
        try:
            extra = parse_qsl(suffix[1:], keep_blank_values=True, strict_parsing=True,
                              max_num_fields=64 - len(pairs))
        except ValueError:
            return None
        if any(key != 'tr' for key, _ in extra):
            return None
        trackers.extend(value for _, value in extra)
    return trackers


def _magnet(entry):
    magnet = entry.get('magnet')
    if (not isinstance(magnet, str) or len(magnet) > 8192
            or any(ord(char) < 33 or ord(char) == 127 for char in magnet)):
        raise ValueError('Invalid magnet')
    parts = urlsplit(magnet)
    if (parts.scheme != 'magnet' or parts.netloc or parts.path or parts.fragment):
        raise ValueError('Invalid magnet')
    hashes = []
    pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=64)
    for key, value in pairs:
        if key.lower() != 'xt' or not value.lower().startswith('urn:btih:'):
            continue
        raw = value[9:]
        if re.fullmatch('[0-9a-fA-F]{40}', raw):
            hashes.append(raw.lower())
        elif re.fullmatch('[A-Za-z2-7]{32}', raw):
            hashes.append(base64.b32decode(raw.upper()).hex())
        else:
            raise ValueError('Invalid BTIH')
    if not hashes or len(set(hashes)) != 1:
        raise ValueError('Missing or conflicting BTIH')
    info_hash = hashes[0]
    trackers = _public_trackers(entry, pairs)
    if trackers is None or not public_trackers(trackers):
        return info_hash, 'magnet:?xt=urn:btih:' + info_hash, ''
    return info_hash, public_magnet(info_hash, trackers), entry['provider']


def parse_page(content):
    """Return candidates, pagination completeness and malformed-row count."""
    if not isinstance(content, bytes) or len(content) > MAX_RESPONSE_BYTES:
        raise ValueError('Resource response exceeds byte budget')
    payload = json.loads(content.decode('utf-8'))
    if (not isinstance(payload, dict) or payload.get('status') != 'OK'
            or not isinstance(payload.get('resources'), list)
            or len(payload['resources']) > MAX_ROWS):
        raise ValueError('Invalid resource envelope')
    pagination = payload.get('pagination')
    if (not isinstance(pagination, dict) or type(pagination.get('page')) is not int
            or pagination['page'] != 1 or type(pagination.get('pageSize')) is not int
            or not 1 <= pagination['pageSize'] <= MAX_ROWS
            or type(pagination.get('complete')) is not bool):
        raise ValueError('Missing bounded pagination receipt')
    rows, rejected = [], 0
    for entry in payload['resources']:
        try:
            if not isinstance(entry, dict):
                raise ValueError('Invalid resource')
            # The upstream labels real anime season packs as 合集. Neither
            # category is identity/file proof: the common gates still decide.
            # Audio, manga, games and unclassified results stay out.
            if entry.get('type') not in ('动画', '合集'):
                continue
            title = entry.get('title')
            size = entry.get('size')
            origin = entry.get('provider')
            if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 2048
                    or any(ord(char) < 32 or ord(char) == 127 for char in title)
                    or type(size) is not int or not 0 <= size < 2 ** 63
                    or not isinstance(origin, str)
                    or not re.fullmatch('[a-z][a-z0-9_-]{0,31}', origin)):
                raise ValueError('Invalid resource fields')
            info_hash, magnet, public_origin = _magnet(entry)
            published = entry.get('createdAt', '')
            if not isinstance(published, str) or len(published) > 40:
                published = ''
            rows.append(TorrentStream(title=title.strip(), type='Torrent',
                indexer='AnimeGarden', subindexer=origin, provider='AnimeGarden',
                publicBtOrigin=source_origin(public_origin, magnet),
                guid='animegarden:' + info_hash, infoHash=info_hash, size=size,
                url=magnet, publishDate=published))
        except (ValueError, TypeError):
            rejected += 1
    return rows, pagination['complete'], rejected


def find_sources(ids, mode, anime_queries, deadline, cancelled, query_cache=None, publish=None,
                 *, slot_factory=None, proxy_path=None, current=lambda: True):
    """Supplement an existing search, with a cancellable four-second ceiling.

    Only the catalogue's anime alias builder may supply anime_queries. This
    function never resolves an inferred BGM/TMDb mapping or bypasses normal
    admission. It neither downloads torrents/media nor creates cloud tasks.
    """
    from lib.clients.jackett_fanout import fetch_independent
    urls = query_plan(anime_queries)
    valid_id = (isinstance(ids, dict)
                and re.fullmatch('[1-9][0-9]{0,9}', str(ids.get('tmdb_id', ''))))
    if mode != 'tv' or not valid_id or not urls:
        return SearchResults([], SearchCompletion())
    cancelled_fn = lambda: cancelled.is_set() or current() is not True
    if cancelled_fn():
        return SearchResults([], SearchCompletion(len(urls), skipped=len(urls)))
    if not isinstance(deadline, (float, int)) or not math.isfinite(deadline) or deadline <= monotonic():
        return SearchResults([], SearchCompletion(len(urls), timed_out=len(urls)))
    deadline = min(deadline, monotonic() + BUDGET_SECONDS)
    observed_at = monotonic()
    cached_rows, missing = [], []
    cached_completion = SearchCompletion()
    for url in urls:
        cached = query_cache.get('animegarden-query', url) if query_cache is not None else None
        if cached is None:
            missing.append(url)
        else:
            cached_rows.extend(cached)
            cached_completion = cached_completion.combine(cached.completion)
    if cached_rows and publish is not None and not cancelled_fn():
        publish(SearchResults(cached_rows, cached_completion))
    if not missing:
        return SearchResults(cached_rows, cached_completion)
    rows, parse_failures, omitted_pages = list(cached_rows), 0, 0
    processed = set()
    def parse_ready(response):
        nonlocal parse_failures, omitted_pages
        processed.add(id(response))
        try:
            if cancelled_fn() or monotonic() >= deadline:
                raise ValueError('Response outlived search')
            if response.status_code != 200:
                raise ValueError('Resource HTTP status changed')
            candidates, complete, malformed = parse_page(response.content)
            rows.extend(candidates)
            parse_failures += int(bool(malformed))
            # Record one discovered continuation deliberately outside this
            # bounded plan. A truncated page must never make a full cache.
            omitted_pages += int(not complete)
            url = getattr(response, '_bobbi_query_url', None)
            if (query_cache is not None and url in missing and not malformed
                    and not cancelled_fn() and monotonic() < deadline):
                # A successful bounded page can be reused without claiming
                # that its unqueried continuation has also been searched.
                receipt = SearchCompletion(1, succeeded=1)
                if not complete:
                    receipt = receipt.combine(SearchCompletion(1, skipped=1))
                query_cache.put('animegarden-query', url, SearchResults(candidates, receipt))
            if candidates and publish is not None and not cancelled_fn() and monotonic() < deadline:
                receipt = SearchCompletion(1, failed=1) if malformed else SearchCompletion(1, succeeded=1)
                if not complete:
                    receipt = receipt.combine(SearchCompletion(1, skipped=1))
                publish(SearchResults(candidates, receipt))
        except (ValueError, UnicodeError, TypeError, AttributeError, RecursionError):
            parse_failures += 1
    with requests.Session() as session:
        session.headers['User-Agent'] = 'AM6B-AnimeGarden/1.0'
        if cancelled_fn():
            return SearchResults([], SearchCompletion(len(urls), skipped=len(urls)))
        proxy = _network_proxy(proxy_path)
        if proxy:
            session.trust_env = False
            session.proxies = {'https://api.animes.garden': proxy}
        responses = fetch_independent(session, missing, budget=BUDGET_SECONDS,
            deadline=deadline, cancelled=cancelled_fn, mode='json',
            max_response_bytes=MAX_RESPONSE_BYTES, request_timeout=None, on_response=parse_ready,
            **({'slot_factory': slot_factory} if slot_factory is not None else {}))
        if proxy and not responses and not cancelled_fn() and deadline - monotonic() > .5:
            # A refused/offline local relay must not remove the direct route.
            # Both attempts share the original deadline, never two full budgets.
            session.proxies = {}
            responses = fetch_independent(session, missing, budget=BUDGET_SECONDS,
                deadline=deadline, cancelled=cancelled_fn, mode='json',
                max_response_bytes=MAX_RESPONSE_BYTES, request_timeout=None, on_response=parse_ready,
                **({'slot_factory': slot_factory} if slot_factory is not None else {}))
    if not isinstance(responses, SearchResults) or responses.completion.succeeded != len(responses):
        # A custom/legacy transport without a receipt cannot claim completeness.
        return SearchResults(cached_rows, cached_completion.combine(
            SearchCompletion(len(missing), failed=len(missing))))
    if cancelled_fn():
        return SearchResults([], SearchCompletion(len(urls), skipped=len(urls)))
    for response in responses:
        if id(response) not in processed:
            parse_ready(response)
    completion = responses.completion.with_parse_failures(parse_failures)
    if omitted_pages:
        completion = completion.combine(SearchCompletion(omitted_pages, skipped=omitted_pages))
    from dataclasses import replace
    cached_completion = replace(cached_completion, snapshot_age=(
        cached_completion.snapshot_age + math.ceil(monotonic() - observed_at)
        if cached_completion.planned else 0))
    completion = cached_completion.combine(completion)
    # Alias pages may disagree about the work or episode for a swarm.
    from bobbi_core.source_candidates import distinct_candidates
    return SearchResults(distinct_candidates(rows, retain_titles=True), completion)
