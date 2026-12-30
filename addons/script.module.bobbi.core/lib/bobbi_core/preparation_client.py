"""Bounded account-scoped preparation through the one local host transport."""
import time
from uuid import uuid4
from bobbi_core.capabilities import IPC_PROTOCOL, compatible

SOCKET_PATH = None  # Optional preparation is registered with the local host.
_CURRENT_ACCOUNT = object()


class VerificationFailed(ValueError):
    """A bounded final-handoff reason, without provider text or a media address."""
    def __init__(self, reason):
        super().__init__('SELECTED_CLOUD_FILE_CHANGED')
        known = ('index', 'qualification', 'identity', 'timeout', 'auth_required', 'offline',
                 'resolve_finish_rejected', 'cloud_dependency_not_ready')
        self.reason = reason if type(reason) is str and reason in known else 'unavailable'


def capture_account(data, allow_capture=True, *, host_call=None):
    """Bind one playback's optional cloud work, including uncertain IPC retries.

    A failed initial capture is deliberately retained as unknown. A later login
    must not silently adopt work belonging to this already-running playback.
    Existing selection/continuation scope wins over the current host account.
    Return a copy so an IPC caller cannot mutate the playback's stored scope.
    """
    from bobbi_core.account_scope import validate_snapshot
    if '_account' not in data:
        data['_account'] = None
        if not allow_capture:
            raise RuntimeError('PREPARATION_ACCOUNT_SCOPE_UNAVAILABLE')
        if not callable(host_call):
            raise RuntimeError('PREPARATION_HOST_BINDING_REQUIRED')
        data['_account'] = validate_snapshot(host_call('account_status', {}, timeout=.1))
    scope = validate_snapshot(data['_account'])
    data['_account'] = dict(scope)
    return scope


def call(method, body, socket_path=SOCKET_PATH, timeout=0.3, expected_account=_CURRENT_ACCOUNT, *, host_call=None):
    if socket_path is not None:
        raise ValueError('Account-scoped preparation requires host transport; legacy Unix transport is retired')
    if method not in {'prepare', 'prepare_selected', 'advance', 'status', 'ping', 'resolve', 'font_preflight',
                      'subtitle_preflight',
                      'catalog_prepare', 'catalog_status', 'catalog_resolve', 'share_open',
                      'manual_magnet', 'magnet_status', 'magnet_retry', 'magnet_prefetch'}:
        raise ValueError('Unsupported preparation command')
    if type(timeout) not in (int, float) or not 0 < timeout <= 0.3:
        raise ValueError('Bounded preparation IPC timeout required')
    from bobbi_core.account_scope import validate_snapshot
    if expected_account is not _CURRENT_ACCOUNT:
        expected_account = validate_snapshot(expected_account)
    if not callable(host_call):
        raise RuntimeError('PREPARATION_HOST_BINDING_REQUIRED')
    deadline = time.monotonic() + timeout
    scope = (host_call('account_status', {}, timeout=min(.1, timeout))
             if expected_account is _CURRENT_ACCOUNT else expected_account)
    scope = validate_snapshot(scope)
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError('Preparation account budget exceeded')
    value = host_call('preparation', dict(method=method, body=body, protocol=IPC_PROTOCOL,
                      account=scope), timeout=remaining)
    if not isinstance(value, dict) or not compatible(value.get('component')):
        raise ValueError('Preparation service component is incompatible')
    return value


def prepare_fonts(data, context, cancelled=lambda: False, *, host_call=None):
    """Bounded local font working-set handoff, never a network font download.

    Preserve previously working ASS styles before creating the AV renderer.
    The three-second ceiling is not an unconditional delay: a completed local
    check or an unavailable cache returns immediately and cannot fail video.
    """
    if cancelled():
        raise RuntimeError('本次播放已取消')
    if not data.get('prepared_resource_id'):
        return dict(state='not_applicable')
    try:
        body = dict(context, resource_id=data['prepared_resource_id'],
                    source_info_hash=data['prepared_source_info_hash'])
    except (KeyError, TypeError, ValueError):
        return dict(state='unavailable', reason='FONT_PREFLIGHT_CONTEXT_UNAVAILABLE')
    deadline = time.monotonic() + 3
    try:
        options = {'host_call': host_call} if host_call is not None else {}
        account = capture_account(data, **options)
    except (OSError, ValueError, TypeError, RuntimeError):
        return dict(state='unavailable', reason='FONT_PREFLIGHT_ACCOUNT_UNAVAILABLE')
    while not cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return dict(state='unavailable', reason='FONT_PREFLIGHT_EXPIRED')
        try:
            result = call('font_preflight', body, timeout=min(0.3, remaining), expected_account=account, **options)
        except OSError:
            result = dict(state='pending')
        except (ValueError, TypeError, RuntimeError):
            result = dict(state='unavailable', reason='FONT_PREFLIGHT_SERVICE_UNAVAILABLE')
        if cancelled():
            break
        if not isinstance(result, dict):
            return dict(state='unavailable', reason='FONT_PREFLIGHT_REPLY_INVALID')
        if result.get('state') != 'pending':
            if result.get('state') == 'ready' and result.get('request_id') != context['request_id']:
                return dict(state='unavailable', reason='FONT_PREFLIGHT_REPLY_MISMATCH')
            return result
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    raise RuntimeError('本次播放已取消，未应用迟到的字体结果')


def resolve_entry(data, snapshot, entry, cancelled=lambda: False, budget=3.0, pending_on_timeout=False,
                  return_verification=False, verification_id=None, *, host_call=None, probe_only=False):
    if type(budget) not in (int, float) or not 0 < budget <= 3:
        raise ValueError('Bounded prepared verification budget required')
    from bobbi_core.preparation import MEDIA
    from bobbi_core.video_context import migrate_entry
    migrate_entry(entry)
    television = data.get('tv_data') or {}
    identifier = (data.get('ids') or {}).get('tmdb_id')
    media_id = ('tmdb:tv:{}:s{}:e{}'.format(identifier, television.get('season'), television.get('episode'))
                if data.get('mode') in {'tv', 'anime', 'episode'} else 'tmdb:movie:{}'.format(identifier))
    if not MEDIA.fullmatch(media_id):
        return None
    account = capture_account(data, **({'host_call': host_call} if host_call is not None else {}))
    if verification_id is not None:
        import re
        if not isinstance(verification_id, str) or not re.fullmatch('[0-9a-f]{32}', verification_id):
            raise ValueError('Bounded prepared verification identity required')
    verification = verification_id if verification_id is not None else uuid4().hex
    body = dict(request_id=data['request_id'], verification_id=verification, resource_id=entry['key'], generation=snapshot['generation'],
                account=snapshot['account'], source_info_hash=entry['prepared_source_info_hash'], media_id=media_id)
    if 'prepared_qualification' in entry:
        body['qualification'] = entry['prepared_qualification']
    if probe_only:
        if return_verification or 'qualification' not in body:
            return None
        body['probe_only'] = True
    report_failure = return_verification or (pending_on_timeout and not probe_only)
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline and not cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            # The server keys this read-only verification by the same nonce.
            # A lost reply must not create another job or bypass fresh identity
            # checks. Writes such as prepare/advance are NOT retried here.
            options = {'host_call': host_call} if host_call is not None else {}
            result = call('resolve', body, timeout=min(0.3, remaining), expected_account=account, **options)
        except OSError:
            result = {'state': 'pending'}
        if result.get('state') == ('verified' if probe_only else 'ready'):
            migrate_entry(result)
            expected = dict(request_id=data['request_id'], verification_id=verification, resource_id=entry['key'], generation=snapshot['generation'],
                            account=snapshot['account'], file_id=entry['prepared_file_id'], path=entry['path'],
                            bytes=entry['bytes'], version_key=entry['prepared_version_key'])
            if 'qualification' in body:
                expected['qualification'] = body['qualification']
            if 'video_context' in entry:
                expected['video_context'] = entry['video_context']
            if cancelled():
                return None
            if not all(result.get(key) == value for key, value in expected.items()):
                if report_failure:
                    raise VerificationFailed('identity')
                return None
            if probe_only:
                return 'playback_url' not in result and 'caption' not in result
            entry = {key: value for key, value in entry.items() if key not in ('_playback_url', '_caption')}
            if isinstance(result.get('caption'), dict):
                entry['_caption'] = dict(result['caption'])
                if not return_verification and entry['_caption'].get('mounted') is True:
                    # EOF already completed this resolve. Pass just its proof
                    # to the caption preflight instead of re-resolving the video.
                    entry['_caption']['verification'] = {k: body[k] for k in (
                        'request_id', 'verification_id', 'resource_id', 'source_info_hash')}
            if 'playback_url' in result:
                from .prepared_transport import checked_url
                # Do not persist this address into the index or use an address
                # supplied by a search candidate. Only the fresh host receipt.
                entry = dict(entry, _playback_url=checked_url(result['playback_url']))
            return {'entry': entry, 'verification': dict(body)} if return_verification else entry
        if result.get('state') != 'pending':
            if report_failure and not cancelled():
                raise VerificationFailed(result.get('reason'))
            return None
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    if pending_on_timeout and not cancelled() and time.monotonic() >= deadline:
        raise TimeoutError('Prepared verification is still pending, not unavailable')
    if return_verification and not cancelled():
        raise VerificationFailed('timeout')
    return None


def source_media(data):
    is_tv = data.get('mode') in {'tv', 'anime', 'episode'}
    television = data.get('tv_data') or {}
    return dict(tmdb_id=int(data['ids']['tmdb_id']), kind='tv' if is_tv else 'movie',
                season=int(television['season']) if is_tv else 0,
                episode=int(television['episode']) if is_tv else 0,
                anime=bool(data.get('anime')), title=data['title'], release_title=data['source_title'])


def source_intent(data, target):
    if (data.get('selection_policy') != 'exact' or not data.get('is_torrent')
            or not isinstance(target, dict) or target.get('request_id') != data.get('request_id')
            or target.get('session') != data.get('request_id')):
        return None
    try:
        value = dict(request_id=data['request_id'], purpose='current', media=source_media(data),
                     selected={key: target[key] for key in ('source_info_hash', 'torrent_file_id', 'torrent_path', 'torrent_file_bytes')})
        from bobbi_core.source_intent import checked_body
        checked_body(value)
        return value
    except (ValueError, KeyError, TypeError):
        return None


def advance_intent(data, *, request_id=None, qualification=None):
    """Only a separately granted operation can echo the resolved file's token."""
    if (not isinstance(data, dict) or data.get('selection_policy') != 'exact' or data.get('is_torrent')
            or data.get('file_evidence') != 'AUTO_VERIFIED_FILE'
            or data.get('mode') not in ('tv', 'anime', 'episode')):
        return None
    try:
        import re
        from bobbi_core.video_context import checked_video
        ids, television = data['ids'], data['tv_data']
        coordinates = (ids['tmdb_id'], television['season'], television['episode'])
        if any(type(n) not in (int, str) or not re.fullmatch('[0-9]+', str(n)) for n in coordinates):
            return None
        video = checked_video(data['video_context'])
        message = dict(request_id=request_id, qualification=qualification,
            resource_id=data['prepared_resource_id'], media_id='tmdb:tv:{}:s{}:e{}'.format(*map(int, coordinates)),
            version_key=data['prepared_version_key'], source_info_hash=data['prepared_source_info_hash'])
        if (request_id == data['request_id'] or not re.fullmatch('[0-9a-f]{32}', request_id)
                or not re.fullmatch('[0-9a-f]{64}', qualification)
                or not re.fullmatch('[0-9a-f]{64}', message['resource_id'])
                or video['media_id'] != message['media_id'] or video['release_key'] != message['version_key']
                or video['selected']['source_info_hash'] != message['source_info_hash']):
            return None
        return message
    except (ValueError, KeyError, TypeError):
        return None


def playback_intent(data):
    """A preparation task must describe the exact file verified for playback."""
    if (not isinstance(data, dict) or data.get('selection_policy') != 'exact'
            or data.get('file_evidence') != 'AUTO_VERIFIED_FILE'):
        return None
    if data.get('prepared_resource_id') or data.get('resolved_backend') != 'local_torrserver':
        return None
    try:
        torrent = data['_torrent']
        chosen = torrent['file']
        if (torrent['info_hash'] != data['info_hash'] or chosen['id'] != data['file_id']
                or chosen['path'] != data['torrent_path']):
            return None
        target = dict(request_id=data['request_id'], session=data['request_id'],
                      source_info_hash=torrent['info_hash'], torrent_file_id=chosen['id'],
                      torrent_path=chosen['path'], torrent_file_bytes=chosen['length'])
        return source_intent(dict(data, is_torrent=True), target)
    except (KeyError, ValueError, TypeError):
        return None


def submit_verified(session, intent, cancel):
    """Rolling episodes spend one grant on send. A lost reply allows only reads."""
    request = intent['request_id']
    method = 'advance' if 'resource_id' in intent else 'prepare'
    for delay in (0, .25, 1):
        if cancel.wait(delay):
            return False
        try:
            if delay:
                result = session.call('status', {'request_id': request})
                if not isinstance(result, dict) or result.get('request_id') != request:
                    continue
                if result.get('state') != 'absent':
                    return result.get('state') in ('queued', 'validating', 'accepted')
                if method == 'advance' or (intent.get('media') or {}).get('kind') == 'tv':
                    return False
            if cancel.is_set():
                return False
            result = session.call(method, intent)
            if isinstance(result, dict) and result.get('request_id') == request:
                return result.get('state') in ('queued', 'validating', 'accepted')
        except OSError:
            continue
        except (RuntimeError, TypeError, ValueError):
            break
    return False
