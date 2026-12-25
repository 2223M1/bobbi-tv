"""Startup wait, session ownership, fullscreen handoff, preparation intake, and terminal reconciliation."""
import hashlib as _default_hashlib
from json import dumps as _default_json_dumps, loads as _default_loads
import re as _default_re
from threading import Thread as _default_thread
from urllib.parse import urlsplit as _default_urlsplit
from uuid import uuid4 as _default_uuid4

from bobbi_core.ui_properties import PlaybackProperties

from . import (
    ACTIVE_PLAYER_SESSION_PROPERTY,
    HANDOFF_CONFIRMATION_POLL_MS,
    HANDOFF_CONFIRMATION_TIMEOUT_SECONDS,
    PLAYBACK_START_TIMEOUT_SECONDS,
    PLAYNEXT_ACTION_PROPERTY,
    TERMINAL_RECONCILIATION_SECONDS,
    VIDEO_FULLSCREEN_CHECK,
    clear_property_fn,
    env_get,
    env_value,
    get_kodilog,
    get_monotonic_fn,
    get_notification,
    get_property_fn,
    get_setting_fn,
    get_sleep_fn,
    get_translation_fn,
    get_visibility_fn,
    get_xbmc,
    set_property_fn,
)
from .scrobble_sync import stop_scrobblers


def _close_busy_dialog(env):
    def _load():
        from lib.utils.kodi.utils import close_busy_dialog
        return close_busy_dialog
    return env_get(env, 'close_busy_dialog', _load)


def _close_all_dialog(env):
    def _load():
        from lib.utils.kodi.utils import close_all_dialog
        return close_all_dialog
    return env_get(env, 'close_all_dialog', _load)


def _execute_builtin(env):
    def _load():
        from lib.utils.kodi.utils import execute_builtin
        return execute_builtin
    return env_get(env, 'execute_builtin', _load)


def _action_url_run(env):
    def _load():
        from lib.utils.kodi.utils import action_url_run
        return action_url_run
    return env_get(env, 'action_url_run', _load)


def _build_url(env):
    def _load():
        from lib.utils.kodi.utils import build_url
        return build_url
    return env_get(env, 'build_url', _load)


def _get_addon_handle(env):
    def _load():
        from lib.utils.kodi.utils import get_addon_handle
        return get_addon_handle
    return env_get(env, 'get_addon_handle', _load)


def _set_resolved_url(env):
    def _load():
        from xbmcplugin import setResolvedUrl
        return setResolvedUrl
    return env_get(env, 'setResolvedUrl', _load)


def _list_item_cls(env):
    def _load():
        from xbmcgui import ListItem
        return ListItem
    return env_get(env, 'ListItem', _load)


def _dialog_cls(env):
    def _load():
        from xbmcgui import Dialog
        return Dialog
    return env_get(env, 'Dialog', _load)


def _make_listing(env):
    def _load():
        from lib.utils.general.utils import make_listing
        return make_listing
    return env_get(env, 'make_listing', _load)


def _set_watched_file(env):
    def _load():
        from lib.utils.general.utils import set_watched_file
        return set_watched_file
    return env_get(env, 'set_watched_file', _load)


def activate_playback_session(player, env=None):
    cancel = getattr(player, '_cinema_cancel', None)
    if cancel is not None and cancel.is_set():
        return False
    re_mod = env_value(env, 're', _default_re)
    uuid4 = env_value(env, 'uuid4', _default_uuid4)
    active_prop = env_value(env, 'ACTIVE_PLAYER_SESSION_PROPERTY', ACTIVE_PLAYER_SESSION_PROPERTY)
    playnext_prop = env_value(env, 'PLAYNEXT_ACTION_PROPERTY', PLAYNEXT_ACTION_PROPERTY)
    request_id = player.data.get("request_id", "")
    player.playback_session_id = (request_id if player.data.get("selection_policy") == "exact"
                                  and isinstance(request_id, str)
                                  and re_mod.fullmatch(r"[0-9a-f]{32}", request_id) else uuid4().hex)
    player.data["playback_session_id"] = player.playback_session_id
    exact = player.data.get("selection_policy") == "exact"
    if exact:
        call = player.playback_client.call
        from bobbi_core.playback_request import context, data_identity, SelectionChanged
        read_snapshot = player.playback_client.read_snapshot
        try:
            snapshot = read_snapshot()
            if cancel is not None and cancel.is_set():
                return False
            if player.data.get('_parent_request_id'):
                parent = context(snapshot, player.data['_parent_request_id'], player.data.get('_selection_context'))
                if cancel is not None and cancel.is_set():
                    return False
                snapshot = call(dict(parent, operation='reserve_child',
                    token=player.data.get('_continuation_token'), child_request_id=player.playback_session_id,
                    selection_identity=data_identity(player.data),
                    **({'account_scope': player.data.get('_account')} if player.data.get('_next_recheck') else {})))
                player._owner_context = context(snapshot, player.playback_session_id)
            else:
                player._owner_context = context(snapshot, player.playback_session_id, player.data.get('_selection_context'))
        except SelectionChanged as error:
            get_kodilog(env)('[CINEMA-NEXT] SESSION_RESERVATION_REJECTED ' + type(error).__name__, level=get_xbmc(env).LOGWARNING)
            player._was_superseded = True
            return False
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            if cancel is not None and cancel.is_set():
                return False
            get_kodilog(env)('[CINEMA-NEXT] SESSION_CONTROL_UNAVAILABLE ' + type(error).__name__, level=get_xbmc(env).LOGWARNING)
            player._preav_control_error = '播放控制暂时不可用，请返回选源重试。'
            get_notification(env)(player._preav_control_error, time=5000)
            return False
    if cancel is not None and cancel.is_set():
        return False
    set_property = set_property_fn(env)
    if exact:
        set_property(active_prop, player.playback_session_id)
        set_property(PlaybackProperties.SELECTION, player.playback_session_id)
        return True
    set_property(active_prop, player.playback_session_id)
    clear_property = clear_property_fn(env)
    clear_property(playnext_prop)
    clear_property(PlaybackProperties.TERMINAL)
    get_kodilog(env)(f"[PLAYER] Activated playback session {player.playback_session_id[:8]}")
    return True


def owns_playback_session(player, env=None) -> bool:
    if getattr(player, 'data', {}).get('selection_policy') == 'exact':
        owned_state = player.playback_client.owned_state
        try:
            snapshot = owned_state(player.playback_session_id)
            original = getattr(player, '_owner_context', None)
            if original and any(snapshot.get(key) != original.get(key) for key in ('boot_id', 'epoch')):
                return False
            observed = snapshot.get('observed') or {}
            pinned = getattr(player, '_native_instance', None)
            if pinned and observed and observed.get('native_instance') != pinned:
                return False
            return True
        except OSError as error:
            get_kodilog(env)('[CINEMA-OWNER] SNAPSHOT_UNAVAILABLE ' + type(error).__name__, level=get_xbmc(env).LOGWARNING)
            return False
        except (ValueError, RuntimeError):
            return False
    active_prop = env_value(env, 'ACTIVE_PLAYER_SESSION_PROPERTY', ACTIVE_PLAYER_SESSION_PROPERTY)
    return bool(player.playback_session_id) and (
        get_property_fn(env)(active_prop) == player.playback_session_id
    )


def consume_next_dialog_action(player, env=None) -> bool:
    playnext_prop = env_value(env, 'PLAYNEXT_ACTION_PROPERTY', PLAYNEXT_ACTION_PROPERTY)
    raw_action = get_property_fn(env)(playnext_prop)
    if not raw_action:
        return False
    loads = env_value(env, 'loads', _default_loads)
    try:
        payload = loads(raw_action)
    except (TypeError, ValueError):
        get_kodilog(env)(f"[PLAYNEXT] Ignoring unscoped action payload: {raw_action!r}")
        return False
    if not isinstance(payload, dict) or payload.get("action") != "next_episode":
        return False
    if payload.get("session_id") != player.playback_session_id:
        return False
    clear_property_fn(env)(playnext_prop)
    return True


def release_playback_session(player, env=None):
    if not player._owns_playback_session():
        return
    clear_property = clear_property_fn(env)
    clear_property(env_value(env, 'PLAYNEXT_ACTION_PROPERTY', PLAYNEXT_ACTION_PROPERTY))
    clear_property(env_value(env, 'ACTIVE_PLAYER_SESSION_PROPERTY', ACTIVE_PLAYER_SESSION_PROPERTY))


def check_volume(player, env=None):
    try:
        get_setting = get_setting_fn(env)
        if not get_setting("volume_check_enabled") or get_visibility_fn(env)("Player.Muted"):
            return True
        threshold = int(get_setting("volume_check_threshold", 50))
        json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
        loads = env_value(env, 'loads', _default_loads)
        request = {
            "jsonrpc": "2.0",
            "method": "Application.GetProperties",
            "params": {"properties": ["volume"]},
            "id": 1,
        }
        json_query = get_xbmc(env).executeJSONRPC(json_dumps(request))
        response = loads(json_query)
        volume = response.get("result", {}).get("volume", 0)
        if volume > threshold:
            _execute_builtin(env)(f"SetVolume({threshold})")
            translation = get_translation_fn(env)
            get_notification(env)(
                translation(90221) % threshold,
                heading=translation(90220),
                time=3000,
            )
        return True
    except Exception as e:
        get_kodilog(env)(f"Error checking volume: {e}")
        return True


def startup_timeout_seconds(player, env=None):
    urlsplit = env_value(env, 'urlsplit', _default_urlsplit)
    timeout = env_value(env, 'PLAYBACK_START_TIMEOUT_SECONDS', PLAYBACK_START_TIMEOUT_SECONDS)
    if (player.data.get('selection_policy') == 'exact' and player.data.get('is_torrent')
            and urlsplit(player.url or '').netloc == 'plugin.video.bobbi.torrent'):
        from bobbi_core.torrent_startup import budgets
        from bobbi_torrent.backend import load_config
        settings = load_config()
        return budgets(settings['metadata_seconds'], settings['buffering_seconds'])['total']
    return timeout


def wait_for_video_start(player, env=None):
    """Wait for this session only; failed child resolvers must not spin forever."""
    monotonic = get_monotonic_fn(env)
    sleep = get_sleep_fn(env)
    kodilog = get_kodilog(env)
    loads = env_value(env, 'loads', _default_loads)

    deadline = monotonic() + player._startup_timeout_seconds()
    while True:
        if not player._owns_playback_session():
            if player.data.get('selection_policy') == 'exact' and monotonic() < deadline:
                owned_state = player.playback_client.owned_state
                try:
                    receipt = player._read_startup_failure()
                    if receipt and not player._cinema_cancel.is_set():
                        player._startup_failure_receipt = receipt
                        player._startup_failed_for_reselect = True
                        player._startup_failure_category = 'native_startup_error'
                        if player.on_error:
                            player.on_error()
                        return False
                    owned_state(player.playback_session_id)
                except OSError:
                    sleep(100)
                    continue
                except (ValueError, RuntimeError):
                    pass
                else:
                    kodilog('[CINEMA-OWNER] STARTUP_OBSERVATION_RECONCILED', level=get_xbmc(env).LOGINFO)
                    continue
            kodilog('[CINEMA-OWNER] STARTUP_SELECTION_REPLACED_OR_UNAVAILABLE', level=get_xbmc(env).LOGWARNING)
            player._was_superseded = True
            return False

        cancelled = getattr(player, '_cinema_cancel', None)
        failed = bool(cancelled and cancelled.is_set())
        failed = failed or (player.data.get("selection_policy") == "exact" and
                            get_property_fn(env)(PlaybackProperties.CANCEL) == player.playback_session_id)
        try:
            if player.data.get('selection_policy') == 'exact':
                owned_state = player.playback_client.owned_state
                owner_snapshot = owned_state(player.playback_session_id)
                terminal = owner_snapshot.get('terminal') or {}
                resolver_failure = (owner_snapshot.get('desired') or {}).get('resolver_failure') or {}
                if resolver_failure.get('request_id') == player.playback_session_id:
                    player._startup_failure_category = resolver_failure.get('category')
                    player._startup_failed_for_reselect = player._startup_failure_category not in ('cancelled', 'aborted')
                    failed = True
                if terminal.get('request_id') == player.playback_session_id and terminal.get('reason') == 'ERROR':
                    player._startup_failed_for_reselect = True
                failed = failed or (terminal.get('request_id') == player.playback_session_id
                                    and terminal.get('reason') in ('STOP', 'ERROR', 'CANCEL', 'SUPERSEDED'))
            else:
                terminal = loads(get_property_fn(env)(PlaybackProperties.TERMINAL) or '{}')
                failed = failed or (isinstance(terminal, dict)
                                    and terminal.get('session') == player.playback_session_id
                                    and terminal.get('end') is False)
        except (OSError, RuntimeError, ValueError, TypeError):
            pass

        if getattr(player, '_startup_failure_category', None) == 'prepared_ready':
            aborted = player.kodi_monitor.abortRequested()
            user_cancelled = bool(cancelled and cancelled.is_set()) or (
                get_property_fn(env)(PlaybackProperties.CANCEL) == player.playback_session_id)
            if not aborted and not user_cancelled:
                kodilog('[PLAYER] same-file 115 ready; BT resolver closed', level=get_xbmc(env).LOGINFO)
                if player.on_error:
                    player.on_error()
                aborted = player.kodi_monitor.abortRequested()
                user_cancelled = bool(cancelled and cancelled.is_set()) or (
                    get_property_fn(env)(PlaybackProperties.CANCEL) == player.playback_session_id)
                if not aborted and not user_cancelled:
                    return False
            player._startup_failure_category = 'aborted' if aborted else 'cancelled'
            player._startup_failed_for_reselect = False
            failed = True

        if failed or player.kodi_monitor.abortRequested() or monotonic() >= deadline:
            if not failed and monotonic() >= deadline:
                player._startup_failure_category = 'startup_timeout'
                player._startup_failed_for_reselect = not player.kodi_monitor.abortRequested()
                kodilog('[PLAYER] bounded startup budget exhausted', level=get_xbmc(env).LOGWARNING)
            if cancelled:
                cancelled.set()
            kodilog('[PLAYER] startup failed or cancelled; closing own resolver', level=get_xbmc(env).LOGWARNING)
            if player.on_error:
                player.on_error()
            if player.data.get("selection_policy") == "exact":
                player.cancel_playback()
            return False

        if player.isPlayingVideo() and player._matches_requested_playback():
            return True
        if player.data.get('selection_policy') == 'exact' and player.data.get('is_torrent'):
            player.start_cinema_preparation(pre_start=True)
        if getattr(player, "on_progress", None):
            player.on_progress()
        sleep(100)


def read_startup_failure(player):
    """Recover a child-bound PRE_AV error without restoring control rights."""
    call = player.playback_client.call
    startup_failure = player.playback_client.startup_failure
    original = getattr(player, '_owner_context', None)
    if not isinstance(original, dict) or not all(k in original for k in ('boot_id', 'epoch', 'request_id')):
        return None
    query = dict(original)
    if not query.get('file_identity'):
        snapshot = call({'operation': 'snapshot'})
        desired = snapshot.get('desired') if isinstance(snapshot, dict) else None
        if (not isinstance(desired, dict)
                or snapshot.get('boot_id') != query['boot_id']
                or snapshot.get('epoch') != query['epoch']
                or desired.get('epoch') != query['epoch']
                or desired.get('request_id') != query['request_id']
                or desired.get('file_bound') is not True
                or desired.get('start_claimed') is not True):
            return None
        identity, selection = desired.get('file_identity'), desired.get('selection_identity')
        if (not isinstance(identity, str) or not 0 < len(identity) <= 1024
                or not isinstance(selection, str) or not selection
                or not identity.startswith(selection + '|')):
            return None
        query['file_identity'] = identity
    scope = getattr(player, 'data', {}).get('_account')
    return startup_failure(query, account_scope=scope) if scope is not None else startup_failure(query)


def matches_requested_playback(player):
    """Do not confuse another video with the selected request's stream."""
    if player.data.get("selection_policy") != "exact":
        return True
    try:
        owned_state = player.playback_client.owned_state
        snapshot = owned_state(player.playback_session_id)
        observed = snapshot.get('observed')
        if (not observed or observed['request_id'] != player.playback_session_id
                or not observed.get('av_started')):
            return False
        instance = observed['native_instance']
        pinned = getattr(player, '_native_instance', None)
        if pinned is not None and pinned != instance:
            return False
        player._native_instance = instance
        return True
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
        return False


def handle_playback_start(player, env=None):
    monotonic = get_monotonic_fn(env)
    kodilog = get_kodilog(env)
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    hashlib_mod = env_value(env, 'hashlib', _default_hashlib)

    began = monotonic()
    session = player.playback_session_id
    cancel_event = getattr(player, '_cinema_cancel', None)
    exact = player.data.get('selection_policy') == 'exact'
    stage = 'MEDIA_OBSERVATION'

    def same_request():
        return (player.playback_session_id == session and player._cinema_cancel is cancel_event
                and (cancel_event is None or not cancel_event.is_set()))

    def note(reason):
        marker = (stage, reason)
        if getattr(player, '_presentation_note', None) != marker:
            player._presentation_note = marker
            kodilog('[CINEMA-HANDOFF] request={} stage={} result={}'.format(
                session[:8], stage, reason), level=get_xbmc(env).LOGINFO)

    def deferred(reason):
        if player.playback_session_id != session or player._cinema_cancel is not cancel_event:
            return False
        player._presentation_finished = True
        if player.playback_session_id == session and player._cinema_cancel is cancel_event:
            player._presentation_result = dict(request_id=session,
                native_instance=getattr(player, '_native_instance', None),
                phase='DEFERRED', stage=stage, reason=reason)
        note(reason)
        callback = getattr(player, 'on_presentation_deferred', None)
        if callback:
            try:
                callback()
            except Exception:
                note('OWNED_WINDOW_RETIREMENT_UNAVAILABLE')
        try:
            remaining = getattr(player, '_presentation_deadline', began) - monotonic()
            current = False
            if (remaining > 0 and player.playback_session_id == session and player._cinema_cancel is cancel_event
                    and not cancel_event.is_set()):
                from bobbi_core.playback_request import context
                call = player.playback_client.call
                state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
                args = context(state, session)
                current = (same_request() and monotonic() < player._presentation_deadline
                    and all(args.get(k) == (getattr(player, '_owner_context', None) or {}).get(k)
                            for k in ('boot_id', 'epoch', 'request_id')))
        except Exception:
            current = False
        if current:
            player._record_cinema_handoff('DEFERRED')
            set_property_fn(env)(PlaybackProperties.PRESENTATION_STATUS, '视频正在播放，可通过播放控制返回视频')
            try:
                from lib.utils.kodi.utils import notification
                notification('视频正在播放，可通过播放控制返回视频', heading='波比TV', time=4000)
            except Exception:
                pass
        return True

    try:
        if not same_request():
            return False
        if not getattr(player, '_media_started', False):
            if (not player._owns_playback_session() or not player.isPlayingVideo()
                    or not player._matches_requested_playback()):
                return False
            player._media_started = True
        if not getattr(player, '_start_notified', False):
            player._start_notified = True
            player._presentation_deadline = began + 3.0
            player._presentation_attempts = 0
            player._presentation_next_at = 0.0
            if exact:
                player._presentation_result = dict(request_id=session,
                    native_instance=getattr(player, '_native_instance', None), phase='ATTEMPTING')
                set_property_fn(env)(PlaybackProperties.STARTED, json_dumps({
                    "request_id": session,
                    "url_sha256": hashlib_mod.sha256(player.getPlayingFile().split("|", 1)[0].encode("utf-8")).hexdigest(),
                    "ids": player.data.get("ids", {}), "tv_data": player.data.get("tv_data", {}),
                    "source_info_hash": player.data.get("info_hash") or player.data.get("prepared_source_info_hash", ""),
                }))
        elif not exact:
            return True
        if exact:
            if getattr(player, '_handoff_confirmed', False) or getattr(player, '_presentation_finished', False):
                return True
            if (monotonic() >= player._presentation_deadline or player._presentation_attempts >= 4):
                return deferred('BUDGET_EXHAUSTED')
            if monotonic() < player._presentation_next_at:
                return True
            player._presentation_attempts += 1
            player._presentation_next_at = monotonic() + .05
        stage = 'LOADING_RETIREMENT'
        if not getattr(player, '_presentation_loading_retired', False):
            ready = (player.on_started(deadline=player._presentation_deadline) if exact else player.on_started()) if player.on_started else True
            if ready is False:
                if exact and monotonic() >= player._presentation_deadline:
                    return deferred('BUDGET_EXHAUSTED')
                note('PENDING')
                return True
            player._presentation_loading_retired = True
        if exact:
            from bobbi_core.playback_request import context
            call = player.playback_client.call
            stage = 'OWNER_READ'
            if not same_request():
                return False
            remaining = player._presentation_deadline - monotonic()
            if remaining <= 0:
                return deferred('BUDGET_EXHAUSTED')
            state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
            if not same_request():
                return False
            args = context(state, session)
            original = getattr(player, '_owner_context', None)
            observed = state.get('observed') or {}
            instance = observed.get('native_instance')
            if (not original or any(args.get(k) != original.get(k) for k in ('boot_id', 'epoch', 'request_id'))
                    or observed.get('request_id') != session or not observed.get('av_started')
                    or not instance or (getattr(player, '_native_instance', None) not in (None, instance))):
                return deferred('OWNER_CHANGED')
            player._native_instance = instance
            if monotonic() >= player._presentation_deadline:
                return deferred('BUDGET_EXHAUSTED')
            stage = 'FULLSCREEN_ADMISSION'
            if player.data.get('_retry_after_failed_source') and not getattr(player, '_retired_play_failure', False):
                from lib.gui.playback_failure import retire_stock_error
                player._retired_play_failure = retire_stock_error()
            if not (state.get('desired') or {}).get('fullscreen_requested'):
                player._record_cinema_handoff('ATTEMPTING')
                remaining = player._presentation_deadline - monotonic()
                if remaining <= 0:
                    return deferred('BUDGET_EXHAUSTED')
                req_msg = dict(args, operation='request_fullscreen', native_instance=instance)
                rwid = player.data.get('_return_window_id')
                if type(rwid) is int and 13000 <= rwid <= 13099:
                    req_msg['return_window_id'] = rwid
                requested = call(req_msg, timeout=min(.3, remaining))
                if not same_request():
                    return False
                if monotonic() >= player._presentation_deadline:
                    return deferred('BUDGET_EXHAUSTED')
                if requested.get('queued') is not True:
                    return deferred('REJECTED')
                note('QUEUED')
            else:
                note('ALREADY_ADMITTED')
            player._record_cinema_handoff('ADMITTED')
            stage = 'FULLSCREEN_RECEIPT'
            confirmed = player._confirm_cinema_fullscreen(session, cancel_event)
            if not same_request():
                return False
            if monotonic() >= player._presentation_deadline:
                return deferred('BUDGET_EXHAUSTED')
            if confirmed is True:
                player._handoff_confirmed = True
                player._presentation_finished = True
                player._record_cinema_handoff('CONFIRMED')
                set_property_fn(env)(PlaybackProperties.PRESENTATION_STATUS, '')
                callback = getattr(player, 'on_handoff', None)
                if callback:
                    callback()
                kodilog('[CINEMA-HANDOFF] target video and fullscreen confirmed '
                        + player.playback_session_id[:8], level=get_xbmc(env).LOGINFO)
                return True
            if confirmed is False:
                return deferred('NOT_CONFIRMED')
            note('UNAVAILABLE')
            return True
        return True
    except OSError:
        note('UNAVAILABLE')
        return bool(getattr(player, '_media_started', False))
    except Exception:
        note('REJECTED')
        if exact and getattr(player, '_media_started', False):
            return deferred('REJECTED')
        return False


def record_cinema_handoff(player, phase, env=None):
    set_property = set_property_fn(env)
    get_visibility = get_visibility_fn(env)
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    check = env_value(env, 'video_fullscreen_check', VIDEO_FULLSCREEN_CHECK)
    result = getattr(player, '_presentation_result', None) or {}
    if result.get('request_id') != player.playback_session_id:
        result = {}
    player._presentation_result = dict(result, request_id=player.playback_session_id,
        native_instance=getattr(player, '_native_instance', None), phase=phase)
    set_property(PlaybackProperties.HANDOFF, json_dumps({
        'request_id': player.playback_session_id, 'phase': phase,
        'fullscreen': bool(get_visibility(check)),
    }))


def confirm_cinema_fullscreen(player, session, cancel_event, env=None):
    """Observe one requested transition; never reactivate after user returns."""
    monotonic = get_monotonic_fn(env)
    sleep = get_sleep_fn(env)
    timeout_s = env_value(env, 'HANDOFF_CONFIRMATION_TIMEOUT_SECONDS', HANDOFF_CONFIRMATION_TIMEOUT_SECONDS)
    poll_ms = env_value(env, 'HANDOFF_CONFIRMATION_POLL_MS', HANDOFF_CONFIRMATION_POLL_MS)

    ticks = int(timeout_s * 1000 / poll_ms)
    deadline = min(monotonic() + timeout_s,
                   getattr(player, '_presentation_deadline', monotonic() + timeout_s))
    for tick in range(ticks + 1):
        if (player.playback_session_id != session or player._cinema_cancel is not cancel_event
                or player._cinema_cancel.is_set() or not player.isPlayingVideo()):
            return False
        from bobbi_core.playback_request import context
        call = player.playback_client.call
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
            if (player.playback_session_id != session or player._cinema_cancel is not cancel_event
                    or cancel_event.is_set() or monotonic() >= deadline):
                return False
            args = context(state, session)
            observed = state.get('observed') or {}
            original = getattr(player, '_owner_context', None)
            if (not original or any(args.get(k) != original.get(k) for k in ('boot_id', 'epoch', 'request_id'))
                    or observed.get('native_instance') != getattr(player, '_native_instance', None)
                    or observed.get('request_id') != session or not observed.get('av_started')):
                return False
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            confirmed = call(dict(args, operation='confirm_fullscreen',
                                  native_instance=player._native_instance), timeout=min(.3, remaining)).get('confirmed')
        except OSError:
            return None
        if (player.playback_session_id != session or player._cinema_cancel is not cancel_event
                or cancel_event.is_set() or monotonic() >= deadline):
            return False
        if confirmed is True:
            return True
        if monotonic() >= deadline:
            return False
        if tick < ticks:
            sleep(min(poll_ms, max(1, int((deadline - monotonic()) * 1000))))
    return False


def update_playback_progress(player, env=None):
    monotonic = get_monotonic_fn(env)
    kodilog = get_kodilog(env)
    try:
        player.total_time = player.getTotalTime()
        player.current_time = player.getTime()
        if player.total_time and player.total_time > 0:
            player.watched_percentage = round(float(player.current_time / player.total_time * 100), 1)
            player.data["progress"] = player.watched_percentage
            player.data["current_time"] = player.current_time
            player.data["total_time"] = player.total_time
            player._progress_observed_at = monotonic()
            player._simkl_resume_playback_observed = True
            player._trakt_resume_playback_observed = True
            checkpoint = getattr(player, '_file_checkpoint', None)
            if (checkpoint and checkpoint.due(player._progress_observed_at, player.current_time, player.total_time,
                                               paused=get_visibility_fn(env)('Player.Paused'))
                    and not player._cinema_cancel.is_set() and player._matches_requested_playback()):
                from lib.services.playback_history import submit_native
                submit_native(player.data, reason='PROGRESS', profile_binding=player._file_history_binding)
    except Exception as e:
        kodilog(f"Error updating playback progress: {e}")


def handle_playback_stop(player, env=None):
    kodilog = get_kodilog(env)
    if getattr(player, '_transport_parent_queued', False):
        player.data.update(terminal_reason='STOP', completed=False)
        if player.data.get('_pan_file') or not player._is_trakt_tracking_excluded():
            from lib.services.playback_history import submit_native
            submit_native(player.data, deferred=True, save=_set_watched_file(env),
                          profile_binding=getattr(player, '_file_history_binding', None))
        return
    kodilog("[PLAYER] handle_playback_stop entered")
    if player.data.get('selection_policy') == 'exact':
        player.data['terminal_reason'] = getattr(player, '_terminal_reason', 'UNKNOWN')
        player.data['completed'] = player.data['terminal_reason'] == 'NATURAL_EOF'
        kodilog('[CINEMA-TERMINAL] ' + player.data['terminal_reason'], level=get_xbmc(env).LOGINFO)

    stop_scrobblers(player, env=env)

    if player.data.get('_pan_file') or not player._is_trakt_tracking_excluded():
        player._cinema_phase('HISTORY_SAVE_BEGIN')
        from lib.services.playback_history import submit_native
        submit_native(player.data, deferred=True, save=_set_watched_file(env),
                      profile_binding=getattr(player, '_file_history_binding', None))
        player._cinema_phase('HISTORY_SAVE_END')

    if player.data.get('selection_policy') != 'exact':
        _close_busy_dialog(env)()
        clear_property_fn(env)(PlaybackProperties.NEXT_DIALOG_ACTION)
    kodilog("[PLAYER] handle_playback_stop completed")


def offer_terminal_actions(player, env=None):
    if (player.data.get('selection_policy') != 'exact'
            or getattr(player, '_transport_parent_queued', False)
            or getattr(player, '_cinema_natural_queued', False)
            or getattr(player, '_terminal_reason', 'UNKNOWN') not in ('ERROR', 'UNKNOWN', 'NATURAL_EOF')):
        return
    episode = player.data.get('mode') in ('tv', 'anime', 'episode')
    ended = getattr(player, '_terminal_reason', 'UNKNOWN') == 'NATURAL_EOF'
    if ended and (not episode or not player.data.get('cinema_continuity')):
        return
    session = player.playback_session_id

    def current():
        return (player.playback_session_id == session and not player.kodi_monitor.abortRequested()
                and not get_xbmc(env).Player().isPlaying() and player._owns_playback_session())

    from lib.gui.terminal_actions import choose
    selected = choose(current, episode, ended)
    if selected == 'sources' and current():
        _execute_builtin(env)(_action_url_run(env)('search', mode=player.data.get('mode', 'movies'),
            query=player.data.get('query') or player.data.get('title', ''), ids=player.data.get('ids', {}),
            tv_data=player.data.get('tv_data', {}), media_type=player.data.get('media_type', ''),
            force_select=True, rescrape=True))
    elif selected == 'episodes' and current():
        target = _build_url(env)('show_episodes_details', mode='tv', ids=player.data.get('ids', {}),
            tv_name=player.data.get('query') or player.data.get('title', ''),
            season=(player.data.get('tv_data') or {}).get('season', 1),
            media_type=player.data.get('media_type', 'tv'))
        _execute_builtin(env)('ActivateWindow(videos,%s,return)' % target)


def record_started_history(player):
    if not getattr(player, '_cinema_history_pending', False):
        return
    player._cinema_history_pending = False
    if player._owns_playback_session() and player._matches_requested_playback():
        from lib.services.playback_history import capture_start
        captured = capture_start(player.data, player.playback_client, getattr(player, '_owner_context', None),
                                 getattr(player, '_native_instance', None), getattr(player, '_file_history_binding', None))
        player._cinema_phase('START_FACTS_CAPTURED' if captured else 'START_FACTS_UNAVAILABLE')
        player._cinema_phase('START_HISTORY_BEGIN')
        player.mark_watched(player.data)
        if player.data.get('_pan_file') and player.data.get('_file_history') and player._file_history_binding is not None:
            from bobbi_core.playback_completion import FileProgressCheckpoint
            player._file_checkpoint = FileProgressCheckpoint()
        player._cinema_phase('START_HISTORY_END')


def start_cinema_preparation(player, pre_start=False, env=None):
    if player.data.get('direct_source') and not player.data.get('is_torrent'):
        return
    monotonic = get_monotonic_fn(env)
    loads = env_value(env, 'loads', _default_loads)
    re_mod = env_value(env, 're', _default_re)
    Thread = env_value(env, 'Thread', _default_thread)

    attempts = getattr(player, '_cinema_prepare_attempts', 0)
    if (getattr(player, '_cinema_prepare_sent', False) or getattr(player, '_cinema_prepare_blocked', False)
            or getattr(player, '_cinema_prepare_inflight', None) is not None or attempts >= 6
            or monotonic() < getattr(player, '_cinema_prepare_due', 0)):
        return
    cancel = getattr(player, '_cinema_cancel', None)
    if (cancel is None or cancel.is_set()
            or get_property_fn(env)(PlaybackProperties.CANCEL) == player.playback_session_id
            or not player._owns_playback_session()):
        return
    try:
        from bobbi_core.preparation_client import source_intent, advance_intent
        target_prop = PlaybackProperties.PREPARATION_TARGET if pre_start else PlaybackProperties.TARGET
        target = loads(get_property_fn(env)(target_prop) or '{}')
        selected_hash = player.data.get('info_hash')
        selected_hash = (selected_hash.lower() if isinstance(selected_hash, str)
                         and re_mod.fullmatch(r'[0-9a-fA-F]{40}', selected_hash) else None)
        if pre_start and selected_hash is None and isinstance(target, dict):
            from lib.utils.player.utils import _jacktorr_base32_transport_hash
            provider_hash = player.data.get('info_hash')
            if (target.get('request_id') == player.playback_session_id
                    and target.get('session') == player.playback_session_id
                    and player.data.get('request_id') == player.playback_session_id
                    and _jacktorr_base32_transport_hash(provider_hash,
                        player.data.get('magnet') or player.data.get('url'))):
                import base64
                selected_hash = base64.b32decode(provider_hash.upper()).hex()
        if pre_start and (not player.data.get('is_torrent') or not isinstance(target, dict)
                or selected_hash is None or target.get('source_info_hash') != selected_hash):
            if isinstance(target, dict) and target.get('request_id') == player.playback_session_id:
                player._preparation_diagnostic('EARLY_SOURCE_HASH_MISMATCH')
            return
        intent = (getattr(player, '_cinema_prepare_intent', None) or source_intent(player.data, target)
                  or (None if pre_start else advance_intent(player.data)))
    except (ValueError, TypeError):
        return
    if intent is None:
        if isinstance(target, dict) and target.get('request_id') == player.playback_session_id:
            player._preparation_diagnostic('SOURCE_INTENT_FIELDS_REJECTED')
        return
    player._cinema_prepare_intent = intent
    prepared_session = getattr(player, 'prepared_session', None)
    if prepared_session is None:
        return
    player._cinema_prepare_attempts = attempts + 1
    player._cinema_prepare_due = monotonic() + min(30, 2 ** (attempts + 1))
    job = player._cinema_prepare_inflight = object()
    session, cancel = player.playback_session_id, player._cinema_cancel

    def current_session():
        return (player._cinema_cancel is cancel and not cancel.is_set()
                and player.playback_session_id == session and player._owns_playback_session()
                and get_property_fn(env)(PlaybackProperties.CANCEL) != session)

    def submit():
        try:
            if not current_session():
                return
            account = prepared_session.capture_account(player.data, allow_capture=not attempts)
            result = None
            allow_submit = not attempts
            if attempts:
                result = prepared_session.call('status', {'request_id': intent['request_id']}, expected_account=account)
                allow_submit = (isinstance(result, dict) and result.get('request_id') == intent['request_id']
                                and result.get('state') == 'absent')
            if not current_session():
                return
            if allow_submit:
                result = prepared_session.call('advance' if 'resource_id' in intent else 'prepare', intent, expected_account=account)
            if (not isinstance(result, dict) or result.get('request_id') != intent['request_id']
                    or result.get('state') not in ('queued', 'validating', 'accepted', 'failed')):
                player._preparation_diagnostic('INTENT_RECEIPT_UNAVAILABLE')
                return
            if current_session():
                player._cinema_prepare_ticket = result['request_id']
                player._cinema_prepare_sent = True
                get_kodilog(env)('[CINEMA-PREPARE] INTENT_ACCEPTED_NOT_CLOUD_READY request=' + session, level=get_xbmc(env).LOGINFO)
        except Exception as error:
            if getattr(error, 'code', '') == 'SELECTION_UNVERIFIED' and current_session():
                player._cinema_prepare_blocked = True
                player._preparation_diagnostic('SELECTION_UNVERIFIED_NOT_SUBMITTED')
                get_notification(env)('当前手选文件未自动存入 115，不影响继续观看。', heading='波比TV', time=5000)
            else:
                get_kodilog(env)('[CINEMA-PREPARE] ' + type(error).__name__, level=get_xbmc(env).LOGWARNING)
        finally:
            if player._cinema_prepare_inflight is job:
                player._cinema_prepare_inflight = None
            if (attempts == 5 and current_session() and not getattr(player, '_cinema_prepare_sent', False)
                    and not getattr(player, '_cinema_prepare_blocked', False)):
                player._preparation_diagnostic('INTENT_RETRY_EXHAUSTED')
                get_notification(env)('尚未确认是否已存入 115。可重新选择此片源检查，不会重复提交。',
                                      heading='波比TV', time=5000)
    try:
        Thread(target=submit, name='cinema-prepare-ipc', daemon=True).start()
    except RuntimeError:
        if player._cinema_prepare_inflight is job:
            player._cinema_prepare_inflight = None


def preparation_diagnostic(player, code, env=None):
    if getattr(player, '_cinema_prepare_diagnostic', None) != code:
        player._cinema_prepare_diagnostic = code
        get_kodilog(env)('[CINEMA-PREPARE] ' + code + ' request=' + player.playback_session_id,
                         level=get_xbmc(env).LOGWARNING)


def transport_note(player, event, state=None, error=None, elapsed_ms=None, env=None):
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    try:
        diagnostic = getattr(player, '_transport_diagnostics', None)
        if diagnostic is None:
            from lib.utils.player.transport_recovery import Diagnostics
            diagnostic = player._transport_diagnostics = Diagnostics(lambda row: get_kodilog(env)(
                '[CINEMA-TRANSPORT-DIAG] ' + json_dumps(row), level=get_xbmc(env).LOGINFO),
                request_id=getattr(player, 'playback_session_id', ''))
        diagnostic(event, state=state, error=error, elapsed_ms=elapsed_ms)
    except Exception:
        pass


def check_cinema_transport_recovery(player, env=None):
    if player.data.get('selection_policy') != 'exact':
        player._transport_note('ENTRY_POLICY')
        return
    if not player.data.get('is_torrent'):
        player._transport_note('ENTRY_NOT_BT')
        return
    if player.data.get('prepared_resource_id'):
        player._transport_note('ENTRY_PREPARED')
        return
    if not getattr(player, '_native_instance', None):
        player._transport_note('ENTRY_NO_INSTANCE')
        return
    if player._cinema_cancel.is_set():
        player._transport_note('ENTRY_CANCELLED')
        return
    player._transport_note('ENTRY_ACTIVE')
    get_visibility = get_visibility_fn(env)
    monotonic = get_monotonic_fn(env)
    from lib.utils.player.transport_recovery import Recovery, exact_context
    call = player.playback_client.call
    buffering = get_visibility('Player.Caching')
    recovery = getattr(player, '_transport_recovery', None)
    if recovery is None:
        if not buffering:
            player._transport_note('ENTRY_NOT_BUFFERING')
            return
        recovery = player._transport_recovery = Recovery(diagnostic=player._transport_note,
            session=getattr(player, 'prepared_session', None))
    context = getattr(player, '_transport_source_context', None)
    if context is None:
        try:
            snapshot = call({'operation': 'snapshot'})
            if any(snapshot.get(key) != player._owner_context.get(key) for key in ('boot_id', 'epoch')):
                player._transport_note('CONTEXT_OWNER_CHANGED')
                recovery.abandon()
                return
            context = exact_context(player.data, getattr(player, '_cinema_prepare_intent', None),
                                    snapshot, player._native_instance)
            player._transport_source_context = context
            player._transport_note('CONTEXT_READY' if context is not None else 'CONTEXT_REJECTED')
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            player._transport_note('CONTEXT_ERROR', error=error)
            recovery.reset_watch()
            return
    else:
        player._transport_note('CONTEXT_CACHED')
    recovery.tick(monotonic(), player.current_time, buffering,
        get_visibility('Player.Paused') or get_visibility('Player.Seeking'), context, call)


def check_cinema_stall(player, env=None):
    if (player.data.get('selection_policy') != 'exact' or player.data.get('is_torrent')
            or not player.url.startswith(('http://', 'https://', '/storage/videos/Clouddrive/'))):
        return False
    get_visibility = get_visibility_fn(env)
    monotonic = get_monotonic_fn(env)
    from lib.utils.player.direct_continuity import ProgressWatchdog
    watch = getattr(player, '_cinema_progress_watchdog', None)
    if watch is None:
        watch = player._cinema_progress_watchdog = ProgressWatchdog()
    suspended = get_visibility('Player.Paused') or get_visibility('Player.Seeking')
    if not watch.stalled(monotonic(), player.current_time, suspended):
        return False
    if not player._owns_playback_session() or not player._matches_requested_playback():
        return False
    player._cinema_end = False
    player._cinema_next_data = None
    get_kodilog(env)('[CINEMA-NEXT] DIRECT_PROGRESS_TIMEOUT_90S', level=get_xbmc(env).LOGWARNING)
    get_notification(env)('片源连续 90 秒无播放进度，已停止重试；请重新播放或更换片源', heading='波比TV', time=6000)
    player.cancel_playback()
    return True


def wait_cinema_terminal(player, budget_seconds=0.5, env=None):
    """Reconcile a terminal event while retaining the same request owner."""
    if not player.data.get('cinema_continuity') and player.data.get('selection_policy') != 'exact':
        return
    max_budget = env_value(env, 'TERMINAL_RECONCILIATION_SECONDS', TERMINAL_RECONCILIATION_SECONDS)
    if type(budget_seconds) not in (float, int) or not 0 < budget_seconds <= max_budget:
        raise ValueError('Bounded terminal reconciliation required')
    monotonic = get_monotonic_fn(env)
    sleep = get_sleep_fn(env)
    kodilog = get_kodilog(env)
    loads = env_value(env, 'loads', _default_loads)

    session, cancel = player.playback_session_id, player._cinema_cancel
    exact = player.data.get('selection_policy') == 'exact'
    deadline = monotonic() + budget_seconds
    for _ in range(int(budget_seconds * 1000 / 50)):
        if (player.playback_session_id != session or player._cinema_cancel is not cancel
                or cancel.is_set() or player._cinema_end):
            return
        try:
            if exact:
                terminal_state = player.playback_client.terminal_state
                terminal = terminal_state(getattr(player, '_owner_context', None),
                                          getattr(player, '_native_instance', None))
                event = ({'session': session, 'end': terminal['reason'] == 'NATURAL_EOF',
                          'reason': terminal['reason']} if terminal else {})
            else:
                if not player._owns_playback_session():
                    return
                event = loads(get_property_fn(env)(PlaybackProperties.TERMINAL) or '{}')
            if (player.playback_session_id != session or player._cinema_cancel is not cancel
                    or cancel.is_set()):
                return
            if isinstance(event, dict) and event.get('session') == player.playback_session_id:
                player._terminal_reason = event.get('reason', 'UNKNOWN')
                if event.get('end') is True:
                    from bobbi_core.playback_completion import terminal_end
                    natural = terminal_end(terminal if exact else {'reason': event.get('reason')},
                        getattr(player, 'current_time', None),
                        getattr(player, 'total_time', None),
                        getattr(player, '_progress_observed_at', None), monotonic())
                    player._cinema_end = natural
                    if natural and exact and 'completion_observation' in terminal:
                        observed = terminal['completion_observation']
                        player.total_time = observed['duration_ms'] / 1000.
                        player.current_time = min(observed['position_ms'], observed['duration_ms']) / 1000.
                        player.watched_percentage = round(player.current_time / player.total_time * 100, 1)
                        player.data.update(current_time=player.current_time, total_time=player.total_time,
                                           progress=player.watched_percentage)
                    if not natural:
                        player._terminal_reason = 'ERROR'
                        player._cinema_cancel.set()
                        kodilog('[CINEMA-TERMINAL] EARLY_OR_UNPROVED_EOF_REJECTED')
                elif event.get('end') is False:
                    player._cinema_cancel.set()
                return
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(50, max(1, int(remaining * 1000))))
    kodilog('[CINEMA-NEXT] no terminal event; no automatic handoff', level=get_xbmc(env).LOGINFO)


def ask_user_retry(player, env=None):
    kodilog = get_kodilog(env)
    translation = get_translation_fn(env)
    dialog = _dialog_cls(env)()
    choice = dialog.yesno(
        translation(90629),
        translation(90630),
        yeslabel=translation(90631),
        nolabel=translation(90242),
    )
    if choice:
        try:
            player.play_video(_make_listing(env)(player.data))
        except Exception as e:
            kodilog(f"Retry failed: {e}")
            player.run_error(e)
    else:
        player.cancel_playback()
        get_notification(env)("Playback Cancelled", time=2000)


def cancel_playback(player, env=None):
    kodilog = get_kodilog(env)
    kodilog("[PLAYER] cancel_playback called")
    if player.data.get("selection_policy") == "exact":
        if not player._owns_playback_session():
            return
        player._cinema_cancel.set()
        set_property_fn(env)(PlaybackProperties.CANCEL, player.playback_session_id)
        call = player.playback_client.call
        try:
            call(dict(player._owner_context, operation='cancel'))
        except (AttributeError, OSError, ValueError, RuntimeError):
            kodilog('[PLAYER] scoped cancel unavailable; no unowned Stop fallback', level=get_xbmc(env).LOGERROR)
        if not player._resolution_answered and not player.data.get("direct_playback_handoff"):
            player._resolution_answered = True
            _set_resolved_url(env)(_get_addon_handle(env)(), False, _list_item_cls(env)(offscreen=True))
        player._cleanup_playback_session()
        return
    player._cleanup_playback_session()
    try:
        _set_resolved_url(env)(_get_addon_handle(env)(), False, _list_item_cls(env)(offscreen=True))
    except Exception as e:
        kodilog(
            f"setResolvedUrl failed in cancel_playback (expected when using direct play): {e}"
        )
    player.stop()


def cleanup_playback_session(player, env=None):
    if player.data.get("selection_policy") == "exact":
        if player._owns_playback_session() and player.on_error:
            player.on_error()
        return
    get_kodilog(env)("[PLAYER] _cleanup_playback_session: clearing PLAYLIST, closing dialogs")
    player.PLAYLIST.clear()
    _close_busy_dialog(env)()
    _close_all_dialog(env)()


def run_error(player, error: Exception, env=None):
    cancelled = getattr(player, '_cinema_cancel', None)
    if (not getattr(player, '_start_notified', False)
            and not (cancelled and cancelled.is_set()) and player._owns_playback_session()):
        player._startup_failed_for_reselect = True
    if player.data.get("selection_policy") == "exact":
        if player._owns_playback_session():
            get_kodilog(env)("[CINEMA-HANDOFF] playback failed: " + type(error).__name__, level=get_xbmc(env).LOGWARNING)
            if (not player.on_error and not player._cinema_cancel.is_set()
                    and getattr(player, '_startup_failure_category', '') not in {'cancelled', 'aborted'}):
                get_notification(env)('播放准备失败，请返回片源列表重试', heading='波比TV', time=4000)
            player.cancel_playback()
            player.clear_playback_properties()
            player._release_playback_session()
        return
    get_notification(env)("Playback Failed", time=3500)
    if player.on_error:
        player.on_error()
    player.cancel_playback()
    player.clear_playback_properties()


def resolve_run_media_url(player, data):
    """Resolve optional catalog/direct-cloud/prepared-index URLs before play_video."""
    if player.url.startswith('plugin://plugin.video.jacktorr/'):
        raise RuntimeError('BT 播放地址已失效，请返回重新选源。')
    if data.get('_catalog_next'):
        from lib.utils.player.direct_continuity import resolve_direct
        player.url = data['url'] = resolve_direct(data, lambda: player._cinema_cancel.is_set()
            or not player._owns_playback_session())
    if data.get('direct_cloud_required') or data.get('direct_cloud_key'):
        from lib.services.standard_playback import resolve_selected_cloud
        resolve_selected_cloud(data, lambda: player._cinema_cancel.is_set() or not player._owns_playback_session(),
                               getattr(player, 'prepared_session', None))
        player.url = data['url']
        player._cinema_phase('DIRECT_CLOUD_VERIFIED')
    if data.get('prepared_resource_id'):
        player._cinema_phase('PREPARED_VERIFY_BEGIN')
        from lib.clients.bobbi_library import load_prepared_index
        from bobbi_core.prepared_transport import playback_path
        session = getattr(player, 'prepared_session', None)
        snapshot = load_prepared_index(session=session)
        entries = [entry for title in snapshot['titles'] for entry in title['sources']
                   if entry['key'] == data['prepared_resource_id']]
        entry = session.resolve_entry(data, snapshot, entries[0], player._cinema_cancel.is_set) if session and len(entries) == 1 else None
        if not entry:
            raise RuntimeError('无法确认网盘文件是否正确，请重新选源')
        player.url = data['url'] = playback_path(snapshot['mount_root'], entry)
        data['source_title'] = entry['title']
        data['video_context'] = entry.get('video_context')
        if entry.get('_playback_url'):
            data['subtitles_path'] = []
        player._cinema_phase('PREPARED_VERIFY_END')


def prepare_play_item_hints(player, list_item):
    """Attach optional original-audio/manual-subtitle URL hints and resume properties."""
    original_audio_hint = None
    if player.data.get('selection_policy') == 'exact' and not getattr(player, '_transport_recovery_child', False):
        try:
            from time import time
            from lib.clients.tmdb.original_audio import cached_hint
            from bobbi_core.original_audio import handoff_url
            original_audio_hint = cached_hint(player.data, player.playback_session_id)
            player.url = handoff_url(player.url, original_audio_hint, player.playback_session_id, time())
        except Exception:
            original_audio_hint = None
        if isinstance(player.url, str) and player.url.startswith('plugin://plugin.video.bobbi.torrent/'):
            raw_manual_sub = player.data.pop('_manual_subtitle_intent', None)
            try:
                from time import time
                from bobbi_core.manual_subtitle import handoff_url as manual_subtitle_handoff_url
                prepared = getattr(player, 'prepared_session', None)
                acct_check = prepared.account_current if prepared is not None else None
                allowed_sub = (
                    raw_manual_sub
                    if (
                        raw_manual_sub
                        and not getattr(player, '_manual_subtitle_consumed', False)
                        and not player._cinema_cancel.is_set()
                        and player._owns_playback_session()
                    )
                    else None
                )
                updated_url = manual_subtitle_handoff_url(
                    player.url, allowed_sub, player.playback_session_id, time(),
                    account_current=acct_check,
                )
                if allowed_sub is not None and 'manual_subtitle=' in updated_url:
                    player._manual_subtitle_consumed = True
                    player._manual_subtitle_pending = True
                    player._cinema_subtitle_manual = True
                player.url = updated_url
            except Exception:
                pass
    list_item.setPath(player.url)
    from lib.cinema.frontend_contract import progress
    resume_percent = progress({'progress': player.data.pop('_bobbi_resume_percent', None)})
    handoff = getattr(player, '_transport_handoff', None)
    if handoff:
        list_item.setProperty('StartPercent', '0')
        list_item.getVideoInfoTag().setResumePoint(0, 0)
        list_item.setProperty('bobitv.handoff_token', handoff['capsule'])
    elif getattr(player, '_bobbi_start_over', False):
        list_item.setProperty('StartOffset', '0')
        list_item.setProperty('StartPercent', '0')
        list_item.getVideoInfoTag().setResumePoint(0, 0)
    elif player.data.get('_pan_file') and player.data.get('_file_resume_position', 0) > 0:
        list_item.setProperty('StartOffset', str(player.data.pop('_file_resume_position')))
    elif 0 < resume_percent < 100:
        list_item.setProperty('StartPercent', str(resume_percent))
    return original_audio_hint, handoff
