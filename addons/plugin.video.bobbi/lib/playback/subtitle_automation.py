"""Subtitle automation, pre-selected manual subtitle handoff, and stream selection."""
from json import dumps as _default_json_dumps, loads as _default_loads

from . import (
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
)


def _subtitle_automation_enabled(env):
    def _load():
        from lib.utils.kodi.settings import subtitle_automation_enabled
        return subtitle_automation_enabled
    return env_get(env, 'subtitle_automation_enabled', _load)


def _get_language_code(env):
    def _load():
        from lib.clients.subtitle.utils import get_language_code
        return get_language_code
    return env_get(env, 'get_language_code', _load)


def handle_subtitles(player, list_item, env=None):
    if getattr(player, '_transport_recovery_child', False):
        return  # Native capsule restores Off/external tracks before AV.
    exact = player.data.get('selection_policy') == 'exact'
    if exact:
        # Ordinary owned playback uses the preparation ledger and native
        # actor after AVStart. Only an explicit request-bound manual
        # pre-selected subtitle may attach once to the final direct ListItem.
        player.subtitles_found = False
        if getattr(player, '_manual_subtitle_consumed', False):
            return
        raw_intent = player.data.pop('_manual_subtitle_intent', None)
        if not raw_intent:
            return
        url = getattr(player, 'url', None) or player.data.get('url') or ''
        if isinstance(url, str) and url.startswith('plugin://'):
            return
        cancel = getattr(player, '_cinema_cancel', None)
        if cancel is not None and cancel.is_set():
            return
        owns = getattr(player, '_owns_playback_session', None)
        if owns is not None and not owns():
            return
        request_id = getattr(player, 'playback_session_id', '') or player.data.get('request_id', '')
        ctx = getattr(player, '_owner_context', None)
        if ctx is None and hasattr(player, 'playback_client'):
            return
        from time import time
        from bobbi_core.manual_subtitle import attach as attach_manual_subtitle, checked as checked_manual_subtitle
        prepared = getattr(player, 'prepared_session', None)
        acct_check = prepared.account_current if prepared is not None else None
        now = time()
        if ctx is not None:
            if not isinstance(ctx, dict) or ctx.get('request_id') != request_id:
                return
            staged_path = None
            registered = False
            pclient = getattr(player, 'playback_client', None)
            if pclient is not None and hasattr(pclient, 'call'):
                try:
                    reg = pclient.call(dict(
                        boot_id=ctx['boot_id'],
                        epoch=ctx['epoch'],
                        request_id=request_id,
                        file_identity=ctx['file_identity'],
                        operation='register_manual_subtitle',
                        manual_subtitle=raw_intent,
                    ))
                    if isinstance(reg, dict) and reg.get('registered') is True and reg.get('path'):
                        staged_path = reg['path']
                        registered = True
                except Exception:
                    staged_path = None
                    registered = False
            if not attach_manual_subtitle(
                list_item, raw_intent, ctx, url, now,
                account_current=acct_check, subtitle_path=staged_path,
            ):
                if staged_path is None or not attach_manual_subtitle(
                    list_item, raw_intent, ctx, url, now, account_current=acct_check,
                ):
                    return
                registered = False
            player._manual_subtitle_pending = registered
        else:
            proof = checked_manual_subtitle(raw_intent, request_id, now, account_current=acct_check)
            if not proof:
                return
            list_item.setSubtitles([proof['path']])
        player._manual_subtitle_consumed = True
        player._cinema_subtitle_manual = True
        player.subtitles_found = True
        return

    kodilog = get_kodilog(env)
    get_property = get_property_fn(env)
    get_setting = get_setting_fn(env)
    subtitle_automation_enabled = _subtitle_automation_enabled(env)
    session = getattr(player, 'playback_session_id', None)
    cancel = getattr(player, '_cinema_cancel', None)

    def cancelled():
        # Checked for every download chunk: only local state here, never an IPC round trip.
        return (not session or getattr(player, 'playback_session_id', None) != session
                or getattr(player, '_cinema_cancel', None) is not cancel
                or cancel is None or cancel.is_set())

    if (player.data.get("autoplay") and not player.data.get("stream_subtitles")
            and not player.data.get("subtitles_path")):
        kodilog("Autoplay mode: skipping subtitle handling")
        return

    player.subtitles_found = False
    subtitles_path = player.data.get("subtitles_path", [])
    if subtitles_path or get_property("search_subtitles"):
        list_item.setSubtitles(subtitles_path)
        if player.data.get('selection_policy') != 'exact':
            player.setSubtitleStream(0)
        player.subtitles_found = True
    elif get_setting("stremio_subtitle_enabled"):
        try:
            from lib.clients.subtitle.submanager import SubtitleManager

            auto_select = player.data.get("autoplay") or subtitle_automation_enabled()
            options = {'cancelled': cancelled} if exact else {}
            subtitle_manager = SubtitleManager(player.data, player.notification, **options)
            subs_paths = subtitle_manager.fetch_subtitles(auto_select=auto_select)
            if exact and (cancelled() or not player._owns_playback_session()):
                player.subtitles_found = False
                return
            if not subs_paths:
                kodilog("No subtitles found, skipping subtitle loading")
                player.subtitles_found = False
                return
            list_item.setSubtitles(subs_paths)
            if player.data.get('selection_policy') != 'exact':
                player.setSubtitleStream(0)
            player.subtitles_found = True
        except Exception as e:
            kodilog(f"Error loading subtitles: {e}")
            player.subtitles_found = False
    elif subtitle_automation_enabled():
        sub_language = str(get_setting("subtitle_language"))
        if sub_language and sub_language.lower() != "None":
            player.lang_code = _get_language_code(env)(sub_language)
    else:
        kodilog("No subtitle handling method selected, skipping subtitle loading")


def handle_subtitle_selection(player, env=None):
    """Handles subtitle activation and selection logic after playback starts."""
    if getattr(player, '_transport_recovery_child', False):
        return
    if player.data.get('selection_policy') == 'exact':
        player.check_cinema_subtitles()
        return  # Prepared sidecars also need instance-scoped native selection.
    xbmc = get_xbmc(env)
    if (player.data.get('selection_policy') == 'exact' or xbmc.getSkinDir() == 'skin.bobbi.cinema') and not getattr(player, 'subtitles_found', False):
        player.check_cinema_subtitles()
        return
    kodilog = get_kodilog(env)
    get_setting = get_setting_fn(env)
    get_property = get_property_fn(env)
    clear_property = clear_property_fn(env)
    translation = get_translation_fn(env)
    auto_select_enabled = _subtitle_automation_enabled(env)()
    stremio_subtitle_enabled = get_setting("stremio_subtitle_enabled")
    search_subtitles = get_property("search_subtitles")
    if player.subtitles_found or stremio_subtitle_enabled or search_subtitles:
        player.showSubtitles(True)
        if player.subtitles_found:
            player.notification(translation(90257), time=2000)
            clear_property("search_subtitles")
            if auto_select_enabled:
                _, _, subtitles = player.get_player_streams()
                kodilog(f"Available subtitles: {subtitles}", level=xbmc.LOGDEBUG)
                for sub in subtitles:
                    if player.lang_code == sub.get("language") and sub.get("isforced") is False:
                        player.setSubtitleStream(sub["index"])
                        player.showSubtitles(True)
                        break
        return

    if auto_select_enabled:
        _, _, subtitles = player.get_player_streams()
        kodilog(f"Available subtitles: {subtitles}", level=xbmc.LOGDEBUG)
        for sub in subtitles:
            if player.lang_code == sub.get("language") and sub.get("isforced") is False:
                player.setSubtitleStream(sub["index"])
                player.showSubtitles(True)
                break
    elif not (stremio_subtitle_enabled or auto_select_enabled):
        kodilog("Auto subtitle selection disabled")
        player.showSubtitles(False)


def check_manual_subtitle(player, env=None):
    """Apply one registered explicit pre-selected subtitle once at AV_STARTED."""
    if (getattr(player, '_transport_recovery_child', False)
            or player.data.get('selection_policy') != 'exact'
            or not getattr(player, '_manual_subtitle_pending', False)
            or getattr(player, '_manual_subtitle_done', False)):
        return
    cancel = getattr(player, '_cinema_cancel', None)
    if ((cancel is not None and cancel.is_set()) or not player._owns_playback_session()
            or not player._matches_requested_playback()):
        return
    ctx = getattr(player, '_owner_context', None)
    native_instance = getattr(player, '_native_instance', None)
    if not isinstance(ctx, dict) or not native_instance:
        return
    monotonic = get_monotonic_fn(env)
    kodilog = get_kodilog(env)
    session = player.playback_session_id
    now = monotonic()
    attempts = getattr(player, '_manual_subtitle_attempts', 0)
    if attempts >= 10 or now < getattr(player, '_manual_subtitle_due', 0.0):
        return
    player._manual_subtitle_attempts = attempts + 1
    player._manual_subtitle_due = now + 0.4
    try:
        call = player.playback_client.call
        result = call(dict(
            ctx,
            operation='apply_manual_subtitle',
            native_instance=native_instance,
            subtitle_final_attempt=(attempts == 9),
        ))
        if (player.playback_session_id != session or not player._owns_playback_session()
                or not player._matches_requested_playback()
                or getattr(player, '_cinema_cancel', None) is not cancel
                or (cancel is not None and cancel.is_set())):
            return
        status = result.get('status') if isinstance(result, dict) else None
        if status in (
            'MANUAL_SUBTITLE_CONFIRMED',
            'MANUAL_PRESERVED',
            'STALE',
            'NO_MANUAL_SUBTITLE',
            'CONTROL_NOT_CONFIRMED',
            'SUBTITLE_EXPORT_INVALID',
            'CONTROL_UNAVAILABLE',
            'INTENT_PROTOCOL_UNAVAILABLE',
        ):
            player._manual_subtitle_done = True
            player._manual_subtitle_pending = False
            kodilog('[ManualSub] Native pre-selected subtitle state: {}'.format(status))
    except Exception as e:
        kodilog(f'[ManualSub] Failed to apply pre-selected subtitle: {e}')


def check_cinema_subtitles(player, env=None, *, _manual_checked=False):
    """Bounded startup discovery; foreign streams do not finish the search."""
    if getattr(player, '_transport_recovery_child', False):
        return
    exact = player.data.get('selection_policy') == 'exact'
    if not _manual_checked and exact and getattr(player, '_manual_subtitle_pending', False):
        player.check_manual_subtitle()
    if exact and not _subtitle_automation_enabled(env)():
        return
    xbmc = get_xbmc(env)
    if ((player.data.get('selection_policy') != 'exact' and xbmc.getSkinDir() != 'skin.bobbi.cinema')
            or getattr(player, '_cinema_subtitle_done', False)
            or getattr(player, '_cinema_subtitle_manual', False)
            or (not exact and (getattr(player, 'subtitles_found', False)
                               or player.data.get('subtitles_path')))):
        return
    cancel = getattr(player, '_cinema_cancel', None)
    if ((cancel is not None and cancel.is_set()) or not player._owns_playback_session()
            or not player._matches_requested_playback()):
        return
    monotonic = get_monotonic_fn(env)
    kodilog = get_kodilog(env)
    notification = get_notification(env)
    get_visibility = get_visibility_fn(env)
    session = player.playback_session_id
    now = monotonic()
    attempts = getattr(player, '_cinema_subtitle_attempts', 0)
    # 30s IO budget plus native apply/receipt time, not a longer search.
    if attempts >= (20 if exact else 16) or now < getattr(player, '_cinema_subtitle_due', 0.0):
        return
    player._cinema_subtitle_attempts = attempts + 1
    player._cinema_subtitle_due = now + (2.0 if exact else min(30.0, 2.0 ** min(attempts, 5)))
    try:
        if exact:
            call = player.playback_client.call
            from lib.services.subtitle_fallback import playback_context
            result = call(dict(player._owner_context, operation='auto_chinese_subtitle',
                               native_instance=player._native_instance,
                               subtitle_final_attempt=attempts == 19,
                               subtitle_context=playback_context(player.data, player.getTotalTime())))
            if (player.playback_session_id != session or not player._owns_playback_session()
                    or not player._matches_requested_playback()
                    or getattr(player, '_cinema_cancel', None) is not cancel
                    or (cancel is not None and cancel.is_set())):
                return
            status = result.get('status')
            if status == 'CANDIDATE_LOADED':
                player._cinema_subtitle_done = True
                notification('中文字幕已加载；可在字幕菜单更换或调整延迟')
            if status == 'MANUAL_PRESERVED':
                player._cinema_subtitle_manual = True
            elif status == 'CONFIRMED':
                player._cinema_subtitle_done = True
                kodilog('[CinemaSubs] Native current-instance full Chinese track confirmed')
            elif status != 'QUEUED':
                kodilog('[CinemaSubs] Native subtitle state: {}'.format(status))
            return  # No unscoped subtitle stream/visibility fallback.
        from bobbi_core.subtitle_language import chinese_track
        _, current, subtitles = player.get_player_streams()
        if (player.playback_session_id != session or not player._owns_playback_session()
                or not player._matches_requested_playback()
                or getattr(player, '_cinema_cancel', None) is not cancel
                or (cancel is not None and cancel.is_set())):
            return
        visible = bool(get_visibility('Player.ShowSubtitles'))
        index = current.get('index') if isinstance(current, dict) else None
        old = getattr(player, '_cinema_subtitle_observed', None)
        indices = {sub.get('index') for sub in subtitles if isinstance(sub, dict)}
        if old is not None and ((index != old[0] and index in old[2]) or visible != old[1]):
            # Existing-track changes and user hide/show beat automation.
            player._cinema_subtitle_manual = True
            return
        player._cinema_subtitle_observed = (index, visible, indices)
        track = chinese_track(subtitles)
        if (track is not None and player._owns_playback_session()
                and player._matches_requested_playback()
                and not (cancel is not None and cancel.is_set())
                and not getattr(player, '_cinema_subtitle_manual', False)):
            player.setSubtitleStream(track['index'])
            player.showSubtitles(True)
            player._cinema_subtitle_done = True
            kodilog('[CinemaSubs] Chinese track enabled at startup')
        elif subtitles and attempts == 0:
            kodilog('[CinemaSubs] No identified Chinese stream; no arbitrary subtitle enabled')
    except (KeyError, TypeError, RuntimeError, OSError) as error:
        kodilog('[CinemaSubs] Discovery deferred: ' + type(error).__name__, level=xbmc.LOGWARNING)


def notify_cinema_subtitles_changed(player, request_id, manual=False):
    """Wake from an attached-sidecar/track event, or freeze a manual choice."""
    if (request_id != player.playback_session_id or not player._owns_playback_session()
            or player._cinema_cancel.is_set()):
        return False
    if manual:
        player._cinema_subtitle_manual = True
    elif not getattr(player, '_cinema_subtitle_manual', False):
        player._cinema_subtitle_attempts = 0
        player._cinema_subtitle_due = 0.0
    return True


def select_audio_stream(player, env=None):
    """Handles automatic audio stream selection based on user settings."""
    if getattr(player, '_transport_recovery_child', False) or player.data.get('selection_policy') == 'exact':
        return
    get_setting = get_setting_fn(env)
    sleep = get_sleep_fn(env)
    auto_audio_enabled = get_setting("auto_audio")
    auto_audio_language = str(get_setting("auto_audio_language"))
    if auto_audio_enabled and auto_audio_language and auto_audio_language.lower() != "none":
        from bobbi_platform.kodi import rpc
        from lib.services.native_streams import snapshot
        try:
            before = snapshot(rpc, 'audio', 'legacy_auto')
            wanted = _get_language_code(env)(auto_audio_language)
            choices = [row['index'] for row in before['rows'] if wanted and row.get('language') == wanted]
            if len(choices) != 1 or choices[0] == before['current']:
                return
            sleep(500)
            if snapshot(rpc, 'audio', 'legacy_auto')['proof'] == before['proof']:
                rpc('Player.SetAudioStream', dict(playerid=before['player'], stream=choices[0]))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            return


def get_player_streams(player, env=None):
    xbmc = get_xbmc(env)
    loads = env_value(env, 'loads', _default_loads)
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    active_players = '{"jsonrpc": "2.0", "method": "Player.GetActivePlayers", "id": 1}'
    json_query = xbmc.executeJSONRPC(active_players)
    json_response = loads(json_query)
    result = json_response.get("result")
    if not result or not isinstance(result, list) or not result:
        return None, {}, []
    playerid = result[0].get("playerid")
    if playerid is None:
        return None, {}, []
    details_query = {
        "jsonrpc": "2.0",
        "method": "Player.GetProperties",
        "params": {
            "properties": ["currentsubtitle", "subtitles"],
            "playerid": playerid,
        },
        "id": 1,
    }
    json_query = xbmc.executeJSONRPC(json_dumps(details_query))
    details = loads(json_query).get("result", {})
    return (
        playerid,
        details.get("currentsubtitle", {}),
        details.get("subtitles", []),
    )
