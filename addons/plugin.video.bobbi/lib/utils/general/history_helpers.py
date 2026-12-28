"""Library, watch-history, and cache-management helpers.

Loaded lazily on demand from lib.utils.general.utils so importing general.utils
does not eagerly initialize auxiliary caches or dialog helpers.
"""
from datetime import timedelta
import sys

from lib.db.cached import cache
from lib.utils.kodi.settings import get_cache_expiration, is_cache_enabled
from lib.utils.kodi.utils import container_refresh, notification, translation


def _general_attr(name, default):
    mod = sys.modules.get("lib.utils.general.utils")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return default


def _pickle_db():
    mod = sys.modules.get("lib.utils.general.utils")
    if mod is not None and "pickle_db" in mod.__dict__:
        return mod.__dict__["pickle_db"]
    from lib.db.pickle_db import pickle_db
    return pickle_db


def _clear_history(keys, heading, message):
    """Delete only the history the caller could see before confirmation."""
    from xbmcgui import Dialog
    from lib.db.cached import request_profile
    from lib.db.file_history import FACTS_KEY, KEY
    from lib.db.pickle_db import PickleDatabase

    binding = request_profile()
    database = PickleDatabase(profile_root=binding.root("plugin.video.bobbi"))
    database.register_companion(KEY, FACTS_KEY)
    snapshot = database.get_keys_checked(keys)
    if not binding.is_current() or not Dialog().yesno(heading, message):
        return False
    if not binding.is_current():
        return False
    for key, rows in snapshot.items():
        for title, data in (rows or {}).items():
            database.delete_item_if(key, title, data, commit=False)
    saved = binding.is_current() and database.commit() and binding.is_current()
    if saved and ('jt:lfh' in keys or KEY in keys):
        from lib.cinema.resume_timeline import notify_history_changed
        notify_history_changed()
    return saved


def clear_continue_watching_history():
    from lib.db.file_history import KEY
    return _clear_history(("jt:lfh", KEY), translation(90112), translation(90110))


def add_to_library(data):
    title = data.get("title")
    if not title:
        return

    _pickle_db().set_item(key="jt:lib", subkey=title, value=data)


def remove_from_library(title):
    _pickle_db().delete_item(key="jt:lib", subkey=title)


def is_in_library(title):
    return _pickle_db().get_item("jt:lib", title) is not None


def get_cached_results(query, mode, media_type, episode, season, cache_scope=""):
    active_cache = _general_attr("cache", cache)
    if mode == "tv" or media_type == "tv" or mode == "anime":
        params = (season, episode, "index", cache_scope)
    else:
        params = ("index", cache_scope)
    result = get_cached(query, params=params)
    # Older empty lists used the hours-long positive-cache lifetime. Their age
    # cannot be proved here; treat them as misses, without deleting the cache.
    if result == [] and active_cache.get(f"cinema:negative-search:v1:{query}|{params}") is not True:
        return None
    return result


def cache_results(results, query, mode, media_type, episode, season, cache_scope=""):
    active_cache = _general_attr("cache", cache)
    if results == []:
        params = (
            (season, episode, "index", cache_scope)
            if mode == "tv" or media_type == "tv" or mode == "anime"
            else ("index", cache_scope)
        )
        # Short cooldown prevents repeated clicks hammering a temporarily empty
        # provider while allowing recovery. Keep the legacy value shape for rollback.
        if is_cache_enabled():
            active_cache.set(f"{query}|{params}", [], timedelta(seconds=30))
            active_cache.set(f"cinema:negative-search:v1:{query}|{params}", True, timedelta(seconds=30))
        return
    if mode == "tv" or media_type == "tv" or mode == "anime":
        set_cached(results, query, params=(season, episode, "index", cache_scope))
    else:
        set_cached(results, query, params=("index", cache_scope))


def get_cached(path, params=None):
    active_cache = _general_attr("cache", cache)
    if params is None:
        params = {}
    identifier = f"{path}|{params}"
    return active_cache.get(identifier)


def set_cached(data, path, params=None):
    active_cache = _general_attr("cache", cache)
    if params is None:
        params = {}
    identifier = f"{path}|{params}"
    active_cache.set(
        identifier,
        data,
        timedelta(hours=get_cache_expiration() if is_cache_enabled() else 0),
    )


def db_get(name, func, path, params):
    active_cache = _general_attr("cache", cache)
    identifier = f"{path}|{params}"
    data = active_cache.get(identifier)
    if not data:
        if name == "search_client":
            data = func()
        active_cache.set(
            identifier,
            data,
            timedelta(hours=get_cache_expiration() if is_cache_enabled() else 0),
        )
    return data


def tvdb_get(path, params=None):
    active_cache = _general_attr("cache", cache)
    if params is None:
        params = {}
    identifier = f"{path}|{params}"
    data = active_cache.get(identifier)
    if data:
        return data
    if path == "get_imdb_id":
        from lib.api.tvdbapi.tvdbapi import TVDBAPI

        data = TVDBAPI().get_imdb_id(params)
    active_cache.set(
        identifier,
        data,
        timedelta(hours=get_cache_expiration() if is_cache_enabled() else 0),
    )
    return data


def clear_cache_on_update():
    clear_history_by_type(update=True)


def clear_trakt_db_cache():
    from lib.api.trakt.base_cache import lists_cache, main_cache
    from lib.api.trakt.trakt_cache import trakt_cache, trakt_watched_cache

    trakt_cache.clear_all()
    trakt_watched_cache.clear_all()
    lists_cache.clear()
    main_cache.clear()
    _general_attr("notification", notification)(_general_attr("translation", translation)(30244))


def clear_tmdb_cache():
    import uuid

    active_cache = _general_attr("cache", cache)
    # Cancel idle navigation work before removing its shared success caches.
    active_cache.set("bobbi_metadata_epoch", uuid.uuid4().hex, timedelta(days=180))
    prefixes = [
        "search_%",
        "movie_%",
        "tv_%",
        "season_%",
        "episode_%",
        "discover_%",
        "trending_%",
        "popular_%",
        "person_%",
        "find_%",
        "anime_%",
        "collection_%",
        "get_imdb_id%",
        "latest_%",
        "tmdb_ui_meta",
    ]
    active_cache.delete("movie_genres|None")
    active_cache.delete("show_genres|None")

    for prefix in prefixes:
        active_cache.delete_like(f"{prefix}|%")
    for pattern in (
        "am6b_details283|%",
        "movie-years303|%",
        "movie-details-retry|%",
        "bobbi_episode_order_v1:%",
        "bobbi_related_movies_%",
        "bobbi_frontend_v1:%",
        "am6b_season_card_v1:%",
    ):
        active_cache.delete_like(pattern)
    from lib.api.tmdbv3api.tmdb import TMDb

    TMDb().cache_clear()
    _general_attr("notification", notification)(_general_attr("translation", translation)(30240))


def clear_database_cache():
    clear_history_by_type("all")


def clear_debrid_cache():
    active_cache = _general_attr("cache", cache)
    active_cache.delete_like("%|%deb%")
    active_cache.delete_like("real_debrid%")
    active_cache.delete_like("premiumize%")
    active_cache.delete_like("all_debrid%")
    active_cache.delete_like("torbox%")
    active_cache.delete_like("debrider%")
    _general_attr("notification", notification)(_general_attr("translation", translation)(30244))


def clear_mdblist_cache():
    active_cache = _general_attr("cache", cache)
    active_cache.delete("get_user_lists|None")
    active_cache.delete("top_mdbd_lists|None")

    active_cache.delete_like("get_user_lists%")
    active_cache.delete_like("get_list_items%")
    active_cache.delete_like("top_mdbd_lists%")
    active_cache.delete_like("search_lists%")
    _general_attr("notification", notification)(_general_attr("translation", translation)(30244))


def clear_history_by_type(type="all", update=False):
    tr = _general_attr("translation", translation)
    keys = {"lth": ("jt:lth",), "lfh": ("jt:lfh",)}.get(type, ("jt:lth", "jt:lfh"))
    if _clear_history(keys, tr(90112), tr(90110 if update else 90111)):
        container_refresh()
        return True
    return False
