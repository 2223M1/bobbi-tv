"""Emby session facade, client loader, and same-season next-episode resolver.

Re-exports the decomposed WebSocket invalidation hub (`emby_ws_client`) and
bounded playback session reporter (`emby_session_reporter`) so existing callers
and monkeypatch seams retain full backward compatibility.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit

from bobbi_core.bounded_http import AttemptHandle, open_connection
from bobbi_core.library_contract import LibraryError
from bobbi_core.next_episode_summary import NextResolution
from bobbi_core.server_ref import identifier
from . import emby_version_resume
from .emby_session_reporter import (
    ALLOWED_EVENT_NAMES,
    PENDING_STOP_TTL_SECONDS,
    TICKS_PER_SECOND,
    EmbySessionReporter,
    _SessionSuperseded,
    _ShutdownAbort,
    _scope_key,
    _server_progress_key,
    seconds_to_ticks,
    ticks_to_seconds,
)
from .emby_ws_client import (
    WS_GUID,
    WS_MAX_CONTROL_BYTES,
    WS_MAX_FRAGMENTS,
    WS_MAX_FRAME_BYTES,
    WS_MAX_MESSAGE_BYTES,
    EmbyInvalidationHub,
    _WSFrameStream,
    _WSProtocolError,
    _close_ws_resources,
    _header_value,
    _is_valid_close_code,
    _ws_send_frame,
    build_ws_client_frame,
    verify_ws_handshake,
    ws_accept_digest,
)
from .libraries import ProfileRegistryGate
from .owned_playback import emby_source_scope
from .pan_accounts import PanError
from .server_emby import Client, static_original_url
from .server_online import connection, initial_progress, online_client


def _load_emby_client(root: Path, source_id: str, generation: str, *, session_factory=None) -> tuple[Client, dict]:
    store = None
    try:
        store = ProfileRegistryGate(root).open(read_only=True, timeout=0.1)
        src, matched_gen = store.source_session_snapshot(source_id, generation)
    except LibraryError as exc:
        if str(exc) == 'STORAGE_UNAVAILABLE':
            raise PanError('PAN_STORAGE_UNAVAILABLE') from exc
        raise PanError('PAN_ACCOUNT_CHANGED') from exc
    finally:
        if store is not None:
            try:
                store.close()
            except LibraryError as exc:
                if str(exc) == 'STORAGE_UNAVAILABLE':
                    raise PanError('PAN_STORAGE_UNAVAILABLE') from exc
                raise PanError('PAN_ACCOUNT_CHANGED') from exc
            except OSError as exc:
                raise PanError('PAN_STORAGE_UNAVAILABLE') from exc
    if not matched_gen:
        raise PanError('PAN_ACCOUNT_CHANGED')
    saved = connection(src)
    session = session_factory(saved) if session_factory is not None else None
    return online_client(saved, session=session), saved


MAX_SEASON_LOOKUP_PAGE = 10000
SEASON_LOOKUP_PAGE_SIZE = 20
MAX_EXHAUSTIVE_SWEEP_PAGES = 10
MAX_SEASON_LOOKUP_REQUESTS = 14


def _find_next_season_episode(
    client: Client,
    season_id: str,
    season_num: int,
    target_ep: int,
    cancelled,
    *,
    series_id: str | None = None,
    start_item_id: str | None = None,
) -> tuple[dict | str | None, bool | None]:
    """Locate target_ep in same season via targeted StartItemId slice or bounded sorted probes.

    Soundness rules:
      - Positive match requires exact single item with ParentIndexNumber == season_num and
        IndexNumber == target_ep; adjacent page boundaries are checked so duplicate episode
        items straddling a page seam return ('duplicate', True).
      - Negative proof (confirmed_end) is NEVER inferred from StartItemId tail alone (which
        skips display-order prefixes); it requires EITHER:
          (a) every page in the season was inspected (len(visited) == raw_last_page), OR
          (b) explicit numeric SortBy=ParentIndexNumber,IndexNumber,SortName query inspected
              the final page (<= 10000) and its maximum (ParentIndexNumber, IndexNumber) is
              strictly below (season_num, target_ep).
      - Otherwise uninspected pages fail closed with (None, False) -> detail='page_limit'.
    """
    parent_ref = 'folder:' + identifier(season_id)
    visited: dict[int, list[dict]] = {}
    total_holder: list[int] = [0]
    used_sorted_query = hasattr(client, 'season_episode_page')

    def _row_sort_key(row: dict) -> tuple[int, int] | None:
        if (
            row.get('Type') == 'Episode'
            and type(row.get('ParentIndexNumber')) is int
            and type(row.get('IndexNumber')) is int
        ):
            return (row['ParentIndexNumber'], row['IndexNumber'])
        return None

    def _matches(rows: list[dict]) -> list[dict]:
        return [
            r
            for r in rows
            if r.get('Type') == 'Episode'
            and r.get('ParentIndexNumber') == season_num
            and r.get('IndexNumber') == target_ep
        ]

    def _ep_numbers(rows: list[dict]) -> list[int]:
        return [
            r['IndexNumber']
            for r in rows
            if r.get('Type') == 'Episode'
            and r.get('ParentIndexNumber') == season_num
            and type(r.get('IndexNumber')) is int
        ]

    if target_ep < 1:
        return None, True

    # 0. Fast O(1) positive candidate via /Shows/{SeriesId}/Episodes?StartItemId=<cur>
    if series_id and start_item_id and hasattr(client, 'season_episodes_from'):
        if cancelled():
            return None, None
        try:
            tail_rows, tail_total = client.season_episodes_from(
                series_id, season_id, start_item_id, SEASON_LOOKUP_PAGE_SIZE,
            )
        except PanError as err:
            if str(err) not in ('PAN_FILE_CHANGED', 'PAN_DIRECTORY_UNAVAILABLE'):
                raise
        else:
            hits = _matches(tail_rows)
            if len(hits) > 1:
                return 'duplicate', True
            tail_keys = [k for r in tail_rows if (k := _row_sort_key(r)) is not None]
            if (
                len(hits) == 1
                and tail_rows
                and tail_rows[0].get('Id') == identifier(start_item_id)
                and _row_sort_key(tail_rows[0]) == (season_num, target_ep - 1)
                and len(tail_keys) == len(tail_rows)
                and tail_keys == sorted(tail_keys)
                and (len(tail_rows) == tail_total or hits[0] is not tail_rows[-1])
            ):
                return hits[0], True

    def _fetch_raw(page_idx: int) -> tuple[dict | str | None, list[dict] | None]:
        if page_idx in visited:
            rows = visited[page_idx]
            hits = _matches(rows)
            return ('duplicate' if len(hits) > 1 else (hits[0] if hits else None)), rows
        if cancelled():
            return None, None
        if used_sorted_query:
            rows, total = client.season_episode_page(season_id, page_idx, SEASON_LOOKUP_PAGE_SIZE)
        else:
            rows, total = client.page_rows(parent_ref, page_idx, SEASON_LOOKUP_PAGE_SIZE, display=True)
        total_holder[0] = total
        visited[page_idx] = rows
        hits = _matches(rows)
        return ('duplicate' if len(hits) > 1 else (hits[0] if hits else None)), rows

    def _resolve_hit(page_idx: int, hit: dict | str, rows: list[dict]) -> tuple[dict | str | None, bool | None]:
        if hit == 'duplicate':
            return 'duplicate', True
        cur_total = total_holder[0]
        cur_last_page = ((cur_total - 1) // SEASON_LOOKUP_PAGE_SIZE + 1) if cur_total > 0 else page_idx
        if page_idx > 1 and rows and rows[0] is hit:
            left_page = page_idx - 1
            if left_page not in visited and len(visited) >= MAX_SEASON_LOOKUP_REQUESTS:
                return None, False
            adj_hit, adj_rows = _fetch_raw(left_page)
            if adj_rows is None:
                return None, None
            if adj_hit is not None:
                return 'duplicate', True
        if page_idx < cur_last_page and rows and rows[-1] is hit:
            right_page = page_idx + 1
            if right_page not in visited and (
                right_page > MAX_SEASON_LOOKUP_PAGE or len(visited) >= MAX_SEASON_LOOKUP_REQUESTS
            ):
                return None, False
            adj_hit, adj_rows = _fetch_raw(right_page)
            if adj_rows is None:
                return None, None
            if adj_hit is not None:
                return 'duplicate', True
        return hit, True

    # 1. Read page 1 first (offset=0 is valid even when TotalRecordCount == 0).
    hit, rows_1 = _fetch_raw(1)
    if rows_1 is None:
        return None, None
    total = total_holder[0]
    raw_last_page = ((total - 1) // SEASON_LOOKUP_PAGE_SIZE + 1) if total > 0 else 1
    max_page = min(MAX_SEASON_LOOKUP_PAGE, raw_last_page)
    if hit is not None:
        return _resolve_hit(1, hit, rows_1)
    if total <= SEASON_LOOKUP_PAGE_SIZE:
        return None, True

    direct_guess = min(max_page, max(1, (target_ep - 1) // SEASON_LOOKUP_PAGE_SIZE + 1))

    # 2. Seasons up to 10 pages (<= 200 items): probe direct arithmetic page first,
    #    then sweep all remaining pages for 100% exhaustive confirmed_end & duplicate proof.
    if raw_last_page <= MAX_EXHAUSTIVE_SWEEP_PAGES:
        probe_order = [direct_guess] + [p for p in range(1, max_page + 1) if p != direct_guess]
        for p in probe_order:
            if p in visited:
                continue
            hit, p_rows = _fetch_raw(p)
            if p_rows is None:
                return None, None
            if hit is not None:
                return _resolve_hit(p, hit, p_rows)
        return None, True

    # 3. Large seasons (> 200 items, up to 200,000 items): probe direct arithmetic page first,
    #    then binary-search by IndexNumber.
    hit, guess_rows = _fetch_raw(direct_guess)
    if guess_rows is None:
        return None, None
    if hit is not None:
        return _resolve_hit(direct_guess, hit, guess_rows)

    lo, hi = 2, max_page
    guess_nums = _ep_numbers(guess_rows)
    if guess_nums and guess_nums == sorted(guess_nums):
        if guess_nums[-1] < target_ep:
            lo = max(lo, direct_guess + 1)
        elif guess_nums[0] > target_ep:
            hi = min(hi, direct_guess - 1)

    while lo <= hi and len(visited) < MAX_SEASON_LOOKUP_REQUESTS:
        mid = (lo + hi) // 2
        hit, mid_rows = _fetch_raw(mid)
        if mid_rows is None:
            return None, None
        if hit is not None:
            return _resolve_hit(mid, hit, mid_rows)
        nums = _ep_numbers(mid_rows)
        if not nums:
            # Leading specials or non-episode rows on mid: advance rightward toward Season episodes.
            lo = mid + 1
            continue
        if nums != sorted(nums):
            break
        if nums[-1] < target_ep:
            lo = mid + 1
        elif nums[0] > target_ep:
            hi = mid - 1
        else:
            for adj in (mid - 1, mid + 1):
                if 1 <= adj <= max_page and len(visited) < MAX_SEASON_LOOKUP_REQUESTS:
                    hit, adj_rows = _fetch_raw(adj)
                    if adj_rows is None:
                        return None, None
                    if hit is not None:
                        return _resolve_hit(adj, hit, adj_rows)
            break

    if cancelled():
        return None, None

    if len(visited) >= raw_last_page and raw_last_page <= MAX_SEASON_LOOKUP_PAGE:
        return None, True

    # Explicit numeric SortBy=ParentIndexNumber,IndexNumber,SortName finale proof:
    # if the globally sorted Episode list ends strictly below (season_num, target_ep),
    # no higher-numbered episode in season_num exists anywhere in the season.
    if used_sorted_query and raw_last_page <= MAX_SEASON_LOOKUP_PAGE:
        if max_page not in visited and len(visited) < MAX_SEASON_LOOKUP_REQUESTS:
            hit, end_rows = _fetch_raw(max_page)
            if end_rows is None:
                return None, None
            if hit is not None:
                return _resolve_hit(max_page, hit, end_rows)
        if max_page in visited:
            first_keys = [_row_sort_key(r) for r in rows_1]
            end_keys = [_row_sort_key(r) for r in visited[max_page]]
            if (
                first_keys
                and end_keys
                and None not in first_keys
                and None not in end_keys
                and first_keys == sorted(first_keys)
                and end_keys == sorted(end_keys)
                and first_keys[-1] <= end_keys[0]
                and end_keys[-1] < (season_num, target_ep)
            ):
                return None, True

    return None, False


def _check_http_origin_preapproved(root: Path, source_id: str, generation: str, server_base: str, media: dict, token: str) -> str | None:
    """Read-only check for Http auto-next prefetch: never probes network or pops hidden auth dialogs."""
    from urllib.parse import unquote
    from bobbi_core.library_contract import LibraryError
    from bobbi_core.source_endpoint import endpoint as media_endpoint
    from .server_emby import emby_media_origin_allowed
    from .t4_tokens import T4TokenStore

    if media.get('IsInfiniteStream') or media.get('RequiresOpening') or media.get('LiveStreamId'):
        return 'unsupported_protocol'
    vtype = media.get('VideoType', 'VideoFile')
    if vtype is not None and vtype != 'VideoFile':
        return 'unsupported_protocol'
    container = str(media.get('Container') or '').strip().lower()
    if container in ('m3u8', 'hls', 'dash', 'mpd', 'ism', 'bluray', 'bdmv', 'dvd', 'video_ts', 'strm'):
        return 'unsupported_protocol'
    raw_url = media.get('Path')
    if not isinstance(raw_url, str) or not raw_url.strip():
        return 'unsupported_protocol'
    if token and token in unquote(raw_url):
        return 'unsupported_protocol'
    raw_path_lower = unquote(urlsplit(raw_url).path).lower()
    if (raw_path_lower.endswith(('.m3u', '.m3u8', '.mpd', '.ism', '.pls', '.strm', '.bdmv', '.ifo'))
            or '/bdmv/' in raw_path_lower or '/video_ts/' in raw_path_lower):
        return 'unsupported_protocol'
    try:
        checked_url = media_endpoint(raw_url, 'SOURCE_HTTP_URL')
    except LibraryError:
        return 'unsupported_protocol'
    approved = set()
    token_db = root / 't4-tokens.sqlite3'
    if token_db.is_file():
        try:
            with T4TokenStore(token_db, read_only=True) as tstore:
                approved = tstore.approved_origins(source_id, generation)
        except LibraryError:
            approved = set()
    if not emby_media_origin_allowed(checked_url, server_base, approved):
        return 'T4_MEDIA_ORIGIN'
    return None


def resolve_next_episode_result(
    current: dict,
    spec: dict,
    cancelled,
    *,
    open_session: bool = True,
    host_call=None,
    request_id: str | None = None,
) -> NextResolution:
    """Resolve the immediate next episode in the SAME season with explicit structured outcomes."""
    from uuid import uuid4
    from bobbi_core.library_contract import LibraryError
    from . import runtime as host_runtime
    from .source_streams import local_media_url

    if cancelled():
        return NextResolution('cancelled')
    meta = current.get('_owned_source') or {}
    root_str = spec.get('profile_root')
    season_id = spec.get('season_id')
    season_num = spec.get('season')
    episode_num = spec.get('episode')
    source_id = meta.get('source_id')
    generation = meta.get('source_generation')
    if (
        not root_str
        or not source_id
        or not generation
        or not season_id
        or type(season_num) is not int
        or type(episode_num) is not int
    ):
        return NextResolution('error', detail='invalid_spec')

    season_ref = hashlib.sha256(f'{source_id}:{season_id}'.encode('utf-8')).hexdigest()[:16]
    selection_ref = {
        'mode': 'tv',
        '_emby_season_ref': season_ref,
        'tv_data': {'season': season_num, 'episode': episode_num + 1},
    }
    identity_mode = ''
    content_fingerprint = ''
    try:
        root_path = Path(root_str)
        client, saved = _load_emby_client(root_path, source_id, generation)
        provider = saved.get('provider', 'emby')
        if any(meta.get(key, saved.get(key)) != saved.get(key)
               for key in ('server_id', 'user_id')) or meta.get('provider', provider) != provider:
            return NextResolution('error', detail='PAN_ACCOUNT_CHANGED')
        raw_series_id = spec.get('series_id') or meta.get('series_id')
        raw_item_id = spec.get('item_id') or meta.get('item_id')
        series_id = raw_series_id if isinstance(raw_series_id, str) and raw_series_id else None
        start_item_id = raw_item_id if isinstance(raw_item_id, str) and raw_item_id else None
        with client.session.budget(8):
            client._identity(user_scoped_read=True)
            candidate, exhausted_all = _find_next_season_episode(
                client,
                season_id,
                season_num,
                episode_num + 1,
                cancelled,
                series_id=series_id,
                start_item_id=start_item_id,
            )
            if exhausted_all is None or cancelled():
                return NextResolution('cancelled')
            if candidate == 'duplicate':
                return NextResolution('needs_selection', selection=selection_ref, detail='duplicate_episode')
            if candidate is None:
                if exhausted_all:
                    return NextResolution('confirmed_end')
                return NextResolution('error', detail='page_limit')

            next_id = identifier(candidate.get('Id'))
            detail = client._item(next_id)
            versions = detail.get('MediaSources')
            if not isinstance(versions, list) or len(versions) == 0:
                return NextResolution('error', detail='no_media_sources')
            if len(versions) > 1:
                # Ambiguous multi-version episode requires explicit user pick; do not guess.
                return NextResolution('needs_selection', selection=selection_ref, detail='multi_version')

            media = versions[0]
            mid = identifier(media.get('Id'))
            protocol = media.get('Protocol')
            if protocol in (None, 'File'):
                gateway_kind = 'emby_file'
            elif protocol == 'Http':
                gateway_kind = 'emby_http'
            else:
                return NextResolution('needs_selection', selection=selection_ref, detail='unsupported_protocol')

            if cancelled():
                return NextResolution('cancelled')
            from .server_online import playback_projection
            hints = playback_projection(client if open_session else None, detail, mid)
            if open_session:
                if cancelled():
                    return NextResolution('cancelled')
                gateway_call = host_call if callable(host_call) else host_runtime.bind_call(root_path / 'runtime.json')
                stream_req_id = (
                    request_id
                    if isinstance(request_id, str) and re.fullmatch(r'[0-9a-f]{32}', request_id)
                    else uuid4().hex
                )
                # Unify final auto-next admission with manual Emby playback through the Host
                # File/HTTP media gateway. Never submit raw upstream /Videos/ URLs to players,
                # and never pop hidden background origin-approval dialogs.
                opened = gateway_call(
                    'source_stream_open',
                    {
                        'source_id': source_id,
                        'generation': generation,
                        'request_id': stream_req_id,
                        'selection': {
                            'kind': gateway_kind,
                            'server_id': saved['server_id'],
                            'user_id': saved['user_id'],
                            'item_id': next_id,
                            'media_source_id': mid,
                            'open_session': True,
                        },
                    },
                    timeout=24,
                )
                local_media_url(opened)
                final_url = opened['url']
                mime = str(opened.get('mime') or '')
                play_session_id = str(opened.get('play_session_id') or '')
                identity_mode = str(opened.get('identity_mode') or '')
                content_fingerprint = str(opened.get('content_fingerprint') or '')
                needs_recheck = False
            else:
                if gateway_kind == 'emby_http':
                    reject_reason = _check_http_origin_preapproved(
                        root_path, source_id, generation, saved['location'], media, saved.get('token', '')
                    )
                    if reject_reason is not None:
                        return NextResolution('needs_selection', selection=selection_ref, detail=reject_reason)
                # Prefetch generates candidate metadata ONLY; never opens a PlaySession,
                # writes watch progress, or hands out a directly playable stream URL.
                final_url = ''
                mime = ''
                play_session_id = ''
                needs_recheck = True
    except LibraryError as err:
        code = str(err.code)
        if code == 'T4_MEDIA_ORIGIN':
            return NextResolution('needs_selection', selection=selection_ref, detail=code)
        if code == 'MEDIA_AUTH':
            return NextResolution('auth', detail=code)
        if code in ('MEDIA_TYPE_UNSUPPORTED', 'MEDIA_NOT_FINITE'):
            return NextResolution('needs_selection', selection=selection_ref, detail=code)
        if code in ('MEDIA_TIMEOUT', 'MEDIA_UNAVAILABLE'):
            return NextResolution('offline', detail=code)
        return NextResolution('error', detail=code)
    except PanError as exc:
        code = str(exc)
        if code in ('PAN_SERVER_UNAUTHORIZED', 'PAN_SERVER_FORBIDDEN'):
            return NextResolution('auth', detail=code)
        if code in ('PAN_NETWORK_ERROR', 'PAN_BUDGET_EXHAUSTED', 'PAN_RATE_LIMITED', 'PAN_STORAGE_UNAVAILABLE'):
            return NextResolution('offline', detail=code)
        if code in ('PAN_EMBY_DIRECT_AUTH_REQUIRED', 'PAN_MEDIA_UNSUPPORTED'):
            return NextResolution('needs_selection', selection=selection_ref, detail=code)
        return NextResolution('error', detail=code)
    except (ValueError, OSError):
        return NextResolution('error', detail='invalid_reply')

    if cancelled():
        return NextResolution('cancelled')
    title = str(detail.get('Name') or f'Episode {episode_num + 1}')[:512]
    series_name = str(detail.get('SeriesName') or '')[:512]
    ticks = detail.get('RunTimeTicks')
    duration = (ticks // TICKS_PER_SECOND) if type(ticks) is int and ticks > 0 else 0
    scope = emby_source_scope(
        provider=provider, source_id=source_id,
        generation=generation,
        server_id=saved['server_id'],
        user_id=saved['user_id'],
    )
    owned_source = {
        'provider': provider,
        **initial_progress(detail),
        'server_id': saved['server_id'],
        'user_id': saved['user_id'],
        'source_id': source_id,
        'source_generation': generation,
        'item_id': next_id,
        'media_source_id': mid,
        'play_session_id': play_session_id,
    }
    if open_session:
        owned_source['identity_mode'] = identity_mode
        owned_source['content_fingerprint'] = content_fingerprint
    # Season grouping ref identifies SxxExx media ref only; never claim same-release version proof from season_id.
    return NextResolution(
        'candidate',
        candidate={
            '_account': scope,
            'mode': 'tv',
            '_emby_season_ref': season_ref,
            'prepared_version_key': None,
            '_next_cloud_verified': False,
            '_next_recheck': needs_recheck,
            'url': final_url,
            'title': title,
            'source_title': title,
            'mime': mime,
            'file_evidence': 'AUTO_VERIFIED_FILE',
            '_bobbi_start_over': True,
            '_resume_offset_seconds': 0,
            'video_info': {
                'title': title,
                'mediatype': 'episode',
                'tvshowtitle': series_name,
                'season': season_num,
                'episode': episode_num + 1,
                'plot': str(detail.get('Overview') or '')[:4096],
                **({'duration': duration} if duration > 0 else {}),
            },
            'tv_data': {'season': season_num, 'episode': episode_num + 1},
            '_owned_source': owned_source,
            '_osd': hints,
            '_owned_next': {
                'resolver': 'emby_same_season',
                'profile_root': root_str,
                'season_id': season_id,
                'season': season_num,
                'episode': episode_num + 1,
                **(
                    {'series_id': identifier(detail['SeriesId'])}
                    if isinstance(detail.get('SeriesId'), str) and detail.get('SeriesId')
                    else ({'series_id': identifier(series_id)} if series_id else {})
                ),
            },
        },
    )


def resolve_next_episode_data(current: dict, spec: dict, cancelled, *, host_call=None, request_id: str | None = None) -> dict | None:
    """Resolve the immediate next episode in the SAME season for Emby NATURAL_EOF continuation."""
    res = resolve_next_episode_result(
        current, spec, cancelled, open_session=True, host_call=host_call, request_id=request_id
    )
    return res.candidate if res.outcome == 'candidate' else None
