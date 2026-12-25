"""Playback session, capability, observation, selection, binding, and claim handlers."""
from copy import deepcopy
import re

from bobbi_core.native_receipt import SHA, receipt


def handle_capabilities(_authority, _message):
    from bobbi_core import CORE_CAPABILITIES, CORE_VERSION
    return dict(version=CORE_VERSION, capabilities=list(CORE_CAPABILITIES))


def handle_resource_snapshot(authority, message):
    if set(message) != {'operation'}:
        raise ValueError('Read-only resource snapshot takes no arguments')
    response = authority.native.state()
    if (not isinstance(response, dict) or type(response.get('protocol')) is not int
            or response['protocol'] != 1 or 'playback' not in response):
        raise RuntimeError('Native resource observation unavailable')
    raw = response['playback']
    checked = receipt(raw) if raw is not None else None
    if raw is not None and checked is None:
        raise ValueError('Native resource receipt invalid')
    # Do not call refresh(): observing retention must never reconcile
    # windows, pause/resume, claim playback or mutate playback authority.
    return dict(protocol=1, playback=checked)


def handle_return_anchor_state(authority, message):
    if set(message) != {'operation'}:
        raise ValueError('Read-only return anchor state takes no arguments')
    response = authority.native.state()
    if (not isinstance(response, dict) or type(response.get('protocol')) is not int
            or response['protocol'] != 1):
        raise RuntimeError('Native return anchor observation unavailable')
    proto = response.get('return_anchor_protocol')
    anchor = response.get('return_anchor')
    return dict(
        protocol=proto if type(proto) is int else 0,
        anchor=deepcopy(anchor) if isinstance(anchor, dict) else None,
    )


def handle_playback_presentation(authority, message):
    if message.get('account_scope') is not None and authority.selection_account != message['account_scope']:
        return dict(available=False, status='rejected', reason='PLAYBACK_SCOPE_CHANGED')
    include_owner = message.get('include_owner', False)
    include_start_facts = message.get('include_start_facts', False)
    if type(include_owner) is not bool or type(include_start_facts) is not bool:
        raise ValueError('Boolean presentation request required')
    return authority._read_playback(include_owner=include_owner, include_start_facts=include_start_facts)


def handle_playback_receipt(authority, message):
    from bobbi_core.playback_presentation import expected
    scope = expected(message.get('expected'))
    stored = authority.playback_commands.get(message.get('command_id'))
    if (scope['boot_id'] != authority.owner.boot_id or not stored
            or stored['command']['expected'] != scope):
        return dict(status='unknown')
    if stored['status'] in ('queued', 'unknown'):
        authority._read_playback(recover_command=message['command_id'])
    return dict(command_id=message['command_id'], status=stored['status'])


def handle_playback_command(authority, message):
    from bobbi_core.playback_presentation import TRANSPORT_ACTIONS, command
    value = command(message.get('command'))
    prior = authority._playback_admission(value)
    if prior is not None:
        return prior
    # Duplicate/full admissions above are entirely read-only. Explicit
    # user transport must not incidentally acquire/release a window lease.
    row = authority.refresh(reconcile_windows=value['action'] not in TRANSPORT_ACTIONS)
    return authority._playback_command(value, row, admitted=True)


def handle_snapshot(authority, _message, _row, _args):
    return authority.owner.snapshot()


def handle_startup_failure(authority, message, row, args):
    # Read-only recovery receipt. Cancellation still revokes ALL control
    # rights; acknowledging an exact failed open does not restore them.
    owner = authority.owner
    desired, terminal, native = owner.desired, owner.terminal, authority.last_native
    if (args != (owner.boot_id, owner.epoch, (desired or {}).get('request_id'))
            or authority.dismissed_startup_failure == args
            or authority.native_epoch != authority.reservation_epoch
            or not desired or not desired['start_claimed'] or not desired['file_bound']
            or desired['file_identity'] != message.get('file_identity')
            or not terminal or terminal['request_id'] != args[2]
            or terminal['epoch'] != args[1] or terminal['reason'] != 'ERROR'
            or terminal['av_started'] or terminal['file_identity'] != desired['file_identity']
            or owner.observed is not None or not native
            or native['phase'] != 'TERMINAL' or native['reason'] != 'ERROR'
            or native['native_instance'] != terminal['native_instance']
            or native['request_id'] != args[2] or native['url_sha256'] != authority.bound_url
            or (row is not None and row != native)):
        return {'failed': False}
    return dict(failed=True, receipt=dict(boot_id=args[0], epoch=args[1], request_id=args[2],
        file_identity=terminal['file_identity'], native_instance=terminal['native_instance'],
        url_sha256=authority.bound_url))


def handle_font_preflight_guard(authority, message, row, args):
    if set(message) != {'operation', 'boot_id', 'epoch', 'request_id', 'file_identity'}:
        raise ValueError('Exact font preflight ownership required')
    owner = authority.owner
    desired = owner.desired
    allowed = bool(owner._current(*args)
        and authority.native_epoch == authority.reservation_epoch
        and desired and desired['file_bound'] and desired['start_claimed']
        and desired['file_identity'] == message['file_identity']
        and (authority.native_idle or (row and row['phase'] == 'TERMINAL'))
        and owner.observed is None)
    return {'allowed': allowed}


def handle_select(authority, message, row, args):
    owner = authority.owner
    old = owner.snapshot()
    if 'retry_from' in message and (not isinstance(message['retry_from'], dict)
                                  or message.get('account_scope') is None):
        raise ValueError('Exact automatic retry guard required')
    result = owner.select(*args, message.get('selection_identity'), retry_from=message.get('retry_from'))
    if owner.epoch != old['epoch']:
        reserved = authority.native.intent({'expected_epoch': authority.native_epoch, 'request_id': args[2]})
        if not isinstance(reserved, dict) or reserved.get('reserved') is not True:
            owner.cancel(owner.boot_id, owner.epoch, args[2])
            raise RuntimeError('Native selection changed; stale intent rejected')
        authority.reservation_epoch = reserved['selection_epoch']
        authority.selection_gui_intent = authority.gui_state['gui_user_intent']
        authority.selection_account = deepcopy(message.get('account_scope'))
        # Original IDs/expectations survive selection for receipt-only
        # recovery. Admission retires only proved-stale final records;
        # pending/unknown entries are never evicted to make room.
        authority.media_segments = None
        authority.transport_child = None
        authority.transport_attempt = None
        authority.account_revocation = None
        authority.continuation = None
        authority.reserved_continuation = False
        authority.next_picker = None
        authority.subtitle_pending = None
        authority.manual_subtitle = None
        authority.start_receipt = None
        authority.start_receipt_consumed = False
        authority.loading_close = None
        authority.fullscreen_attempt = None
        authority.bound_url, authority.pending_stop = None, None
        authority.previous_instance = row['native_instance'] if row and row['phase'] != 'TERMINAL' else None
        if row and row['phase'] != 'TERMINAL' and owner.observed is None:
            owner.observe_external(row['native_instance'], row['file_identity'] or row['url_sha256'])
    return result


def handle_bind_file(authority, message, _row, args):
    owner = authority.owner
    # Identity remains UI-only even if native intent applied but its
    # reply was lost before the permit could be returned/stored.
    if owner.desired and owner.desired['selection_identity'].startswith('next-picker:'):
        return {'bound': False}
    if authority.transport_child and (message.get('file_identity') != authority.transport_child['file_identity']
            or args[2] != authority.transport_child['child_request_id']):
        return {'bound': False}
    url_hash = message.get('url_sha256')
    if not isinstance(url_hash, str) or not SHA.fullmatch(url_hash):
        raise ValueError('Actual resolved transport digest required, not media hash')
    if authority.bound_url is not None and authority.bound_url != url_hash:
        return {'bound': False}
    accepted = owner.bind_file(*args, message.get('selection_identity'), message.get('file_identity'),
                               message.get('file_evidence', 'AUTO_VERIFIED_FILE'))
    if accepted:
        authority.bound_url = url_hash
    return {'bound': accepted}


def handle_claim(authority, message, row, args):
    owner = authority.owner
    operation = message['operation']
    if owner.desired and owner.desired['selection_identity'].startswith('next-picker:'):
        return {'status': 'UI_ONLY'}
    if not owner._current(*args) or authority.native_epoch != authority.reservation_epoch:
        return {'status': 'STALE'}
    claim_id = message.get('claim_id')
    if claim_id is not None and (not isinstance(claim_id, str)
            or not re.fullmatch('[0-9a-f]{32}', claim_id)):
        raise ValueError('Exact claim command identity required')
    if operation == 'claim_status' and claim_id is None:
        raise ValueError('Receipt query requires its command identity')
    if (authority.reserved_continuation
            and authority.gui_state.get('gui_user_intent') != authority.selection_gui_intent):
        owner.cancel(*args)
        return {'status': 'STALE'}
    if owner.desired['resolver_failure']:
        return {'status': 'STALE'}
    if authority.start_receipt is not None:
        expected = dict(boot_id=args[0], epoch=args[1], request_id=args[2],
            claim_id=claim_id, route=message.get('route'),
            file_identity=owner.desired['file_identity'], url_sha256=authority.bound_url)
        if expected != authority.start_receipt:
            return {'status': 'ALREADY_CLAIMED'}
        if (authority.start_receipt_consumed or owner.desired['observed_once'] or owner.observed is not None
                or (row and row['phase'] != 'TERMINAL')):
            return {'status': 'CONSUMED'}
        return {'status': 'CLAIMED', 'receipt': deepcopy(authority.start_receipt)}
    if operation == 'claim_status':
        return {'status': 'ALREADY_CLAIMED' if owner.desired['start_claimed'] else 'NOT_RECEIVED'}
    target = owner.stop_barrier_target(*args)
    if target:
        if target['native_instance'] != authority.previous_instance:
            return {'status': 'OTHER_PLAYBACK'}
        if not row or row['native_instance'] != target['native_instance']:
            return {'status': 'WAIT_TERMINAL'}
        stop_key = (row['native_instance'], row['sequence'], row['user_intent'])
        if authority.pending_stop != stop_key:
            if not authority._control(row, 'stop'):
                return {'status': 'CONTROL_UNAVAILABLE'}
            authority.pending_stop = stop_key
        return {'status': 'WAIT_TERMINAL'}
    # A newer external open must not be silently stopped or displaced.
    if row and row['phase'] != 'TERMINAL':
        return {'status': 'OTHER_PLAYBACK'}
    if not owner.desired['file_bound']:
        return {'status': 'UNBOUND_FILE'}
    if not owner.claim_start(*args, message.get('route')):
        return {'status': 'ALREADY_CLAIMED'}
    if claim_id is None:
        return {'status': 'CLAIMED'}  # Isolated legacy caller, no replay rights.
    authority.start_receipt = dict(boot_id=args[0], epoch=args[1], request_id=args[2],
        claim_id=claim_id, route=message.get('route'),
        file_identity=owner.desired['file_identity'], url_sha256=authority.bound_url)
    return {'status': 'CLAIMED', 'receipt': deepcopy(authority.start_receipt)}


def handle_resolver_failed(authority, message, _row, args):
    return {'recorded': authority.owner.resolver_failed(*args, message.get('category'))}


def handle_cancel(authority, _message, row, args):
    owner = authority.owner
    if args == (owner.boot_id, owner.epoch, (owner.desired or {}).get('request_id')):
        authority.dismissed_startup_failure = args
    accepted = owner.cancel(*args)
    if accepted:
        authority.manual_subtitle = None
        if authority.fullscreen_attempt and authority.fullscreen_attempt['args'] == args and not owner.desired['fullscreen_confirmed']:
            authority._handoff_note(args[2], 'FAIL', 'NATIVE_FULLSCREEN_UNCONFIRMED',
                                    2 if authority.fullscreen_attempt['retried'] else 1)
        cancelled_native = False
        if authority.native_epoch == authority.reservation_epoch:
            reserved = authority.native.intent({'expected_epoch': authority.native_epoch, 'request_id': ''})
            cancelled_native = (isinstance(reserved, dict) and reserved.get('reserved') is True
                                and type(reserved.get('selection_epoch')) is int)
            if cancelled_native:
                authority.native_epoch = reserved['selection_epoch']
        if cancelled_native and row and row['request_id'] == args[2] and row['phase'] != 'TERMINAL':
            authority._control(row, 'stop')
    return {'cancelled': accepted}
