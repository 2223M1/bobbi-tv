"""Strict plugin entry; one pending Kodi handle, one successful handoff at most."""
import json
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlsplit

from bobbi_core.movie_identity import MAX_BINDING_BYTES as MAX_MOVIE_BINDING_BYTES

from .backend import Backend, BackendError, playback_config
from .stock import OfflineChoice, Selection, media
from .owner import Owner
from .resolver import Resolver, checked_expected_file


def failure_log(error, request_id=''):
    """A closed diagnostic schema; input strings never become log details."""
    reason = error.code if isinstance(error, BackendError) else ''
    if not isinstance(reason, str) or not re.fullmatch(r'TORRENT_[A-Z_]{1,80}', reason):
        reason = 'TORRENT_RESOLVER_FAILED'
    domain = error.domain if reason != 'TORRENT_RESOLVER_FAILED' else None
    detail = {'failure_domain': domain} if domain else {}
    if isinstance(request_id, str) and re.fullmatch('[0-9a-f]{32}', request_id):
        detail['request_id'] = request_id
    diagnostic = error.diagnostic if isinstance(error, BackendError) else {}
    if isinstance(diagnostic, dict):
        stage = diagnostic.get('stage')
        if stage in ('backend', 'download', 'add', 'metadata', 'metadata_schema',
                     'binding', 'selector', 'filename_identity', 'movie_identity',
                     'buffering', 'final_selection'):
            detail['stage'] = stage
        for key, allowed in (('operation', ('echo', 'add', 'upload', 'status', 'preload', 'other')),
                             ('method', ('GET', 'POST')),
                             ('wait_choice', ('continue', 'sources', 'cancel', 'timeout')),
                             ('wait_reason', ('stalled', 'deadline', 'underfed')),
                             ('offline_115', ('not_requested', 'unverified_download', 'manual_file',
                                              'offline_timeout', 'offline_unavailable')),
                             ('substage', ('manual_recheck', 'sole_recheck', 'manual_wait', 'add_reconcile'))):
            value = diagnostic.get(key)
            if isinstance(value, str) and value in allowed:
                detail[key] = value
        for key in ('http_status', 'initial_http_status'):
            value = diagnostic.get(key)
            if type(value) is int and 100 <= value <= 599:
                detail[key] = value
        for key in ('file_count', 'candidate_count', 'metadata_polls'):
            value = diagnostic.get(key)
            if type(value) is int and 0 <= value <= 4096:
                detail[key] = value
        if type(diagnostic.get('binding_present')) is bool:
            detail['binding_present'] = diagnostic['binding_present']
        for key in ('elapsed_ms', 'opening_queue_ms', 'file_choice_ms', 'prompt_ms',
                    'torrent_preloaded', 'torrent_preload_target',
                    'selected_file_bytes', 'selected_opening_bytes', 'selected_opening_target', 'peers', 'download_bps',
                    'media_bps', 'recent_bps'):
            value = diagnostic.get(key)
            if type(value) is int and 0 <= value <= 512*1024**3:
                detail[key] = value
        spans = diagnostic.get('ranges')
        if isinstance(spans, dict):
            detail['ranges'] = {name: {k: v for k, v in row.items()
                if k in ('bytes', 'elapsed_ms', 'first_byte_ms', 'idle_ms', 'delivery_bps', 'resume_offset')
                and type(v) is int and 0 <= v <= 512*1024**3}
                for name, row in spans.items() if name in ('head', 'tail', 'adjacent') and isinstance(row, dict)}
        timings = diagnostic.get('stage_ms')
        if isinstance(timings, dict):
            detail['stage_ms'] = {k: v for k, v in timings.items()
                if k in ('backend', 'download', 'add', 'metadata', 'selector', 'buffering', 'final_selection')
                and type(v) is int and 0 <= v <= 1200000}
    return '[BOBBI-TORRENT] reason=' + reason + ' detail=' + json.dumps(
        detail, sort_keys=True, separators=(',', ':'))


def parse_request(argv):
    if len(argv) < 3 or not isinstance(argv[2], str) or len(argv[2]) > 32768:
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    pairs = parse_qsl(argv[2].lstrip('?'), keep_blank_values=True, max_num_fields=24)
    if len({key for key, _ in pairs}) != len(pairs):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    request = dict(pairs)
    action = urlsplit(argv[0]).path.strip('/')
    if action not in ('play_magnet', 'play_url'):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    fields = {'magnet', 'url', 'title', 'description', 'poster', 'category',
              'season', 'episode', 'release_title', 'selection_policy', 'request_id',
              'episode_binding', 'movie_binding',
              'expected_file', 'ready_context'}
    if (set(request) - fields or request.get('selection_policy') != 'exact'
            or not re.fullmatch('[0-9a-f]{32}', request.get('request_id', ''))):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    locator = 'magnet' if action == 'play_magnet' else 'url'
    if not request.get(locator) or len(request[locator]) > 16384:
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    if action == 'play_magnet' and not request[locator].startswith('magnet:?'):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    if action == 'play_url' and urlsplit(request[locator]).scheme not in ('http', 'https'):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    for key, limit in (('episode_binding', 2048), ('movie_binding', MAX_MOVIE_BINDING_BYTES)):
        if len(request.get(key, '').encode('utf-8')) > limit:
            raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    for key in fields - {'magnet', 'url', 'expected_file', 'episode_binding', 'movie_binding'}:
        if len(request.get(key, '')) > 4096:
            raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    if 'expected_file' in request:
        checked_expected_file(request['expected_file'])
    if 'ready_context' in request:
        try:
            from bobbi_core.prepared_retry import decode_context
            decode_context(request['ready_context'], request['request_id'])
        except (ValueError, RuntimeError, TypeError):
            raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request') from None
    request['action'] = action
    return request


def execute(request, owner, backend, download_session, list_item, resolve_url,
            resolver_factory=Resolver):
    """Injectable workflow; an uncertain Kodi response is never retried."""
    answered = False
    try:
        result = resolver_factory(backend, owner, download_session).resolve(request)
        owner.active()
        item = list_item(label=request.get('title') or result['file']['path'], path=result['url'], offscreen=True)
        mime = {'.mkv':'video/x-matroska', '.mk3d':'video/x-matroska',
                '.webm':'video/webm', '.mp4':'video/mp4', '.m4v':'video/mp4',
                '.mov':'video/quicktime'}.get(Path(result['file']['path']).suffix.lower())
        if mime:
            item.setMimeType(mime)
            item.setContentLookup(False)
        from bobbi_platform.kodi import configure_torrent_input
        configure_torrent_input(item, result['url'], {'info_hash': result['info_hash'], 'file': result['file']})
        item.setProperty('IsPlayable', 'true')
        item.setProperty('no-ext-subs-scan', 'true')
        tag = item.getVideoInfoTag()
        tag.setTitle(request.get('title') or result['file']['path'])
        if request.get('description'):
            tag.setPlot(request['description'])
        if request.get('poster'):
            item.setArt({'poster': request['poster']})
        owner.progress('starting', 100)
        final_url = owner.bind(item, result['info_hash'], result['file'], result['url'],
                               result['resolution'], result.get('file_evidence', 'AUTO_VERIFIED_FILE'))
        owner.selected(result['info_hash'], result['file'], final_url=final_url)
        owner.active()
        answered = True  # Kodi may accept a throwing call; never answer it twice.
        resolve_url(True, item)
        return True
    except Exception as error:
        category = error.category if isinstance(error, BackendError) else 'playback_failed'
        if not answered and category != 'prepared_ready':
            owner.failure(category)
        if not answered:
            answered = True
            resolve_url(False, list_item(offscreen=True))
            if category == 'prepared_ready':
                # No receipt if Kodi's answer throws or has an unknown outcome.
                # main publishes only after both owned IO sessions have closed.
                owner.prepared_ready_answered = True
        raise


def main(argv=None):
    import xbmc
    import xbmcgui
    import xbmcplugin
    import requests
    argv = sys.argv if argv is None else argv
    owner = backend = session = None
    entered = False
    try:
        request = parse_request(argv)
        from bobbi_platform.playback_client import capture_transport
        binding, _, call = capture_transport()
        if binding is None:
            raise BackendError('TORRENT_OWNER_UNAVAILABLE', 'superseded')
        owner = Owner(request['request_id'], protocol=Selection(request, call))
        owner.active()
        def cancelled():
            owner.active()
            return owner.monitor.abortRequested()
        config = playback_config(cancelled=cancelled)
        backend = Backend(config)
        session = requests.Session()
        entered = True
        execute(request, owner, backend, session, xbmcgui.ListItem,
            lambda success, item: xbmcplugin.setResolvedUrl(int(argv[1]), success, item))
    except Exception as error:
        if owner is not None and not entered:
            owner.failure(error.category if isinstance(error, BackendError) else 'playback_failed')
        if not entered:
            try:
                xbmcplugin.setResolvedUrl(int(argv[1]), False, xbmcgui.ListItem(offscreen=True))
            except Exception:
                pass
        level = xbmc.LOGINFO if isinstance(error, BackendError) and error.category == 'prepared_ready' else xbmc.LOGWARNING
        xbmc.log(failure_log(error, owner.request_id if owner is not None else ''), level)
    finally:
        try:
            if backend is not None:
                backend.close()
        finally:
            if session is not None:
                session.close()
        if owner is not None and getattr(owner, 'prepared_ready_answered', False):
            owner.failure('prepared_ready')


def resolve_for_stock(data, call, cancelled, prepared_session=None, *, choose_file=False, offline_115=False,
                      renew_115=None):
    """Resolve in the existing selection window. Only its caller hands a ListItem to Kodi."""
    import requests
    import xbmcgui

    parts = urlsplit(data['url'])
    if parts.scheme != 'plugin' or parts.netloc != 'plugin.video.bobbi.torrent' or parts.fragment or cancelled():
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
    try:
        request = parse_request([data['url'], '-1', '?' + parts.query])
    except (ValueError, KeyError, TypeError):
        raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request', dict(stage='binding')) from None
    if request['request_id'] != data['request_id']:
        raise BackendError('TORRENT_SUPERSEDED', 'superseded')
    if offline_115 and ('expected_file' in request or 'url' in request and 'magnet' in request
                        or prepared_session is None or prepared_session.account != data.get('_account')
                        or data.get('selection_policy') != 'exact' or data.get('is_torrent') is not True):
        raise BackendError('TORRENT_OFFLINE_UNAVAILABLE', 'offline_unavailable')
    selection = Selection(request, call, prepare=True, expected_hash=data.get('info_hash'))
    if selection.reserved['account'] != data['_account'] or cancelled():
        raise BackendError('TORRENT_SUPERSEDED', 'superseded')
    window = xbmcgui.Window(10000)
    window.setProperty('bobbi.portable_selection', request['request_id'])
    if prepared_session and 'ready_context' not in request:
        from bobbi_core.prepared_retry import attach_context
        from urllib.parse import parse_qs
        with_context = urlsplit(attach_context(data['url'], data))
        ready = parse_qs(with_context.query, max_num_fields=25).get('ready_context')
        if ready:
            request['ready_context'] = ready[0]
    owner = Owner(request['request_id'], protocol=selection, window=window, prepared_session=prepared_session)
    owner.cancel_probe = cancelled
    owner.renew_115 = renew_115
    owner.force_picker = choose_file
    if data.pop('_auto_local_fallback', False) is True:
        owner.choose_file = None
    owner.active()
    with requests.Session() as session:
        session.trust_env = False
        return _resolve_selected(request, data, owner, selection, session, offline_115)


def _resolve_selected(request, data, owner, selection, session, offline_115):
    download = None
    if offline_115:
        from .offline_115 import cached_media, magnet_media
        # Only the current picker may opt in, never the plugin URL.
        choice = data.pop('_offline_choice', None)
        if choice is not None and (not isinstance(choice, OfflineChoice)
                or choice.selection_identity != selection.source
                or choice.info_hash != (selection.expected_hash or '')):
            raise BackendError('TORRENT_SOURCE_CHANGED', 'source_identity_mismatch')
        owner.offline_data = {key: data[key] for key in ('request_id', 'selection_policy', 'is_torrent',
            'title', 'source_title', 'mode', 'ids', 'tv_data', 'anime', '_account', 'filename',
            'fileIdx', 'file_idx', 'expected_file') if key in data}
        from bobbi_core.public_torrent import file_index
        try:
            index = file_index(owner.offline_data, {'fileIdx':getattr(choice,'file_index',None)})
        except ValueError:
            raise BackendError('TORRENT_OFFLINE_FILE_CHANGED', 'selected_file_missing') from None
        if index is not None:
            owner.offline_data['fileIdx'] = owner.file_index = index
        if request['action'] == 'play_url':
            from dataclasses import replace
            from .resolver import download_url
            from .torrent_identity import TorrentPolicy
            if not choice or not choice.origin:
                raise BackendError('TORRENT_OFFLINE_UNAVAILABLE', 'offline_unavailable')
            # Neither an advertised hash nor an old ready entry proves this URL's contents.
            owner.torrent_policy = TorrentPolicy(choice.origin, choice.download_identity)
            with owner.show_progress(metainfo=True):
                download = download_url(request['url'], owner, session)
                raw, info_hash, _ = download
                selection.resolve_torrent(owner.request_id, request['url'], info_hash, info_hash)
                owner.bind_offline_torrent(info_hash, raw)
            choice = replace(choice, release_bytes=owner.torrent_policy.release_bytes)
        else:
            from bobbi_core.public_torrent import public_magnet_fields
            try:
                public = public_magnet_fields(request['magnet'], from_feed=bool(choice and choice.origin))
            except (ValueError, TypeError):
                public = False
            if not public:
                raise BackendError('TORRENT_OFFLINE_UNAVAILABLE', 'offline_unavailable')
            owner.offline_data['info_hash'] = selection.source[3:]
        if owner.offline_data is not None and not owner.force_picker and index is None:
            hit = cached_media(owner) or magnet_media(owner, choice)
            if hit is not None:
                if download is not None:
                    hit['info_hash'] = info_hash
                return hit
    owner.active()
    backend = Backend(playback_config(cancelled=owner.cancel_probe))
    try:
        with owner.show_progress():
            try:
                options = {'download': download} if download is not None else {}
                result = Resolver(backend, owner, session).resolve(request, **options)
            except BackendError as error:
                ready = getattr(owner.ready_probe, 'ready', None)
                if not ready or error.category != 'prepared_ready':
                    raise
                # The same exact file is already available in the user's
                # prepared library. The final stock resolver verifies it again.
                from .offline_115 import prepared_media
                return prepared_media(owner, ready)
            selection.validate_torrent_resolution(request['request_id'], result['resolution'], result['info_hash'])
            owner.active()
            return media(result)
    finally:
        backend.close()
