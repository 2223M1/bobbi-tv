"""Navigation action facade and playback entrypoints.

Domain action groups live under `lib.nav.*`:
- `lib.nav.catalog_menus`: catalog/root/search/anime/telegram/torrserver menus
- `lib.nav.playback_actions`: autoscrape, direct URL, and trailer playback
- `lib.nav.trackers_nuvio`: Trakt, Simkl, and Nuvio auth/resume/library sync
- `lib.nav.settings_maintenance`: settings, view choosers, caches, logs, downloads
- `lib.nav.debrid`: debrid cloud/auth/download actions
- `lib.nav.library_history`: local library & history views

Every public symbol is re-exported here so `lib.router` and all existing callers
continue working without edits.
"""
import json

from lib.clients.stremio.playback import resolve_stremio_playback_url
from lib.nav.catalog_menus import (
    _add_torrent_items,
    _animation_item_menu_entries,
    _animation_menu_entries,
    _anime_item_menu_entries,
    _anime_menu_entries,
    _build_media_menu_entries,
    _build_search_item_menu_entries,
    _get_cached_menu_entries,
    _menu_condition_signature,
    _movie_menu_entries,
    _normalize_torrent_category,
    _notify_trakt_request_failure,
    _render_cached_menu_entries,
    _torrent_categories,
    _tv_menu_entries,
    animation_item,
    animation_menu,
    anime_item,
    anime_menu,
    anime_search,
    direct_menu,
    list_trakt_page,
    mdblist_menu,
    movies_items,
    next_page_anime,
    people_menu,
    render_menu,
    root_menu,
    search,
    search_item,
    search_jackgram,
    search_menu,
    search_tmdb_genres,
    search_tmdb_year,
    telegram_menu,
    torrents,
    trakt_group_menu,
    trakt_list_content,
    tv_menu,
    tv_shows_items,
)
from lib.nav.debrid import (
    ad_auth,
    ad_remove_auth,
    alldebrid_info,
    cloud,
    cloud_details,
    debrider_auth,
    debrider_info,
    debrider_remove_auth,
    download,
    easynews_info,
    get_oc_downloads,
    get_rd_downloads,
    get_tb_downloads,
    oc_auth,
    oc_remove_auth,
    offcloud_info,
    pm_auth,
    pm_remove_auth,
    rd_auth,
    rd_remove_auth,
    real_debrid_info,
    tb_auth,
    tb_remove_auth,
    torbox_info,
)
from lib.nav.library_history import (
    add_to_library,
    clear_history,
    clear_library,
    clear_search_history,
    files_history,
    history_menu,
    library_calendar,
    library_menu,
    library_movies,
    library_shows,
    remove_from_continue_watching,
    remove_from_library,
    search_direct,
    titles_calendar,
    titles_history,
)
from lib.nav.playback_actions import (
    play_autoscraped,
    play_trailer,
    play_url,
)
from lib.nav.settings_maintenance import (
    _set_chooser_content,
    _translate_view_label,
    choose_view,
    clear_all_cached,
    clear_database_cache,
    clear_debrid_cache,
    clear_mdblist_cache,
    clear_stremio_cache,
    clear_tmdb_cache,
    clear_trakt_cache,
    downloads_menu,
    export_settings_backup,
    factory_reset,
    kodi_logs,
    open_burst_config,
    open_download_manager,
    reset_all_settings,
    reset_views,
    restore_settings_backup,
    save_view,
    settings,
    settings_menu,
    test_download_dialog,
    test_resume_dialog,
    test_run_next,
    test_source_select,
    torrentio_selection,
    views_menu,
)
from lib.nav.trackers_nuvio import (
    _NUVIO_LIBRARY_BACKGROUND_SIZE,
    _NUVIO_LIBRARY_POSTER_SIZE,
    _apply_nuvio_add_result,
    _apply_nuvio_remove_result,
    _build_nuvio_library_item,
    _enrich_nuvio_library_item,
    _nuvio_tmdb_id,
    _prepare_resume_search_params,
    _refresh_nuvio_library,
    _to_nuvio_mirror_item,
    nuvio_add_to_library,
    nuvio_auth,
    nuvio_collection_discover,
    nuvio_collection_folders,
    nuvio_collection_source_unavailable,
    nuvio_collection_sources,
    nuvio_collections,
    nuvio_continue_watching,
    nuvio_history,
    nuvio_library,
    nuvio_logout,
    nuvio_menu,
    nuvio_remove_from_library,
    nuvio_remove_progress,
    nuvio_resume,
    nuvio_toggle_addons,
    nuvio_update_history,
    simkl_auth,
    simkl_continue_watching,
    simkl_discard_playback,
    simkl_library,
    simkl_library_items,
    simkl_library_statuses,
    simkl_logout,
    simkl_move_to_status,
    simkl_resume,
    simkl_update_history,
    trakt_auth,
    trakt_auth_revoke,
    trakt_continue_watching,
    trakt_discard_playback,
    trakt_resume,
)
from lib.player import JacktookPLayer
from lib.utils.kodi.utils import (
    ADDON_VERSION,
    CHANGELOG_PATH,
    dialog_text,
    kodilog,
    notification,
    translation,
)


def _resume_search_params(data, params):
    ids = data.get("ids") or {}
    tv_data = data.get("tv_data") or {}
    search_params = {
        "query": data.get("query") or data.get("title") or "",
        "mode": params.get("mode") or data.get("mode") or "",
        "media_type": params.get("media_type") or data.get("media_type") or "",
        "ids": json.dumps(ids),
        "rescrape": True,
        "force_select": True,
    }
    if tv_data:
        search_params["tv_data"] = json.dumps(tv_data)
    if params.get("start_over") == "true" or data.get("_bobbi_start_over") is True:
        search_params["_bobbi_start_over"] = True
    else:
        from lib.cinema.frontend_contract import progress

        percent = progress(data)
        if 0 < percent < 100:
            search_params["_bobbi_resume_percent"] = percent
    return search_params


_CAPTURE_PLAYBACK = object()


def _open_resume_picker(data, params, *, playback_client=_CAPTURE_PLAYBACK):
    search_params = _resume_search_params(data, params)
    if not search_params["query"] or not json.loads(search_params["ids"]):
        return False
    from lib.search import run_search_entry

    options = {} if playback_client is _CAPTURE_PLAYBACK else dict(playback_client=playback_client)
    run_search_entry(search_params, **options)
    return True


def _reselect_cached_torrent(data, params):
    """Stored child URLs are one-use handoffs, never durable playback rights."""
    from urllib.parse import urlsplit

    value = data.get("url")
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.scheme != "plugin" or parts.netloc not in (
        "plugin.video.bobbi.torrent",
        "plugin.video.jacktorr",
    ):
        return False
    search_params = _resume_search_params(data, params)
    ids, tv = data.get("ids"), data.get("tv_data")

    def number(val, minimum):
        return (
            type(val) in (int, str)
            and len(str(val)) <= 12
            and str(val).isascii()
            and str(val).isdigit()
            and minimum <= int(val) <= 999999999999
        )

    valid = (
        isinstance(ids, dict)
        and number(ids.get("tmdb_id"), 1)
        and isinstance(search_params["query"], str)
        and 0 < len(search_params["query"].strip()) <= 512
        and search_params["mode"] in ("movies", "movie", "tv")
    )
    if search_params["mode"] == "tv":
        valid = (
            valid
            and isinstance(tv, dict)
            and number(tv.get("season"), 0)
            and number(tv.get("episode"), 1)
        )
    if not valid:
        notification("这条 BT 历史缺少完整作品资料，请重新进入作品选源；观看记录未修改。")
        return True
    # Preserve the existing progress/start-over forwarding. No old proof is
    # rewritten, no request is reserved for the child URL, and no source opens.
    _open_resume_picker(data, params)
    return True


def _resume_failure_still_current(player, data):
    if (
        getattr(player, "_startup_failed_for_reselect", False) is not True
        or getattr(player, "_start_notified", False)
        or getattr(player, "_was_superseded", False)
    ):
        return False
    if data.get("selection_policy") == "exact":
        try:
            failure = getattr(player, "_startup_failure_receipt", None)
            if failure:
                return player._read_startup_failure() == failure
            snapshot = player.playback_client.call({"operation": "snapshot"})
            owner = player._owner_context
            return (
                snapshot["boot_id"] == owner["boot_id"]
                and snapshot["epoch"] == owner["epoch"]
                and (snapshot.get("desired") or {}).get("request_id") == data.get("request_id")
            )
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError):
            return False
    return player._owns_playback_session()


def play_media(params):
    data = json.loads(params["data"])
    continuing = params.get("continue_watching") == "true"
    if params.get("start_over") == "true":
        for field in (
            "current_time",
            "progress",
            "resume",
            "simkl_resume_progress",
            "trakt_resume_progress",
            "nuvio_resume_percent",
        ):
            data.pop(field, None)
        data["_bobbi_start_over"] = True
    if _reselect_cached_torrent(data, params):
        return
    if continuing:
        # Signed transport URLs and one-use handoff state are not durable
        # history. Reselect the catalogue work, never replay a stored token.
        if data.get("transient_url") and _open_resume_picker(data, params):
            return
        from lib.clients.cinema_ui import is_ui_action

        data["direct_playback_handoff"] = is_ui_action()
        if not data.get("_bobbi_start_over"):
            from lib.cinema.frontend_contract import progress

            percent = progress(data)
            if 0 < percent < 100:
                data["_bobbi_resume_percent"] = percent
    from lib.player import play_standard_navigation, reserve_navigation_entry

    player_options = None
    try:
        data, playback_client, player_options = reserve_navigation_entry(data)
        if player_options["playback_adapter"] == "standard":
            if not play_standard_navigation(
                data, playback_client, player_options, resolve_stremio_playback_url
            ):
                notification("本次未确认打开所选片源，请返回后重试。")
            return
    except (OSError, RuntimeError, ValueError):
        notification(
            "本次播放未完成确认，不会自动重试。"
            if player_options and player_options["playback_adapter"] == "standard"
            else "播放请求未能建立，请返回后重试。"
        )
        return
    data = resolve_stremio_playback_url(data, playback_client=playback_client)
    if not data:
        notification("Failed to resolve playback URL")
        fallback_params = _resume_search_params(json.loads(params["data"]), params)
        has_search_identity = bool(fallback_params["query"]) and bool(
            json.loads(fallback_params["ids"])
        )
        if not has_search_identity:
            kodilog("play_media: cannot fall back to search, missing query/ids")
            return
        kodilog("play_media: playback URL resolution failed, falling back to search")
        from lib.search import run_search_entry

        run_search_entry(fallback_params, playback_client=playback_client)
        return
    player = JacktookPLayer(playback_client=playback_client, **player_options)
    player.run(data=data)
    if continuing and _resume_failure_still_current(player, data):
        _open_resume_picker(data, params, playback_client=playback_client)
    del player


def play_from_pack(params):
    data = json.loads(params.get("data"))
    from lib.player import play_standard_navigation, reserve_navigation_entry

    player_options = None
    try:
        data, playback_client, player_options = reserve_navigation_entry(data)
        if player_options["playback_adapter"] == "standard":
            if not play_standard_navigation(
                data, playback_client, player_options, resolve_stremio_playback_url
            ):
                notification("本次未确认打开所选片源，请返回后重试。")
            return
    except (OSError, RuntimeError, ValueError):
        notification(
            "本次播放未完成确认，不会自动重试。"
            if player_options and player_options["playback_adapter"] == "standard"
            else "播放请求未能建立，请返回后重试。"
        )
        return
    data = resolve_stremio_playback_url(data, playback_client=playback_client)
    if not data:
        return
    player = JacktookPLayer(playback_client=playback_client, **player_options)
    player.run(data=data)
    del player


def addon_update(params):
    import xbmc

    xbmc.executebuiltin("RunScript(script.bobbi.setup,updates)")


def show_changelog(params):
    try:
        from bobbi_platform.version_notes import read_installed_notes

        notes = read_installed_notes(CHANGELOG_PATH, ADDON_VERSION)
        dialog_text(notes["title"], content=notes["body"])
    except ImportError:
        dialog_text(translation(90577), file=CHANGELOG_PATH)
