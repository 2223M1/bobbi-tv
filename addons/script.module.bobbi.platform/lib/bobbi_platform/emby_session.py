"""Emby session facade, client loader and server episode resolver.

Re-exports the decomposed WebSocket invalidation hub (`emby_ws_client`) and
bounded playback session reporter (`emby_session_reporter`) so existing callers
and monkeypatch seams retain full backward compatibility.
"""
from __future__ import annotations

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
from .owned_playback import (edition_group, edition_items, emby_source_scope, episode_end, episode_group, episode_spec,
                             first_parts, next_selection_identity, split_episode, video_profile)
from .pan_accounts import PanError
from .server_emby import Client, static_original_url
from .server_online import connection, initial_progress, online_client, playback_projection, protocol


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
MAX_SEASON_LOOKUP_REQUESTS = 14


class _PageLimit(Exception):
    """The visible window is insufficient to prove a unique neighbour."""


def _episode_key(row):
    season, number = row.get('ParentIndexNumber'), row.get('IndexNumber')
    if (row.get('Type') != 'Episode' or type(season) is not int or season < 0
            or type(number) is not int or number < 1):
        raise PanError('PAN_REPLY_INVALID')
    return season, number


def _consecutive(left, right):
    season, number = _episode_key(right)
    return season == _episode_key(left)[0] and number > episode_end(left)


class _EpisodeOrder:
    """One bounded, read-only lookup. Only actual directory rows identify targets."""

    def __init__(self, client, spec, meta, cancelled):
        self.client, self.cancelled = client, cancelled
        self.series = identifier(spec['series_id']) if spec.get('series_id') else None
        self.season = identifier(spec['season_id'])
        self.key = spec['season'], spec['episode']
        self.item = meta.get('item_id') or spec.get('item_id')
        self.media, self.server = meta.get('media_source_id'), meta['server_id']
        self.end = spec.get('episode_end')
        self.split = self.media and spec.get('split_source') == self.media and not spec.get('part_root')
        self.part = spec.get('part_root')
        self.group = spec.get('edition_group') if meta.get('provider') == 'emby' else None
        self.pages, self.totals = {}, {}
        self.requests = 0

    def _check(self):
        if self.cancelled():
            raise PanError('PAN_OPERATION_CANCELLED')
        if self.requests >= MAX_SEASON_LOOKUP_REQUESTS:
            raise _PageLimit
        self.requests += 1

    def _page(self, parent, index):
        key = parent, index
        if key in self.pages:
            return self.pages[key]
        if not 1 <= index <= MAX_SEASON_LOOKUP_PAGE:
            raise _PageLimit
        self._check()
        size = SEASON_LOOKUP_PAGE_SIZE
        if parent == self.series or not hasattr(self.client, 'season_episode_page'):
            rows, total = self.client.page_rows('folder:' + parent, index, size)
        else:
            rows, total = self.client.season_episode_page(parent, index, size)
        if (self.totals.setdefault(parent, total) != total
                or len(rows) != min(size, max(0, total - (index - 1) * size))):
            raise PanError('PAN_PAGE_EXPIRED')
        if parent != self.series:
            keys = [_episode_key(row) for row in rows]
            if keys != sorted(keys):
                raise PanError('PAN_PAGE_EXPIRED')
            for (folder, page), previous in self.pages.items():
                if folder == parent and (page < index and _episode_key(previous[-1]) > keys[0]
                                         or page > index and _episode_key(previous[0]) < keys[-1]):
                    raise PanError('PAN_PAGE_EXPIRED')
        self.pages[key] = rows
        return rows

    def _at(self, parent, position):
        if 0 <= position < self.totals[parent]:
            page, offset = divmod(position, SEASON_LOOKUP_PAGE_SIZE)
            return self._page(parent, page + 1)[offset]

    def _matches_item(self, row):
        if not self.item or row['Id'] == self.item:
            return True
        # Emby may display A in /Shows and B in /Users. A shared episode
        # number is insufficient: require the original set of exact file pairs.
        if self.group:
            items = edition_items(row)
            return items.get(self.media) == self.item and edition_group(items) == self.group
        return False

    def _locate(self):
        self._page(self.season, 1)
        size = SEASON_LOOKUP_PAGE_SIZE
        lo, hi = 1, (self.totals[self.season] + size - 1) // size
        # The number is only a page hint. Specials, gaps and combined
        # episodes can all shift the actual position in either direction.
        index = min(hi, (self.key[1] - 1) // size + 1)
        while lo <= hi:
            rows = self._page(self.season, index)
            if _episode_key(rows[-1]) < self.key:
                lo = index + 1
            elif _episode_key(rows[0]) > self.key:
                hi = index - 1
            else:
                for offset, row in enumerate(rows):
                    if _episode_key(row) == self.key and self._matches_item(row):
                        return (index - 1) * size + offset
                break
            index = (lo + hi) // 2
        if self.totals[self.season] > size * len(self.pages):
            raise _PageLimit
        raise PanError('PAN_FILE_CHANGED')

    def _validate(self, row, parent):
        if (row.get('ServerId', self.server) != self.server or row.get('SeasonId', parent) != parent
                or self.series and row.get('SeriesId', self.series) != self.series):
            raise PanError('PAN_FILE_CHANGED')

    def _forward_slice(self):
        """StartItemId proves a positive match only. Display order cannot prove a finale."""
        fetch = getattr(self.client, 'season_episodes_from', None)
        # Older player records have no authenticated span. Use the fuller
        # sorted directory instead of guessing what a short suffix omitted.
        if not self.series or not self.item or not fetch or self.end is None:
            return
        self._check()
        try:
            rows, total = fetch(self.series, self.season, self.item, SEASON_LOOKUP_PAGE_SIZE)
        except PanError as exc:
            if str(exc) not in ('PAN_FILE_CHANGED', 'PAN_DIRECTORY_UNAVAILABLE', 'PAN_SERVER_NOT_FOUND'):
                raise
            return
        if (len(rows) < 2 or len(rows) == 2 < total or rows[0]['Id'] != self.item
                or _episode_key(rows[0]) != self.key or not _consecutive(rows[0], rows[1])):
            return
        keys = [_episode_key(row) for row in rows]
        if keys == sorted(keys):
            return rows

    def _boundary(self, direction):
        season, episode = self.key
        if not self.series or not season:
            return NextResolution('confirmed_end')
        # A series directory can be displayed in any order. Never bridge
        # the specials folder to either end of the regular seasons.
        seasons = {}
        self._page(self.series, 1)
        size = SEASON_LOOKUP_PAGE_SIZE
        for page in range(1, (self.totals[self.series] + size - 1) // size + 1):
            for row in self._page(self.series, page):
                number = row.get('IndexNumber')
                if (row.get('Type') != 'Season' or row.get('SeriesId', self.series) != self.series
                        or row.get('ServerId', self.server) != self.server
                        or type(number) is not int or number < 0 or number in seasons):
                    return NextResolution('needs_selection', detail='season_order')
                seasons[number] = identifier(row.get('Id'))
        if seasons.get(season) != self.season or len(set(seasons.values())) != len(seasons):
            raise PanError('PAN_FILE_CHANGED')
        following = sorted((s for s in seasons if s and (s - season) * direction > 0), reverse=direction < 0)
        if not following:
            return NextResolution('confirmed_end')
        parent = seasons[following[0]]
        self._page(parent, 1)
        position = 0 if direction > 0 else self.totals[parent] - 1
        target = self._at(parent, position)
        if not target or _episode_key(target)[0] != following[0]:
            return NextResolution('needs_selection', detail='episode_gap')
        return self._unique(parent, target, self._at(parent, position - 1), self._at(parent, position + 1))

    def _unique(self, parent, target, before, after):
        # Different start numbers can still cover the very same episode.
        season, number = _episode_key(target)
        if ((before and _episode_key(before)[0] == season and episode_end(before) >= number)
                or (after and _episode_key(after)[0] == season and episode_end(target) >= after['IndexNumber'])):
            return NextResolution('needs_selection', detail='duplicate_episode')
        self._validate(target, parent)
        if target.get('Id') == self.item:
            raise PanError('PAN_FILE_CHANGED')
        return target, parent

    def neighbour(self, direction):
        if self.split:
            return NextResolution('needs_selection', detail='multi_part')
        rows = self._forward_slice() if direction > 0 else None
        if rows:
            current, target = rows[:2]
        else:
            position = self._locate()
            current = self._at(self.season, position)
            target = self._at(self.season, position + direction)
        self._validate(current, self.season)
        if split_episode(current, self.media) and not self.part:
            return NextResolution('needs_selection', detail='multi_part')
        if self.end is not None and episode_end(current) != self.end:
            return NextResolution('needs_selection', detail='episode_gap')
        if target is None:
            return self._boundary(direction)
        if _episode_key(target) == self.key:
            return NextResolution('needs_selection', detail='duplicate_episode')
        left, right = (current, target) if direction > 0 else (target, current)
        if not _consecutive(left, right):
            if self.totals[self.season] > SEASON_LOOKUP_PAGE_SIZE * len(self.pages):
                raise _PageLimit
            return NextResolution('needs_selection', detail='episode_gap')
        if rows:
            outer = rows[2] if len(rows) > 2 else None
        else:
            outer = self._at(self.season, position + 2 * direction)
        before, after = (current, outer) if direction > 0 else (outer, current)
        return self._unique(self.season, target, before, after)


def _check_http_origin_preapproved(root: Path, source_id: str, generation: str, server_base: str, media: dict, token: str) -> str | None:
    """Read-only check for Http auto-next prefetch: never probes network or pops hidden auth dialogs."""
    from urllib.parse import unquote
    from bobbi_core.library_contract import LibraryError
    from bobbi_core.source_endpoint import media_endpoint
    from .source_media_http import _origin_key

    if media.get('IsInfiniteStream') or media.get('RequiresOpening') or media.get('LiveStreamId'):
        return 'unsupported_protocol'
    vtype = media.get('VideoType', 'VideoFile')
    if vtype is not None and vtype != 'VideoFile':
        return 'unsupported_protocol'
    container = str(media.get('Container') or '').strip().lower()
    if container in ('dash', 'mpd', 'ism', 'bluray', 'bdmv', 'dvd', 'video_ts', 'strm'):
        return 'unsupported_protocol'
    raw_url = media.get('Path')
    if not isinstance(raw_url, str) or not raw_url.strip():
        return 'unsupported_protocol'
    if token and token in unquote(raw_url):
        return 'unsupported_protocol'
    raw_path_lower = unquote(urlsplit(raw_url).path).lower()
    if (raw_path_lower.endswith(('.m3u', '.mpd', '.ism', '.pls', '.strm', '.bdmv', '.ifo'))
            or '/bdmv/' in raw_path_lower or '/video_ts/' in raw_path_lower):
        return 'unsupported_protocol'
    try:
        media_endpoint(raw_url, public_only=_origin_key(raw_url) != _origin_key(server_base))
    except (LibraryError, ValueError):
        return 'unsupported_protocol'
    return None


def _episode_detail(client, target, parent, series, server_id):
    """Don't turn a moved item, missing file or a partial version list into a single cut."""
    entry = identifier(target['Id'])
    detail = client._item(entry)
    if (detail.get('Id') != entry or detail.get('ServerId', server_id) != server_id
            or _episode_key(detail) != _episode_key(target)
            or episode_end(detail) != episode_end(target)
            or detail.get('SeasonId') != parent or series and detail.get('SeriesId') != series):
        raise PanError('PAN_FILE_CHANGED')
    if detail.get('LocationType') in ('Virtual', 'Offline') or detail.get('IsMissing') or detail.get('IsVirtualUnaired'):
        raise PanError('PAN_MEDIA_UNSUPPORTED')
    versions = detail.get('MediaSources')
    if not versions:
        return detail
    count = detail.get('MediaSourceCount', len(versions))
    if (type(versions) is not list or len(versions) > 256 or not all(type(v) is dict for v in versions)
            or type(count) is not int or count != len(versions)
            or len({identifier(v.get('Id')) for v in versions}) != len(versions)):
        raise PanError('PAN_REPLY_INVALID')
    return detail


def _resolve_version(detail, selection, origin, expected, manual, pick_version, spec):
    versions = detail.get('MediaSources')
    if not versions:
        return NextResolution('error', detail='no_media_sources')
    if origin['provider'] == 'plex':
        versions = first_parts(detail)
        if not versions:
            return NextResolution('needs_selection', selection=selection, detail='multi_part')
    if expected:
        items = edition_items(detail) if origin['provider'] == 'emby' else {}
        for version in versions:
            meta = dict(origin, item_id=items.get(version['Id'], origin['item_id']), media_source_id=version['Id'])
            if next_selection_identity({'_owned_source': meta}) == expected:
                return version
        return NextResolution('needs_selection', selection=selection, detail='version_changed')
    if len(versions) == 1:
        return versions[0]
    from .emby_dynamic import version_labels
    allowed = protocol(origin['provider']).protocols
    choices = [v for v in versions if v.get('Protocol', 'File') in allowed]
    if not choices:
        return NextResolution('needs_selection', selection=selection, detail='unsupported_protocol')
    if pick_version is None:
        height, codec = spec.get('height', 0), spec.get('codec', '')
        def score(version):
            h, c = video_profile(version)
            return (bool(height and h == height), bool(codec and c == codec),
                    -abs(h - height) if height else h)
        return max(choices, key=score)
    pick = pick_version(version_labels(choices))
    if type(pick) is not int or not 0 <= pick < len(choices):
        return NextResolution('cancelled')
    return choices[pick]


def checked_episode_version(client, detail, media, origin, *, refresh=False):
    """Re-read the selected edition's own item, including its user state."""
    entry = detail['Id']
    items = edition_items(detail) if origin['provider'] == 'emby' else {}
    if origin['provider'] == 'emby' and media.get('ItemId') not in (None, entry) and not items:
        raise PanError('PAN_FILE_CHANGED')
    selected = items.get(media['Id'], entry)
    if selected == entry and not refresh:
        return detail
    with client.session.budget(8):
        client._identity(user_scoped_read=True)
        current = _episode_detail(client, dict(detail, Id=selected), detail['SeasonId'],
                                  detail.get('SeriesId'), origin['server_id'])
    # On Emby only this field is relative to the requested item: the same
    # alternate becomes the default when reading its own authenticated detail.
    if selected != entry and media.get('Type') == 'Grouping':
        media = dict(media, Type='Default')
    if media not in (current.get('MediaSources') or ()) or items and edition_items(current) != items:
        raise PanError('PAN_FILE_CHANGED')
    return current


def _part_step(client, spec, meta, direction):
    """Rebuild the selected part list from this user's live server on every step."""
    index, count = spec['part_number'], spec['part_count']
    if (type(index) is not int or type(count) is not int or not 1 <= index <= count <= 256
            or spec['split_source'] != meta['media_source_id']):
        raise PanError('PAN_FILE_CHANGED')
    root = client._item(identifier(spec['part_root']))
    target = index + direction
    if not 1 <= target <= count:
        return NextResolution('confirmed_end') if spec.get('movie_parts') else None
    if meta['provider'] == 'plex':
        group = [m for m in root['MediaSources'] if m.get('EditionId') == spec.get('part_edition')]
        if (len(group) != count or root['Id'] != meta['item_id'] or
                group[index - 1]['Id'] != meta['media_source_id'] or
                [m.get('PartIndex') for m in group] != list(range(1, count + 1))):
            raise PanError('PAN_FILE_CHANGED')
        detail, media = root, group[target-1]
    else:
        if root.get('PartCount') != count or not hasattr(client, 'additional_parts'):
            return NextResolution('needs_selection', detail='multi_part')
        items = client.additional_parts(root)
        if items[index-1] != meta['item_id']:
            raise PanError('PAN_FILE_CHANGED')
        detail = root if target == 1 else client._item(items[target-1])
        if detail.get('ServerId', meta['server_id']) != meta['server_id'] or detail['Id'] != items[target-1]:
            raise PanError('PAN_FILE_CHANGED')
        choices = detail.get('MediaSources')
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return NextResolution('needs_selection', detail='multi_version')
        media = choices[0]
    next_spec = dict(spec, split_source=identifier(media.get('Id')), part_number=target)
    if spec.get('movie_parts'):
        next_spec['episode'] = target
    return detail, media, next_spec


def resolve_next_episode_result(
    current: dict,
    spec: dict,
    cancelled,
    *,
    open_session: bool = True,
    host_call=None,
    request_id: str | None = None,
    manual_step: int | None = None,
    pick_version=None,
) -> NextResolution:
    """Resolve a server neighbour. Only an explicit final request may ask about cuts."""
    from uuid import uuid4
    from . import runtime as host_runtime
    from .source_streams import local_media_url

    if cancelled():
        return NextResolution('cancelled')
    meta = current.get('_owned_source') or {}
    root_str = spec.get('profile_root')
    source_id, generation = meta.get('source_id'), meta.get('source_generation')
    item_id = meta.get('item_id') or spec.get('item_id')
    manual = manual_step is not None and open_session
    if (not root_str or not source_id or not generation or not spec.get('season_id')
            or type(spec.get('season')) is not int or spec['season'] < 0
            or type(spec.get('episode')) is not int or spec['episode'] < 1
            or open_session and (not item_id or not meta.get('media_source_id') or not current.get('_account'))
            or spec.get('item_id', item_id) != item_id):
        return NextResolution('error', detail='invalid_spec')

    selection = None
    opened = {}
    try:
        root_path = Path(root_str)
        client, saved = _load_emby_client(root_path, source_id, generation)
        provider = saved.get('provider', 'emby')
        scope = emby_source_scope(provider=provider, source_id=source_id, generation=generation,
                                  server_id=saved['server_id'], user_id=saved['user_id'])
        if (current.get('_account', scope) != scope
                or any(meta.get(k) != scope[k] for k in ('provider', 'server_id', 'user_id'))):
            return NextResolution('cancelled', detail='PAN_ACCOUNT_CHANGED')
        # Socket reads can probe dozens of times per response. Only the
        # request boundaries below need the full registry/profile check.
        client.session.cancelled = getattr(cancelled, 'interrupted', cancelled)
        with client.session.budget(8):
            client._identity(user_scoped_read=True)
            part = None
            if spec.get('part_root'):
                part = _part_step(client, spec, meta, manual_step or 1)
                if isinstance(part, NextResolution):
                    return part
            if part:
                detail, media, next_spec = part
                selection = dict(mode='tv', _emby_season_ref=episode_group(source_id, spec),
                                 tv_data=dict(season=next_spec['season'], episode=next_spec['episode']))
            else:
                # AdditionalParts have their own item IDs. The episode directory
                # names the first part when moving beyond this episode's final part.
                order_meta = dict(meta, item_id=spec['part_root']) if spec.get('part_root') else meta
                order = _EpisodeOrder(client, spec, order_meta, cancelled)
                found = order.neighbour(manual_step or 1)
                if cancelled():
                    return NextResolution('cancelled')
                if isinstance(found, NextResolution):
                    return found
                target, parent = found
                selection = dict(mode='tv', _emby_season_ref=episode_group(source_id, spec),
                                 tv_data=dict(season=target['ParentIndexNumber'], episode=target['IndexNumber']))
                detail = _episode_detail(client, target, parent, order.series, order.server)
        origin = dict(provider=provider, server_id=saved['server_id'], user_id=saved['user_id'],
                      source_id=source_id, source_generation=generation, item_id=detail['Id'])
        expected = current.get('_continuation_owned_identity')
        if cancelled():
            return NextResolution('cancelled')
        if part:
            if expected and expected != next_selection_identity(
                    {'_owned_source': dict(origin, media_source_id=media['Id'])}):
                return NextResolution('needs_selection', selection=selection, detail='version_changed')
        else:
            media = _resolve_version(detail, selection, origin, expected, manual, pick_version if manual else None, spec)
        if isinstance(media, NextResolution):
            return media
        if cancelled():
            return NextResolution('cancelled')
        mid = media['Id']
        if media.get('Protocol', 'File') not in protocol(provider).protocols:
            return NextResolution('needs_selection', selection=selection, detail='unsupported_protocol')
        # A person can leave a selector open longer than the request budget.
        # Re-read the item by ID, never by the old list index.
        if not part and open_session and len(detail['MediaSources']) > 1:
            detail = checked_episode_version(client, detail, media, origin, refresh=not expected)
            origin['item_id'] = detail['Id']
        if not part:
            next_spec = episode_spec(root_path, detail, media)
        if not next_spec:
            raise PanError('PAN_FILE_CHANGED')
        if not part and not order.series:
            next_spec.pop('series_id', None)  # Keep the original season-only scope.
        hints = playback_projection(client if open_session else None, detail, mid)
        http = media.get('Protocol') == 'Http'
        if open_session:
            if cancelled():
                return NextResolution('cancelled')
            gateway = host_call if callable(host_call) else host_runtime.bind_call(root_path / 'runtime.json')
            # The Host revalidates account, media and first Range. A preview
            # never opens a stream or an origin-approval dialog.
            opened = gateway('source_stream_open', dict(
                source_id=source_id, generation=generation, request_id=request_id or uuid4().hex,
                selection=dict(kind='emby_http' if http else 'emby_file', server_id=saved['server_id'],
                               user_id=saved['user_id'], item_id=detail['Id'], media_source_id=mid,
                               open_session=True)), timeout=24)
            local_media_url(opened)
        elif http:
            reject = _check_http_origin_preapproved(root_path, source_id, generation, saved['location'],
                                                     media, saved.get('token', ''))
            if reject:
                return NextResolution('needs_selection', selection=selection, detail=reject)
    except _PageLimit:
        return NextResolution('error', detail='page_limit')
    except (PanError, LibraryError) as exc:
        code = exc.code if isinstance(exc, LibraryError) else str(exc)
        if cancelled() or code in ('PAN_OPERATION_CANCELLED', 'PAN_ACCOUNT_CHANGED', 'CATALOG_AUTHORITY_CHANGED'):
            return NextResolution('cancelled', detail=code)
        if code in ('PAN_SERVER_UNAUTHORIZED', 'PAN_SERVER_FORBIDDEN', 'PAN_AUTH_REQUIRED', 'MEDIA_AUTH'):
            return NextResolution('auth', detail=code)
        if code in ('PAN_NETWORK_ERROR', 'PAN_BUDGET_EXHAUSTED', 'PAN_RATE_LIMITED', 'PAN_STORAGE_UNAVAILABLE',
                    'MEDIA_TIMEOUT', 'MEDIA_UNAVAILABLE'):
            return NextResolution('offline', detail=code)
        if code in ('PAN_EMBY_DIRECT_AUTH_REQUIRED', 'PAN_MEDIA_UNSUPPORTED', 'T4_MEDIA_ORIGIN',
                    'MEDIA_TYPE_UNSUPPORTED', 'MEDIA_NOT_FINITE'):
            return NextResolution('needs_selection', selection=selection, detail=code)
        return NextResolution('error', detail=code)
    except (KeyError, ValueError, OSError, TypeError):
        return NextResolution('cancelled') if cancelled() else NextResolution('error', detail='invalid_reply')

    owned_source = dict(origin, **initial_progress(detail), media_source_id=mid,
                        play_session_id=opened.get('play_session_id', ''))
    ticks = media.get('RunTimeTicks') or (detail.get('RunTimeTicks') if len(detail['MediaSources']) == 1 else 0)
    duration = (ticks // TICKS_PER_SECOND) if type(ticks) is int and ticks > 0 else 0
    resume = 0
    if open_session:
        owned_source.update(identity_mode=opened.get('identity_mode', ''),
                            content_fingerprint=opened.get('content_fingerprint', ''))
        from .server_progress import resume_seconds
        resume = resume_seconds(detail, media, owned_source)
        if manual and expected:
            try:
                resume = emby_version_resume.load(root_path, owned_source, duration_ticks=ticks, fallback=resume)
            except LibraryError:
                pass
    if cancelled():
        return NextResolution('cancelled')
    title = str(detail.get('Name') or 'Episode %d' % next_spec['episode'])[:512]
    return NextResolution('candidate', candidate=dict(
        selection, _account=scope, _owned_source=owned_source, _owned_next=next_spec, _osd=hints,
        prepared_version_key=None, _next_cloud_verified=False, _next_recheck=not open_session,
        url=opened.get('url', ''), mime=opened.get('mime', ''), title=title, source_title=title,
        file_evidence='AUTO_VERIFIED_FILE', _bobbi_start_over=not resume, _resume_offset_seconds=resume,
        video_info=dict({} if spec.get('movie_parts') else selection['tv_data'], title=title,
                        mediatype='movie' if spec.get('movie_parts') else 'episode',
                        tvshowtitle=str(detail.get('SeriesName') or '')[:512],
                        plot=str(detail.get('Overview') or '')[:4096],
                        **({'duration': duration} if duration > 0 else {}))))


def resolve_next_episode_data(current: dict, spec: dict, cancelled, *, host_call=None, request_id: str | None = None) -> dict | None:
    """Compatibility projection for callers that only consume a confirmed candidate."""
    res = resolve_next_episode_result(
        current, spec, cancelled, open_session=True, host_call=host_call, request_id=request_id
    )
    return res.candidate if res.outcome == 'candidate' else None
