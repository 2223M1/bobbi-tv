"""The local library opens without a per-title TMDb request or a cached copy of its routes."""
import os

import xbmc
import xbmcplugin

from bobbi_platform.directory import DirectoryDelivery
from lib.cinema.frontend_contract import parse_time
from lib.db.cached import cache_profile, request_profile
from lib.db.pickle_db import PickleDatabase
from lib.utils.general.utils import remove_from_library, set_media_infoTag, set_pluging_category
from lib.utils.kodi.utils import (
    ADDON_PATH,
    apply_section_view,
    build_url,
    get_addon_handle,
    make_list_item,
    notification,
    translation,
)

PAGE_SIZE = 100


def _is_stremio_library_item(data):
    return data.get("source") == "stremio_catalog" or (
        data.get("addon_url")
        and data.get("catalog_type")
        and (data.get("meta_id") or data.get("ids", {}).get("original_id"))
    )


def _local_details(title, data, mode):
    ids = data.get("ids", {})
    details = {
        "title": title,
        "name": title,
        "overview": data.get("overview", ""),
        "poster": data.get("poster", ""),
        "fanart": data.get("fanart", ""),
        "banner": data.get("fanart", ""),
        "landscape": data.get("fanart", ""),
        "clearart": "",
        "clearlogo": "",
        "imdb_id": ids.get("imdb_id", ""),
        "tvdb_id": ids.get("tvdb_id", ""),
        "id": ids.get("tmdb_id", "") or ids.get("original_id", ""),
        "genres": data.get("genres", []),
    }
    if mode == "tv":
        details["original_name"] = title
    else:
        details["original_title"] = title
    return details


def _build_library_context_menu(title):
    remove_url = build_url("remove_from_library", title=title)
    return [(translation(90204), f"RunPlugin({remove_url})")]


def _library_mode_matches(item_mode, mode):
    if mode == "tv":
        return item_mode == "tv"
    return item_mode in ["movie", "movies"]


def _get_stremio_library_url(data, mode):
    ids = data.get("ids", {})
    meta_id = data.get("meta_id") or ids.get("original_id", "")
    if mode == "tv":
        if data.get("addon_url") and data.get("catalog_type") and meta_id:
            return build_url(
                "list_stremio_seasons",
                addon_url=data.get("addon_url"),
                catalog_type=data.get("catalog_type"),
                meta_id=meta_id,
            )
        return build_url("show_seasons_details", ids=ids, mode=mode)

    if data.get("addon_url") and data.get("catalog_type") and meta_id:
        return build_url(
            "list_stremio_movie",
            addon_url=data.get("addon_url"),
            catalog_type=data.get("catalog_type"),
            meta_id=meta_id,
            ids=data.get("ids", {}),
            title=data.get("title", ""),
            overview=data.get("overview", ""),
            poster=data.get("poster", ""),
            fanart=data.get("fanart", ""),
            genres=data.get("genres", []),
        )

    return build_url("search", mode=mode, query=data.get("title", ""), ids=ids)


def _library_card(title, data, mode):
    stremio = _is_stremio_library_item(data)
    item = make_list_item(label=title)
    item.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "trending.png")})
    item.addContextMenuItems(_build_library_context_menu(title))
    # Stored title and IDs own navigation. The ordinary card presenter
    # overlays cached translations/art and queues any missing public data.
    details = _local_details(data.get("title") or title, data, mode)
    try:
        set_media_infoTag(item, data=details, mode=mode)
    except (AttributeError, TypeError, ValueError, RuntimeError, OSError):
        item.getVideoInfoTag().setTitle(title)
    if stremio:
        url = _get_stremio_library_url(data, mode)
    elif mode == "tv":
        url = build_url("show_seasons_details", ids=data.get("ids", {}), mode=mode)
    else:
        url = build_url("search", mode=mode, query=title, ids=data.get("ids", {}))
    if mode == "movies":
        item.setProperty("IsPlayable", "false" if stremio else "true")
    return url, item, mode == "tv"


def _library_rows(items, mode, page, listing):
    from bobbi_platform.artwork import image_batch
    from lib.clients.tmdb.frontend_metadata import catalog_page

    start = (page - 1) * PAGE_SIZE
    visible = items[start:start + PAGE_SIZE]
    kind = "tv" if mode == "tv" else "movie"
    works = ((kind, data.get("ids", {}).get("tmdb_id")) for _, data in visible)
    rows = []
    with catalog_page(works), image_batch():
        for title, data in visible:
            if listing.cancelled():
                return []
            rows.append(_library_card(title, data, mode))
    if start + PAGE_SIZE < len(items):
        item = make_list_item(label=translation(90515))
        item.setProperty("Bobbi.NextPage", "true")
        action = "library_shows" if mode == "tv" else "library_movies"
        rows.append((build_url(action, page=page + 1), item, True))
    return rows


def _clear_library(database, entries, listing):
    from xbmcgui import Dialog
    if not Dialog().yesno(translation(90201), translation(90691)):
        return True
    if not listing.active():
        return False
    for title, data in entries:
        # A new search may have replaced the same title during confirmation.
        database.delete_item_if("jt:lib", title, data, commit=False)
    if not database.commit() or not listing.active():
        return False
    notification("", translation(90692 if entries else 90693))
    return True


def _entries(database, mode):
    rows = database.get_key_checked("jt:lib")
    return [(title, data) for title, data in reversed(rows.items())
            if isinstance(data, dict) and isinstance(data.get("ids", {}), dict)
            and _library_mode_matches(data.get("mode"), mode)]


def show_library_items(mode, params):
    from lib.clients.tmdb.frontend_metadata import flush
    from lib.utils.simkl_indicators import apply_simkl_indicators

    handle = get_addon_handle()
    try:
        binding = request_profile()
    except (OSError, ValueError, RuntimeError):
        if handle >= 0:
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    monitor = xbmc.Monitor()
    listing = DirectoryDelivery(
        lambda rows: xbmcplugin.addDirectoryItems(handle, rows),
        lambda ok: xbmcplugin.endOfDirectory(handle, succeeded=ok, cacheToDisc=False),
        monitor.abortRequested, binding.is_current,
        probe=(lambda: xbmcplugin.addDirectoryItems(handle, [])) if handle >= 0 else None,
    )
    try:
        if mode not in ("tv", "movies") or listing.cancelled():
            return
        with cache_profile(binding):
            database = PickleDatabase(profile_root=binding.root("plugin.video.bobbi"))
            entries = _entries(database, mode)
            if str(params.get("clear", "0")).lower() in ("1", "true", "yes"):
                if not _clear_library(database, entries, listing):
                    return
                if handle < 0:
                    xbmc.executebuiltin("Container.Refresh")
                    return
                entries = _entries(database, mode)
            if listing.cancelled(boundary=True):
                return
            set_pluging_category(translation(90202 if mode == "tv" else 90203))
            xbmcplugin.setContent(handle, mode)
            entries.sort(key=parse_time, reverse=True)
            page = max(1, int(params.get("page") or 1))
            rows = _library_rows(entries, mode, page, listing)
            if listing.cancelled(boundary=True):
                return
            if rows:
                apply_simkl_indicators(rows)
            if listing.publish(rows) and listing.active():
                apply_section_view("view.library", content_type="tvshows" if mode == "tv" else "movies")
                flush()
    except (OSError, ValueError, RuntimeError):
        if listing.active():
            notification(translation(91636))
    finally:
        if handle >= 0 and not listing.closed:
            listing.finish()


def remove_library_item(params):
    title = params.get("title")
    if title:
        remove_from_library(title)
        xbmc.executebuiltin("Container.Refresh")
