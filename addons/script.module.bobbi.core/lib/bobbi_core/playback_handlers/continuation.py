"""Continuation grants, next-episode picker, next summary, and transport handoff handlers."""
from copy import deepcopy
import re
from uuid import uuid4

from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
from bobbi_core.native_receipt import receipt


def handle_next_summary(authority, message):
    # Presentation only: unlike normal owner commands this path does
    # not call refresh/reconcile or issue player/window commands.
    from bobbi_core.next_episode_summary import checked, envelope
    value = checked(message.get('summary'))
    args = (message.get('boot_id'), message.get('epoch'), message.get('request_id'))
    instance = message.get('native_instance')
    fresh = authority.native.state()
    row = receipt(fresh.get('playback')) if (isinstance(fresh, dict)
        and type(fresh.get('protocol')) is int and fresh['protocol'] == 1
        and fresh.get('selection_epoch') == authority.reservation_epoch) else None
    observed = authority.owner.observed or {}
    if (not authority.owner._current(*args) or not row or row['phase'] != 'AV_STARTED'
            or row['request_id'] != args[2] or row['native_instance'] != instance
            or observed.get('native_instance') != instance
            or row.get('file_identity') != authority.owner.desired.get('file_identity')
            or authority.owner.desired.get('file_evidence') in PLAY_ONCE_EVIDENCE):
        return {'accepted': False}
    account = deepcopy(authority.selection_account or message.get('account_scope'))
    authority.next_presentation = (args, instance, account, envelope(value, 'native',
        dict(boot_id=args[0], epoch=args[1], request_id=args[2], native_instance=instance), account, args[1]))
    return {'accepted': True}


def handle_next_picker_status(authority, _message, row, args):
    owner = authority.owner
    permit = authority.next_picker
    terminal_matches = bool(permit and row and row['phase'] == 'TERMINAL'
        and row['reason'] == 'NATURAL_EOF'
        and row['native_instance'] == permit['native_instance']
        and row['request_id'] == permit['parent_request_id']
        and row['user_intent'] == permit['native_user_intent'])
    allowed = bool(permit and permit['args'] == args and owner._current(*args)
        and authority.native_epoch == authority.reservation_epoch
        and owner.observed is None
        and (authority.native_idle or terminal_matches)
        and type(permit['gui_user_intent']) is int and permit['gui_user_intent'] >= 0
        and type(authority.gui_state.get('gui_user_intent')) is int
        and authority.gui_state.get('gui_user_intent') == permit['gui_user_intent'])
    if permit and permit['args'] == args and not allowed:
        # A newer player/UI interaction is final revocation, not a
        # temporary reason to retry and reopen this old picker later.
        authority.next_picker = None
    return dict(allowed=allowed, snapshot=owner.snapshot())


def handle_reserve_next_picker(authority, message, row, args):
    # EOF grants permission to show choices, never to bind/start a source.
    # Reserve before optional metadata/search IO spends the retained
    # native terminal's three-second admission window.
    owner = authority.owner
    child = message.get('child_request_id')
    if (not isinstance(child, str) or not re.fullmatch('[0-9a-f]{32}', child)
            or child == args[2]):
        raise ValueError('Fresh next-picker request identity required')
    terminal = owner.terminal
    ended = authority._continuation_receipt(row)
    instance = message.get('native_instance')
    if (authority.continuation or authority.next_picker or not owner._current(*args)
            or authority.native_epoch != authority.reservation_epoch or owner.observed is not None
            or type(authority.gui_state.get('gui_user_intent')) is not int
            or authority.gui_state['gui_user_intent'] < 0
            or not ended or ended['phase'] != 'TERMINAL' or ended['reason'] != 'NATURAL_EOF'
            or ended['native_instance'] != instance or ended['request_id'] != args[2]
            or not terminal or terminal['native_instance'] != instance
            or not owner.consume_next(*args, instance)):
        return {'reserved': False}
    permit = dict(parent_request_id=args[2], native_instance=instance,
        native_user_intent=ended['user_intent'],
        gui_user_intent=authority.gui_state.get('gui_user_intent'))
    scope = authority.selection_account if authority.selection_account is not None else message.get('account_scope')
    selected = authority.dispatch(dict(operation='select', boot_id=args[0], epoch=args[1],
        request_id=child, selection_identity='next-picker:' + args[2], account_scope=scope))
    permit['args'] = (selected['boot_id'], selected['epoch'], child)
    authority.next_picker = permit
    return dict(reserved=True, snapshot=selected, account_scope=deepcopy(authority.selection_account))


def handle_transport(authority, message, row, args):
    from bobbi_core.transport_handoff import dispatch
    result = dispatch(authority, message, row, args)
    if (message['operation'] == 'transport_status' and result.get('state') == 'CAPTURED'
            and row and any(window.get('request_id') == args[2]
                and window.get('native_instance') == row['native_instance']
                for window in authority.gui_state['windows'].values())):
        # A fresh native window invalidates a live capture even before
        # the resident tick acquires its pause lease. Observation must
        # not acquire that lease or issue the pause itself.
        authority.continuation = None
        return dict(state='REJECTED')
    return result


def handle_authorize_or_manual_next(authority, message, row, args):
    owner = authority.owner
    operation = message['operation']
    instance = message.get('native_instance')
    identity = message.get('selection_identity')
    if not isinstance(identity, str) or not identity or len(identity) > 1024:
        raise ValueError('Exact next-release identity required')
    if (authority.continuation or not owner._current(*args)
            or owner.desired['file_evidence'] in PLAY_ONCE_EVIDENCE):
        return {'authorized': False}
    if operation == 'authorize_next':
        row = authority._continuation_receipt(row)
        if row is None or row['native_instance'] != instance:
            return {'authorized': False}
        accepted = owner.consume_next(*args, instance)
    else:
        accepted = bool(row and row['phase'] == 'AV_STARTED'
            and row['native_instance'] == instance and owner.owns_instance(*args, instance))
        if accepted:
            accepted = authority._control(row, 'stop')
    if not accepted:
        return {'authorized': False}
    authority.continuation = dict(token=uuid4().hex, request_id=args[2],
        native_instance=instance, selection_identity=identity,
        native_user_intent=row['user_intent'] if row else None,
        gui_user_intent=authority.gui_state.get('gui_user_intent'),
        kind='natural' if operation == 'authorize_next' else 'manual',
        account_scope=deepcopy(message.get('account_scope')))
    authority._continuation_note('GRANTED', authority.continuation)
    return {'authorized': True, 'token': authority.continuation['token']}


def handle_reserve_child(authority, message, row, args):
    owner = authority.owner
    row = authority._continuation_receipt(row)
    grant, terminal = authority.continuation, owner.terminal
    transport = grant and grant['kind'] == 'transport'
    allowed_reasons = ({'STOP'} if transport else
                       {'NATURAL_EOF'} if grant and grant['kind'] == 'natural' else {'STOP', 'NATURAL_EOF'})
    capsule = None
    if transport:
        from bobbi_core.transport_handoff import checked_receipt, matches_grant
        capsule = checked_receipt(authority.native_handoff)
        if (not matches_grant(capsule, grant) or capsule['phase'] != 'STOPPED'
                or not capsule['restorable'] or not 0 <= authority._now() - grant['started'] <= 30
                or capsule['command_id'] != grant.get('stop_command_id')
                or message.get('child_request_id') != grant['child_request_id']):
            raise RuntimeError('Transport recovery requires its exact stopped capsule')
    if (not owner._current(*args) or not grant or not terminal
            or grant['request_id'] != args[2] or grant['token'] != message.get('token')
            or grant['selection_identity'] != message.get('selection_identity')
            or terminal['native_instance'] != grant['native_instance']
            or not row or row['native_instance'] != grant['native_instance']
            or row['user_intent'] != grant['native_user_intent']
            or authority.gui_state.get('gui_user_intent') != grant['gui_user_intent']
            or terminal['reason'] not in allowed_reasons or owner.observed is not None):
        raise RuntimeError('Continuation has no matching terminal and one-use grant')
    result = authority.dispatch(dict(operation='select', boot_id=args[0], epoch=args[1],
        request_id=message.get('child_request_id'), selection_identity=grant['selection_identity'],
        account_scope=grant.get('account_scope')))
    authority.reserved_continuation = True
    authority._continuation_note('CHILD_RESERVED', grant, result['desired']['request_id'])
    if transport:
        authority.transport_child = dict(child_request_id=grant['child_request_id'],
            file_identity=grant['file_identity'], capsule=capsule['token'], position_ms=capsule['position_ms'])
    return result


def handle_consume_next(authority, message, _row, args):
    return {'consumed': authority.owner.consume_next(*args, message.get('native_instance'))}
