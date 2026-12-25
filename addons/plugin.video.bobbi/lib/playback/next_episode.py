"""Next-episode queue drain, autoscrape, Elementum pack, and cinema continuity."""
from copy import deepcopy as _default_deepcopy
from datetime import date as _default_date
from json import dumps as _default_json_dumps
import re as _default_re
from threading import Thread as _default_thread
from typing import Optional
from uuid import uuid4 as _default_uuid4

from . import (
    AUTOPLAY_CONTEXT_NEXT_EPISODE,
    TERMINAL_RECONCILIATION_SECONDS,
    clear_property_fn,
    env_get,
    env_value,
    get_kodilog,
    get_monotonic_fn,
    get_notification,
    get_property_fn,
    get_setting_fn,
    get_sleep_fn,
    get_visibility_fn,
    get_xbmc,
    set_property_fn,
)


def _player_cls(player, env):
    return env_value(env, 'JacktookPLayer', type(player))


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


def _list_item_cls(env):
    def _load():
        from xbmcgui import ListItem
        return ListItem
    return env_get(env, 'ListItem', _load)


def _cache(env):
    def _load():
        from lib.db.cached import cache
        return cache
    return env_get(env, 'cache', _load)


def _tmdb_get(env):
    def _load():
        from lib.clients.tmdb.utils.utils import tmdb_get
        return tmdb_get
    return env_get(env, 'tmdb_get', _load)


def _autoscrape_next_episode(env):
    def _load():
        from lib.utils.player.utils import autoscrape_next_episode
        return autoscrape_next_episode
    return env_get(env, 'autoscrape_next_episode', _load)


def _build_elementum_pack_next(env):
    def _load():
        from lib.utils.player.utils import build_elementum_pack_next_playback
        return build_elementum_pack_next_playback
    return env_get(env, 'build_elementum_pack_next_playback', _load)


def _autoscrape_cache_key(env):
    def _load():
        from lib.utils.player.utils import get_autoscrape_cache_key
        return get_autoscrape_cache_key
    return env_get(env, 'get_autoscrape_cache_key', _load)


def _autoscrape_results_cache_key(env):
    def _load():
        from lib.utils.player.utils import get_autoscrape_results_cache_key
        return get_autoscrape_results_cache_key
    return env_get(env, 'get_autoscrape_results_cache_key', _load)


def drain_nextep_queue(player, env=None) -> bool:
    """Process queued next episodes after current video has stopped."""
    player_cls = _player_cls(player, env)
    if not player_cls._nextep_queue:
        return False

    kodilog = get_kodilog(env)

    while player_cls._nextep_queue:
        if player._cinema_cancel.is_set() or player.kodi_monitor.abortRequested():
            from lib.utils.player.next_source_picker import discard
            discard(player, player_cls._nextep_queue)
            return False
        entry = player_cls._nextep_queue.pop(0)
        data = entry.get("data", {})
        results = entry.get("results")
        if 'next_picker' in entry:
            # UI-only EOF reservation. No candidate is an autoplay payload,
            # and cancelling this picker must not close a newer user's UI.
            from lib.search import show_next_sources
            from lib.utils.player.next_source_picker import release
            job = entry['next_picker']
            try:
                show_next_sources(data, next_picker=job, playback_client=player.playback_client)
            finally:
                if job:
                    job.cancel()
                release(data, playback_client=player.playback_client)
            return True
        kodilog(
            f"[PLAYNEXT] _drain_nextep_queue: "
            f"title={data.get('title', '')}, "
            f"has_results={results is not None}, "
            f"queue_remaining={len(player_cls._nextep_queue)}"
        )

        if 'kodi_end_wait' in entry:
            wait_end, reserved_at = entry['kodi_end_wait']
            outcome = wait_end(reserved_at, player._cinema_cancel.is_set)
            player._cinema_phase('KODI_EOF_DRAIN_' + outcome.upper())
            if (outcome == 'cancelled' or player._cinema_cancel.is_set()
                    or player.kodi_monitor.abortRequested() or player.isPlaying()):
                try:
                    player.playback_client.call(dict(data['_selection_context'], operation='cancel'))
                except (KeyError, ValueError, OSError, RuntimeError):
                    pass
                return True
        if results is None:
            handoff_data = dict(data)
            handoff_data["direct_playback_handoff"] = True
            handoff_data['_queue_drained_by_parent'] = True
            player._cinema_phase('NEXT_CONSTRUCT_BEGIN')
            child = player_cls(prepared_session=getattr(player, 'prepared_session', None),
                playback_client=player.playback_client)
            child._reconcile_eof_claim = True
            player._cinema_phase('NEXT_CONSTRUCT_END')
            child.run(data=handoff_data)
            stopped = (child._was_superseded or child._cinema_cancel.is_set()
                       or child.kodi_monitor.abortRequested())
            del child
            if stopped:
                return True  # Child cancellation is not the parent's Event.
        else:
            from lib.search import show_next_sources

            resolved = show_next_sources(data, playback_client=player.playback_client)
            kodilog(f"[PLAYNEXT] source_select returned resolved={resolved}")
            if not resolved:
                kodilog("[PLAYNEXT] source_select cancelled; cleanup only")
                _close_busy_dialog(env)()
                _close_all_dialog(env)()
                clear_property_fn(env)("bobbi_next_dialog_action")
                try:
                    player.PLAYLIST.clear()
                except Exception as e:
                    kodilog(f"[PLAYNEXT] failed clearing playlist after cancel: {e}")
                return True

    return True


def check_autoscrape_threshold(player, env=None):
    if player.data.get('cinema_continuity'):
        return  # Do not run the legacy quality-only source picker in parallel.
    get_setting = get_setting_fn(env)
    kodilog = get_kodilog(env)
    Thread = env_value(env, 'Thread', _default_thread)
    try:
        if not getattr(player, "total_time", None) or player.total_time < 60:
            return
        if not getattr(player, "current_time", None):
            return
        if getattr(player, "autoscrape_started", False) is not False:
            return
        if not get_setting("autoscrape_next_episode", False):
            return
        if player.data.get("mode") != "tv":
            return

        threshold = int(get_setting("autoscrape_threshold", 70))
        if player.current_time >= (player.total_time * threshold / 100):
            player.autoscrape_started = True
            next_tv_data = player._get_next_episode_data()
            if not next_tv_data:
                return
            thread = Thread(target=_autoscrape_next_episode(env), args=(player.data, next_tv_data))
            thread.daemon = True
            thread.start()
    except Exception as e:
        kodilog(f"Error in check_autoscrape_threshold: {e}")


def check_next_dialog(player, env=None):
    if player.data.get('cinema_continuity'):
        return  # Natural EOF, not an early countdown/automatic credit skip.
    get_setting = get_setting_fn(env)
    kodilog = get_kodilog(env)
    try:
        if player.data.get("mode") != "tv":
            return
        if not getattr(player, "total_time", None) or player.total_time < 60:
            return
        if not getattr(player, "current_time", None):
            return
        if not getattr(player, "playback_started_properly", False):
            if player.current_time < 10:
                player.playback_started_properly = True
            else:
                return
        if player.current_time < (player.total_time * 0.5):
            return

        use_percentage = get_setting("playnext_use_percentage", False)
        if use_percentage:
            percentage = int(get_setting("playnext_percentage", 95))
            if player.next_dialog and player.watched_percentage >= percentage:
                player._open_next_dialog()
        else:
            time_left = int(player.total_time) - int(player.current_time)
            if player.next_dialog and time_left <= player.playing_next_time:
                player._open_next_dialog()
    except Exception as e:
        kodilog(f"Error in check_next_dialog: {e}")


def open_next_dialog(player, env=None):
    """Open PlayNext with one resolved next episode payload."""
    kodilog = get_kodilog(env)
    xbmc = get_xbmc(env)
    action_url_run = _action_url_run(env)
    try:
        next_tv_data = player._get_next_episode_data()
    except Exception as e:
        kodilog(f"[PLAYNEXT] Failed resolving next_tv_data for dialog: {e}")
        next_tv_data = None
    item_info = dict(player.data)
    if player._is_valid_next_tv_data(next_tv_data):
        player.data["next_tv_data"] = next_tv_data
        item_info["next_tv_data"] = next_tv_data
    xbmc.executebuiltin(action_url_run(name="run_next_dialog", item_info=item_info))
    player.next_dialog = False


def is_valid_next_tv_data(player, next_tv_data) -> bool:
    """Return True when next_tv_data identifies a positive non-current episode."""
    if not isinstance(next_tv_data, dict):
        return False
    try:
        season = int(next_tv_data.get("season"))
        episode = int(next_tv_data.get("episode"))
    except (TypeError, ValueError):
        return False
    if season <= 0 or episode <= 0:
        return False
    current_tv_data = player.data.get("tv_data") or {}
    try:
        current_season = int(current_tv_data.get("season"))
        current_episode = int(current_tv_data.get("episode"))
    except (TypeError, ValueError):
        return True
    return (season, episode) != (current_season, current_episode)


def authoritative_next_tv_data(player, env=None):
    """Prefer dialog/player next_tv_data, falling back to recalculation."""
    kodilog = get_kodilog(env)
    next_tv_data = player.data.get("next_tv_data")
    if player._is_valid_next_tv_data(next_tv_data):
        kodilog(f"[PLAYNEXT] Using authoritative next_tv_data {next_tv_data}")
        return next_tv_data
    next_tv_data = player._get_next_episode_data()
    kodilog(f"[PLAYNEXT] _get_next_episode_data returned {next_tv_data}")
    if player._is_valid_next_tv_data(next_tv_data):
        player.data["next_tv_data"] = next_tv_data
        return next_tv_data
    return None


def check_still_watching_threshold(player, env=None) -> bool:
    """Check consecutive autoplay count and prompt 'Still Watching?' dialog."""
    get_setting = get_setting_fn(env)
    get_property = get_property_fn(env)
    set_property = set_property_fn(env)
    clear_property = clear_property_fn(env)
    threshold = int(get_setting("playnext_threshold", 0))
    if threshold <= 0:
        return False
    count_str = get_property("bobbi_consecutive_autoplays")
    try:
        count = int(count_str) if count_str else 1
    except (ValueError, TypeError):
        count = 1
    if count >= threshold:
        from xbmcgui import Dialog
        confirmed = Dialog().yesno(
            "Still watching?",
            "You've watched several episodes in a row. Continue?",
            yeslabel="Continue",
            nolabel="Stop",
        )
        if not confirmed:
            clear_property("bobbi_consecutive_autoplays")
            clear_property("bobbi_next_dialog_action")
            return True
        count = 1
    else:
        count += 1
    set_property("bobbi_consecutive_autoplays", str(count))
    return False


def queue_elementum_pack_next(player, next_tv_data: dict, env=None) -> bool:
    """Queue the next episode from the currently selected Elementum pack."""
    next_data = _build_elementum_pack_next(env)(player.data, next_tv_data)
    if not next_data:
        return False
    kodilog = get_kodilog(env)
    clear_property = clear_property_fn(env)
    _player_cls(player, env)._nextep_queue.append({"data": next_data})
    kodilog(
        f"[PLAYNEXT] Queued same Elementum pack for "
        f"S{next_tv_data.get('season')}E{next_tv_data.get('episode')}"
    )
    player.stop()
    clear_property("bobbi_next_dialog_action")
    return True


def queue_from_autoscrape_cache(player, next_tv_data: dict, ids: dict, env=None) -> bool:
    """Queue resolved autoplay data or raw results for manual selection."""
    id_value = ids.get("original_id") or ids.get("imdb_id") or ids.get("tmdb_id")
    if id_value is None:
        return False
    kodilog = get_kodilog(env)
    clear_property = clear_property_fn(env)
    cache = _cache(env)
    player_cls = _player_cls(player, env)
    cache_key = _autoscrape_cache_key(env)(
        id_value, next_tv_data.get("season"), next_tv_data.get("episode")
    )
    results_cache_key = _autoscrape_results_cache_key(env)(
        id_value, next_tv_data.get("season"), next_tv_data.get("episode")
    )
    from lib.utils.kodi.settings import auto_play_enabled
    cached_data = cache.get(cache_key) if auto_play_enabled() else None
    if cached_data:
        entry_data = dict(cached_data)
        entry_data["autoplay"] = True
        entry_data["playnext_context"] = True
        player_cls._nextep_queue.append({"data": entry_data})
        kodilog("[PLAYNEXT] Queued autoplay from cache, stopping player")
    else:
        cached_results = cache.get(results_cache_key)
        if not cached_results:
            kodilog(f"[PLAYNEXT] Autoscrape results cache MISS for key={results_cache_key}")
            return False
        entry_data = {
            "mode": player.data.get("mode", "tv"),
            "ids": ids,
            "tv_data": next_tv_data,
            "return_tv_data": player.data.get("tv_data", {}),
            "query": player.data.get("title", ""),
            "media_type": player.data.get("media_type", ""),
            "playnext_context": True,
        }
        player_cls._nextep_queue.append({"data": entry_data, "results": cached_results})
        kodilog("[PLAYNEXT] Queued source search with per-query cache, stopping player")
    player.stop()
    clear_property("bobbi_next_dialog_action")
    return True


def handle_next_dialog_action(player, env=None):
    """Handle PlayNext using the dialog's logical next episode as authority."""
    player_cls = _player_cls(player, env)
    if player.data.get('cinema_continuity'):
        if getattr(player, '_cinema_next_data', None) and player._owns_playback_session():
            prepared = player._cinema_fresh_next()
            if not prepared or not player._owns_playback_session() or player._cinema_cancel.is_set():
                return
            if player.data.get('selection_policy') == 'exact':
                from bobbi_core.playback_request import data_identity
                call = player.playback_client.call
                grant = call(dict(player._owner_context, operation='manual_next',
                    native_instance=player._native_instance, selection_identity=data_identity(prepared),
                    **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
                if not grant.get('authorized'):
                    return
                prepared.update(_parent_request_id=player.playback_session_id,
                                _selection_context=dict(player._owner_context),
                                _continuation_token=grant['token'])
            else:
                player.stop()
            player_cls._nextep_queue.append({'data': prepared})
            player._cinema_next_data = None
        return

    kodilog = get_kodilog(env)
    clear_property = clear_property_fn(env)
    Thread = env_value(env, 'Thread', _default_thread)
    kodilog(
        f"[PLAYNEXT] _handle_next_dialog_action:"
        f" tv_data={player.data.get('tv_data')},"
        f" ids={player.data.get('ids')}"
    )
    if player._check_still_watching_threshold():
        return
    next_tv_data = player._authoritative_next_tv_data()
    if not next_tv_data:
        clear_property("bobbi_next_dialog_action")
        return
    ids = player.data.get("ids", {})
    if player._queue_elementum_pack_next(next_tv_data):
        return
    if player._queue_from_autoscrape_cache(next_tv_data, ids):
        return
    kodilog("[PLAYNEXT] No cache, firing silent background search")
    item_data = {
        "ids": ids,
        "title": player.data.get("title", ""),
        "mode": player.data.get("mode", ""),
        "media_type": player.data.get("media_type", ""),
    }
    Thread(target=player._background_search_and_queue, args=(item_data, next_tv_data)).start()
    clear_property("bobbi_next_dialog_action")


def background_search_and_queue(player, item_data: dict, next_tv_data: dict, env=None) -> None:
    """Search silently in background, queue result, then stop player."""
    kodilog = get_kodilog(env)
    from lib.utils.player.utils import autoscrape_next_episode
    try:
        kodilog("[PLAYNEXT] Background search starting (silent)")
        autoscrape_next_episode(item_data, next_tv_data, force=True)
        kodilog("[PLAYNEXT] Background search complete, checking cache")
        ids = item_data.get("ids", {})
        player._queue_from_autoscrape_cache(next_tv_data, ids)
    except Exception as e:
        kodilog(f"[PLAYNEXT] Background search error: {e}")


def validate_next_episode_inputs(player):
    """Return (tmdb_id, season, episode) or None."""
    if player.data.get("mode") != "tv":
        return None
    ids = player.data.get("ids") or {}
    tmdb_id = ids.get("tmdb_id")
    if not tmdb_id:
        return None
    tv_data = player.data.get("tv_data") or {}
    season = tv_data.get("season")
    episode = tv_data.get("episode")
    if season is None or episode is None:
        return None
    try:
        season = int(season)
        episode = int(episode)
    except (TypeError, ValueError):
        return None
    return tmdb_id, season, episode


def fetch_season_episodes(tmdb_id: str, season: int, env=None) -> Optional[list]:
    season_details = _tmdb_get(env)("season_details", {"id": tmdb_id, "season": season})
    if not season_details or not hasattr(season_details, "episodes"):
        return None
    episodes = getattr(season_details, "episodes", [])
    return episodes or None


def advance_across_season_boundary(
    player, tmdb_id: str, season: int, episode: int, episodes: list, tv_details
) -> Optional[tuple]:
    max_episode = max((getattr(ep, "episode_number", 0) for ep in episodes), default=0)
    next_season = season
    next_episode = episode + 1
    if episode < max_episode:
        return next_season, next_episode, episodes

    all_seasons = getattr(tv_details, "seasons", None)
    if all_seasons:
        real_seasons = {s.season_number for s in all_seasons if getattr(s, "season_number", 0) > 0}
        max_season = max(real_seasons) if real_seasons else 1
    else:
        max_season = getattr(tv_details, "number_of_seasons", 1) or 1
    if season >= max_season:
        return None
    next_season = season + 1
    next_episode = 1
    next_episodes = player._fetch_season_episodes(tmdb_id, next_season)
    if not next_episodes:
        return None
    return next_season, next_episode, next_episodes


def find_next_episode_by_number(episodes: list, target_episode: int, env=None):
    date_cls = env_value(env, 'date', _default_date)
    for ep in episodes:
        if getattr(ep, "episode_number", 0) != target_episode:
            continue
        air_date = getattr(ep, "air_date", None)
        if air_date:
            try:
                parts = air_date.split("-")
                ep_date = date_cls(int(parts[0]), int(parts[1]), int(parts[2]))
                if date_cls.today() < ep_date:
                    return None
            except (ValueError, IndexError):
                pass
        return ep
    return None


def get_next_episode_data(player, env=None):
    """Return next_tv_data dict for the next aired episode, or None."""
    kodilog = get_kodilog(env)
    kodilog(
        f"[PLAYNEXT] _get_next_episode_data: mode={player.data.get('mode')}, "
        f"tv_data={player.data.get('tv_data')}, ids={player.data.get('ids')}"
    )
    inputs = player._validate_next_episode_inputs()
    if not inputs:
        kodilog("[PLAYNEXT] _get_next_episode_data: missing required inputs, returning None")
        return None
    tmdb_id, season, episode = inputs
    kodilog(
        f"[PLAYNEXT] _get_next_episode_data: tmdb_id={tmdb_id},"
        f" season={season}, episode={episode}"
    )
    tv_details = _tmdb_get(env)("tv_details", tmdb_id)
    if not tv_details:
        kodilog("[PLAYNEXT] _get_next_episode_data: tv_details fetch failed, returning None")
        return None
    episodes = player._fetch_season_episodes(tmdb_id, season)
    if not episodes:
        kodilog("[PLAYNEXT] _get_next_episode_data: no episodes found for current season, returning None")
        return None
    pos = player._advance_across_season_boundary(tmdb_id, season, episode, episodes, tv_details)
    if not pos:
        kodilog("[PLAYNEXT] _get_next_episode_data: at series end or boundary fetch failed, returning None")
        return None
    next_season, next_episode, search_episodes = pos
    next_ep = player._find_next_episode_by_number(search_episodes, next_episode)
    if not next_ep:
        kodilog("[PLAYNEXT] _get_next_episode_data: next episode not found or not yet aired, returning None")
        return None
    result = {
        "name": getattr(next_ep, "name", ""),
        "episode": next_episode,
        "season": next_season,
    }
    kodilog(f"[PLAYNEXT] _get_next_episode_data returning: {result}")
    return result


def build_playlist(player, env=None):
    kodilog = get_kodilog(env)
    get_setting = get_setting_fn(env)
    build_url = _build_url(env)
    ListItem = _list_item_cls(env)
    next_tv_data = player._get_next_episode_data()
    kodilog(f"[PLAYNEXT] build_playlist: next_tv_data={next_tv_data}")
    if not next_tv_data:
        return
    ids = player.data.get("ids") or {}
    episode_name = next_tv_data.get("name", "")
    label = f"{next_tv_data.get('season')}x{next_tv_data.get('episode')}. {episode_name}"
    query = player.data.get("title", "")
    if get_setting("autoscrape_next_episode", False):
        url = build_url(
            "play_autoscraped",
            mode=player.data["mode"],
            query=query,
            ids=ids,
            tv_data=next_tv_data,
            preferred_group=player.preferred_group,
            autoplay_context=str(AUTOPLAY_CONTEXT_NEXT_EPISODE),
        )
    else:
        url = build_url(
            "search",
            mode=player.data["mode"],
            query=query,
            ids=ids,
            tv_data=next_tv_data,
            rescrape=True,
            preferred_group=player.preferred_group,
            autoplay_context=str(AUTOPLAY_CONTEXT_NEXT_EPISODE),
            skip_cancel_on_back=True,
        )
    for i in range(player.PLAYLIST.size()):
        if player.PLAYLIST[i].getPath() == url:
            kodilog(f"[PLAYNEXT] build_playlist: duplicate URL, skipping: {url}")
            return
    kodilog(f"[PLAYNEXT] build_playlist: adding to PLAYLIST label={label}, url={url}")
    list_item = ListItem(label=label)
    list_item.setPath(url)
    list_item.setProperty("IsPlayable", "true")
    player.PLAYLIST.add(url=url, listitem=list_item)


def check_cinema_continuity(player, env=None):
    if not player.data.get('cinema_continuity') or not player._owns_playback_session():
        return
    if player._cinema_cancel.is_set() or player.total_time < 60 or player.current_time < 20:
        return
    get_visibility = get_visibility_fn(env)
    monotonic = get_monotonic_fn(env)
    kodilog = get_kodilog(env)
    xbmc = get_xbmc(env)
    deepcopy = env_value(env, 'deepcopy', _default_deepcopy)
    json_dumps = env_value(env, 'json_dumps', _default_json_dumps)
    Thread = env_value(env, 'Thread', _default_thread)

    if (player.data.get('selection_policy') == 'exact' and not player._cinema_next_data
            and 0 < player.total_time - player.current_time <= 120
            and not get_visibility('Player.Paused') and not get_visibility('Player.Caching')):
        from lib.utils.player.next_source_picker import prefetch
        prefetch(player)
    now = monotonic()
    from lib.utils.player.direct_continuity import is_catalog_source, next_direct_data
    if not is_catalog_source(player.data) and now >= getattr(player, '_cinema_generation_due', 0):
        player._cinema_generation_due = now + 2
        from lib.clients.bobbi_library import prepared_generation
        generation = prepared_generation(session=getattr(player, 'prepared_session', None))
        if generation:
            player.notify_cinema_resources_changed(player.playback_session_id, generation)
    gate = getattr(player, '_cinema_discovery', None)
    if gate is None:
        from lib.utils.player.discovery_gate import DiscoveryGate
        gate = player._cinema_discovery = DiscoveryGate()
    token = gate.begin(monotonic())
    if token is not None:
        session = player.playback_session_id
        cancel_event = player._cinema_cancel
        data = deepcopy(player.data)
        prepared_session = getattr(player, 'prepared_session', None)
        intent = getattr(player, '_cinema_prepare_intent', None)
        if isinstance(intent, dict) and intent.get('request_id') == session and intent.get('selected'):
            data['_bt_current_selected'] = deepcopy(intent['selected'])

        def current_session():
            return (player.playback_session_id == session
                    and player._cinema_cancel is cancel_event
                    and not cancel_event.is_set() and player._owns_playback_session())

        def prepare():
            prepared = None
            reason = 'NO_VERIFIED_SAME_VERSION'
            try:
                if current_session():
                    ticket = getattr(player, '_cinema_prepare_ticket', None)
                    if ticket:
                        if prepared_session is None:
                            raise RuntimeError('PREPARATION_ACCOUNT_SCOPE_UNAVAILABLE')
                        status = prepared_session.call('status', {'request_id': ticket},
                            expected_account=prepared_session.capture_account(data, allow_capture=False))
                        if status.get('state') == 'accepted':
                            expected_media = 'tmdb:tv:{}:s{}:e{}'.format((data.get('ids') or {}).get('tmdb_id'),
                                (data.get('tv_data') or {}).get('season'), (data.get('tv_data') or {}).get('episode'))
                            versions = {item['version_key'] for item in status['result'].get('tasks', [])
                                        if item.get('media_id') == expected_media}
                            if len(versions) == 1 and current_session():
                                data['prepared_version_key'] = next(iter(versions))
                                player.data['prepared_version_key'] = data['prepared_version_key']
                                player._cinema_prepare_ticket = None
                    from lib.utils.player.bt_continuity import applies, choose_next, prepared_snapshot
                    if is_catalog_source(data):
                        prepared, reason = next_direct_data(data, lambda: not current_session())
                    elif applies(data):
                        index = prepared_snapshot(session=prepared_session)
                        prepared = choose_next(data, index, lambda: not current_session(), session=prepared_session)
                    else:
                        from lib.clients.bobbi_library import load_index
                        from lib.utils.player.continuity import next_cloud_data
                        index = load_index(session=prepared_session)
                        prepared = next_cloud_data(data, index)
            except Exception as error:
                kodilog('[CINEMA-NEXT] prepare failed: ' + type(error).__name__)
            finally:
                def publish():
                    if current_session():
                        player._cinema_next_data = prepared
                        player._cinema_warm_started = False
                        state = 'SAME_VERSION_RESOLVED' if prepared else reason
                        if state != getattr(player, '_cinema_next_status', None):
                            player._cinema_next_status = state
                            kodilog('[CINEMA-NEXT] ' + state, level=xbmc.LOGINFO)
                gate.finish(token, bool(prepared), monotonic(), publish,
                            provisional=bool(prepared and prepared.get('_next_transport') == 'bt'))
        try:
            Thread(target=prepare, daemon=True).start()
        except RuntimeError:
            gate.finish(token, False, monotonic(), lambda: None)

    if (player._cinema_next_data and not player._cinema_warm_started
            and player._cinema_next_data.get('url', '').startswith('/storage/videos/Clouddrive/CloudDrive/')
            and getattr(player, '_cinema_warm_job', None) is None
            and 0 < player.total_time - player.current_time <= 90
            and not get_visibility('Player.Paused')
            and not get_visibility('Player.Caching')):
        player._cinema_warm_started = True
        warm_data = player._cinema_next_data
        target = warm_data['url']
        warm_job = player._cinema_warm_job = object()
        warm_session = player.playback_session_id
        warm_cancel = player._cinema_cancel

        def warm():
            try:
                from lib.utils.player.continuity import warm_cloud_head

                def cancelled():
                    return (warm_cancel.is_set() or player._cinema_cancel is not warm_cancel
                            or player._cinema_next_data is not warm_data
                            or player.playback_session_id != warm_session or not player._owns_playback_session()
                            or get_visibility('Player.Caching'))

                result = warm_cloud_head(target, cancelled)
                if not cancelled():
                    player._cinema_warm_result = result
                    kodilog('[CINEMA-NEXT] warm ' + json_dumps(result), level=xbmc.LOGINFO)
            except Exception as error:
                kodilog('[CINEMA-NEXT] warm failed: ' + type(error).__name__)
            finally:
                if player._cinema_warm_job is warm_job:
                    player._cinema_warm_job = None
        try:
            Thread(target=warm, daemon=True).start()
        except RuntimeError:
            if player._cinema_warm_job is warm_job:
                player._cinema_warm_job = None


def publish_next_summary(player):
    """Project existing results; the resident authority checks current AV ownership."""
    if (not player.data.get('cinema_continuity') or player._cinema_cancel.is_set()
            or player.data.get('selection_policy') != 'exact' or not getattr(player, '_native_instance', None)):
        return
    from bobbi_core.next_episode_summary import project
    selection = None
    picker = getattr(player, '_cinema_picker_search', None)
    if picker and not picker.cancelled():
        existing = picker.snapshot()
        if existing:
            selection = existing[0]
    gate = getattr(player, '_cinema_discovery', None)
    summary = project(player.data, player._cinema_next_data,
        preparing=bool(gate and gate.inflight()) or getattr(
            player, '_cinema_next_status', None) == 'DIRECT_CLOUD_PREPARING',
        failed=getattr(player, '_cinema_next_status', None) == 'DIRECT_CLOUD_FAILED', selection=selection)
    if summary == getattr(player, '_next_summary_sent', None):
        return
    try:
        call = player.playback_client.call
        reply = call(dict(player._owner_context, operation='next_summary',
            native_instance=player._native_instance, account_scope=player.data.get('_account'), summary=summary))
        if reply.get('accepted'):
            player._next_summary_sent = summary
    except (ValueError, OSError, RuntimeError):
        pass


def notify_cinema_resources_changed(player, request_id, generation):
    """Local index/service completion adapter; it never resolves on this thread."""
    if (request_id != player.playback_session_id or not player._owns_playback_session()
            or player._cinema_cancel.is_set() or not isinstance(generation, str)
            or not generation or len(generation) > 128):
        return False
    gate = getattr(player, '_cinema_discovery', None)
    if gate is None:
        from lib.utils.player.discovery_gate import DiscoveryGate
        gate = player._cinema_discovery = DiscoveryGate()
    return gate.wake(generation)


def cinema_fresh_next(player, env=None):
    """Final bounded ready-cloud check before the one-use next reservation."""
    deepcopy = env_value(env, 'deepcopy', _default_deepcopy)
    from lib.utils.player.bt_continuity import applies, choose_next, prepared_snapshot
    if not applies(player.data):
        return dict(player._cinema_next_data) if player._cinema_next_data else None
    session, cancel = player.playback_session_id, player._cinema_cancel

    def cancelled():
        return (cancel.is_set() or player._cinema_cancel is not cancel
                or player.playback_session_id != session or not player._owns_playback_session())

    data = deepcopy(player.data)
    intent = getattr(player, '_cinema_prepare_intent', None)
    if isinstance(intent, dict) and intent.get('request_id') == session and intent.get('selected'):
        data['_bt_current_selected'] = deepcopy(intent['selected'])
    try:
        prepared_session = getattr(player, 'prepared_session', None)
        return choose_next(data, prepared_snapshot(session=prepared_session), cancelled,
                           fresh=True, session=prepared_session)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def queue_cinema_natural_end(player, env=None):
    if (not player.data.get('cinema_continuity') or not getattr(player, '_cinema_end', False)
            or getattr(player, '_cinema_natural_queued', False) or not player._owns_playback_session()
            or player._cinema_cancel.is_set()):
        return
    kodilog = get_kodilog(env)
    monotonic = get_monotonic_fn(env)
    re_mod = env_value(env, 're', _default_re)
    uuid4 = env_value(env, 'uuid4', _default_uuid4)
    player_cls = _player_cls(player, env)

    player._cinema_next_data = player._cinema_fresh_next()
    if (player.data.get('cinema_continuity') and getattr(player, '_cinema_end', False)
            and player._owns_playback_session() and not player._cinema_cancel.is_set()
            and not player._cinema_next_data):
        kodilog('[CINEMA-NEXT] EOF_WITHOUT_VERIFIED_NEXT', level=get_xbmc(env).LOGINFO)
        from lib.utils.player.next_source_picker import queue
        if queue(player, player_cls._nextep_queue):
            player._cinema_picker_queued = True
            kodilog('[CINEMA-NEXT] NATURAL_EOF_MANUAL_PICKER_RESERVED', level=get_xbmc(env).LOGINFO)
            return
        message = ('下一集尚未在 115 就绪，请稍后重试或手动选源'
                   if str(getattr(player, '_cinema_next_status', '')).startswith('DIRECT_CLOUD')
                   else '本集已播完，未找到同版本下一集，请手动选源')
        get_notification(env)(message, heading='波比TV', time=5000)
    if (not player.data.get('cinema_continuity') or not getattr(player, '_cinema_end', False)
            or not player._owns_playback_session() or player._cinema_cancel.is_set()
            or not player._cinema_next_data):
        return
    if player._check_still_watching_threshold():
        return
    prepared = dict(player._cinema_next_data)
    if player.data.get('selection_policy') == 'exact':
        from bobbi_core.playback_request import context, data_identity
        call = player.playback_client.call
        try:
            grant = call(dict(player._owner_context, operation='authorize_next',
                native_instance=player._native_instance, selection_identity=data_identity(prepared),
                **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
            if not grant.get('authorized'):
                return
            child = prepared.get('request_id')
            if not isinstance(child, str) or not re_mod.fullmatch('[0-9a-f]{32}', child):
                child = uuid4().hex
            reserved = call(dict(player._owner_context, operation='reserve_child',
                token=grant['token'], child_request_id=child,
                selection_identity=data_identity(prepared),
                **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
            prepared['_selection_context'] = context(reserved, child)
            prepared['request_id'] = prepared['_ui_reserved_request'] = child
            prepared.pop('_parent_request_id', None)
            prepared.pop('_continuation_token', None)
        except (AttributeError, OSError, ValueError, RuntimeError) as error:
            kodilog('[CINEMA-NEXT] NATURAL_RESERVATION_REJECTED ' + type(error).__name__, level=get_xbmc(env).LOGWARNING)
            return
    entry = {'data': prepared}
    wait_end = getattr(getattr(player, 'kodi_monitor', None), 'wait_for_reserved_next', None)
    if player.data.get('selection_policy') == 'exact' and callable(wait_end):
        entry['kodi_end_wait'] = (wait_end, monotonic())
    player_cls._nextep_queue.append(entry)
    player._cinema_natural_queued = True
    player._cinema_next_data = None
    kodilog('[CINEMA-NEXT] NATURAL_EOF_SAME_VERSION_HANDOFF', level=get_xbmc(env).LOGINFO)


def queue_cinema_transport_end(player, budget_seconds, env=None):
    recovery = getattr(player, '_transport_recovery', None)
    if (not recovery or not recovery.stop_sent or recovery.state in ('REJECTED', 'CONSUMED')
            or player._cinema_cancel.is_set() or not 0 < budget_seconds <= TERMINAL_RECONCILIATION_SECONDS):
        return False
    monotonic = get_monotonic_fn(env)
    sleep = get_sleep_fn(env)
    kodilog = get_kodilog(env)
    player_cls = _player_cls(player, env)
    call = player.playback_client.call
    deadline = monotonic() + budget_seconds
    for _ in range(int(budget_seconds * 20) + 1):
        if player._cinema_cancel.is_set() or monotonic() >= deadline:
            return False
        recovery.poll(monotonic(), call, allow_stop=False)
        if recovery.state == 'STOPPED':
            prepared = recovery.reserve(call)
            if prepared is None:
                return False
            player._terminal_reason = 'STOP'
            player._cinema_end = False
            player._cinema_next_data = None
            player.data['completed'] = False
            player._transport_parent_queued = True
            player_cls._nextep_queue.append({'data': prepared})
            kodilog('[CINEMA-TRANSPORT] SAME_FILE_115_CHILD_RESERVED', level=get_xbmc(env).LOGINFO)
            return True
        if recovery.state == 'REJECTED':
            return False
        sleep(min(50, max(1, int((deadline - monotonic()) * 1000))))
    return False
