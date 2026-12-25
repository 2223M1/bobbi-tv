"""Window lifecycle, fullscreen handoff, and pause lease handlers."""


def handle_register_window(authority, message, _row, args):
    return {'registered': authority.owner.register_window(*args, message.get('token'), message.get('role'))}


def handle_begin_window_close(authority, message, row, args):
    owner = authority.owner
    token = message.get('token')
    registered = owner.windows.get(token) if isinstance(token, str) else None
    window = authority._loading_window(message.get('dialog_id'), token)
    if (authority.fullscreen_attempt is not None or not owner._current(*args)
            or not registered or registered['role'] != 'loading'
            or not row or row['phase'] != 'AV_STARTED'
            or not owner.owns_instance(*args, row['native_instance'])
            or not window or not window['visible'] or not window['matching']
            or type(authority.gui_state['gui_generation']) is not int
            or authority.gui_state['gui_user_intent'] != authority.selection_gui_intent):
        return {'tracked': False}
    authority.loading_close = dict(args=args, token=token, dialog_id=message['dialog_id'],
        instance=row['native_instance'], native_intent=row['user_intent'],
        generation=authority.gui_state['gui_generation'], active_window=window['active_window'],
        released=False, hidden=False)
    authority._handoff_note(args[2], 'WINDOW_CLOSE', 'OWNED_LOADING_VISIBLE', 0)
    return {'tracked': True}


def handle_close_window(authority, message, row, args):
    owner = authority.owner
    pending = authority.loading_close
    # A removed token alone proves nothing. Only this retained tracked
    # close receipt can acknowledge a lost reply, while the exact
    # request/native instance and original GUI intent remain current.
    if (pending and pending['released'] and pending['args'] == args
            and pending['token'] == message.get('token')
            and row and row['phase'] == 'AV_STARTED'
            and row['native_instance'] == pending['instance']
            and owner.owns_instance(*args, pending['instance'])
            and row['user_intent'] == pending['native_intent']
            and authority.native_epoch == authority.reservation_epoch
            and authority.gui_state['gui_user_intent'] == authority.selection_gui_intent):
        return {'closed': True}
    closed = owner.close_window(*args, message.get('token'))
    if closed and pending and pending['args'] == args and pending['token'] == message.get('token'):
        pending['released'] = True
        window = authority._loading_window(pending['dialog_id'], pending['token'])
        pending['hidden'] = bool(window and not window['visible']
            and window['active_window'] == pending['active_window'])
    return {'closed': closed}


def handle_return_to_menu(authority, message, _row, args):
    return {'accepted': authority.owner.user_action(*args, message.get('native_instance'), 'return_to_menu')}


def handle_claim_fullscreen(authority, message, _row, args):
    return {'claimed': authority.owner.claim_fullscreen(*args, message.get('native_instance'))}


def handle_request_fullscreen(authority, message, row, args):
    owner = authority.owner
    instance = message.get('native_instance')
    gui = authority.gui_state
    return_window_id = message.get('return_window_id')
    if return_window_id is not None:
        if type(return_window_id) is not int or not 13000 <= return_window_id <= 13099:
            raise ValueError('Bounded Python window id required for return anchor')
    if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
            or type(gui['gui_generation']) is not int or type(authority.selection_gui_intent) is not int
            or gui['gui_user_intent'] != authority.selection_gui_intent
            or not owner.claim_fullscreen(*args, instance)):
        return {'queued': False}
    command = dict(native_instance=instance, request_id=args[2],
                   selection_epoch=authority.reservation_epoch,
                   gui_generation=gui['gui_generation'], gui_user_intent=authority.selection_gui_intent)
    if return_window_id is not None and authority.return_anchor_protocol == 1:
        command['return_window_id'] = return_window_id
    authority.fullscreen_attempt = dict(args=args, instance=instance, generation=gui['gui_generation'],
        gui_intent=authority.selection_gui_intent, native_intent=row['user_intent'],
        owner_intent=owner.user_intent, started=authority._now(), retried=False,
        return_window_id=return_window_id)
    authority._handoff_note(args[2], 'REQUEST', 'CONDITIONAL_NATIVE_COMMAND', 1)
    result = authority.native.fullscreen(command)
    return {'queued': isinstance(result, dict) and result.get('queued') is True}


def handle_confirm_fullscreen(authority, message, row, args):
    owner = authority.owner
    instance = message.get('native_instance')
    # A caller-controlled visibility bool is not a native GUI receipt.
    actual = authority.gui_state.get('fullscreen_instance') == instance
    was_confirmed = bool(owner.desired and owner.desired['fullscreen_confirmed'])
    confirmed = owner.confirm_fullscreen(*args, instance, actual)
    if confirmed and not was_confirmed:
        authority._handoff_note(args[2], 'CONFIRM', 'NATIVE_INSTANCE_RECEIPT',
            2 if authority.fullscreen_attempt and authority.fullscreen_attempt['retried'] else 1)
    elif not confirmed:
        authority._retry_retired_loading_fullscreen(args, instance, row)
    return {'confirmed': confirmed}


def handle_pause(authority, message, row, args):
    owner = authority.owner
    instance = message.get('native_instance')
    if not row or row['native_instance'] != instance:
        return {'queued': False}
    if message['operation'] == 'acquire_pause':
        action = owner.acquire_pause(*args, instance, message.get('token'), row['paused'])
    else:
        action = owner.release_pause(*args, instance, message.get('token'))
    return {'queued': bool(action and authority._control(row, action['action'], message.get('token')))}
