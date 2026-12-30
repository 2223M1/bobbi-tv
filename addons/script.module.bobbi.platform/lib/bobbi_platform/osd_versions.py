"""Resolve another cut on demand. Until the Kodi owner commits, the old cut keeps playing."""
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4
import time

from bobbi_core.server_ref import identifier, PROVIDERS
from .osd_media import server_projection


def _source(data):
    account, meta = data.get('_account'), data.get('_owned_source')
    if not isinstance(account, dict) or not isinstance(meta, dict):
        return None
    if (account.get('kind') != 'emby_source' or account.get('provider') not in PROVIDERS
            or any(not account.get(k) or account[k] != meta.get(k)
                   for k in ('source_id', 'provider', 'user_id', 'server_id'))
            or not account.get('generation') or account['generation'] != meta.get('source_generation')):
        return None
    try:
        identifier(meta.get('item_id'))
        identifier(meta.get('media_source_id'))
    except ValueError:
        return None
    return meta


def version_count(data):
    hints = data.get('_osd')
    count = hints.get('versions') if isinstance(hints, dict) else None
    return count if type(count) is int and 1 < count <= 256 and _source(data) else 0


@dataclass
class _GatewayRequest:
    """A provisional stream, not a new playback selection."""
    request_id: str
    host_call: object
    require_current: object


def prepare_version(host, data, seconds, dialog, require_current):
    """Worker only. Return a fresh candidate, or None on Back, without retiring the owner."""
    from .emby_dynamic import _fmt_clock, _t, version_labels
    from .emby_session import _load_emby_client, checked_episode_version
    from .emby_version_resume import load
    from .owned_playback import validate_owned_source_meta
    from .server_online import initial_progress, protocol
    from .source_streams import (open_emby_file_gateway_playback, open_emby_http_gateway_playback,
                                 local_media_url)

    require_current()
    if not version_count(data):
        raise ValueError('OSD_NO_VERSIONS')
    old = _source(data)
    client, saved = _load_emby_client(host.root, old['source_id'], old['source_generation'])
    if any(saved.get(k) != old[k] for k in ('provider', 'server_id', 'user_id')):
        raise ValueError('OSD_SOURCE_CHANGED')
    with client.session.budget(8):
        require_current()
        client._identity()
        require_current()
        detail = client._item(old['item_id'])
    versions = detail.get('MediaSources')
    if (detail.get('Id') != old['item_id'] or not isinstance(versions, list)
            or not 2 <= len(versions) <= 256 or not all(isinstance(v, dict) for v in versions)):
        raise ValueError('OSD_VERSIONS_CHANGED')
    ids = [identifier(v.get('Id')) for v in versions]
    if old['media_source_id'] not in ids or len(ids) != len(set(ids)):
        raise ValueError('OSD_VERSIONS_CHANGED')
    eligible = protocol(old['provider']).protocols
    choices = [i for i, row in enumerate(versions)
               if row.get('Protocol', 'File') in eligible and ids[i] != old['media_source_id']]
    if not choices:
        raise ValueError('OSD_NO_VERSIONS')
    labels = version_labels(versions)
    require_current()
    pick = dialog.select(_t('切换版本', 'Switch version'), [labels[i] for i in choices])
    if type(pick) is not int or not 0 <= pick < len(choices):
        return None
    index = choices[pick]
    media = versions[index]
    require_current()
    if old['provider'] == 'emby' and detail.get('Type') == 'Episode':
        detail = checked_episode_version(client, detail, media, old)
        require_current()

    def call(action, body, timeout=24):
        require_current()
        return host.dispatch(action, body)

    request = _GatewayRequest(uuid4().hex, call, require_current)
    gateway = (open_emby_http_gateway_playback if media.get('Protocol') == 'Http'
               else open_emby_file_gateway_playback)
    candidate = None
    try:
        result = gateway(
            request, dialog, host.root, source_id=old['source_id'], generation=old['source_generation'],
            server_id=old['server_id'], user_id=old['user_id'], item_id=detail['Id'],
            media_source_id=ids[index], require_current=require_current, open_session=True)
        if not result:
            return None
        url = local_media_url(result)
        require_current()
        identity = {key: old[key] for key in ('provider', 'source_id', 'source_generation', 'server_id', 'user_id')}
        meta = validate_owned_source_meta(dict(
            identity, item_id=detail['Id'], media_source_id=ids[index], **initial_progress(detail),
            play_session_id=result.get('play_session_id', ''),
            identity_mode=result.get('identity_mode', ''), content_fingerprint=result.get('content_fingerprint', ''),
            handoff_monotonic=f'{time.monotonic():.3f}'))
        duration = media.get('RunTimeTicks', 0)
        bookmark = load(host.root, meta, duration_ticks=duration)
        # A cut has its own history. Never silently apply the current position
        # to a different edit or resume a weak, replaceable HTTP session.
        offsets = [(_t('从头播放', 'Play from start'), 0)]
        if bookmark > 0:
            offsets.insert(0, (_t('此版本的进度', 'This version’s bookmark') + ' · ' + _fmt_clock(bookmark), bookmark))
        if (type(seconds) in (int, float) and type(duration) is int and 0 < seconds < duration / 10_000_000
                and seconds < 864000 and meta.get('identity_mode') == 'strong_etag'
                and meta.get('content_fingerprint')):
            offsets.append((_t('跳到当前时间', 'Jump to this time') + ' · ' + _fmt_clock(seconds), seconds))
        require_current()
        start = dialog.select(labels[index], [row[0] for row in offsets]) if len(offsets) > 1 else 0
        if type(start) is not int or not 0 <= start < len(offsets):
            return None
        offset = offsets[start][1]
        # Keep title metadata and next-episode identity, never any of the old
        # file's subtitle paths, stream handles, track indices or resume flags.
        keep = ('title', 'source_title', 'tv_data', 'mode', 'poster', 'fanart', 'thumb',
                '_account', '_owned_next', '_emby_season_ref', 'video_info')
        fresh = {k: deepcopy(data[k]) for k in keep if k in data}
        if isinstance(fresh.get('video_info'), dict):
            fresh['video_info'].pop('duration', None)
            if type(duration) is int and 0 < duration < 8_640_000_000_000:
                fresh['video_info']['duration'] = duration // 10_000_000
        fresh.update(request_id=request.request_id, _ui_reserved_request=request.request_id, url=url,
                     _owned_source=meta, mime=result.get('mime', ''), _osd=server_projection(detail, ids[index]),
                     file_evidence='USER_CONFIRMED_FILE', selection_policy='exact', direct_playback_handoff=True,
                     _bobbi_start_over=not offset, _resume_offset_seconds=offset)
        require_current()
        candidate = fresh
        return candidate
    finally:
        if candidate is None and host.source_streams is not None:
            host.source_streams.revoke(request.request_id)
