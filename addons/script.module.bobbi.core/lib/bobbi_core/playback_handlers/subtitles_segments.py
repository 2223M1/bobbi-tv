"""Subtitle selection, manual subtitle export, and media segment handlers."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from bobbi_core.native_receipt import SHA, receipt, subtitle_snapshot_follows


def handle_segments(authority, message, row, _args=None):
    from bobbi_core import media_segments
    operation = message['operation']
    args = tuple(message.get(key) for key in ('boot_id', 'epoch', 'request_id'))
    if (not authority.owner._current(*args) or not row or row['native_instance'] != message.get('native_instance')
            or row['request_id'] != args[2]):
        return dict(available=False)
    view = authority._playback_view(row, publish=operation != 'segment_status')
    if not view['available']:
        return dict(available=False)
    if operation == 'segment_register':
        segments = media_segments.normalize(message.get('segments'), row['file_identity'],
            view['duration_ms'] / 1000, authority._now())
        authority.media_segments = dict(args=args, instance=row['native_instance'], segments=segments)
        return dict(accepted=bool(segments), count=len(segments))
    stored = authority.media_segments
    if (not stored or stored['args'] != args or stored['instance'] != row['native_instance']
            or message.get('expected', view['expected']) != view['expected']):
        return dict(available=False)
    segment = media_segments.current(stored['segments'], view['position_ms'], view['duration_ms'],
                                     row['file_identity'], authority._now())
    if (not segment or not view['can_seek'] or segment['end_ms'] >= view['duration_ms']
            or message.get('segment_id', segment['segment_id']) != segment['segment_id']):
        return dict(available=False)
    if operation == 'segment_status':
        return dict(available=True, segment=dict(segment_id=segment['segment_id'], kind=segment['kind'],
            label=media_segments.LABELS[segment['kind']]), expected=view['expected'], auto_allowed=False)
    if operation == 'segment_action' and 'expected' in message:
        result = authority._playback_command(dict(expected=message['expected'], command_id=message.get('command_id'),
            action='seek', params=dict(position_ms=segment['end_ms'])), row)
        return dict(result, queued=result['status'] == 'queued')
    return dict(available=False)


def handle_torrent_subtitle_context(authority, message, _row, args):
    from bobbi_core.torrent_subtitles import checked_context
    owner = authority.owner
    if (not owner._current(*args) or authority.native_epoch != authority.reservation_epoch
            or not owner.desired['file_bound'] or not owner.desired['start_claimed']):
        return {'registered': False}
    metadata = checked_context(message.get('torrent'), owner.desired['file_identity'])
    setter = getattr(authority.native, 'set_torrent_context', None)
    if setter is None:
        return {'registered': False}
    setter(args[2], owner.desired['file_identity'], metadata)
    return {'registered': True}


def handle_register_manual_subtitle(authority, message, _row, args):
    from bobbi_core.manual_subtitle import export_to_native_cache
    owner = authority.owner
    if (not owner._current(*args) or authority.native_epoch != authority.reservation_epoch
            or not owner.desired['file_bound'] or not owner.desired['start_claimed']):
        return {'registered': False, 'reason': 'STALE'}
    file_identity = message.get('file_identity')
    if file_identity is not None and file_identity != owner.desired['file_identity']:
        return {'registered': False, 'reason': 'FILE_IDENTITY_MISMATCH'}
    if authority.subtitle_root is None or authority.profile_current() is not True:
        return {'registered': False, 'reason': 'SUBTITLE_ROOT_UNAVAILABLE'}
    acct_check = authority.accounts.is_current if authority.accounts is not None else None
    exported = export_to_native_cache(
        message.get('manual_subtitle'),
        args[2],
        authority.subtitle_root,
        account_current=acct_check,
        current=authority.profile_current,
    )
    if exported is None:
        return {'registered': False, 'reason': 'SUBTITLE_EXPORT_INVALID'}
    existing = authority.manual_subtitle
    if (existing is not None and existing['request_id'] == args[2]
            and existing['file_identity'] == owner.desired['file_identity']):
        if existing['sha256'] == exported['sha256']:
            return {'registered': True, 'path': existing['path'],
                    'sha256': existing['sha256'], 'bytes': existing['bytes']}
        return {'registered': False, 'reason': 'ALREADY_REGISTERED'}
    authority.manual_subtitle = dict(
        request_id=args[2],
        file_identity=owner.desired['file_identity'],
        path=exported['path'],
        sha256=exported['sha256'],
        bytes=exported['bytes'],
        origin=exported['origin'],
        account_scope=deepcopy(exported['account_scope']),
        applied=False,
        result=None,
        pending=None,
    )
    return {'registered': True, 'path': exported['path'],
            'sha256': exported['sha256'], 'bytes': exported['bytes']}


def publish_subtitle_status(authority, args, instance, result, final_attempt=False):
    """Presentation has the same serialized owner as native subtitle work."""
    publish = getattr(authority.native, 'publish_subtitle_status', None)
    if publish is None or result.get('status') == 'STALE':
        return
    try:
        current = authority.refresh(strict_protocol=True)
        event = authority.history.items.get(instance)
        previous = authority.subtitle_status_receipt
        if previous and previous['native_instance'] != instance:
            previous = None
        if (current and current['phase'] == 'AV_STARTED'
                and current['native_instance'] == instance
                and current['request_id'] == args[2]
                and event and event['sequence'] == current['sequence']
                and subtitle_snapshot_follows(current, event)
                and subtitle_snapshot_follows(current, previous)
                and authority.native_epoch == authority.reservation_epoch
                and authority.owner.owns_instance(*args, instance)):
            # A display watermark is not an accepted playback event. Keep
            # manual intent even if later native reads repeat an older row.
            authority.subtitle_status_receipt = deepcopy(current)
            publish(current, result.get('status'), final_attempt)
    except (OSError, ValueError, RuntimeError):
        # Unknown native/presentation state is not a stop, a new owner, or
        # permission to replace manual intent. It cannot fail playback.
        return


def auto_chinese_subtitle(authority, args, instance, row, context=None):
    from bobbi_core.subtitle_language import chinese_track

    if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
            or not authority.owner.owns_instance(*args, instance)):
        return {'status': 'STALE'}
    catalog = authority.native.subtitles()
    if not isinstance(catalog, dict) or catalog.get('status') != 'READY':
        return {'status': 'CATALOG_UNAVAILABLE'}
    captured = receipt(catalog.get('receipt'))
    if (not captured or captured['native_instance'] != instance
            or captured['request_id'] != args[2] or captured['phase'] != 'AV_STARTED'
            or catalog.get('selection_epoch') != authority.reservation_epoch):
        return {'status': 'STALE'}
    for key in ('subtitle_intent', 'subtitle_auto_intent'):
        if type(captured.get(key)) is not int or captured[key] < 0:
            return {'status': 'INTENT_PROTOCOL_UNAVAILABLE'}
    if captured['subtitle_intent'] != captured['subtitle_auto_intent']:
        return {'status': 'MANUAL_PRESERVED'}
    if (authority.manual_subtitle is not None
            and authority.manual_subtitle['request_id'] == args[2]
            and authority.manual_subtitle['file_identity'] == captured.get('file_identity')):
        return {'status': 'MANUAL_PRESERVED'}
    completed_key = (instance, args[2], captured['subtitle_intent'], authority.reservation_epoch)
    if authority.subtitle_completed and authority.subtitle_completed[0] == completed_key:
        return dict(authority.subtitle_completed[1])
    context_setter = getattr(authority.native, 'set_subtitle_context', None)
    if context_setter is not None and context is not None:
        context_setter(captured, context)
    if captured.get('subtitle_file_applied') is True:
        current = authority.refresh()
        if (not current or current['native_instance'] != instance
                or current.get('subtitle_intent') != captured['subtitle_intent']
                or not authority.owner.owns_instance(*args, instance)
                or not isinstance(captured.get('subtitle_file_sha256'), str)
                or not SHA.fullmatch(captured['subtitle_file_sha256'])):
            return {'status': 'STALE'}
        candidate = (authority.subtitle_pending and authority.subtitle_pending.get('candidate') is True
                     and authority.subtitle_pending['claim'][:2] == (instance, captured.get('subtitle_file_sha256')))
        result = {'status': ('CANDIDATE_LOADED' if candidate else 'CONFIRMED') if catalog.get('visible') is True else 'CONTROL_NOT_CONFIRMED',
                  'subtitle_sha256': captured.get('subtitle_file_sha256')}
        if catalog.get('visible') is True:
            authority.subtitle_completed = (completed_key, result)
        return result
    streams = catalog.get('streams')
    if not isinstance(streams, list) or len(streams) > 256:
        return {'status': 'CATALOG_UNAVAILABLE'}
    track = chinese_track(streams)
    if track is None:
        return authority._auto_external_subtitle(args, instance, captured)
    if not isinstance(track.get('stream_key'), str) or not SHA.fullmatch(track['stream_key']):
        return {'status': 'STREAM_IDENTITY_UNAVAILABLE'}
    # Re-read before admission; the native actor repeats this comparison at
    # execution and also verifies the actual stream fingerprint, not ordinal.
    current = authority.refresh()
    if (not current or current['native_instance'] != instance
            or current.get('subtitle_intent') != captured['subtitle_intent']
            or not authority.owner.owns_instance(*args, instance)):
        return {'status': 'STALE'}
    if catalog.get('current_index') == track['index'] and catalog.get('visible') is True:
        cancel_lookup = getattr(authority.native, 'cancel_external_subtitle_lookup', None)
        if cancel_lookup is not None:
            cancel_lookup()
        authority.subtitle_pending = None
        result = {'status': 'CONFIRMED', 'stream_key': track['stream_key']}
        authority.subtitle_completed = (completed_key, result)
        return result
    claim = (instance, track['stream_key'], captured['subtitle_intent'], authority.reservation_epoch)
    if (authority.subtitle_pending and authority.subtitle_pending['claim'][0] == instance
            and authority.subtitle_pending['claim'][2:] == claim[2:]):
        return {'status': 'QUEUED' if authority._now() - authority.subtitle_pending['submitted'] < 3.0
                else 'CONTROL_NOT_CONFIRMED', 'stream_key': track['stream_key']}
    command = dict(native_instance=instance, request_id=args[2],
        selection_epoch=authority.reservation_epoch, subtitle_intent=captured['subtitle_intent'],
        command_id=uuid4().hex, index=track['index'], stream_key=track['stream_key'])
    accepted = authority.native.subtitle(command)
    if isinstance(accepted, dict) and accepted.get('queued') is True:
        authority.subtitle_pending = dict(claim=claim, submitted=authority._now(), command_id=command['command_id'])
        cancel_lookup = getattr(authority.native, 'cancel_external_subtitle_lookup', None)
        if cancel_lookup is not None:
            cancel_lookup()
    return {'status': 'QUEUED' if isinstance(accepted, dict) and accepted.get('queued') is True
            else 'CONTROL_UNAVAILABLE', 'stream_key': track['stream_key']}


def auto_external_subtitle(authority, args, instance, captured, subtitle_failure):
    if authority.subtitle_root is None or authority.profile_current() is not True:
        return {'status': 'SUBTITLE_SERVICE_UNAVAILABLE'}
    lookup = getattr(authority.native, 'external_subtitle', None)
    if lookup is None:
        return {'status': 'NO_FULL_CHINESE_TRACK'}
    try:
        result = lookup(captured)
    except (OSError, ValueError, RuntimeError):
        return {'status': 'SUBTITLE_SERVICE_UNAVAILABLE'}
    if not isinstance(result, dict) or result.get('state') not in ('ready', 'candidate'):
        if isinstance(result, dict) and result.get('state') == 'pending':
            return {'status': 'SUBTITLE_PREPARING'}
        return subtitle_failure(result.get('reason') if isinstance(result, dict) else None)
    if any(result.get(k) != captured[k] for k in ('native_instance', 'request_id', 'subtitle_intent')):
        return {'status': 'STALE'}
    file = result.get('file')
    root = authority.subtitle_root + os.sep
    if (not isinstance(file, dict) or set(file) != {'path', 'sha256', 'bytes'}
            or not isinstance(file['path'], str) or not file['path'].startswith(root)
            or not re.fullmatch(r'[0-9a-f]{32}\.(?:srt|ass|ssa|vtt)', file['path'][len(root):])
            or not isinstance(file['sha256'], str) or not SHA.fullmatch(file['sha256'])
            or type(file['bytes']) is not int or not 0 < file['bytes'] <= 8 * 1024 * 1024):
        return {'status': 'SUBTITLE_EXPORT_INVALID'}
    current = authority.refresh()
    if (authority.profile_current() is not True or not current or current['phase'] != 'AV_STARTED'
            or current['native_instance'] != instance
            or current.get('subtitle_intent') != captured['subtitle_intent']
            or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
            or not authority.owner.owns_instance(*args, instance)):
        return {'status': 'STALE'}
    claim = (instance, file['sha256'], captured['subtitle_intent'], authority.reservation_epoch)
    if (authority.subtitle_pending and authority.subtitle_pending['claim'][0] == instance
            and authority.subtitle_pending['claim'][2:] == claim[2:]):
        return {'status': 'QUEUED' if authority._now() - authority.subtitle_pending['submitted'] < 3.0
                else 'CONTROL_NOT_CONFIRMED'}
    command = dict(file, native_instance=instance, request_id=args[2],
        selection_epoch=authority.reservation_epoch, subtitle_intent=captured['subtitle_intent'],
        command_id=uuid4().hex)
    if result.get('account_scope') is not None:
        current_account = getattr(authority.native, 'subtitle_candidate_current', None)
        if current_account is None or current_account(result) is not True:
            return {'status': 'STALE'}
    accepted = authority.native.subtitle_file(command)
    if isinstance(accepted, dict) and accepted.get('queued') is True:
        authority.subtitle_pending = dict(claim=claim, submitted=authority._now(), command_id=command['command_id'],
                                          candidate=result.get('state') == 'candidate')
        return {'status': 'QUEUED'}
    return {'status': 'CONTROL_UNAVAILABLE'}


def apply_manual_subtitle(authority, args, instance, row):
    """Apply one registered explicit pre-selected subtitle once at AV_STARTED.

    Prior saved track/Off settings leave subtitle_intent == subtitle_auto_intent
    at AV_STARTED and are overridden by this explicit selection. Any manual
    user Off or track change after start increments subtitle_intent and wins.
    """
    ms = authority.manual_subtitle
    if ms is None:
        return {'status': 'NO_MANUAL_SUBTITLE'}
    if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
            or row['request_id'] != args[2] or ms['request_id'] != args[2]
            or row.get('file_identity') != ms['file_identity']
            or authority.native_epoch != authority.reservation_epoch
            or not authority.owner.owns_instance(*args, instance)):
        return {'status': 'STALE'}
    if ms['applied'] is True:
        return dict(ms['result'])
    if authority.profile_current() is not True or authority.subtitle_root is None:
        ms['applied'] = True
        ms['result'] = {'status': 'STALE'}
        return {'status': 'STALE'}
    if ms['account_scope'] is not None:
        if authority.accounts is None or not authority.accounts.is_current(ms['account_scope']):
            ms['applied'] = True
            ms['result'] = {'status': 'STALE'}
            return {'status': 'STALE'}
    catalog = authority.native.subtitles()
    if not isinstance(catalog, dict) or catalog.get('status') != 'READY':
        return {'status': 'CATALOG_UNAVAILABLE'}
    captured = receipt(catalog.get('receipt'))
    if (not captured or captured['native_instance'] != instance
            or captured['request_id'] != args[2] or captured['phase'] != 'AV_STARTED'
            or captured.get('file_identity') != ms['file_identity']
            or catalog.get('selection_epoch') != authority.reservation_epoch):
        return {'status': 'STALE'}
    for key in ('subtitle_intent', 'subtitle_auto_intent'):
        if type(captured.get(key)) is not int or captured[key] < 0:
            ms['applied'] = True
            ms['result'] = {'status': 'INTENT_PROTOCOL_UNAVAILABLE'}
            return dict(ms['result'])
    # Post-start user manual Off or track change increments subtitle_intent
    # above subtitle_auto_intent and must win over delayed pre-selected intent.
    if captured['subtitle_intent'] != captured['subtitle_auto_intent']:
        ms['applied'] = True
        ms['result'] = {'status': 'MANUAL_PRESERVED'}
        return dict(ms['result'])
    if captured.get('subtitle_file_applied') is True:
        current = authority.refresh()
        if (not current or current['native_instance'] != instance
                or current.get('subtitle_intent') != captured['subtitle_intent']
                or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
                or not authority.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        if (captured.get('subtitle_file_sha256') == ms['sha256']
                and catalog.get('visible') is True):
            result = {'status': 'MANUAL_SUBTITLE_CONFIRMED', 'subtitle_sha256': ms['sha256']}
            ms['applied'] = True
            ms['result'] = result
            return dict(result)
        result = {'status': 'CONTROL_NOT_CONFIRMED', 'subtitle_sha256': captured.get('subtitle_file_sha256')}
        ms['applied'] = True
        ms['result'] = result
        return dict(result)
    pending = ms['pending']
    if (pending is not None and pending['instance'] == instance
            and pending['subtitle_intent'] == captured['subtitle_intent']
            and pending['epoch'] == authority.reservation_epoch):
        if authority._now() - pending['submitted'] < 3.0:
            return {'status': 'QUEUED'}
        ms['applied'] = True
        ms['result'] = {'status': 'CONTROL_NOT_CONFIRMED'}
        return dict(ms['result'])
    root = authority.subtitle_root + os.sep
    target = Path(ms['path'])
    if (not ms['path'].startswith(root)
            or not re.fullmatch(r'[0-9a-f]{32}\.(?:srt|ass|ssa|vtt)', ms['path'][len(root):])):
        ms['applied'] = True
        ms['result'] = {'status': 'SUBTITLE_EXPORT_INVALID'}
        return dict(ms['result'])
    try:
        tinfo = target.lstat()
        if not stat.S_ISREG(tinfo.st_mode) or tinfo.st_size != ms['bytes']:
            raise ValueError('size_drift')
        with target.open('rb') as stream:
            raw = stream.read(ms['bytes'] + 1)
        if len(raw) != ms['bytes'] or hashlib.sha256(raw).hexdigest() != ms['sha256']:
            raise ValueError('digest_drift')
    except (OSError, ValueError):
        ms['applied'] = True
        ms['result'] = {'status': 'SUBTITLE_EXPORT_INVALID'}
        return dict(ms['result'])
    current = authority.refresh()
    if (authority.profile_current() is not True or not current or current['phase'] != 'AV_STARTED'
            or current['native_instance'] != instance
            or current['request_id'] != args[2]
            or current.get('file_identity') != ms['file_identity']
            or current.get('subtitle_intent') != captured['subtitle_intent']
            or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
            or not authority.owner.owns_instance(*args, instance)):
        return {'status': 'STALE'}
    if ms['account_scope'] is not None and (authority.accounts is None or not authority.accounts.is_current(ms['account_scope'])):
        ms['applied'] = True
        ms['result'] = {'status': 'STALE'}
        return {'status': 'STALE'}
    command = dict(
        path=ms['path'],
        sha256=ms['sha256'],
        bytes=ms['bytes'],
        native_instance=instance,
        request_id=args[2],
        selection_epoch=authority.reservation_epoch,
        subtitle_intent=captured['subtitle_intent'],
        command_id=uuid4().hex,
    )
    accepted = authority.native.subtitle_file(command)
    if isinstance(accepted, dict) and accepted.get('queued') is True:
        ms['pending'] = dict(
            instance=instance,
            subtitle_intent=captured['subtitle_intent'],
            epoch=authority.reservation_epoch,
            command_id=command['command_id'],
            submitted=authority._now(),
        )
        return {'status': 'QUEUED'}
    ms['applied'] = True
    ms['result'] = {'status': 'CONTROL_UNAVAILABLE'}
    return dict(ms['result'])


def handle_auto_chinese_subtitle(authority, message, row, args):
    instance = message.get('native_instance')
    result = authority._auto_chinese_subtitle(args, instance, row, message.get('subtitle_context'))
    authority._publish_subtitle_status(args, instance, result,
                                       message.get('subtitle_final_attempt') is True)
    return result


def handle_apply_manual_subtitle(authority, message, row, args):
    instance = message.get('native_instance')
    result = authority._apply_manual_subtitle(args, instance, row)
    if result.get('status') not in ('NO_MANUAL_SUBTITLE', 'STALE'):
        authority._publish_subtitle_status(args, instance, result,
                                           message.get('subtitle_final_attempt') is True)
    return result
