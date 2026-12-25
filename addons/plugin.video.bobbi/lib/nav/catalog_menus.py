"""Catalog menus, cached menu builders, TMDb/Trakt/Anime/Telegram browse actions, and TorrServer listings."""
import json
import os

from xbmcplugin import addDirectoryItem

import lib.nav.library_history as library_history_navigation
from lib.api.trakt.trakt import ProviderException
from lib.api.trakt.trakt_utils import is_trakt_auth
from lib.clients.catalog_hub import list_merged_catalogs
from lib.clients.tmdb.tmdb import TmdbClient
from lib.clients.trakt.trakt import TraktClient
from lib.db.cached import RuntimeCache, cache
from lib.utils.general.items_menus import (
    animation_items,
    anime_items,
    movie_items,
    root_menu_items,
    trakt_movie_discovery_items,
    trakt_movie_library_items,
    trakt_tv_discovery_items,
    trakt_tv_library_items,
    tv_items,
)
from lib.utils.general.utils import (
    build_list_item,
    set_content_type,
    set_pluging_category,
)
from lib.utils.kodi.utils import (
    ADDON_PATH,
    JACKTORR_ADDON,
    action_url_run,
    add_directory_items_batch,
    apply_section_view,
    build_url,
    end_of_directory,
    get_addon_handle,
    get_setting,
    make_list_item,
    notification,
    play_info_hash,
    translation,
)
from lib.utils.torrent.display_metadata import get_display_metadata, prune_display_metadata
from lib.utils.torrent.torrserver_init import get_torrserver_api


def _menu_condition_signature(items):
    signature = []
    for item in items:
        condition = item.get("condition")
        signature.append(True if condition is None else bool(condition()))
    return tuple(signature)


def _get_cached_menu_entries(cache_key, builder, *builder_args, **builder_kwargs):
    cached_menu_entries = RuntimeCache.get(cache_key)
    if cached_menu_entries is not None:
        return cached_menu_entries

    menu_entries = builder(*builder_args, **builder_kwargs)
    RuntimeCache.set(cache_key, menu_entries)
    return menu_entries


def _build_search_item_menu_entries(items, mode=None, filter_api=None):
    menu_entries = []
    for item in items:
        if filter_api and item.get("api") != filter_api:
            continue
        menu_entries.append(
            {
                "url": build_url(
                    "search_item",
                    category=item["category"],
                    mode=item["mode"],
                    submode=mode,
                    api=item["api"],
                ),
                "name": item["name"],
                "icon": item["icon"],
                "is_folder": True,
            }
        )
    return menu_entries


def _build_media_menu_entries(items):
    menu_entries = []
    for item in items:
        if item.get("action"):
            url = build_url(item["action"], **item.get("params", {}))
        else:
            url = build_url(
                "search_item",
                mode=item["mode"],
                submode=item.get("submode", ""),
                query=item["query"],
                api=item["api"],
            )
        menu_entries.append(
            {
                "url": url,
                "name": item["name"],
                "icon": item["icon"],
                "is_folder": True,
            }
        )
    return menu_entries


def _tv_menu_entries():
    return _build_media_menu_entries(tv_items)


def _movie_menu_entries():
    return _build_media_menu_entries(movie_items)


def _animation_item_menu_entries(mode):
    return _build_search_item_menu_entries(
        animation_items,
        mode=mode,
        filter_api=None if mode == "tv" else "tmdb",
    )


def _animation_menu_entries():
    return [
        {
            "url": build_url("animation_item", mode="tv"),
            "name": translation(90007),
            "icon": "tv.png",
            "is_folder": True,
        },
        {
            "url": build_url("animation_item", mode="movies"),
            "name": translation(90008),
            "icon": "movies.png",
            "is_folder": True,
        },
    ]


def _anime_menu_entries():
    return [
        {
            "url": build_url("anime_item", mode="tv"),
            "name": translation(90007),
            "icon": "tv.png",
            "is_folder": True,
        },
        {
            "url": build_url("anime_item", mode="movies"),
            "name": translation(90008),
            "icon": "movies.png",
            "is_folder": True,
        },
    ]


def _anime_item_menu_entries(mode):
    return _build_search_item_menu_entries(anime_items, mode=mode)


def _render_cached_menu_entries(menu_entries, cache=True):
    directory_items = []
    for menu_entry in menu_entries:
        directory_items.append(
            (
                menu_entry["url"],
                build_list_item(menu_entry["name"], menu_entry["icon"]),
                menu_entry.get("is_folder", True),
            )
        )
    add_directory_items_batch(directory_items)


def render_menu(items, cache=True, cache_key=None, condition_results=None):
    def _build_menu_entries():
        menu_entries = []
        for index, item in enumerate(items):
            condition_met = (
                condition_results[index]
                if condition_results is not None
                else "condition" not in item or bool(item["condition"]())
            )
            if not condition_met:
                continue
            name = item["name"]
            if isinstance(name, int):
                name = translation(name)
            menu_entries.append(
                {
                    "name": name,
                    "icon": item["icon"],
                    "url": build_url(item["action"], **item.get("params", {})),
                    "is_folder": item.get("is_folder", True),
                }
            )
        return menu_entries

    menu_entries = (
        _build_menu_entries()
        if not cache_key
        else _get_cached_menu_entries(cache_key, _build_menu_entries)
    )
    _render_cached_menu_entries(menu_entries)
    end_of_directory(cache=cache)


def root_menu():
    set_pluging_category(translation(90069))
    condition_results = _menu_condition_signature(root_menu_items)
    render_menu(
        root_menu_items,
        cache=False,
        cache_key=f"nav.root:{condition_results}",
        condition_results=condition_results,
    )
    apply_section_view("view.main")


def animation_menu(params):
    _render_cached_menu_entries(
        _get_cached_menu_entries(
            "nav.animation_menu",
            _animation_menu_entries,
        )
    )
    end_of_directory()
    apply_section_view("view.main")


def animation_item(params):
    mode = params.get("mode")
    _render_cached_menu_entries(
        _get_cached_menu_entries(
            f"nav.animation_item:{mode}",
            _animation_item_menu_entries,
            mode,
        )
    )
    end_of_directory()
    if mode == "tv":
        apply_section_view("view.tvshows")
    else:
        apply_section_view("view.movies")


def telegram_menu(params):
    set_pluging_category(translation(90013))
    add_directory_items_batch(
        [
            (
                build_url("search_jackgram", mode="direct"),
                build_list_item(translation(30262), "search.png"),
                True,
            ),
            (
                build_url("list_jackgram_latest_movies", page=1),
                build_list_item(translation(90369), "movies.png"),
                True,
            ),
            (
                build_url("list_jackgram_latest_series", page=1),
                build_list_item(translation(90370), "tv.png"),
                True,
            ),
            (
                build_url("list_jackgram_raw_files", page=1),
                build_list_item(translation(90371), "cloud.png"),
                True,
            ),
            (
                build_url("test_jackgram_connection"),
                build_list_item(translation(30259), "settings.png"),
                False,
            ),
        ]
    )
    end_of_directory()
    apply_section_view("view.main")


def search_jackgram(params):
    jparams = dict(params)
    jparams["jackgram_only"] = "true"
    jparams["history_key"] = "direct_jackgram"
    jparams.setdefault("mode", "direct")
    jparams["label_id"] = 30262
    return library_history_navigation.search_direct(jparams)


def search_tmdb_year(params):
    mode = params["mode"]
    submode = params["submode"]
    page = int(params["page"])
    year = int(params["year"])

    set_content_type(mode)
    TmdbClient.tmdb_search_year(mode, submode, year, page)


def search_tmdb_genres(params):
    mode = params["mode"]
    submode = params["submode"]
    genre_id = params["genre_id"]
    page = int(params["page"])

    set_content_type(mode)
    TmdbClient.tmdb_search_genres(mode, genre_id, page, submode=submode)


def tv_shows_items(params):
    set_pluging_category(translation(90007))
    stremio_only = get_setting("stremio_only_catalogs", False)

    if not stremio_only:
        _render_cached_menu_entries(
            _get_cached_menu_entries(
                "nav.tv_items:default",
                _tv_menu_entries,
            )
        )
    list_merged_catalogs(menu_type="series", sub_menu_type="series")
    end_of_directory()
    apply_section_view("view.main")


def movies_items(params):
    set_pluging_category(translation(90008))
    stremio_only = get_setting("stremio_only_catalogs", False)

    if not stremio_only:
        _render_cached_menu_entries(
            _get_cached_menu_entries(
                "nav.movie_items:default",
                _movie_menu_entries,
            )
        )
    list_merged_catalogs(menu_type="movie", sub_menu_type="movie")
    end_of_directory()
    apply_section_view("view.main")


def direct_menu(params):
    library_history_navigation.search_direct({"mode": "direct"})


def trakt_group_menu(params):
    mode = params["mode"]
    group = params["group"]

    def _group_items(items):
        return [
            {
                "name": item["name"],
                "icon": item["icon"],
                "action": "search_item",
                "params": {
                    "mode": item["mode"],
                    "submode": item.get("submode", ""),
                    "query": item["query"],
                    "api": item["api"],
                },
            }
            for item in items
        ]

    if group == "library" and not (get_setting("trakt_enabled") and is_trakt_auth()):
        notification(translation(90998), time=3000)
        end_of_directory(cache=False)
        return

    if mode == "tv" and group == "library":
        set_pluging_category(translation(90292))
        render_menu(_group_items(trakt_tv_library_items), cache=False)
        apply_section_view("view.tvshows")
        return

    if mode == "tv" and group == "discovery":
        set_pluging_category(translation(90293))
        render_menu(_group_items(trakt_tv_discovery_items), cache=False)
        apply_section_view("view.tvshows")
        return

    if mode == "movies" and group == "library":
        set_pluging_category(translation(90292))
        render_menu(_group_items(trakt_movie_library_items), cache=False)
        apply_section_view("view.movies")
        return

    if mode == "movies" and group == "discovery":
        set_pluging_category(translation(90293))
        render_menu(_group_items(trakt_movie_discovery_items), cache=False)
        apply_section_view("view.movies")
        return

    end_of_directory(cache=False)


def search_menu(params):
    set_pluging_category(translation(90006))
    directory_items = [
        (
            build_url("handle_tmdb_search", mode="multi", page=1),
            build_list_item(translation(90207), "search.png"),
            True,
        ),
        (
            build_url("search_direct", mode="direct"),
            build_list_item(translation(90011), "search.png"),
            True,
        ),
        (
            build_url("handle_keyword_search", mode="multi"),
            build_list_item(translation(90368), "tmdb.png"),
            True,
        ),
    ]

    tmdb_history = cache.get_list(key="multi")
    if tmdb_history:
        header = make_list_item(label=f"[B][COLOR gray]— {translation(90208)} —[/COLOR][/B]")
        header.setProperty("IsPlayable", "false")
        directory_items.append(("", header, False))

        for _, text in tmdb_history[:5]:
            list_item = make_list_item(label=f"[I]{text}[/I]")
            list_item.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "tmdb.png")})
            list_item.setProperty("IsPlayable", "false")
            directory_items.append(
                (
                    build_url("handle_tmdb_search", mode="multi", page=1, query=text),
                    list_item,
                    True,
                )
            )

    direct_history = cache.get_list(key="direct")
    if direct_history:
        header = make_list_item(label=f"[B][COLOR gray]— {translation(90209)} —[/COLOR][/B]")
        header.setProperty("IsPlayable", "false")
        directory_items.append(("", header, False))

        for mode, text in direct_history[:5]:
            list_item = make_list_item(label=f"[I]{text}[/I]")
            list_item.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "search.png")})
            list_item.setProperty("IsPlayable", "true")
            directory_items.append(
                (
                    build_url("search", mode=mode, query=text, direct=True),
                    list_item,
                    False,
                )
            )

    if tmdb_history or direct_history:
        clear_li = make_list_item(label=translation(90210))
        clear_li.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "clear.png")})
        directory_items.append((build_url("clear_search_history"), clear_li, False))

    add_directory_items_batch(directory_items)
    end_of_directory()
    apply_section_view("view.main")


def anime_menu(params):
    set_pluging_category(translation(90009))
    _render_cached_menu_entries(
        _get_cached_menu_entries(
            "nav.anime_menu",
            _anime_menu_entries,
        )
    )
    end_of_directory()
    apply_section_view("view.main")


def anime_item(params):
    set_pluging_category(translation(90009))
    mode = params.get("mode")
    stremio_only = get_setting("stremio_only_catalogs", False)

    if mode == "tv":
        if not stremio_only:
            _render_cached_menu_entries(
                _get_cached_menu_entries(
                    "nav.anime_item:tv",
                    _anime_item_menu_entries,
                    mode,
                )
            )
        list_merged_catalogs(menu_type="anime", sub_menu_type="series")
    if mode == "movies":
        if not stremio_only:
            _render_cached_menu_entries(
                _get_cached_menu_entries(
                    "nav.anime_item:movies",
                    _anime_item_menu_entries,
                    mode,
                )
            )
        list_merged_catalogs(menu_type="anime", sub_menu_type="movie")
    end_of_directory()
    apply_section_view("view.main")


def tv_menu(params):
    set_pluging_category(translation(90010))
    list_merged_catalogs(menu_type="tv")
    end_of_directory()
    apply_section_view("view.main")


def search(params):
    from lib.search import run_search_entry

    run_search_entry(params)


def _normalize_torrent_category(category):
    if not isinstance(category, str):
        return None
    category = category.strip()
    return category or None


def _torrent_categories(torrent_list):
    categories = {_normalize_torrent_category(torrent.get("category")) for torrent in torrent_list}
    return sorted(
        (category for category in categories if category is not None),
        key=lambda category: (category.casefold(), category),
    ) + ([None] if None in categories else [])


def _add_torrent_items(torrent_list):
    api = get_torrserver_api()
    for torrent in torrent_list:
        info_hash = torrent.get("hash")
        display_metadata = get_display_metadata(api._base_url, info_hash)
        display_title = display_metadata.get("title") or torrent.get("title", "")
        display_plot = display_metadata.get("plot", "")
        display_poster = display_metadata.get("poster") or torrent.get("poster") or ""

        context_menu_items = [(translation(30700), play_info_hash(info_hash))]

        parsed_data = {}
        if info_hash:
            from lib.utils.torrent.torrserver_utils import get_torrent_meta

            parsed_data = get_torrent_meta(info_hash)

        parsed_ids = (
            parsed_data.get("ids", {}) if isinstance(parsed_data.get("ids", {}), dict) else {}
        )
        meta = {
            "title": parsed_data.get("title") or display_title,
            "mode": parsed_data.get("mode", ""),
            "ids": {
                "tmdb_id": parsed_ids.get("tmdb_id", ""),
                "tvdb_id": parsed_ids.get("tvdb_id", ""),
                "imdb_id": parsed_ids.get("imdb_id"),
                "original_id": parsed_ids.get("original_id", ""),
            },
            "tv_data": parsed_data.get("tv_data", {}),
        }
        context_menu_items.append(
            (
                translation(90082),
                action_url_run(
                    "download_torrent_subtitles",
                    hash=info_hash,
                    meta=json.dumps(meta),
                ),
            )
        )

        if torrent.get("stat") not in [0, 4, 8]:
            context_menu_items.append(
                (
                    translation(30709),
                    action_url_run("torrent_action", info_hash=info_hash, action_str="drop"),
                )
            )

        context_menu_items.extend(
            [
                (
                    translation(30705),
                    action_url_run(
                        "torrent_action",
                        info_hash=info_hash,
                        action_str="remove_torrent",
                    ),
                ),
                (
                    translation(30707),
                    action_url_run(
                        "torrent_action",
                        info_hash=info_hash,
                        action_str="torrent_status",
                    ),
                ),
            ]
        )

        torrent_li = build_list_item(display_title, "magnet.png", poster_path=display_poster)
        get_video_info_tag = getattr(torrent_li, "getVideoInfoTag", None)
        if callable(get_video_info_tag):
            video_info_tag = get_video_info_tag()
            video_info_tag.setTitle(display_title)
            if display_plot:
                video_info_tag.setPlot(display_plot)
        else:
            torrent_li.setInfo("video", {"title": display_title, "plot": display_plot})
        torrent_li.addContextMenuItems(context_menu_items)
        addDirectoryItem(
            get_addon_handle(),
            build_url("torrent_files", info_hash=info_hash),
            torrent_li,
            isFolder=True,
        )


def torrents(params):
    if not JACKTORR_ADDON:
        notification(translation(30253))
        end_of_directory(cache=False)
        return

    api = get_torrserver_api()
    torrent_list = api.torrents()
    prune_display_metadata(api._base_url)
    uncategorized = str(params.get("uncategorized", "")).lower() == "true"
    selected_category = _normalize_torrent_category(params.get("category"))

    if uncategorized or selected_category:
        category_label = translation(90963) if uncategorized else selected_category
        set_pluging_category(f"{translation(90012)}: {category_label}")
        if uncategorized:
            torrent_list = (
                torrent
                for torrent in torrent_list
                if _normalize_torrent_category(torrent.get("category")) is None
            )
        else:
            torrent_list = (
                torrent
                for torrent in torrent_list
                if _normalize_torrent_category(torrent.get("category")) == selected_category
            )
        _add_torrent_items(torrent_list)
    else:
        set_pluging_category(translation(90012))
        for category in _torrent_categories(torrent_list):
            label = category or translation(90963)
            torrent_li = build_list_item(label, "magnet.png")
            query = {"uncategorized": True} if category is None else {"category": category}
            addDirectoryItem(
                get_addon_handle(), build_url("torrents", **query), torrent_li, isFolder=True
            )
    end_of_directory()
    apply_section_view("view.downloads", content_type="files")


def people_menu(mode):
    set_pluging_category(translation(90078))
    addDirectoryItem(
        get_addon_handle(),
        build_url(
            "search_item",
            mode=mode,
            api="tmdb",
            query="tmdb_people",
            subquery="search_people",
        ),
        build_list_item(translation(90081), "search.png"),
        isFolder=True,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url(
            "search_item",
            mode=mode,
            api="tmdb",
            query="tmdb_people",
            subquery="latest_people",
        ),
        build_list_item(translation(90080), "tmdb.png"),
        isFolder=True,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url(
            "search_item",
            mode=mode,
            api="tmdb",
            query="tmdb_people",
            subquery="popular_people",
        ),
        build_list_item(translation(90079), "tmdb.png"),
        isFolder=True,
    )
    end_of_directory()
    apply_section_view("view.main")


def mdblist_menu(mode):
    set_pluging_category(translation(90372))
    addDirectoryItem(
        get_addon_handle(),
        build_url("search_mdbd_lists", mode=mode, page=1),
        build_list_item(translation(90076), "search.png"),
        isFolder=True,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url("top_mdbd_lists", mode=mode, page=1),
        build_list_item(translation(90074), "mdblist.png"),
        isFolder=True,
    )
    addDirectoryItem(
        get_addon_handle(),
        build_url("user_mdbd_lists", mode=mode, page=1),
        build_list_item(translation(90075), "mdblist.png"),
        isFolder=True,
    )
    end_of_directory()
    apply_section_view("view.main")


def _notify_trakt_request_failure(error):
    notification(error.user_message, time=3500)


def search_item(params):
    query = params.get("query", "")
    category = params.get("category", None)
    api = params["api"]
    mode = params["mode"]
    submode = params.get("submode", "")
    page = int(params.get("page", 1))

    if api == "trakt":
        try:
            result = TraktClient.handle_trakt_query(
                query, category, mode, page, submode, api, params=params
            )
            if result is not None:
                TraktClient.process_trakt_result(
                    result,
                    query,
                    category,
                    mode,
                    submode,
                    api,
                    page,
                    search_term=params.get("search_term", ""),
                )
        except ProviderException as error:
            _notify_trakt_request_failure(error)
            end_of_directory(cache=False)
    elif api == "tmdb":
        if submode == "people_menu":
            people_menu(mode)
        else:
            TmdbClient.handle_tmdb_query(params)
    elif api == "mdblist":
        mdblist_menu(mode)
    else:
        notification("Unsupported API")


def trakt_list_content(params):
    mode = params.get("mode")
    set_content_type(mode)
    try:
        TraktClient.show_trakt_list_content(
            params.get("list_type"),
            mode,
            params.get("user"),
            params.get("slug"),
            params.get("with_auth", ""),
            params.get("page", 1),
            params.get("trakt_id"),
        )
    except ProviderException as error:
        _notify_trakt_request_failure(error)
        end_of_directory(cache=False)


def list_trakt_page(params):
    mode = params.get("mode")
    set_content_type(mode)
    try:
        TraktClient.show_list_trakt_page(
            int(params.get("page", "")),
            mode,
            params.get("list_type"),
            params.get("user"),
            params.get("slug"),
            params.get("with_auth", ""),
            params.get("trakt_id"),
        )
    except ProviderException as error:
        _notify_trakt_request_failure(error)
        end_of_directory(cache=False)


def anime_search(params):
    mode = params.get("mode")
    page = params.get("page", 1)
    category = params.get("category")
    set_content_type(mode)
    TmdbClient.handle_tmdb_anime_query(category, mode, submode=mode, page=page)


def next_page_anime(params):
    mode = params.get("mode")
    set_content_type(mode)
    TmdbClient.handle_tmdb_anime_query(
        params.get("category"),
        mode,
        params.get("submode"),
        page=int(params.get("page", 1)) + 1,
    )
