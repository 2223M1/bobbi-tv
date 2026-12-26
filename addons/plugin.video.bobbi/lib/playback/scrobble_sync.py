"""External playback scrobbling, resume sync, and segment/stinger observers.

Handles Trakt, Simkl, Nuvio, and Yamtrack progress/watched reporting plus
IntroDB segment registration and TMDB stinger notifications as focused
subscribers invoked by JacktookPLayer lifecycle hooks.
"""
from copy import deepcopy as _default_deepcopy
from json import dumps as _default_json_dumps
from threading import Thread as _default_thread

from . import (
    env_get,
    env_value,
    get_kodilog,
    get_notification,
    get_setting_fn,
    get_translation_fn,
    get_visibility_fn,
    set_property_fn,
)


def _trakt_api(env):
    def _load():
        from lib.api.trakt.trakt import TraktAPI
        return TraktAPI
    return env_get(env, 'TraktAPI', _load)


def _trakt_lists(env):
    def _load():
        from lib.api.trakt.trakt import TraktLists
        return TraktLists
    return env_get(env, 'TraktLists', _load)


def _trakt_scrobble(env):
    def _load():
        from lib.api.trakt.trakt import TraktScrobble
        return TraktScrobble
    return env_get(env, 'TraktScrobble', _load)


def _is_trakt_auth(env):
    def _load():
        from lib.api.trakt.trakt_utils import is_trakt_auth
        return is_trakt_auth
    return env_get(env, 'is_trakt_auth', _load)


def _simkl_client(env):
    def _load():
        from lib.api.simkl import SimklClient
        return SimklClient
    return env_get(env, 'SimklClient', _load)


def _is_simkl_enabled(env):
    def _load():
        from lib.api.simkl import is_simkl_scrobbling_enabled
        return is_simkl_scrobbling_enabled
    return env_get(env, 'is_simkl_scrobbling_enabled', _load)


def _nuvio_client(env):
    def _load():
        from lib.api.nuvio import NuvioClient
        return NuvioClient
    return env_get(env, 'NuvioClient', _load)


def _is_nuvio_enabled(env):
    def _load():
        from lib.api.nuvio import is_nuvio_progress_sync_enabled
        return is_nuvio_progress_sync_enabled
    return env_get(env, 'is_nuvio_progress_sync_enabled', _load)


def _get_movie_keywords(env):
    def _load():
        from lib.clients.tmdb.utils.utils import get_movie_keywords
        return get_movie_keywords
    return env_get(env, 'get_movie_keywords', _load)


def is_positive_integer(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    return isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0


def is_non_negative_integer(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    return isinstance(value, str) and value.strip().isdigit()


def is_live_tv(player):
    return bool(player.data.get("is_live_tv"))


def tracking_target(data):
    """Allowlist only the public work identity. Never queue a title, path or locator."""
    if not isinstance(data, dict) or data.get('is_live_tv') or data.get('is_informational_placeholder'):
        return None
    ids, mode = data.get('ids'), data.get('mode')
    if not isinstance(ids, dict) or mode not in ('movies', 'tv'):
        return None

    def number(value):
        if type(value) is str and len(value) <= 10 and value.strip().isascii() and value.strip().isdigit():
            value = int(value)
        return value if type(value) is int and 0 <= value < 10**10 else None

    tmdb = number(ids.get('tmdb_id'))
    if not tmdb:
        return None
    result = dict(mode=mode, ids=dict(tmdb_id=tmdb))
    if mode == 'tv':
        tv = data.get('tv_data')
        if not isinstance(tv, dict):
            return None
        season, episode = number(tv.get('season')), number(tv.get('episode'))
        if season is None or not episode:
            return None
        result['tv_data'] = dict(season=season, episode=episode)
    return result


def has_trakt_tracking_identity(player):
    target = tracking_target(player.data)
    return bool(target and target.get('tv_data', {}).get('season') != 0)


def is_trakt_tracking_excluded(player):
    return (
        player._is_live_tv()
        or bool(player.data.get("is_informational_placeholder"))
        or not player._has_trakt_tracking_identity()
    )


def has_simkl_tracking_identity(player):
    return tracking_target(player.data) is not None


def is_simkl_tracking_excluded(player):
    return (
        player._is_live_tv()
        or bool(player.data.get("is_informational_placeholder"))
        or not player._has_simkl_tracking_identity()
    )


def log_trakt_playback_failure(player, action, error, env=None):
    kodilog = get_kodilog(env)
    ids = player.data.get("ids") or {}
    kodilog(
        f"[TRAKT] {action} failed; continuing playback "
        f"(mode={player.data.get('mode')!r}, tmdb_id={ids.get('tmdb_id')!r}): {error}"
    )


def handle_trakt_scrobble(player, list_item, env=None):
    if player._is_trakt_tracking_excluded():
        return
    get_setting = get_setting_fn(env)
    if _is_trakt_auth(env)() and get_setting("trakt_scrobbling_enabled") and player.data.get("ids"):
        TraktAPI = _trakt_api(env)
        last_position = 0
        if not getattr(player, '_transport_recovery_child', False):
            try:
                last_position = TraktAPI().scrobble.trakt_get_last_tracked_position(player.data)
            except Exception as e:
                player._log_trakt_playback_failure("resume lookup", e)
        if last_position > 0 and not getattr(player, '_bobbi_start_over', False):
            list_item.setProperty("StartPercent", str(last_position))
            player.playback_started_properly = True
        try:
            TraktAPI().scrobble.trakt_start_scrobble(player.data)
            player._is_trakt_scrobble_active = True
        except Exception as e:
            player._log_trakt_playback_failure("start scrobble", e)


def is_trakt_scrobble_enabled(player, env=None):
    get_setting = get_setting_fn(env)
    return (
        not player._is_trakt_tracking_excluded()
        and player._is_trakt_scrobble_active
        and _is_trakt_auth(env)()
        and get_setting("trakt_scrobbling_enabled")
    )


def handle_simkl_scrobble(player, env=None):
    kodilog = get_kodilog(env)
    try:
        if player._is_simkl_tracking_excluded() or not _is_simkl_enabled(env)():
            return
        player._is_simkl_scrobble_active = player._queue_simkl_scrobble("start")
    except Exception as error:
        player._is_simkl_scrobble_active = False
        kodilog(f"[SIMKL] start setup failed; continuing playback ({type(error).__name__})")


def is_simkl_scrobble_enabled(player, env=None):
    kodilog = get_kodilog(env)
    try:
        return (
            getattr(player, "_is_simkl_scrobble_active", False)
            and not player._is_simkl_tracking_excluded()
            and _is_simkl_enabled(env)()
        )
    except Exception as error:
        kodilog(f"[SIMKL] state check failed; continuing playback ({type(error).__name__})")
        return False


def queue_simkl_scrobble(player, action, env=None):
    kodilog = get_kodilog(env)
    Thread = env_value(env, 'Thread', _default_thread)
    try:
        data = {
            "mode": player.data.get("mode"),
            "ids": dict(player.data.get("ids") or {}),
            "tv_data": dict(player.data.get("tv_data") or {}),
            "progress": player.data.get("progress", 0),
        }
        thread = Thread(target=player._send_simkl_scrobble, args=(action, data))
        thread.daemon = True
        thread.start()
        return True
    except Exception as error:
        kodilog(f"[SIMKL] {action} queue failed; continuing playback ({type(error).__name__})")
        return False


def send_simkl_scrobble(action, data, env=None):
    kodilog = get_kodilog(env)
    try:
        _simkl_client(env)().scrobble(action, data)
    except Exception as error:
        kodilog(f"[SIMKL] {action} failed; continuing playback ({type(error).__name__})")


def handle_trakt_pause_resume(player, env=None):
    get_visibility = get_visibility_fn(env)
    is_paused = bool(get_visibility("Player.Paused"))
    if is_paused and not player._playback_was_paused:
        if player._is_trakt_scrobble_enabled():
            try:
                _trakt_api(env)().scrobble.trakt_pause_scrobble(player.data)
            except Exception as e:
                player._log_trakt_playback_failure("pause scrobble", e)
        if player._is_simkl_scrobble_enabled():
            player._queue_simkl_scrobble("pause")
    elif player._playback_was_paused and not is_paused:
        if player._is_trakt_scrobble_enabled():
            try:
                _trakt_api(env)().scrobble.trakt_start_scrobble(player.data)
            except Exception as e:
                player._log_trakt_playback_failure("resume scrobble", e)
        if player._is_simkl_scrobble_enabled():
            player._queue_simkl_scrobble("start")
    player._playback_was_paused = is_paused


def queue_nuvio_progress_sync(player, env=None):
    kodilog = get_kodilog(env)
    Thread = env_value(env, 'Thread', _default_thread)
    try:
        if not _is_nuvio_enabled(env)():
            return
        data = dict(player.data)
        data["ids"] = dict(player.data.get("ids") or {})
        data["tv_data"] = dict(player.data.get("tv_data") or {})
        thread = Thread(target=player._send_nuvio_progress, args=(data,))
        thread.daemon = True
        thread.start()
    except Exception as error:
        kodilog(
            f"[NUVIO] playback sync queue failed; continuing playback ({type(error).__name__})"
        )


def send_nuvio_progress(data, env=None):
    kodilog = get_kodilog(env)
    try:
        _nuvio_client(env)().push_watch_progress(data)
    except Exception as error:
        kodilog(f"[NUVIO] playback sync failed; continuing playback ({type(error).__name__})")


def apply_nuvio_resume(player, env=None):
    kodilog = get_kodilog(env)
    if getattr(player, '_bobbi_start_over', False) or getattr(player, '_transport_recovery_child', False):
        return
    if getattr(player, "_nuvio_resume_applied", False):
        return
    try:
        progress = float(player.data.get("nuvio_resume_percent"))
        total_time = float(player.getTotalTime())
    except (TypeError, ValueError):
        return
    if progress <= 0 or progress >= 95 or total_time <= 0:
        return
    try:
        player.seekTime(total_time * progress / 100)
        player.playback_started_properly = True
        player._nuvio_resume_applied = True
    except Exception as error:
        kodilog(f"[NUVIO] resume seek failed; continuing playback ({type(error).__name__})")


def apply_simkl_resume(player, env=None):
    kodilog = get_kodilog(env)
    if getattr(player, '_bobbi_start_over', False) or getattr(player, '_transport_recovery_child', False):
        return
    if getattr(player, "_simkl_resume_applied", False):
        return
    try:
        progress = float(player.data.get("simkl_resume_progress"))
        total_time = float(player.getTotalTime())
    except (TypeError, ValueError):
        return
    if progress <= 0 or progress >= 100 or total_time <= 0:
        return
    try:
        player.seekTime(total_time * progress / 100)
        player.playback_started_properly = True
        player._simkl_resume_applied = True
    except Exception as error:
        kodilog(f"[SIMKL] resume seek failed; continuing playback ({type(error).__name__})")


def delete_completed_simkl_playback(player, env=None):
    Thread = env_value(env, 'Thread', _default_thread)
    if player.data.get('completed') is False:
        return
    if getattr(player, "_simkl_playback_delete_attempted", False):
        return
    if not getattr(player, "_simkl_resume_playback_observed", False):
        return
    session_id = _simkl_client(env)._positive_integer(player.data.get("simkl_session_id"))
    try:
        completed = float(player.data.get("progress", 0)) >= 90
    except (TypeError, ValueError):
        completed = False
    if not session_id or not completed:
        return
    player._simkl_playback_delete_attempted = True
    thread = Thread(target=player._delete_simkl_playback, args=(session_id,))
    thread.daemon = True
    thread.start()


def delete_simkl_playback(session_id, env=None):
    kodilog = get_kodilog(env)
    try:
        _simkl_client(env)().delete_playback(session_id)
    except Exception as error:
        kodilog(f"[SIMKL] playback deletion failed; preserving resume ({type(error).__name__})")


def apply_trakt_resume(player, env=None):
    kodilog = get_kodilog(env)
    if getattr(player, '_bobbi_start_over', False) or getattr(player, '_transport_recovery_child', False):
        return
    if getattr(player, "_trakt_resume_applied", False):
        return
    try:
        progress = float(player.data.get("trakt_resume_progress"))
        total_time = float(player.getTotalTime())
    except (TypeError, ValueError):
        return
    if progress <= 0 or progress >= 80 or total_time <= 0:
        return
    try:
        player.seekTime(total_time * progress / 100)
        player.playback_started_properly = True
        player._trakt_resume_applied = True
    except Exception as error:
        kodilog(f"Trakt resume seek failed; continuing playback ({type(error).__name__})")


def delete_completed_trakt_playback(player, env=None):
    Thread = env_value(env, 'Thread', _default_thread)
    if player.data.get('completed') is False:
        return
    if getattr(player, "_trakt_playback_delete_attempted", False):
        return
    if not getattr(player, "_trakt_resume_playback_observed", False):
        return
    playback_id = _trakt_scrobble(env)._playback_positive_integer(player.data.get("trakt_playback_id"))
    try:
        completed = float(player.data.get("progress", 0)) >= 80
    except (TypeError, ValueError):
        completed = False
    if not playback_id or not completed:
        return
    player._trakt_playback_delete_attempted = True
    thread = Thread(target=player._delete_trakt_playback, args=(playback_id,))
    thread.daemon = True
    thread.start()


def delete_trakt_playback(playback_id, env=None):
    kodilog = get_kodilog(env)
    try:
        _trakt_api(env)().scrobble.delete_playback(playback_id)
    except Exception as error:
        kodilog(f"Trakt playback deletion failed; preserving resume ({type(error).__name__})")


def sync_yamtrack_watched(player, env=None):
    kodilog = get_kodilog(env)
    if player.data.get('completed') is False:
        return
    if getattr(player, "_yamtrack_stop_attempted", False):
        return
    if player._is_live_tv() or player.data.get("is_informational_placeholder"):
        return
    try:
        progress = float(player.data.get("progress") or 0)
    except (TypeError, ValueError):
        return
    if progress < 90:
        return
    player._yamtrack_stop_attempted = True
    try:
        from lib.clients.yamtrack import send_watched_state
        send_watched_state(player.data)
    except Exception as error:
        kodilog(f"[YAMTRACK] Playback sync failed ({type(error).__name__})")


def stop_scrobblers(player, env=None):
    """Run all external scrobbler/tracker stop observers for a terminated session."""
    player._cinema_phase('YAMTRACK_STOP_BEGIN')
    player._sync_yamtrack_watched()
    player._cinema_phase('YAMTRACK_STOP_END')
    player._queue_nuvio_progress_sync()
    if player._is_trakt_scrobble_enabled():
        try:
            scrobble = _trakt_api(env)().scrobble
            if player.data.get('completed') is False:
                scrobble.trakt_pause_scrobble(player.data)
            else:
                scrobble.trakt_stop_scrobble(player.data)
        except Exception as e:
            player._log_trakt_playback_failure("stop scrobble", e)
        player._is_trakt_scrobble_active = False
    if getattr(player, "_is_simkl_scrobble_active", False):
        if player._is_simkl_scrobble_enabled():
            player._queue_simkl_scrobble("pause" if player.data.get('completed') is False else "stop")
        player._is_simkl_scrobble_active = False
    player._delete_completed_simkl_playback()
    player._delete_completed_trakt_playback()
    player._cinema_phase('TRACKING_STOP_END')


def add_external_trakt_scrolling(player, env=None):
    if player._is_trakt_tracking_excluded():
        return
    set_property = set_property_fn(env)
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    try:
        ids = player.data.get("ids", {})
        mode = player.data.get("mode")
        title = player.data.get("title", "")
        trakt_ids = {
            "tmdb": ids.get("tmdb_id"),
            "imdb": ids.get("imdb_id"),
            "slug": _trakt_lists(env)().make_trakt_slug(title),
        }
        if mode == "tv":
            trakt_ids["tvdb"] = ids.get("tvdb_id")
        set_property("script.trakt.ids", json_dumps(trakt_ids))
    except Exception as e:
        player._log_trakt_playback_failure("metadata setup", e)


def fetch_introdb_segments(player, env=None):
    """Public episode data is a suggestion, never an edition/auto-seek proof."""
    kodilog = get_kodilog(env)
    deepcopy = env_value(env, 'deepcopy', _default_deepcopy)
    try:
        context = deepcopy(getattr(player, '_owner_context', None))
        instance = getattr(player, '_native_instance', None)
        if not context or not instance or player._cinema_cancel.is_set():
            return
        ids = player.data.get("ids", {})
        tv_data = player.data.get("tv_data", {})
        imdb_id = ids.get("imdb_id")
        season = tv_data.get("season")
        episode = tv_data.get("episode")
        if not imdb_id or season is None or episode is None:
            kodilog("Skip intro: Missing IMDb ID, season, or episode")
            return
        from lib.clients.introdb import get_segments
        call = player.playback_client.call
        segments = get_segments(imdb_id, season, episode)
        if player._cinema_cancel.is_set() or context != player._owner_context or instance != player._native_instance:
            return
        reply = call(dict(context, native_instance=instance, operation='segment_register', segments=segments))
        if reply.get('accepted') is True:
            player.skip_intro_segments = dict(context, native_instance=instance)
            player._skip_segment_count = reply.get('count', 0)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        kodilog('Skip segments unavailable for this playback instance')


def fetch_stinger_info(player, env=None):
    """Fetch stinger keywords from TMDB in a background thread."""
    get_setting = get_setting_fn(env)
    kodilog = get_kodilog(env)
    try:
        if not get_setting("stinger_notifications_enabled"):
            return
        if player.data.get("mode") != "movies":
            return
        ids = player.data.get("ids", {})
        tmdb_id = ids.get("tmdb_id")
        if not tmdb_id:
            kodilog("Stinger: Missing TMDB ID")
            return
        player.stinger_keywords = _get_movie_keywords(env)(tmdb_id)
        player.has_stinger = any(
            k.lower() in ("aftercreditsstinger", "duringcreditsstinger")
            for k in player.stinger_keywords
        )
        kodilog(f"Stinger keywords: {player.stinger_keywords}, has_stinger: {player.has_stinger}")
    except Exception as e:
        kodilog(f"Error fetching stinger info: {e}")


def check_stinger_notification(player, env=None):
    get_setting = get_setting_fn(env)
    kodilog = get_kodilog(env)
    notification = get_notification(env)
    translation = get_translation_fn(env)
    try:
        if not get_setting("stinger_notifications_enabled"):
            return
        if not player.has_stinger or player.stinger_notified:
            return
        if not getattr(player, "total_time", None) or player.total_time < 60:
            return
        if not getattr(player, "current_time", None):
            return
        time_left = int(player.total_time) - int(player.current_time)
        stinger_notification_time = int(get_setting("stinger_notification_time", 180))
        if time_left <= stinger_notification_time:
            notification(translation(90183), time=5000)
            player.stinger_notified = True
    except Exception as e:
        kodilog(f"Error in check_stinger_notification: {e}")
