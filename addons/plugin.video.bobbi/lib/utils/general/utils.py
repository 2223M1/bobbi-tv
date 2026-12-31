"""Lean facade for general addon utilities with lazy domain submodule loading.

Heavy artwork, metadata, stream-processor, dialog, thread-pool, archive, and
cache helpers live in focused submodules (media_helpers, history_helpers,
ui_helpers) loaded on demand via PEP 562 __getattr__ so cold imports stay fast
and perform zero Kodi/SQLite/pickle IO.
"""
from collections import deque
from datetime import datetime, timedelta
from importlib import import_module
import os
from typing import Dict, List
from urllib.parse import unquote

from xbmcplugin import addDirectoryItem, setContent, setPluginCategory

from lib.domain.source_types import Enum, Indexer, IndexerType
from lib.domain.torrent import TorrentStream
from lib.utils.kodi.utils import (
    EPISODES_TYPE,
    MOVIES_TYPE,
    SEASONS_TYPE,
    SHOWS_TYPE,
    TITLES_TYPE,
    build_url,
    cache,
    copy2clip,
    dialog_text,
    get_addon_handle,
    get_setting,
    get_setting_fresh,
    kodilog,
    make_list_item,
    notification,
    sleep,
    translatePath,
    translation,
)

# Resolve addon root statically from __file__ (zero xbmcaddon.Addon() call at import).
ADDON_PATH = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

PROVIDER_COLOR_MIN_BRIGHTNESS = 128

URL_REGEX = r"^(?!\/)(rtmps?:\/\/|mms:\/\/|rtsp:\/\/|https?:\/\/|ftp:\/\/)?([^\/:]+:[^\/@]+@)?(www\.)?(?=[^\/:\s]+\.[^\/:\s]+)([^\/:\s]+\.[^\/:\s]+)(:\d+)?(\/[^#\s]*[\s\S]*)?(\?[^#\s]*)?(#.*)?$"

USER_AGENT_HEADER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
}

USER_AGENT_STRING = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"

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

MEDIA_FUSION_DEFAULT_KEY = "eJwBYACf_4hAkZJe85krAoD5hN50-2M0YuyGmgswr-cis3uap4FNnLMvSfOc4e1IcejWJmykujTnWAlQKRi9cct5k3IRqhu-wFBnDoe_QmwMjJI3FnQtFNp2u3jDo23THEEgKXHYqTMrLos="

dialog_update = {"count": -1, "percent": 50}

UNDESIRED_QUALITIES = (
    "SD",
    "CAM",
    "TELE",
    "SYNC",
    "TS",
    "HDTV",
    "HDCAM",
    "HDTS",
    "HDTC",
    "HDTVRip",
)

video_extensions = (
    ".001", ".3g2", ".3gp", ".asf", ".asx", ".avc", ".avi", ".avs", ".bdm", ".bdmv",
    ".bin", ".bivx", ".dat", ".divx", ".dv", ".dvr-ms", ".evo", ".f4v", ".fli", ".flv",
    ".h264", ".img", ".iso", ".m2t", ".m2ts", ".m2v", ".m3u8", ".m4v", ".mk3d", ".mkv",
    ".mov", ".mp4", ".mpeg", ".mpg", ".mpl", ".mpls", ".mts", ".nrg", ".nuv", ".ogm",
    ".ogv", ".pva", ".qt", ".rcv", ".rec", ".rmvb", ".sdp", ".svq3", ".tp", ".trp",
    ".ts", ".ty", ".udf", ".vc1", ".vdr", ".viv", ".vob", ".vp3", ".webm", ".wmv", ".xvid",
)

non_direct_exts = {
    ".zip", ".rar", ".001", ".002", ".strm", ".ifo", ".vob", ".bdat",
    ".pvr", ".dvr-ms", ".disc", ".nrg", ".img", ".bin", ".iso",
}


class DebridType(Enum):
    RD = "RealDebrid"
    PM = "Premiumize"
    TB = "Torbox"
    OC = "Offcloud"
    ED = "EasyDebrid"
    DB = "Debrider"
    AD = "AllDebrid"


class SearchVariant(Enum):
    DEFAULT = "default"
    TITLE_YEAR = "title_year"
    ORIGINAL_TITLE = "original_title"
    ORIGINAL_TITLE_YEAR = "original_title_year"


class Players(Enum):
    JACKTORR = "Jacktorr"
    TORREST = "Torrest"
    ELEMENTUM = "Elementum"
    JACKGRAM = "Jackgram"


class Anime(Enum):
    SEARCH = "Anime_Search"
    POPULAR = "Anime_Popular"
    POPULAR_RECENT = "Anime_Popular_Recent"
    CURRENT_QUARTER = "Anime_Current_Quarter"
    MOVIES_NEW = "Anime_Movies_New"
    TRENDING = "Anime_Trending"
    TRENDING_RECENT = "Anime_Trending_Recent"
    AIRING = "Anime_On_The_Air"
    MOST_WATCHED = "Anime_Most_Watched"
    FAVORITED = "Anime_Favorited"
    YEARS = "Anime_Years"
    GENRES = "Anime_Genres"
    TOP_RATED = "Anime_Top_Rated"


class Animation(Enum):
    POPULAR = "Animation_Popular"


class Cartoons(Enum):
    SEARCH = "Cartoons_Search"
    POPULAR = "Cartoons_Popular"
    POPULAR_RECENT = "Cartoons_Popular_Recent"
    YEARS = "Cartoons_Years"


torrent_clients = [
    Players.JACKTORR,
    Players.TORREST,
    Players.ELEMENTUM,
]

torrent_indexers = [
    Indexer.PROWLARR,
    Indexer.JACKETT,
    Indexer.TORRENTIO,
    Indexer.PEERFLIX,
    Indexer.ELHOSTED,
    Indexer.BURST,
    Indexer.EXTERNAL_SCRAPER,
]

PROVIDER_COLORS = {
    "debrid": "FF1E90FF",  # dodger blue
    "direct": "FFFFA500",  # orange
    "stremio": "FF8A2BE2",  # blue-violet
    "torrent": "FFFFD700",  # gold
}


# ---------------------------------------------------------------------------
# Lightweight facade wrappers & core listing/history/cache entry points
# ---------------------------------------------------------------------------

def set_media_infoTag(list_item, data, fanart_data=None, mode="video", detailed=False):
    from lib.utils.general.media_helpers import set_media_infoTag as _impl

    return _impl(list_item, data, fanart_data=fanart_data, mode=mode, detailed=detailed)


def get_random_color(provider_name, formatted=True):
    from lib.utils.general.ui_helpers import get_random_color as _impl

    return _impl(provider_name, formatted=formatted)


def export_to_kodi_paste(log_content):
    from lib.utils.general.ui_helpers import export_to_kodi_paste as _impl

    return _impl(log_content)


def show_log_export_dialog(params):
    from xbmcgui import Dialog

    dialog = Dialog()
    log_file = (params or {}).get("log_file")
    if not log_file:
        picked = dialog.select(
            translation(92323),
            ["当前运行日志 (kodi.log)", "上次运行日志 (kodi.old.log)"],
        )
        if picked not in (0, 1):
            return
        log_file = "kodi.log" if picked == 0 else "kodi.old.log"
    elif log_file not in ("kodi.log", "kodi.old.log"):
        notification(translation(90603))
        return

    kodi_log_path = os.path.join(translatePath("special://logpath"), log_file)
    if os.path.exists(kodi_log_path):
        try:
            with open(kodi_log_path, encoding="utf-8", errors="ignore") as f:
                lines = deque(f, maxlen=500)

            content = "".join(reversed(lines))

            # Local viewing is default option 0; upload happens ONLY on explicit choice 1.
            choice = dialog.select(
                translation(90566),
                [translation(90567), translation(90568)],
            )
            if choice < 0:
                return
            if choice == 1:
                paste_url = export_to_kodi_paste(content)
                if not paste_url:
                    notification(translation(90601))
                    return
                from lib.gui.qr_progress_dialog import QRProgressDialog
                from lib.utils.debrid.qrcode_utils import make_qrcode

                qr_code = make_qrcode(paste_url)
                copy2clip(paste_url)
                progressDialog = QRProgressDialog("qr_dialog.xml", ADDON_PATH)
                progressDialog.setup(
                    translation(90569),
                    qr_code,
                    paste_url,
                    is_debrid=False,
                )
                count = 20
                try:
                    progressDialog.show_dialog()
                    while not progressDialog.iscanceled and count >= 0:
                        try:
                            count -= 1
                            progressDialog.update_progress(count)
                        except Exception:
                            pass
                        sleep(1000 * count)
                finally:
                    progressDialog.close_dialog()
            elif choice == 0:
                dialog_text(translation(90566), content)
        except Exception as e:
            notification(translation(90602) % e)
    else:
        notification(translation(90603))


def make_listing(data):
    if data.get("_pan_file") is True:
        # An explicitly chosen personal file is not a catalog movie/episode.
        # Avoid fabricated IDs and optional metadata IO on this direct path.
        item = make_list_item(label=data["title"])
        item.setContentLookup(False)
        item.setProperty("IsPlayable", "true")
        item.getVideoInfoTag().setTitle(data["title"])
        item.getVideoInfoTag().setMediaType("video")
        return item
    title = data.get("title")
    ids = data.get("ids", {})
    tv_data = data.get("tv_data", {})
    mode = data.get("mode", "")
    mode = "episode" if mode == "tv" else "movies"

    list_item = make_list_item(label=title)
    list_item.setContentLookup(False)
    list_item.setProperty("IsPlayable", "true")

    data["episode"] = tv_data.get("episode", data.get("episode", ""))
    data["season"] = tv_data.get("season", data.get("season", ""))
    data["name"] = tv_data.get("name", "")
    data["id"] = ids.get("tmdb_id")
    data["imdb_id"] = ids.get("imdb_id")

    set_media_infoTag(list_item, data=data, mode=mode, detailed=True)

    return list_item


def set_watched_file(data, database=None, *, result_sink=None):
    if database is None:
        from lib.db.pickle_db import pickle_db as database

    if data.get("_pan_file"):
        from lib.db.file_history import FileHistory

        result = FileHistory(
            database,
            report=lambda code: kodilog("[FILE-HISTORY] " + code),
        ).save_result(data)
        # Both existing writers reach this branch. A sink is an explicit local
        # completion observer, never part of deepcopy(data), history or a DB lock.
        # It must be fast/nonblocking; no server operation is installed here.
        disposition = result["disposition"]
        if result_sink is not None:
            try:
                result_sink(result)
            except Exception:
                pass  # Observer failure cannot undo or misreport the saved row.
        return disposition not in ("failed", "invalid")
    title = data.get("title", "")
    if isinstance(title, str):
        title = unquote(title)
        data["title"] = title
    is_torrent = data.get("is_torrent", False)
    is_direct = data.get("type", "") == IndexerType.DIRECT
    is_stremio = data.get("type", "") == IndexerType.STREMIO_DEBRID

    if is_direct:
        color = get_random_color("Direct", formatted=False)
        title = f"[B][COLOR {color}][Direct][/COLOR][/B] - {title}"
    elif is_stremio:
        color = get_random_color("Stremio", formatted=False)
        title = f"[B][COLOR {color}][Stremio Debrid][/COLOR][/B] - {title}"
    elif is_torrent:
        color = get_random_color("Torrent", formatted=False)
        title = f"[B][COLOR {color}][Torrent][/COLOR][/B] - {title}"
    else:
        color = get_random_color("Cached", formatted=False)
        title = f"[B][COLOR {color}][Cached][/COLOR][/B] - {title}"

    now = datetime.now()
    data["timestamp"] = now.strftime("%a, %d %b %Y %I:%M %p")

    if "_account" in data:
        from lib.cinema.frontend_contract import history_digest, history_owner_prefix

        # A new request may have the same display title as another cut. Keep
        # the old label for Last Files and order quick reselections within a minute.
        data["_history_saved_at"] = now.timestamp()
        data.pop("_bt_history_key", None)
        data.pop("_episode_history_key", None)
        if data.get("resolved_backend") == "local_torrserver" and "_torrent" in data:
            from lib.cinema.frontend_contract import history_torrent_identity

            identity = history_torrent_identity(data)
            if not identity:
                return False
            data["_bt_history_key"] = history_digest(identity)
        elif (data.get("prepared_resource_id") and data.get("file_evidence") == "AUTO_VERIFIED_FILE"
              and data.get("mode") in ("tv", "anime", "episode")):
            from lib.cinema.episode_resume import episode_key

            if key := episode_key(data):
                data["_episode_history_key"] = key
                data.pop("autoplay", None)
                data.pop("playnext_context", None)
        if "_bt_history_key" in data or "_episode_history_key" in data:
            # The next resume is derived from the observed position, even
            # when this playback explicitly started the newly chosen cut at zero.
            for key in ("_bobbi_start_over", "_bobbi_resume_percent", "_resume_offset_seconds",
                        "trakt_resume_progress", "simkl_resume_progress", "nuvio_resume_percent"):
                data.pop(key, None)
        title = history_owner_prefix(data) + title
    return database.set_item(key="jt:lfh", subkey=title, value=data)


def set_watched_title(title, ids, mode, tg_data="", media_type="", library_data=None):
    from lib.db.pickle_db import pickle_db

    payload = {
        "timestamp": datetime.now().strftime("%a, %d %b %Y %I:%M %p"),
        "ids": ids,
        "mode": media_type if mode == "multi" else mode,
        "tg_data": tg_data,
    }
    if library_data:
        payload.update(library_data)

    pickle_db.save_title(title, payload)


def set_pluging_category(heading: str):
    setPluginCategory(get_addon_handle(), heading)


def set_content_type(mode, media_type="movies"):
    if mode == "season":
        setContent(get_addon_handle(), SEASONS_TYPE)
    elif mode == "episode":
        setContent(get_addon_handle(), EPISODES_TYPE)
    elif mode == "files":
        setContent(get_addon_handle(), "files")
    elif mode in ("tv", "anime") or media_type == "tv":
        setContent(get_addon_handle(), SHOWS_TYPE)
    elif mode == "movies" or media_type == "movies":
        setContent(get_addon_handle(), MOVIES_TYPE)
    else:
        setContent(get_addon_handle(), TITLES_TYPE)


def clear_all_cache():
    import uuid

    cache.clean_all()
    cache.set("bobbi_metadata_epoch", uuid.uuid4().hex, timedelta(days=180))


def clear_stremio_cache():
    cache.delete_like("stremio.%")
    cache.delete_like("stremio_stream:%")
    cache.delete_like("%stremio_resource:%")
    cache.delete_like("search_catalog%")
    cache.delete_like("list_catalog%")
    cache.delete_like("list_stremio_%")
    notification(translation(30244))


def add_next_button(func_name, page=1, **kwargs):
    page += 1
    list_item = make_list_item(label="下一页")
    list_item.setProperty("Bobbi.NextPage", "true")
    list_item.setArt({"icon": os.path.join(ADDON_PATH, "resources", "img", "nextpage.png")})

    addDirectoryItem(
        get_addon_handle(),
        build_url(func_name, page=page, **kwargs),
        list_item,
        isFolder=True,
    )


# ---------------------------------------------------------------------------
# Lazy submodule export table (PEP 562)
# ---------------------------------------------------------------------------

_LAZY_EXPORTS = {
    # media_helpers
    "get_image_size": ("lib.utils.general.media_helpers", "get_image_size"),
    "_set_simkl_indicator_identity": ("lib.utils.general.media_helpers", "_set_simkl_indicator_identity"),
    "_set_basic_info": ("lib.utils.general.media_helpers", "_set_basic_info"),
    "_set_media_type": ("lib.utils.general.media_helpers", "_set_media_type"),
    "_set_identification": ("lib.utils.general.media_helpers", "_set_identification"),
    "_set_artwork": ("lib.utils.general.media_helpers", "_set_artwork"),
    "_set_released_info": ("lib.utils.general.media_helpers", "_set_released_info"),
    "_set_detailed_info": ("lib.utils.general.media_helpers", "_set_detailed_info"),
    "_get_valid_media_id": ("lib.utils.general.media_helpers", "_get_valid_media_id"),
    "_coerce_int": ("lib.utils.general.media_helpers", "_coerce_int"),
    "_get_runtime_seconds": ("lib.utils.general.media_helpers", "_get_runtime_seconds"),
    "_is_valid_trakt_progress": ("lib.utils.general.media_helpers", "_is_valid_trakt_progress"),
    "_set_trakt_progress_state": ("lib.utils.general.media_helpers", "_set_trakt_progress_state"),
    "_set_trakt_ui_state": ("lib.utils.general.media_helpers", "_set_trakt_ui_state"),
    "_set_show_info": ("lib.utils.general.media_helpers", "_set_show_info"),
    "extract_genres": ("lib.utils.general.media_helpers", "extract_genres"),
    "get_cast_and_crew": ("lib.utils.general.media_helpers", "get_cast_and_crew"),
    "extract_cast": ("lib.utils.general.media_helpers", "extract_cast"),
    "extract_crew": ("lib.utils.general.media_helpers", "extract_crew"),
    "build_actor": ("lib.utils.general.media_helpers", "build_actor"),
    "set_listitem_artwork": ("lib.utils.general.media_helpers", "set_listitem_artwork"),
    "extract_tmdb_logo_url": ("lib.utils.general.media_helpers", "extract_tmdb_logo_url"),
    "tmdb_url": ("lib.utils.general.media_helpers", "tmdb_url"),
    "get_rpdb_poster": ("lib.utils.general.media_helpers", "get_rpdb_poster"),
    "build_media_metadata": ("lib.utils.general.media_helpers", "build_media_metadata"),
    "get_fanart": ("lib.utils.general.media_helpers", "get_fanart"),
    "get_fanart_details": ("lib.utils.general.media_helpers", "get_fanart_details"),
    # history_helpers
    "clear_continue_watching_history": ("lib.utils.general.history_helpers", "clear_continue_watching_history"),
    "add_to_library": ("lib.utils.general.history_helpers", "add_to_library"),
    "remove_from_library": ("lib.utils.general.history_helpers", "remove_from_library"),
    "is_in_library": ("lib.utils.general.history_helpers", "is_in_library"),
    "get_cached_results": ("lib.utils.general.history_helpers", "get_cached_results"),
    "cache_results": ("lib.utils.general.history_helpers", "cache_results"),
    "get_cached": ("lib.utils.general.history_helpers", "get_cached"),
    "set_cached": ("lib.utils.general.history_helpers", "set_cached"),
    "db_get": ("lib.utils.general.history_helpers", "db_get"),
    "tvdb_get": ("lib.utils.general.history_helpers", "tvdb_get"),
    "clear_cache_on_update": ("lib.utils.general.history_helpers", "clear_cache_on_update"),
    "clear_trakt_db_cache": ("lib.utils.general.history_helpers", "clear_trakt_db_cache"),
    "clear_tmdb_cache": ("lib.utils.general.history_helpers", "clear_tmdb_cache"),
    "clear_database_cache": ("lib.utils.general.history_helpers", "clear_database_cache"),
    "clear_debrid_cache": ("lib.utils.general.history_helpers", "clear_debrid_cache"),
    "clear_mdblist_cache": ("lib.utils.general.history_helpers", "clear_mdblist_cache"),
    "clear_history_by_type": ("lib.utils.general.history_helpers", "clear_history_by_type"),
    # ui_helpers
    "DialogListener": ("lib.utils.general.ui_helpers", "DialogListener"),
    "WEEKDAY_TRANSLATIONS": ("lib.utils.general.ui_helpers", "WEEKDAY_TRANSLATIONS"),
    "is_debrid_activated": ("lib.utils.general.ui_helpers", "is_debrid_activated"),
    "check_debrid_enabled": ("lib.utils.general.ui_helpers", "check_debrid_enabled"),
    "is_rd_enabled": ("lib.utils.general.ui_helpers", "is_rd_enabled"),
    "is_ad_enabled": ("lib.utils.general.ui_helpers", "is_ad_enabled"),
    "is_pm_enabled": ("lib.utils.general.ui_helpers", "is_pm_enabled"),
    "is_debrider_enabled": ("lib.utils.general.ui_helpers", "is_debrider_enabled"),
    "is_tb_enabled": ("lib.utils.general.ui_helpers", "is_tb_enabled"),
    "is_oc_enabled": ("lib.utils.general.ui_helpers", "is_oc_enabled"),
    "is_ed_enabled": ("lib.utils.general.ui_helpers", "is_ed_enabled"),
    "build_list_item": ("lib.utils.general.ui_helpers", "build_list_item"),
    "get_provider_color": ("lib.utils.general.ui_helpers", "get_provider_color"),
    "get_colored_languages": ("lib.utils.general.ui_helpers", "get_colored_languages"),
    "execute_thread_pool": ("lib.utils.general.ui_helpers", "execute_thread_pool"),
    "execute_thread_pool_collection": ("lib.utils.general.ui_helpers", "execute_thread_pool_collection"),
    "paginate_list": ("lib.utils.general.ui_helpers", "paginate_list"),
    "limit_results": ("lib.utils.general.ui_helpers", "limit_results"),
    "get_description_length": ("lib.utils.general.ui_helpers", "get_description_length"),
    "truncate_text": ("lib.utils.general.ui_helpers", "truncate_text"),
    "remove_duplicate": ("lib.utils.general.ui_helpers", "remove_duplicate"),
    "unzip": ("lib.utils.general.ui_helpers", "unzip"),
    "pre_process": ("lib.utils.general.ui_helpers", "pre_process"),
    "post_process": ("lib.utils.general.ui_helpers", "post_process"),
    "filter_debrid_episode": ("lib.utils.general.ui_helpers", "filter_debrid_episode"),
    "clean_auto_play_undesired": ("lib.utils.general.ui_helpers", "clean_auto_play_undesired"),
    "is_torrent_url": ("lib.utils.general.ui_helpers", "is_torrent_url"),
    "supported_video_extensions": ("lib.utils.general.ui_helpers", "supported_video_extensions"),
    "is_video": ("lib.utils.general.ui_helpers", "is_video"),
    "get_info_hash_from_magnet": ("lib.utils.general.ui_helpers", "get_info_hash_from_magnet"),
    "is_magnet_link": ("lib.utils.general.ui_helpers", "is_magnet_link"),
    "is_url": ("lib.utils.general.ui_helpers", "is_url"),
    "info_hash_to_magnet": ("lib.utils.general.ui_helpers", "info_hash_to_magnet"),
    "get_state_string": ("lib.utils.general.ui_helpers", "get_state_string"),
    "get_service_host": ("lib.utils.general.ui_helpers", "get_service_host"),
    "get_username": ("lib.utils.general.ui_helpers", "get_username"),
    "get_password": ("lib.utils.general.ui_helpers", "get_password"),
    "ssl_enabled": ("lib.utils.general.ui_helpers", "ssl_enabled"),
    "get_port": ("lib.utils.general.ui_helpers", "get_port"),
    "unicode_flag_to_country_code": ("lib.utils.general.ui_helpers", "unicode_flag_to_country_code"),
    "debrid_dialog_update": ("lib.utils.general.ui_helpers", "debrid_dialog_update"),
    "get_public_ip": ("lib.utils.general.ui_helpers", "get_public_ip"),
    "extract_publish_date": ("lib.utils.general.ui_helpers", "extract_publish_date"),
    "extract_release_group": ("lib.utils.general.ui_helpers", "extract_release_group"),
    "translate_weekday": ("lib.utils.general.ui_helpers", "translate_weekday"),
    "format_season_episode": ("lib.utils.general.ui_helpers", "format_season_episode"),
    "safe_json_loads": ("lib.utils.general.ui_helpers", "safe_json_loads"),
    "normalize_tv_data": ("lib.utils.general.ui_helpers", "normalize_tv_data"),
    # Legacy re-exports resolved lazily for backward compatibility
    "pickle_db": ("lib.db.pickle_db", "pickle_db"),
    "PickleDatabase": ("lib.db.pickle_db", "PickleDatabase"),
    "LazyPickleDatabase": ("lib.db.pickle_db", "LazyPickleDatabase"),
    "parse_time": ("lib.cinema.frontend_contract", "parse_time"),
    "image_batch": ("bobbi_platform.artwork", "image_batch"),
    "tmdb_image_url": ("bobbi_platform.artwork", "image_url"),
    "TorrentStream": ("lib.domain.torrent", "TorrentStream"),
    "STREMIO_ADDONS_CATALOGS_KEY": ("lib.clients.stremio.constants", "STREMIO_ADDONS_CATALOGS_KEY"),
    "STREMIO_ADDONS_KEY": ("lib.clients.stremio.constants", "STREMIO_ADDONS_KEY"),
    "STREMIO_TV_ADDONS_KEY": ("lib.clients.stremio.constants", "STREMIO_TV_ADDONS_KEY"),
    "STREMIO_USER_ADDONS": ("lib.clients.stremio.constants", "STREMIO_USER_ADDONS"),
    "get_language_code": ("lib.clients.subtitle.utils", "get_language_code"),
    "QRProgressDialog": ("lib.gui.qr_progress_dialog", "QRProgressDialog"),
    "PostProcessBuilder": ("lib.utils.general.processors", "PostProcessBuilder"),
    "PreProcessBuilder": ("lib.utils.general.processors", "PreProcessBuilder"),
    "get_cache_expiration": ("lib.utils.kodi.settings", "get_cache_expiration"),
    "is_cache_enabled": ("lib.utils.kodi.settings", "is_cache_enabled"),
    "container_refresh": ("lib.utils.kodi.utils", "container_refresh"),
    "copy2clip": ("lib.utils.kodi.utils", "copy2clip"),
    "dialog_text": ("lib.utils.kodi.utils", "dialog_text"),
    "get_jacktorr_setting": ("lib.utils.kodi.utils", "get_jacktorr_setting"),
    "sleep": ("lib.utils.kodi.utils", "sleep"),
    "translatePath": ("lib.utils.kodi.utils", "translatePath"),
    "xbmc": ("xbmc", None),
    "getSupportedMedia": ("xbmc", "getSupportedMedia"),
    "Dialog": ("xbmcgui", "Dialog"),
    "DialogProgressBG": ("xbmcgui", "DialogProgressBG"),
}


def __getattr__(name):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = import_module(module_name)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value
