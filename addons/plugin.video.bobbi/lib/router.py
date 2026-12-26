"""Each saved action maps to one lazy target and one Kodi completion policy."""
from collections import namedtuple
from importlib import import_module
import sys
from urllib import parse


VALID_COMPLETIONS = frozenset(
    {
        "directory",
        "run_plugin",
        "script_or_dialog",
        "end_directory_finally",
        "end_directory_failed_if_handle",
    }
)


RouteSpec = namedtuple("RouteSpec", (
    "group", "actions", "module", "attr_map", "completion",
    "bypass_prepare_catalog", "ensure_tmdb", "pass_params", "custom",
))


def _spec(
    group,
    targets,
    module="",
    *,
    completion="directory",
    bypass_prepare_catalog=False,
    ensure_tmdb=True,
    pass_params=True,
    custom=None,
):
    if completion not in VALID_COMPLETIONS:
        raise ValueError(f"Unsupported route completion: {completion}")
    if isinstance(targets, dict):
        actions = tuple(targets.keys())
        attr_map = dict(targets)
    else:
        actions = tuple(targets)
        attr_map = {name: name for name in actions} if module else {}
    return RouteSpec(
        group=group,
        actions=actions,
        module=module,
        attr_map=attr_map,
        completion=completion,
        bypass_prepare_catalog=bypass_prepare_catalog,
        ensure_tmdb=ensure_tmdb,
        pass_params=pass_params,
        custom=custom,
    )


def _custom_emby_rail(_action, params):
    handle = int(sys.argv[1])
    if params.get("section") in ("resume", "recent"):
        try:
            from bobbi_platform.paths import ProfileBinding

            if not (ProfileBinding().root() / "libraries.sqlite3").is_file():
                if handle >= 0:
                    import xbmcplugin

                    xbmcplugin.endOfDirectory(handle, succeeded=True, cacheToDisc=False)
                return None
        except (ImportError, OSError, ValueError, RuntimeError):
            pass
    from bobbi_platform.emby_dynamic import execute_home_rail

    return execute_home_rail(handle, params)


def _open_remote_page(_action, params):
    """An explicit remote shortcut always opens the named page in the active profile."""
    if int(sys.argv[1]) >= 0 or set(params) != {"action", "section"}:
        return False
    target = {"works": "personal_catalog&wall=1",
              "watch": "continue_watching_menu"}.get(params["section"])
    if not target:
        return False
    from os import urandom
    import xbmc
    import xbmcgui

    # With "return", Kodi restores the last child when the start URI matches.
    # Keep Back for deep links and give only the window entry a new identity.
    uri = "plugin://plugin.video.bobbi/?action=" + target + "&visit=" + urandom(16).hex()
    if xbmc.Monitor().abortRequested():
        return False
    if xbmcgui.getCurrentWindowId() == 10025:
        xbmc.executebuiltin('Container.Update("' + uri + '")')
    else:
        xbmc.executebuiltin('ActivateWindow(Videos,"' + uri + '",return)')
    return True


def _custom_retry_rail(_action, params):
    from lib.cinema.focus_anchor import bump
    import xbmcgui

    return bump(xbmcgui.Window(10000), params.get("rail", ""))


def _route_am6b_warmup():
    """Pre-import the lightweight catalog graph without opening a Kodi window."""
    from lib.clients.tmdb import anime_fast_catalog  # noqa: F401


def _custom_am6b_warm(_action, _params):
    return _route_am6b_warmup()


def _is_am6b_anime_catalog_action(action, params):
    locked_categories = {"Anime_Current_Quarter", "Anime_Movies_New"}
    if action == "next_page_anime":
        return params.get("mode") == "anime" and params.get("category") in locked_categories
    return (
        action == "search_item"
        and params.get("api") == "tmdb"
        and params.get("mode") == "anime"
        and params.get("category") in locked_categories
    )


def _route_am6b_anime_catalog(action, params):
    """Route the locked anime catalogs without importing all navigation clients."""
    from lib.clients.tmdb.anime_fast_catalog import handle_am6b_anime_catalog

    return handle_am6b_anime_catalog(params, next_page=action == "next_page_anime")


def _custom_tmdb_year_or_genres(action, params):
    from lib.clients.tmdb.tmdb import TmdbClient
    from lib.utils.general.utils import set_content_type

    mode = params["mode"]
    set_content_type(mode)
    if action == "search_tmdb_year":
        return TmdbClient.tmdb_search_year(
            mode, params["submode"], int(params["year"]), int(params["page"])
        )
    return TmdbClient.tmdb_search_genres(
        mode,
        params["genre_id"],
        int(params["page"]),
        submode=params.get("submode"),
    )


def _custom_extras(_action, params):
    from lib.gui.extras_window import ExtrasWindow
    from lib.jacktook.utils import ADDON_PATH

    item_information = {
        "tmdb_id": params.get("id"),
        "imdb_id": params.get("imdb_id"),
        "media_type": params.get("media_type"),
        "title": params.get("title"),
        "plot": params.get("plot", ""),
        "genre": params.get("genre", ""),
        "rating": params.get("rating", ""),
        "tv_data": params.get("tv_data", "{}"),
    }
    window = ExtrasWindow("extras.xml", ADDON_PATH, item_information=item_information)
    window.doModal()
    del window


def _resolve_callable(module_name, attr_path):
    target = import_module(module_name)
    for part in attr_path.split("."):
        target = getattr(target, part)
    return target


def _invoke_spec(spec, action, params):
    def _call():
        if spec.custom is not None:
            return spec.custom(action, params)
        attr_path = spec.attr_map.get(action)
        if not attr_path:
            return None
        fn = _resolve_callable(spec.module, attr_path)
        return fn(params) if spec.pass_params else fn()

    if spec.completion == "end_directory_finally":
        import xbmcplugin

        try:
            return _call()
        finally:
            xbmcplugin.endOfDirectory(int(sys.argv[1]), cacheToDisc=False)
    if spec.completion == "end_directory_failed_if_handle":
        try:
            return _call()
        finally:
            if int(sys.argv[1]) >= 0:
                import xbmcplugin

                xbmcplugin.endOfDirectory(int(sys.argv[1]), succeeded=False, cacheToDisc=False)
    return _call()


# ---------------------------------------------------------------------------
# Single-source RouteSpec registry (every action declared exactly once)
# ---------------------------------------------------------------------------

ROUTE_SPECS = (
    # OSD popup bypass routes (never trigger prepare_catalog or ensure_tmdb_init)
    # Direct / pre-TMDb routes
    _spec("direct", {"bobbi_video_addons": "listing"}, "lib.cinema.companion_search", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_section_plugin": "plugin_shortcut"}, "lib.cinema.section_ui", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_search_groups": "listing", "bobbi_search_open_plugin": "open_plugin"},
          "lib.cinema.search_groups", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_edit_sections": "manage", "bobbi_open_section": "open_section", "bobbi_refresh_section": "refresh"},
          "lib.cinema.section_ui", completion="end_directory_failed_if_handle", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_plugin_pref": "preference", "bobbi_plugin_search": "search", "bobbi_plugin_browser": "browser"},
          "lib.cinema.companion_search", completion="end_directory_failed_if_handle", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_relationships": "PeopleClient.relationships"}, "lib.clients.tmdb.people_client", completion="directory", ensure_tmdb=False),
    _spec("direct", {"bobbi_resume_card": "open_resume_card"}, "lib.utils.views.continue_watching", completion="script_or_dialog", ensure_tmdb=False),
    _spec("direct", {"continue_watching_menu": "show_continue_watching"}, "lib.utils.views.continue_watching", completion="directory", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_refresh_resume": "warm"}, "lib.cinema.resume_timeline", completion="run_plugin", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", ("emby_rail",), completion="directory", bypass_prepare_catalog=True, ensure_tmdb=False, custom=_custom_emby_rail),
    _spec("direct", ("source_import_manage_phone",), "lib.services.companion_drop",
          completion="end_directory_failed_if_handle", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"bobbi_add_source": "add_source", "bobbi_paste_intake": "open_keyboard",
                     "stremio_manage_phone": "open_keyboard",
                     "add_custom_stremio_addon": "open_keyboard"}, "lib.services.paste_intake",
          completion="end_directory_failed_if_handle", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", ("bobbi_remote_page",), completion="end_directory_failed_if_handle",
          bypass_prepare_catalog=True, ensure_tmdb=False, custom=_open_remote_page),
    _spec("direct", ("bobbi_retry_rail",), completion="run_plugin", ensure_tmdb=False, custom=_custom_retry_rail),
    _spec("direct", {"bobbi_retry_sources": "open_picker"}, "lib.utils.player.next_source_picker",
          completion="run_plugin", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"personal_catalog": "execute"}, "lib.utils.views.personal_catalog", completion="directory", ensure_tmdb=False),
    _spec("direct", {"personal_catalog_play": "indexed"}, "lib.pan_playback", completion="directory", ensure_tmdb=False),
    _spec("direct", {"personal_catalog_open": "single"}, "lib.pan_playback", completion="directory", ensure_tmdb=False),
    _spec("direct", {"personal_catalog_manage": "manage"}, "lib.utils.views.personal_catalog", completion="script_or_dialog", ensure_tmdb=False),
    _spec("direct", {"pan_play": "play", "pan_history_play": "resume"}, "lib.pan_playback", completion="directory", ensure_tmdb=False),
    _spec("direct", {"pan_vfs_play": "play"}, "lib.pan_playback", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("direct", {"am6b_helper_pick": "helper_pick"}, "lib.clients.maintainable_ui", completion="script_or_dialog", ensure_tmdb=False),
    _spec("direct", {"am6b_home": "handle", "am6b_discovery": "handle", "bobbi_setup": "handle"}, "lib.clients.maintainable_ui", completion="directory", ensure_tmdb=False),
    _spec("direct", {"bobbi_order_episodes": "show_order_episodes"}, "lib.clients.tmdb.episode_order", completion="directory", ensure_tmdb=False),
    _spec("direct", {"bobbi_related_movies": "show_related_movies"}, "lib.clients.tmdb.related_movies", completion="directory", ensure_tmdb=False),
    _spec("direct", {"bobbi_search_prompt": "search_prompt"}, "lib.clients.cinema_ui", completion="script_or_dialog", ensure_tmdb=False),
    _spec("direct", {"bobbi_ui_row": "handle"}, "lib.clients.cinema_ui", completion="directory", ensure_tmdb=False),
    _spec("direct", {"bobbi_library": "handle", "bobbi_open": "handle"}, "lib.clients.bobbi_library", completion="directory", ensure_tmdb=False),
    _spec("direct", ("am6b_warm",), completion="run_plugin", ensure_tmdb=False, pass_params=False, custom=_custom_am6b_warm),
    # AM6B fast-path routes
    _spec("am6b_fast", {"bobbi_refresh_metadata": "hydrate"}, "lib.clients.tmdb.frontend_metadata", completion="run_plugin", ensure_tmdb=False),
    _spec("am6b_fast", {"bobbi_continue_action": "continue_action"}, "lib.utils.views.continue_watching", completion="script_or_dialog", ensure_tmdb=False),
    _spec("am6b_fast", {"am6b_refresh_season_cards": "hydrate"}, "lib.clients.tmdb.season_cards", completion="run_plugin", ensure_tmdb=False),
    _spec(
        "am6b_fast",
        {"am6b_streaming_search": "handle_am6b_streaming_search"},
        "lib.clients.tmdb.anime_fast_catalog",
        completion="directory",
        bypass_prepare_catalog=True,
        ensure_tmdb=False,
    ),
    _spec(
        "am6b_fast",
        {
            "am6b_streaming_catalog": "handle_am6b_streaming_catalog",
            "am6b_open_streaming_item": "handle_am6b_open_item",
            "am6b_refresh_anime_catalog": "hydrate_am6b_anime_catalog",
            "am6b_refresh_anime_search": "hydrate_am6b_anime_search",
        },
        "lib.clients.tmdb.anime_fast_catalog",
        completion="directory",
        ensure_tmdb=False,
    ),
    # Stremio group
    _spec(
        "stremio",
        (
            "stremio_toggle_addons",
            "stremio_toggle_catalogs",
            "stremio_toggle_tv_addons",
            "stremio_filtered_selection",
            "configure_stremio_addon",
            "remove_custom_stremio_addon",
            "rename_stremio_addon",
            "rename_stremio_catalog",
            "stremio_bypass_addons_select",
            "stremio_subtitle_addons_select",
        ),
        "lib.clients.stremio.addon_selection",
        completion="script_or_dialog",
    ),
    _spec("stremio", ("stremio_login", "stremio_logout", "stremio_update"), "lib.clients.stremio.authentication", completion="script_or_dialog"),
    _spec("stremio", ("torrentio_toggle_providers",), "lib.clients.stremio.torrentio", completion="script_or_dialog"),
    _spec("stremio", ("list_catalog", "list_catalog_genres", "search_catalog"), "lib.clients.catalog_hub", completion="directory"),
    _spec(
        "stremio",
        (
            "clear_stremio_search_history",
            "list_stremio_seasons",
            "list_stremio_episodes",
            "list_stremio_movie",
            "list_stremio_tv_streams",
            "list_stremio_tv",
        ),
        "lib.clients.stremio.catalog_menus",
        completion="directory",
    ),
    # TMDb group
    _spec(
        "tmdb",
        ("search_tmdb_year", "search_tmdb_genres"),
        completion="directory",
        custom=_custom_tmdb_year_or_genres,
    ),
    _spec(
        "tmdb",
        {
            "search_people_by_id": "PeopleClient.search_people_by_id",
            "handle_tmdb_person_details": "PeopleClient.handle_tmdb_person_details",
            "handle_tmdb_person_info": "PeopleClient.handle_tmdb_person_info",
        },
        "lib.clients.tmdb.people_client",
        completion="directory",
    ),
    _spec("tmdb", {"handle_collection_details": "TmdbCollections.add_collection_details"}, "lib.clients.tmdb.collections", completion="directory"),
    _spec(
        "tmdb",
        {
            "handle_tmdb_search": "TmdbClient.handle_tmdb_search",
            "handle_tmdb_query": "TmdbClient.handle_tmdb_query",
            "search_tmdb_lang": "TmdbClient.show_lang_items",
            "search_tmbd_network": "TmdbClient.show_network_items",
            "search_tmdb_recommendations": "TmdbClient.search_tmdb_recommendations",
            "search_tmdb_similar": "TmdbClient.search_tmdb_similar",
            "tmdb_search_modes": "TmdbClient.tmdb_search_modes",
            "tmdb_episode_search_modes": "TmdbClient.tmdb_episode_search_modes",
            "rescrape_tmdb_media": "TmdbClient.rescrape_tmdb_media",
            "show_tmdb_item": "TmdbClient.show_tmdb_item",
            "handle_collection_query": "TmdbClient.handle_collection_query",
            "handle_keyword_search": "TmdbClient.handle_keyword_search",
            "show_keyword_results": "TmdbClient.show_keyword_results",
        },
        "lib.clients.tmdb.tmdb",
        completion="directory",
    ),
    # Trakt group
    _spec(
        "trakt",
        {
            "trakt_add_to_watchlist": "TraktClient.trakt_add_to_watchlist",
            "trakt_remove_from_watchlist": "TraktClient.trakt_remove_from_watchlist",
            "trakt_add_to_favorites": "TraktClient.trakt_add_to_favorites",
            "trakt_remove_from_favorites": "TraktClient.trakt_remove_from_favorites",
            "trakt_mark_as_watched": "TraktClient.trakt_mark_as_watched",
            "trakt_mark_as_unwatched": "TraktClient.trakt_mark_as_unwatched",
            "add_to_collection": "TraktClient.trakt_add_to_collection",
            "remove_from_collection": "TraktClient.trakt_remove_from_collection",
            "trakt_create_list": "TraktClient.trakt_create_list",
            "trakt_delete_list": "TraktClient.trakt_delete_list",
            "trakt_like_list": "TraktClient.trakt_like_list",
            "trakt_unlike_list": "TraktClient.trakt_unlike_list",
            "trakt_add_item_to_list": "TraktClient.trakt_add_item_to_list",
            "trakt_remove_item_from_list": "TraktClient.trakt_remove_item_from_list",
        },
        "lib.clients.trakt.trakt",
        completion="run_plugin",
    ),
    _spec("trakt", (
        "trakt_auth", "trakt_auth_revoke", "trakt_continue_watching", "trakt_discard_playback",
        "trakt_resume",
    ), "lib.nav.trackers_nuvio"),
    _spec("trakt", ("trakt_group_menu", "trakt_list_content", "list_trakt_page"), "lib.nav.catalog_menus"),
    # Simkl group
    _spec("simkl", (
        "simkl_auth", "simkl_logout", "simkl_continue_watching", "simkl_library",
        "simkl_library_statuses", "simkl_library_items", "simkl_move_to_status",
        "simkl_update_history", "simkl_resume", "simkl_discard_playback",
    ), "lib.nav.trackers_nuvio"),
    # Nuvio group
    _spec("nuvio", (
        "nuvio_auth", "nuvio_logout", "nuvio_toggle_addons", "nuvio_menu", "nuvio_continue_watching",
        "nuvio_history", "nuvio_library", "nuvio_remove_progress", "nuvio_resume",
        "nuvio_add_to_library", "nuvio_remove_from_library", "nuvio_update_history",
        "nuvio_collections", "nuvio_collection_folders", "nuvio_collection_sources",
        "nuvio_collection_discover", "nuvio_collection_source_unavailable",
    ), "lib.nav.trackers_nuvio"),
    # Debrid group
    _spec("debrid", (
        "rd_auth", "rd_remove_auth", "ad_auth", "ad_remove_auth", "real_debrid_info",
        "alldebrid_info", "debrider_auth", "debrider_remove_auth", "debrider_info",
        "get_rd_downloads", "get_tb_downloads", "get_oc_downloads", "cloud", "cloud_details",
        "pm_auth", "pm_remove_auth", "tb_auth", "tb_remove_auth", "oc_auth", "oc_remove_auth",
        "torbox_info", "offcloud_info", "easynews_info",
    ), "lib.nav.debrid"),
    # Telegram / Jackgram group
    _spec("telegram", ("telegram_menu",), "lib.nav.catalog_menus", ensure_tmdb=False),
    _spec("telegram", ("search_jackgram",), "lib.nav.catalog_menus"),
    _spec("telegram", ("test_jackgram_connection",), "lib.clients.jackgram.utils", completion="script_or_dialog"),
    _spec(
        "telegram",
        (
            "list_jackgram_raw_files",
            "list_jackgram_latest_movies",
            "list_jackgram_latest_series",
            "list_jackgram_title_sources",
        ),
        "lib.clients.jackgram.utils",
        completion="directory",
    ),
    # Torrserver group
    _spec(
        "torrserver",
        (
            "torrent_action",
            "torrent_files",
            "display_picture",
            "display_text",
            "download_torrent_subtitles",
            "download_and_play_subtitles",
        ),
        "lib.utils.torrent.torrserver_utils",
        completion="directory",
    ),
    _spec("torrserver", ("torrents",), "lib.nav.catalog_menus"),
    _spec("torrserver", {"torrentio_selection": "open_providers_selection"},
          "lib.utils.torrentio.utils", pass_params=False, ensure_tmdb=False),
    # WebDAV group
    _spec(
        "webdav",
        (
            "list_webdav",
            "webdav_provider_test",
            "display_text_webdav",
            "show_picture_webdav",
        ),
        "lib.clients.webdav.client",
        completion="directory",
    ),
    # Downloads group
    _spec(
        "downloads",
        (
            "download_video",
            "handle_download_file",
            "handle_cancel_download",
            "handle_pause_download",
            "handle_delete_file",
            "resume_download",
            "download_cloud_file",
            "downloads_viewer",
        ),
        "lib.downloader",
        completion="script_or_dialog",
    ),
    _spec("downloads", ("downloads_menu", "open_download_manager"), "lib.nav.settings_maintenance", ensure_tmdb=False),
    # MDBList group
    _spec(
        "mdblist",
        (
            "search_mdbd_lists",
            "user_mdbd_lists",
            "top_mdbd_lists",
            "show_mdblist_list",
        ),
        "lib.clients.mdblist.mdblist",
        completion="directory",
    ),
    # Cache group
    _spec("cache", ("clear_all_cached",), "lib.nav.settings_maintenance",
          completion="run_plugin", ensure_tmdb=False),
    _spec("cache", {
        "clear_trakt_cache": "clear_trakt_db_cache",
        "clear_tmdb_cache": "clear_tmdb_cache",
        "clear_debrid_cache": "clear_debrid_cache",
        "clear_mdblist_cache": "clear_mdblist_cache",
        "clear_database_cache": "clear_database_cache",
    }, "lib.utils.general.history_helpers", completion="run_plugin", pass_params=False, ensure_tmdb=False),
    _spec("cache", ("clear_stremio_cache",), "lib.utils.general.utils",
          completion="run_plugin", pass_params=False, ensure_tmdb=False),
    _spec("cache", ("clear_history", "clear_search_history"), "lib.nav.library_history",
          completion="run_plugin", ensure_tmdb=False),
    # GUI group
    _spec(
        "gui",
        ("run_next_dialog", "run_resume_dialog"),
        "lib.gui.custom_dialogs",
        completion="script_or_dialog",
    ),
    _spec("gui", ("extras",), completion="script_or_dialog", custom=_custom_extras),
    _spec("gui", {
        "test_source_select": "source_select_mock", "test_run_next": "run_next_mock",
        "test_resume_dialog": "resume_dialog_mock", "test_download_dialog": "download_dialog_mock",
    }, "lib.gui.custom_dialogs", completion="script_or_dialog", pass_params=False, ensure_tmdb=False),
    # Source manager group
    _spec(
        "source_manager",
        {"source_manager_toggle": "open_source_manager_dialog", "manage_search_sources": "open_unified_sources_hub"},
        "lib.gui.source_manager_dialog",
        completion="script_or_dialog",
        pass_params=False,
    ),
    # Core fallback group
    _spec("core", {"search": "run_search_entry"}, "lib.search", completion="directory"),
    _spec("core", ("open_excluded_languages_dialog",), "lib.gui.excluded_languages_dialog", completion="script_or_dialog", pass_params=False),
    _spec(
        "core",
        ("choose_external_scraper", "open_external_scraper_settings"),
        "lib.gui.external_scraper_dialog",
        completion="script_or_dialog",
        pass_params=False,
    ),
    _spec("core", ("resolve_for_pack_selection", "resolve_for_subtitles"), "lib.actions", completion="script_or_dialog"),
    _spec("core", ("show_episodes_details", "show_seasons_details"), "lib.utils.views.shows", completion="directory"),
    _spec("core", ("delete_last_title_entry",), "lib.utils.views.last_titles", completion="run_plugin"),
    _spec("core", ("search_menu", "anime_menu", "animation_menu", "animation_item"),
          "lib.nav.catalog_menus", ensure_tmdb=False),
    _spec("core", (
        "tv_shows_items", "movies_items", "direct_menu", "anime_item", "anime_search",
        "tv_menu", "search_item", "next_page_anime",
    ), "lib.nav.catalog_menus"),
    _spec("core", (
        "history_menu", "files_history", "titles_history", "library_menu", "library_shows",
        "library_movies", "remove_from_library", "clear_library", "add_to_library",
    ), "lib.nav.library_history", ensure_tmdb=False),
    _spec("core", ("search_direct", "titles_calendar", "library_calendar"), "lib.nav.library_history"),
    _spec("core", ("play_media", "play_from_pack"), "lib.navigation"),
    _spec("core", ("addon_update", "show_changelog"), "lib.navigation", ensure_tmdb=False),
    _spec("core", ("play_autoscraped", "play_trailer"), "lib.nav.playback_actions"),
    _spec("core", ("play_url",), "lib.nav.playback_actions", bypass_prepare_catalog=True, ensure_tmdb=False),
    _spec("core", ("settings_menu", "settings", "choose_view", "save_view", "reset_views", "views_menu"),
          "lib.nav.settings_maintenance", ensure_tmdb=False),
    _spec("core", {
        "export_settings_backup": "export_settings_backup", "restore_settings_backup": "restore_settings_backup",
        "reset_all_settings": "reset_all_settings_action", "factory_reset": "factory_reset_action",
    }, "lib.utils.kodi.settings_backup", ensure_tmdb=False),
    _spec("core", {"open_burst_config": "burst_addon_settings"}, "lib.utils.kodi.utils",
          pass_params=False, ensure_tmdb=False),
    _spec("core", {"kodi_logs": "show_log_export_dialog"}, "lib.utils.general.utils", ensure_tmdb=False),
    _spec("core", {"remove_continue_watching": "remove_from_continue_watching"}, "lib.nav.library_history"),
)


def _index_routes(specs):
    routes = {}
    for spec in specs:
        for action in spec.actions:
            if action in routes:
                raise ValueError(f"Duplicate route action declaration: {action}")
            routes[action] = spec
    return routes


ROUTE_BY_ACTION = _index_routes(ROUTE_SPECS)


def addon_router(*, prepare_catalog=None):
    param_string = sys.argv[2][1:] if len(sys.argv) > 2 and sys.argv[2] else ""
    params = dict(parse.parse_qsl(param_string))
    action = params.get("action", "")
    # Kodi favourites and saved URLs may outlive the version that created them.
    if action.startswith("bobi_"):
        action = params["action"] = "bobbi_" + action[5:]

    if not param_string:
        if prepare_catalog is not None:
            prepare_catalog()
        from lib.nav.catalog_menus import root_menu
        return root_menu()

    spec = ROUTE_BY_ACTION.get(action)
    if spec is None:
        return None
    if prepare_catalog is not None and not spec.bypass_prepare_catalog:
        prepare_catalog()
    if _is_am6b_anime_catalog_action(action, params):
        return _route_am6b_anime_catalog(action, params)
    if spec.ensure_tmdb:
        from lib.utils.tmdb_init import ensure_tmdb_init
        ensure_tmdb_init()
    return _invoke_spec(spec, action, params)
