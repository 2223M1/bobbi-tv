"""Media metadata, artwork, cast/crew, and video info-tag helpers.

Split out of lib.utils.general.utils so heavy artwork/metadata dependencies
(bobbi_platform.artwork, image_cache, frontend_contract) are loaded lazily
only when media listing or metadata hydration actually runs.
"""
from datetime import timedelta
import sys

import xbmc
from bobbi_platform.artwork import image_batch, image_url as tmdb_image_url

from lib.db.cached import cache
from lib.utils.kodi.settings import get_cache_expiration, is_cache_enabled
from lib.utils.kodi.utils import get_setting, get_setting_fresh, kodilog

TMDB_IMAGE_SIZES = {
    "low": {"poster": "w185", "thumb": "w185", "profile": "w185", "fanart": "w300"},
    "medium": {"poster": "w342", "thumb": "w342", "profile": "w342", "fanart": "w780"},
    "high": {"poster": "w780", "thumb": "w780", "profile": "w780", "fanart": "w1280"},
    "original": {
        "poster": "original",
        "thumb": "original",
        "profile": "original",
        "fanart": "original",
    },
}


def _general_override(name, default):
    mod = sys.modules.get("lib.utils.general.utils")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return default


def get_image_size(image_type):
    tier_map = {"0": "low", "1": "medium", "2": "high", "3": "original"}
    getter = _general_override("get_setting_fresh", get_setting_fresh)
    tier = tier_map.get(getter("image_resolution_tier", "2"), "high")
    return TMDB_IMAGE_SIZES.get(tier, {}).get(image_type, "")


def set_media_infoTag(list_item, data, fanart_data=None, mode="video", detailed=False):
    if fanart_data is None:
        fanart_data = {}
    if mode == "multi" and data.get("media_type") in ("movie", "tv"):
        mode = data["media_type"]
    mode = "movies" if mode in ("movie", "movies") else mode
    info_tag = list_item.getVideoInfoTag()

    _set_basic_info(info_tag, data)
    _set_media_type(info_tag, mode)
    _set_identification(info_tag, data)
    _set_artwork(list_item, data, fanart_data)
    _set_released_info(info_tag, data)
    _set_trakt_ui_state(list_item, info_tag, data, mode)
    _set_simkl_indicator_identity(list_item, data, mode)

    if mode == "tv" or mode == "season" or mode == "episode":
        _set_show_info(info_tag, data, mode)

    if detailed:
        _set_detailed_info(info_tag, data, mode)

    from lib.clients.tmdb.frontend_metadata import apply
    from lib.cinema.frontend_contract import chinese

    # Season/episode IDs are not series IDs. Only use an explicit parent ID.
    identifier = data.get("tmdb_id") if mode in ("season", "episode") else data.get("id")
    apply(
        list_item,
        identifier,
        mode,
        data,
        {"zh": chinese(data.get("title") or data.get("name"))} if mode in ("movies", "tv") else {},
    )


def _set_simkl_indicator_identity(list_item, data, mode):
    tmdb_id = data.get("id")
    if not tmdb_id or mode not in ("movies", "tv"):
        return
    list_item.setProperty("bobbi.simkl.tmdb_id", str(tmdb_id))
    list_item.setProperty("bobbi.simkl.media_type", "movie" if mode == "movies" else "show")


def _set_basic_info(info_tag, data):
    from lib.utils.general.ui_helpers import truncate_text

    info_tag.setTitle(data.get("title", data.get("name", "")))
    info_tag.setOriginalTitle(
        data.get("original_title", data.get("original_name", data.get("title", "")))
    )
    info_tag.setPlot(truncate_text(data.get("overview") or data.get("biography") or "暂无剧情简介"))


def _set_media_type(info_tag, mode):
    if mode == "movies":
        info_tag.setMediaType("movie")
    elif mode == "tv":
        info_tag.setMediaType("tvshow")
    elif mode == "season":
        info_tag.setMediaType("season")
    elif mode == "episode":
        info_tag.setMediaType("episode")
    else:
        info_tag.setMediaType("video")


def _set_identification(info_tag, data):
    if "imdb_id" in data:
        info_tag.setIMDBNumber(data["imdb_id"])
    if "id" in data:
        unique_ids = {
            "tmdb": str(data.get("id", "")),
            "imdb": data.get("imdb_id", ""),
            "tvdb": data.get("tvdb_id", ""),
        }
        unique_ids = {k: str(v) for k, v in unique_ids.items() if v}
        if unique_ids:
            info_tag.setUniqueIDs(unique_ids, "tmdb")


def _set_artwork(list_item, data, fanart_data):
    set_listitem_artwork(list_item, data, fanart_data)


def _set_released_info(info_tag, data):
    if "first_air_date" in data:
        first_air_date = data["first_air_date"]
        if first_air_date:
            info_tag.setFirstAired(first_air_date)
            info_tag.setYear(int(first_air_date.split("-")[0]))
    elif "air_date" in data:
        info_tag.setFirstAired(data["air_date"])
    elif "release_date" in data:
        release_date = data["release_date"]
        if release_date:
            info_tag.setPremiered(release_date)
            info_tag.setYear(int(release_date.split("-")[0]))

    if "runtime" in data:
        runtime = data.get("runtime")
        if runtime:
            info_tag.setDuration(runtime * 60)


def _set_detailed_info(info_tag, data, mode):
    # Rating
    info_tag.setRating(
        data.get("vote_average", data.get("rating", 0)),
        votes=data.get("vote_count", data.get("votes", 0)),
    )
    info_tag.setUserRating(int(float(data.get("popularity", 0))))

    # Classification
    genres = data.get("genre_ids", data.get("genres", []))
    final_genres = extract_genres(genres, mode)
    info_tag.setGenres(final_genres)

    # Countries
    countries = list(data.get("origin_country", data.get("countries", [])))
    if isinstance(countries, str):
        countries = [countries]
    info_tag.setCountries(countries)

    # Cast & crew
    info_tag.setCast(get_cast_and_crew(data))


def _get_valid_media_id(*raw_ids):
    for raw_id in raw_ids:
        if raw_id in (None, ""):
            continue
        return str(raw_id)
    return ""


def _coerce_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _get_runtime_seconds(data):
    runtime = data.get("runtime")
    if runtime in (None, ""):
        return None

    try:
        runtime_seconds = int(float(runtime) * 60)
    except (TypeError, ValueError):
        return None

    if runtime_seconds <= 0:
        return None

    return runtime_seconds


def _is_valid_trakt_progress(progress):
    try:
        progress = float(progress)
    except (TypeError, ValueError):
        return False

    return 0 < progress <= 100


def _set_trakt_progress_state(list_item, info_tag, data, progress):
    if not _is_valid_trakt_progress(progress):
        return

    progress = float(progress)

    list_item.setProperty("PercentPlayed", str(progress))

    total = _get_runtime_seconds(data)
    if total is None:
        return

    current = total * progress / 100
    info_tag.setResumePoint(current, total)


def _set_trakt_ui_state(list_item, info_tag, data, mode):
    from lib.api.trakt.trakt_cache import trakt_watched_cache

    normalized_mode = "movies" if mode in ("movie", "movies") else mode

    if normalized_mode == "movies":
        tmdb_id = _get_valid_media_id(data.get("tmdb_id"), data.get("id"))
        if not tmdb_id:
            return

        is_watched = trakt_watched_cache.get_watched_status("movie", tmdb_id)
        if is_watched:
            info_tag.setPlaycount(1)
            return

        progress = trakt_watched_cache.get_progress("movie", tmdb_id)
        _set_trakt_progress_state(list_item, info_tag, data, progress)
        return

    if normalized_mode != "episode":
        return

    tmdb_id = _get_valid_media_id(data.get("tmdb_id"))
    season = _coerce_int(data.get("season"))
    episode = _coerce_int(data.get("episode"))
    if not tmdb_id or season is None or episode is None:
        return

    is_watched = trakt_watched_cache.get_watched_status("episode", tmdb_id, season, episode)
    if is_watched:
        info_tag.setPlaycount(1)
        return

    progress = trakt_watched_cache.get_progress("episode", tmdb_id, season, episode)
    _set_trakt_progress_state(list_item, info_tag, data, progress)


def _set_show_info(info_tag, data, mode):
    if "seasons" in data:
        seasons = list(data["seasons"])
        if isinstance(seasons, list):
            named_seasons = [
                (season.get("season_number", 0), season.get("name", "")) for season in seasons
            ]
            info_tag.addSeasons(named_seasons)
        else:
            info_tag.addSeason(seasons.get("season_number", 0), seasons.get("name", ""))

    if mode == "tv" or mode == "season":
        info_tag.setTvShowTitle(data.get("title", data.get("name", "")))
        season = _coerce_int(data.get("season", data.get("season_number")))
        if season is not None:
            info_tag.setSeason(season)
    elif mode == "episode":
        info_tag.setTvShowTitle(data.get("title", data.get("name", "")))
        season = _coerce_int(data.get("season", data.get("season_number")))
        episode = _coerce_int(data.get("episode", data.get("episode_number")))
        if season is not None:
            info_tag.setSeason(season)
        if episode is not None:
            info_tag.setEpisode(episode)


def extract_genres(genres, media_type="movies"):
    genre_list = []
    path = "movie_genres" if media_type == "movies" else "show_genres"

    from lib.clients.tmdb.utils.utils import tmdb_get

    genre_response = tmdb_get(path=path)
    if not genre_response or "genres" not in genre_response:
        kodilog(f"Failed to fetch genres for {media_type}", level=xbmc.LOGDEBUG)
        return genre_list

    genre_mapping = {g["id"]: g["name"] for g in genre_response.get("genres", [])}

    for g in genres:
        if isinstance(g, dict) and "name" in g:  # Case: { "id": 28, "name": "Action" }
            genre_list.append(g["name"])
        elif isinstance(g, int):
            genre_list.append(genre_mapping.get(g, str(g)))
        elif isinstance(g, str):
            try:
                genre_id = int(g)
                genre_list.append(genre_mapping.get(genre_id, g))
            except ValueError:
                genre_list.append(g)

    return genre_list


def get_cast_and_crew(data):
    """Return combined list of xbmc.Actor objects for cast and crew."""
    cast_list = []

    casts = extract_cast(data)
    crew = extract_crew(data)

    # Build actors
    cast_list.extend(build_actor(c, is_cast=True) for c in casts)
    cast_list.extend(build_actor(c, is_cast=False) for c in crew)

    return cast_list


def extract_cast(data):
    if data is None:
        return []

    if hasattr(data, "to_dict"):
        data = data.to_dict()

    if not hasattr(data, "get"):
        return []

    credits = data.get("credits", {})
    if isinstance(credits, dict) and "cast" in credits:
        return credits.get("cast", []) or []

    casts = data.get("casts", {})
    if isinstance(casts, dict) and "cast" in casts:
        return casts.get("cast", []) or []

    if "cast" in data:
        return data.get("cast", []) or []

    if "actors" in data:
        return data.get("actors", []) or []

    return []


def extract_crew(data):
    if data is None:
        return []

    if hasattr(data, "to_dict"):
        data = data.to_dict()

    if not hasattr(data, "get"):
        return []

    credits = data.get("credits", {})
    if isinstance(credits, dict) and "crew" in credits:
        return credits.get("crew", []) or []

    if "crew" in data:
        return data.get("crew", []) or []

    return []


def build_actor(member, is_cast=True):
    """Build an xbmc.Actor from a cast or crew member dict."""
    if is_cast:
        return xbmc.Actor(
            name=member.get("name", "Unknown"),
            role=member.get("character", "Unknown"),
            thumbnail=(
                tmdb_image_url(member["profile_path"], "w185")
                if member.get("profile_path")
                else ""
            ),
            order=member.get("order", 0),
        )
    else:
        return xbmc.Actor(
            name=member.get("name", "Unknown"),
            role=member.get("job", "Unknown"),
            thumbnail=(
                tmdb_image_url(member["profile_path"], "w185")
                if member.get("profile_path")
                else ""
            ),
            order=0,  # Crew usually has no ordering
        )


@image_batch()
def set_listitem_artwork(list_item, data, fanart_data):
    tier_map = {"0": "low", "1": "medium", "2": "high", "3": "original"}
    getter = _general_override("get_setting_fresh", get_setting_fresh)
    tier = tier_map.get(getter("image_resolution_tier", "2"), "high")
    image_sizes = TMDB_IMAGE_SIZES.get(tier, {})
    thumb_sources = [
        (data.get("poster_path"), image_sizes.get("thumb", "")),
        (data.get("still_path"), image_sizes.get("thumb", "")),
    ]
    poster_sources = [
        (data.get("poster_path"), image_sizes.get("poster", "")),
        (data.get("still_path"), image_sizes.get("poster", "")),
        (data.get("profile_path"), image_sizes.get("profile", "")),
    ]
    fanart_sources = [
        (data.get("backdrop_path"), image_sizes.get("fanart", "")),
        (data.get("still_path"), image_sizes.get("fanart", "")),
    ]

    clear_logo = [(extract_tmdb_logo_url(data), "original")]

    def first_valid(sources, fallback_key=""):
        for path, size in sources:
            url = tmdb_url(path, size)
            if url:
                return url
        if fallback_key:
            return data.get(fallback_key, "") or fanart_data.get(fallback_key, "")
        return ""

    list_item.setArt(
        {
            "thumb": first_valid(thumb_sources),
            "poster": first_valid(poster_sources, "poster"),
            "fanart": first_valid(fanart_sources, "fanart"),
            "icon": first_valid(poster_sources),
            "banner": first_valid(fanart_sources, "banner"),
            "clearart": first_valid(fanart_sources, "clearart"),
            "clearlogo": first_valid(clear_logo, "clearlogo"),
            "tvshow.clearart": first_valid(fanart_sources, "clearart"),
            "tvshow.clearlogo": first_valid(clear_logo, "clearlogo"),
            "tvshow.landscape": first_valid(fanart_sources, "landscape"),
            "tvshow.banner": first_valid(fanart_sources, "banner"),
        }
    )


def extract_tmdb_logo_url(data):
    images = data.get("images", {}) or {}
    logos = images.get("logos", []) or []
    if logos:
        file_path = logos[0].get("file_path")
        if file_path:
            return file_path


def tmdb_url(path, size):
    return tmdb_image_url(path, size)


def get_rpdb_poster(imdb_id, api_key, cached_only=False):
    active_cache = _general_override("cache", cache)
    cache_key = f"rpdb_poster|{imdb_id}"
    cached = active_cache.get(cache_key)
    if cached:
        return cached

    from bobbi_core.metadata_transport import request_remaining

    remaining = request_remaining(10)
    if cached_only or not remaining:
        return None

    import requests

    try:
        response = requests.get(
            f"https://api.ratingposterdb.com/{api_key}/imdb/{imdb_id}?lang=en",
            timeout=max(0.05, remaining),
        )
        if response.status_code == 200:
            data = response.json()
            poster_url = data.get("poster") or data.get("poster_large")
            if poster_url:
                if request_remaining(10):
                    active_cache.set(cache_key, poster_url, timedelta(hours=24))
                return poster_url
    except requests.RequestException as e:
        kodilog("RPDB request error: " + type(e).__name__)

    return None


def build_media_metadata(ids, mode: str, enrich_art=True, details=None) -> dict:
    metadata = {
        "poster": "",
        "fanart": "",
        "clearlogo": "",
        "overview": "",
        "clearart": "",
        "keyart": "",
        "banner": "",
        "landscape": "",
        "title": "",
        "original_title": "",
        "genres": [],
        "countries": [],
        "year": None,
        "runtime": None,
        "tmdb_id": 0,
        "tvdb_id": 0,
        "vote_average": 0,
        "vote_count": 0,
        "popularity": 0,
        "cast": [],
    }

    tmdb_id = ids.get("tmdb_id", "")
    tvdb_id = ids.get("tvdb_id", "")
    imdb_id = ids.get("imdb_id", "")

    if not tmdb_id and imdb_id:
        from lib.clients.tmdb.utils.utils import tmdb_get

        res = tmdb_get("find_by_imdb_id", imdb_id)
        if mode == "movies" and getattr(res, "movie_results", []):
            tmdb_id = str(res.movie_results[0]["id"])
            ids["tmdb_id"] = tmdb_id
        elif mode in ("tv", "episode", "season", "anime") and getattr(res, "tv_results", []):
            tmdb_id = str(res.tv_results[0]["id"])
            ids["tmdb_id"] = tmdb_id

    metadata["tmdb_id"] = str(tmdb_id)
    metadata["tvdb_id"] = str(tvdb_id)

    tmdb_logo_path = None
    getter_fresh = _general_override("get_setting_fresh", get_setting_fresh)

    # TMDB details
    if tmdb_id:
        from lib.clients.tmdb.utils.utils import get_tmdb_media_details

        if details is None:
            details = get_tmdb_media_details(tmdb_id, mode)
        if details is None:
            # Optional TMDb enrichment must not block already discovered
            # sources from reaching the playback dialog.
            kodilog(
                f"TMDb details unavailable for {mode} {tmdb_id}; using minimal metadata",
                level=xbmc.LOGWARNING,
            )
            details = {}
        poster_path = getattr(details, "poster_path", "")
        metadata["poster"] = tmdb_url(poster_path, get_image_size("poster")) if poster_path else ""

        if imdb_id and getter_fresh("rpdb_enabled"):
            rpdb_api_key = getter_fresh("rpdb_api_key", "")
            if rpdb_api_key:
                rpdb_poster = get_rpdb_poster(imdb_id, rpdb_api_key, cached_only=not enrich_art)
                if rpdb_poster:
                    metadata["poster"] = rpdb_poster

        metadata["overview"] = getattr(details, "overview", "")
        metadata["title"] = getattr(details, "title", getattr(details, "name", ""))
        metadata["original_title"] = getattr(
            details, "original_title", getattr(details, "original_name", "")
        )
        metadata["year"] = (
            int(str(getattr(details, "release_date", "0"))[:4])
            if getattr(details, "release_date", None)
            else None
        )
        metadata["runtime"] = getattr(details, "runtime", None)
        metadata["first_air_date"] = getattr(details, "first_air_date", "") or ""
        # Reuse the detail payload already fetched: no extra genre request.
        # Stable numeric IDs avoid locale-dependent animation classification.
        genre_rows = (
            details.get("genres", []) if isinstance(details, dict) else getattr(details, "genres", [])
        )
        # Runtime TMDb lists are AsObj containers, not Python lists. Normalize
        # only this small field; do not copy the full detail/credits payload.
        from lib.api.tmdbv3api.as_obj import AsObj

        if isinstance(genre_rows, AsObj):
            genre_rows = genre_rows.to_dict()
        metadata["genre_ids"] = (
            [g.get("id") for g in genre_rows if isinstance(g, dict) and isinstance(g.get("id"), int)]
            if isinstance(genre_rows, (list, tuple))
            else []
        )
        metadata["vote_average"] = getattr(details, "vote_average", 0)
        metadata["vote_count"] = getattr(details, "vote_count", 0)
        metadata["popularity"] = getattr(details, "popularity", 0)
        metadata["cast"] = extract_cast(details)
        tmdb_logo_path = extract_tmdb_logo_url(details) or ""
        if tmdb_logo_path:
            metadata["clearlogo"] = tmdb_url(tmdb_logo_path, "original")

        backdrop_path = getattr(details, "backdrop_path", "")
        if backdrop_path:
            metadata["fanart"] = tmdb_url(backdrop_path, "original")

    # Fanart details
    if tmdb_id or tvdb_id:
        fanart_details = get_fanart_details(
            tvdb_id=tvdb_id, tmdb_id=tmdb_id, mode=mode, cached_only=not enrich_art
        )

        if not tmdb_logo_path and fanart_details.get("clearlogo"):
            metadata["clearlogo"] = fanart_details.get("clearlogo")

        for key in ("fanart", "clearart", "keyart", "banner", "landscape"):
            if fanart_details.get(key):
                metadata[key] = fanart_details.get(key)

    return metadata


def get_fanart(*args, **kwargs):
    from lib.api.fanart.fanart import get_fanart as fetch

    return fetch(*args, **kwargs)


def get_fanart_details(tvdb_id="", tmdb_id="", mode="tv", cached_only=False):
    active_cache = _general_override("cache", cache)
    identifier = "{}|{}".format("fanart.tv", tvdb_id if tvdb_id and tvdb_id != "None" else tmdb_id)
    cached = active_cache.get(identifier)
    if isinstance(cached, dict) and cached and cached.get("fanart_added") is not False:
        return cached
    if cached_only:
        return {}

    from lib.clients.tmdb.utils.utils import LANGUAGES

    getter = _general_override("get_setting", get_setting)
    try:
        language_index = int(getter("language", 18))
        lang = LANGUAGES[language_index].split("-")[0].strip()
    except Exception:
        lang = "en"

    if mode == "tv":
        data = get_fanart(mode, lang, tvdb_id)
    else:
        data = get_fanart(mode, lang, tmdb_id)

    from bobbi_core.metadata_transport import request_remaining

    if isinstance(data, dict) and data.get("fanart_added") is True and request_remaining(12):
        hours = get_cache_expiration() if is_cache_enabled() else 0
        active_cache.set(identifier, data, timedelta(hours=hours))

    return data or {}
