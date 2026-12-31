"""Reserve and deliver one selected file through stock Kodi.

An active StandardSession owns normal requests. Before the resident player
has bound its observer, the startup host holds a revocable reservation.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re
import time
from uuid import uuid4

from bobbi_core.next_episode_summary import NextResolution
from bobbi_core.server_ref import PROVIDERS, identifier
from bobbi_core.playback_request import SelectionChanged
from .kodi import make_item
from .playback import Handoff, check_media, selected_identity
from .playback_client import capture_transport


def next_selection_locator(candidate: dict) -> str:
    meta = candidate.get('_owned_source') if isinstance(candidate, dict) else None
    if isinstance(candidate, dict) and candidate.get('_folder_series'):
        from bobbi_core.typed_ref import digest
        ref = (candidate.get('_file_history') or {}).get('file_ref')
        key = digest(ref) if ref else (meta or {}).get('content_fingerprint')
        if not key:
            raise ValueError('OWNED_NEXT_LOCATOR_MISSING')
        return 'folder-next://' + key
    if isinstance(meta, dict) and meta.get('source_id') and meta.get('item_id'):
        provider = str(meta.get('provider') or 'owned')
        mid = str(meta.get('media_source_id') or '')
        base = f"{provider}-next://{meta['source_id']}/{meta['item_id']}"
        return f"{base}/{mid}" if mid else base
    raw_url = str((candidate or {}).get('url') or '').partition('|')[0]
    if not raw_url:
        raise ValueError('OWNED_NEXT_LOCATOR_MISSING')
    return raw_url


def next_selection_identity(candidate: dict) -> str:
    return 'transport:' + selected_identity(next_selection_locator(candidate))


def episode_group(source_id, spec):
    """A known show can span seasons. A season alone never joins two shows."""
    group = 'series:' + spec['series_id'] if spec.get('series_id') else spec['season_id']
    return hashlib.sha256(f'{source_id}:{group}'.encode()).hexdigest()[:16]


def episode_end(row):
    """A merged file covers every episode through IndexNumberEnd, inclusive."""
    number, end = row.get('IndexNumber'), row.get('IndexNumberEnd')
    if end is None:
        end = number
    if type(number) is not int or type(end) is not int or not 1 <= number <= end:
        raise ValueError('INVALID_EPISODE_SPAN')
    return end


def split_episode(row, media_id=None):
    """Jellyfin can flag the item, Plex the selected original Part."""
    return row.get('PartCount', 1) != 1 or any(
        v.get('PartCount', 1) != 1 and (media_id is None or v.get('Id') == media_id)
        for v in row.get('MediaSources') or ())


def edition_items(row):
    """Only a complete one-to-one Emby version group can establish an alternate item ID."""
    versions = row.get('MediaSources')
    if (not isinstance(versions, list) or not 2 <= len(versions) <= 256
            or row.get('MediaSourceCount', len(versions)) != len(versions)):
        return {}
    try:
        items = {identifier(v['Id']): identifier(v['ItemId']) for v in versions}
    except (ValueError, KeyError, TypeError):
        return {}
    if (row.get('Id') not in items.values() or len(items) != len(versions)
            or len(set(items.values())) != len(versions)):
        return {}
    return items


def edition_group(items):
    return selected_identity(repr(sorted(items.items())))


def video_profile(media):
    tracks = media.get('MediaStreams')
    video = next((t for t in tracks if isinstance(t, dict) and t.get('Type') == 'Video'), {}) if isinstance(tracks, list) else {}
    height = video.get('Height')
    codec = video.get('Codec')
    return (height if type(height) is int and 0 < height <= 32768 else 0,
            codec.lower() if isinstance(codec, str) and re.fullmatch('[a-zA-Z0-9_.-]{1,32}', codec) else '')


def first_parts(detail):
    # Plex exposes all parts under one edition. Only part 1 is a version choice.
    return [m for m in detail.get('MediaSources') or () if m.get('PartIndex', 1) == 1]


def resume_part(detail, selected):
    if 'EditionId' in selected:
        ticks = (detail.get('UserData') or {}).get('PlaybackPositionTicks')
        if type(ticks) is int and ticks > 0:
            for media in detail['MediaSources']:
                offset = media.get('PartOffsetTicks')
                if (media.get('EditionId') == selected['EditionId'] and type(offset) is int
                        and offset <= ticks < offset + media.get('RunTimeTicks', 0)):
                    return media
    return selected


def episode_spec(root, detail, media):
    """Keep only the show, season and selected file's span from the authenticated detail."""
    count = media.get('PartCount', detail.get('PartCount', 1))
    index = media.get('PartIndex', 1)
    if type(count) is not int or type(index) is not int or not 1 <= index <= count <= 256:
        raise ValueError('INVALID_PART')
    part = {}
    if count > 1:
        part = dict(part_root=identifier(detail.get('Id')), part_count=count, part_number=index,
                    split_source=identifier(media.get('Id')))
        if media.get('EditionId'):
            part['part_edition'] = identifier(media['EditionId'])
        if detail.get('Type') == 'Movie':
            return dict(resolver='emby_same_season', profile_root=str(root), movie_parts=True,
                        season_id=part['part_root'], season=1, episode=index, **part)
    season = detail.get('ParentIndexNumber')
    if detail.get('Type') != 'Episode' or type(season) is not int or season < 0:
        return None
    try:
        end = episode_end(detail)
        spec = dict(resolver='emby_same_season', profile_root=str(root),
                    season_id=identifier(detail.get('SeasonId')), season=season, episode=detail['IndexNumber'])
        if detail.get('SeriesId'):
            spec['series_id'] = identifier(detail['SeriesId'])
        if 'series_id' in spec or end != spec['episode']:
            spec['episode_end'] = end
        height, codec = video_profile(media)
        if height or codec:
            spec.update(height=height, codec=codec)
        spec.update(part)
        if items := edition_items(detail):
            spec['edition_group'] = edition_group(items)
        return spec
    except ValueError:
        return None


def resolve_owned_next_result(current, spec, cancelled, *, open_session=True,
                              host_call=None, request_id=None, pick_version=None) -> NextResolution:
    if cancelled():
        return NextResolution('cancelled')
    if not isinstance(spec, dict) or spec.get('resolver') != 'emby_same_season':
        return NextResolution('error', detail='unknown_resolver')
    direction = current.get('_continuation_direction')
    if '_continuation_direction' in current and (type(direction) is not int or direction not in (-1, 1)):
        return NextResolution('error', detail='invalid_direction')
    # The resident can receive a next-episode request in a different invoker
    # from the one that built the directory. No import-time registration.
    from .emby_session import resolve_next_episode_result
    return resolve_next_episode_result(current, spec, cancelled, open_session=open_session,
        host_call=host_call, request_id=request_id, manual_step=direction, pick_version=pick_version)


def library_source_scope(source_id: str, generation: str) -> dict:
    """Account-equivalent scope bound to a Registry source and its exact generation."""
    if (
        not isinstance(source_id, str)
        or not re.fullmatch(r'[0-9a-f]{32}', source_id)
        or not isinstance(generation, str)
        or not re.fullmatch(r'[0-9a-f]{64}', generation)
    ):
        raise ValueError('OWNED_SOURCE_SCOPE_INVALID')
    return {
        'kind': 'library_source',
        'source_id': source_id,
        'generation': generation,
    }


def emby_source_scope(
    *,
    source_id: str,
    generation: str,
    server_id: str,
    user_id: str,
    provider: str = 'emby',
) -> dict:
    """Keep the original wire kind while binding the actual server and user."""
    if (
        provider not in PROVIDERS
        or not isinstance(source_id, str)
        or not re.fullmatch(r'[0-9a-f]{32}', source_id)
        or not isinstance(generation, str)
        or not re.fullmatch(r'[0-9a-f]{64}', generation)
        or not isinstance(server_id, str)
        or not server_id
        or not isinstance(user_id, str)
        or not user_id
    ):
        raise ValueError('OWNED_EMBY_SCOPE_INVALID')
    return {
        'kind': 'emby_source',
        'provider': provider,
        'server_id': server_id,
        'user_id': user_id,
        'source_id': source_id,
        'generation': generation,
    }


def validate_owned_source_meta(meta: dict | None) -> dict:
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError('OWNED_SOURCE_META_INVALID')
    allowed = {
        'provider',
        'server_id',
        'user_id',
        'source_id',
        'source_generation',
        'item_id',
        'media_source_id',
        'play_session_id',
        'identity_mode',
        'content_fingerprint',
        'initial_ticks',
        'initial_played',
        'handoff_monotonic',
    }
    if set(meta) - allowed:
        raise ValueError('OWNED_SOURCE_META_INVALID')
    cleaned = {}
    for k, v in meta.items():
        if v is None:
            continue
        if not isinstance(v, str) or len(v) > 256 or any(ord(c) < 32 for c in v):
            raise ValueError('OWNED_SOURCE_META_INVALID')
        cleaned[k] = v
    return cleaned


class OwnedPlaybackReservation:
    """Single user-intent playback reservation owned by Host."""

    def __init__(self, *, binding, host_call, adapter, request_id, account_scope):
        if adapter not in ('standard', 'starting'):
            raise RuntimeError('PLAYBACK_ADAPTER_UNAVAILABLE')
        self.binding = binding
        self.host_call = host_call
        self.adapter = adapter
        self.request_id = request_id
        self.account_scope = deepcopy(account_scope)
        self.submitted = False
        self.cancelled = False

    def _request(self, operation, **fields):
        body = dict(request_id=self.request_id, **fields)
        if self.adapter == 'standard':
            return self.host_call('standard_playback', dict(body, operation=operation))
        action = {'select': 'reserve', 'register': 'track'}.get(operation, operation)
        return self.host_call('owned_playback_' + action, body)

    def is_current(self):
        if self.cancelled or self.binding is not None and not self.binding.is_current():
            return False
        try:
            reply = self._request('current')
            return isinstance(reply, dict) and reply.get('current') is True
        except (SelectionChanged, OSError, ValueError, RuntimeError):
            return False

    def require_current(self) -> None:
        if not self.is_current():
            raise SelectionChanged('PLAYBACK_SELECTION_SUPERSEDED')

    def build_data(
        self,
        url: str,
        *,
        title: str,
        source_meta: dict | None = None,
        info: dict | None = None,
        art: dict | None = None,
        mime: str | None = None,
        resume_offset: float | int = 0,
        start_over: bool = False,
        subtitles: list[str] | None = None,
        next_candidate: dict | None = None,
        osd: dict | None = None,
    ) -> dict:
        check_media({'url': url})
        if self.account_scope.get('kind') in ('emby_source', 'library_source'):
            from .source_streams import check_stream_url
            check_stream_url(url)
        meta = validate_owned_source_meta(source_meta)
        # A callback cannot attach another account's metadata to this file.
        if self.account_scope.get('kind') == 'emby_source':
            if (any(key in meta and meta[key] != self.account_scope[key]
                    for key in ('provider', 'source_id', 'server_id', 'user_id'))
                    or 'source_generation' in meta and meta['source_generation'] != self.account_scope['generation']):
                raise SelectionChanged('PLAYBACK_SELECTION_SUPERSEDED')
        if meta.get('provider') in PROVIDERS and 'handoff_monotonic' not in meta:
            meta['handoff_monotonic'] = f'{time.monotonic():.3f}'
        info_dict = dict(info or {})
        art_dict = dict(art or {})
        data: dict = {
            'request_id': self.request_id,
            '_ui_reserved_request': self.request_id,
            '_account': deepcopy(self.account_scope),
            'url': url,
            'title': title,
            'source_title': title,
            'selection_policy': 'exact',
            'direct_playback_handoff': True,
            'file_evidence': 'AUTO_VERIFIED_FILE' if next_candidate else 'USER_CONFIRMED_FILE',
            '_owned_source': meta,
        }
        if info_dict:
            data['video_info'] = deepcopy(info_dict)
            if isinstance(info_dict.get('season'), int) or isinstance(info_dict.get('episode'), int):
                data['tv_data'] = {
                    k: info_dict[k]
                    for k in ('season', 'episode')
                    if isinstance(info_dict.get(k), int) and info_dict[k] >= 0
                }
        for key in ('poster', 'fanart', 'thumb'):
            if isinstance(art_dict.get(key), str) and art_dict[key]:
                data[key] = art_dict[key]
        if isinstance(mime, str) and mime:
            data['mime'] = mime
        if subtitles:
            data['subtitles_path'] = list(subtitles[:4])
        if osd and self.adapter == 'standard':
            data['_osd'] = deepcopy(osd)
        if next_candidate is not None:
            data['_owned_next'] = deepcopy(next_candidate)
            if (
                next_candidate.get('resolver') == 'emby_same_season'
                and isinstance(next_candidate.get('season_id'), str)
            ):
                data['mode'] = 'tv'
                if next_candidate.get('movie_parts'):
                    data['tv_data'] = dict(season=1, episode=next_candidate['part_number'])
                data['_emby_season_ref'] = episode_group(meta.get('source_id', ''), next_candidate)
        if start_over or not resume_offset or resume_offset <= 0:
            if start_over or meta.get('provider') != 'strm':
                data['_bobbi_start_over'] = True
                data['_resume_offset_seconds'] = 0
        else:
            if type(resume_offset) not in (int, float) or not (0 < resume_offset <= 864000):
                raise ValueError('OWNED_RESUME_OFFSET_INVALID')
            data['_resume_offset_seconds'] = float(resume_offset)
        return data

    def submit(
        self,
        handle: int,
        url: str,
        *,
        title: str,
        source_meta: dict | None = None,
        info: dict | None = None,
        art: dict | None = None,
        mime: str | None = None,
        resume_offset: float | int = 0,
        start_over: bool = False,
        subtitles: list[str] | None = None,
        next_candidate: dict | None = None,
        osd: dict | None = None,
        directory_relative: str | None = None,
        directory_kind: str | None = None,
        ready=None,
        resolve_fn=None,
        play_fn=None,
        item_factory=make_item,
    ) -> dict:
        if self.cancelled or self.submitted:
            raise SelectionChanged('PLAYBACK_RESERVATION_CLOSED')
        if self.binding is not None:
            self.binding.require_current()
        if ready is not None and not ready():
            self.cancel()
            raise SelectionChanged('PLAYBACK_NOT_READY')

        if directory_kind:
            # A registered VFS path goes to Kodi. The owner sees the account,
            # path without credentials, and a digest of the file observation.
            from bobbi_core.library_contract import public_vfs_path
            from bobbi_core.typed_ref import KINDS, LibraryFile
            check_media({'url': url})
            data = dict(request_id=self.request_id, _account=deepcopy(self.account_scope),
                        url=public_vfs_path(url), _mounted_path=True, selection_policy='exact',
                        title=title, source_title=title, file_evidence='USER_CONFIRMED_FILE',
                        _owned_source=validate_owned_source_meta(source_meta), _directory_kind=directory_kind)
            if (directory_kind not in KINDS or not directory_relative or not LibraryFile.for_playback(data)
                    or data['_owned_source'].get('provider') != 'vfs'):
                raise SelectionChanged('PLAYBACK_SELECTION_SUPERSEDED')
            if start_over:
                data['_bobbi_start_over'] = True
        else:
            data = self.build_data(
                url,
                title=title,
                source_meta=source_meta,
                info=info,
                art=art,
                mime=mime,
                resume_offset=resume_offset,
                start_over=start_over,
                subtitles=subtitles,
                next_candidate=next_candidate,
                osd=osd,
            )
        if directory_relative:
            from bobbi_core.typed_ref import relative
            data['_directory_relative'] = relative(directory_relative)
        raw_url = url.partition('|')[0]
        handoff_id = selected_identity(f'{self.request_id}\n{raw_url}')

        if self.adapter == 'standard':
            if data.get('_osd'):
                from .runtime import encode_message, MAX_MESSAGE_BYTES
                # Bound optional display metadata, never trim the selected file.
                body = dict(operation='register', request_id=self.request_id, data=data)
                message = dict(action='standard_playback', body=body)
                if len(encode_message(message)) > MAX_MESSAGE_BYTES:
                    data['_osd'].pop('chapters', None)
                    if len(encode_message(message)) > MAX_MESSAGE_BYTES:
                        data.pop('_osd')
            reg = self._request('register', data=data)
            if not isinstance(reg, dict) or reg.get('accepted') is not True:
                raise SelectionChanged('STANDARD_REGISTRATION_REJECTED')
            from .kodi import apply_registration
            apply_registration(data, reg)
        else:
            tracked = self._request('register', account=deepcopy(self.account_scope), data=deepcopy(data))
            if not isinstance(tracked, dict) or tracked.get('tracked') is not True:
                raise SelectionChanged('OWNED_SELECTION_SUPERSEDED')

        if directory_kind:
            data = dict(data, url=url)
        if handle >= 0 and resolve_fn is None:
            import xbmcplugin
            resolve_fn = xbmcplugin.setResolvedUrl
        elif handle < 0 and play_fn is None:
            import xbmc
            play_fn = xbmc.Player().play

        def check_ready():
            return (ready is None or ready()) and self.is_current()

        handoff = Handoff(handoff_id, handle, resolve_fn, play_fn, item_factory, check_ready)
        outcome = handoff.submit(handoff_id, data)
        if not outcome.get('opened'):
            self.cancel()
            raise SelectionChanged('HANDOFF_CANCELLED')
        self.submitted = True
        return {
            'opened': True,
            'request_id': self.request_id,
            'adapter': self.adapter,
            'evidence': outcome.get('evidence', 'handoff'),
        }

    def cancel(self) -> None:
        if self.submitted or self.cancelled:
            return
        self.cancelled = True
        try:
            self._request('cancel')
        except (OSError, ValueError, RuntimeError):
            pass

    def __enter__(self) -> OwnedPlaybackReservation:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not self.submitted:
            self.cancel()
        return False


def reserve_playback(
    selection_locator: str,
    account_scope: dict,
    *,
    binding=None,
    transport=None,
    request_id: str | None = None,
    allow_starting: bool = False,
) -> OwnedPlaybackReservation:
    """Reserve with the resident before any remote resolution or version dialog."""
    if not isinstance(selection_locator, str) or not selection_locator:
        raise ValueError('OWNED_SELECTION_LOCATOR_REQUIRED')
    req_id = request_id or uuid4().hex
    if not isinstance(req_id, str) or not re.fullmatch(r'[0-9a-f]{32}', req_id):
        raise ValueError('OWNED_REQUEST_ID_INVALID')
    bound_profile, _, host_call = transport if transport is not None else capture_transport(binding=binding)
    status = host_call('status', {}, timeout=1.5)
    adapter = status.get('playback_adapter') if isinstance(status, dict) else None
    if adapter == 'starting' and not allow_starting:
        raise RuntimeError('PLAYBACK_ADAPTER_UNAVAILABLE')
    reservation = OwnedPlaybackReservation(binding=bound_profile, host_call=host_call, adapter=adapter,
                                             request_id=req_id, account_scope=account_scope)
    try:
        reply = reservation._request('select', account=deepcopy(account_scope))
        if (not isinstance(reply, dict) or reply.get('request_id') != req_id
                or adapter == 'starting' and reply.get('reserved') is not True):
            raise SelectionChanged('OWNED_SELECTION_SUPERSEDED')
    except (ValueError, OSError, RuntimeError):
        # Selection may have reached the owner before its reply was lost.
        # Cancel only this request. Do not retry the selection or stop Kodi.
        reservation.cancel()
        raise
    return reservation
