"""Stream-processing, debrid/jacktorr settings, thread-pool, dialog, and formatting helpers.

Heavy stdlib/domain/GUI dependencies (concurrent.futures, zipfile, processors,
QRProgressDialog, requests, torf) are imported lazily inside the functions that
need them so cold startup stays fast on ARM32 devices.
"""
import contextlib
from datetime import timedelta
import json
import os
import re
import sys
from typing import Dict, List
from urllib.parse import unquote

import xbmc

from lib.utils.kodi.utils import (
    copy2clip,
    dialog_text,
    get_jacktorr_setting,
    get_setting,
    get_setting_fresh,
    kodilog,
    make_list_item,
    notification,
    sleep,
    translatePath,
    translation,
)

PROVIDER_COLOR_MIN_BRIGHTNESS = 128

URL_REGEX = r"^(?!\/)(rtmps?:\/\/|mms:\/\/|rtsp:\/\/|https?:\/\/|ftp:\/\/)?([^\/:]+:[^\/@]+@)?(www\.)?(?=[^\/:\s]+\.[^\/:\s]+)([^\/:\s]+\.[^\/:\s]+)(:\d+)?(\/[^#\s]*[\s\S]*)?(\?[^#\s]*)?(#.*)?$"

USER_AGENT_HEADER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
}

USER_AGENT_STRING = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"

MEDIA_FUSION_DEFAULT_KEY = "eJwBYACf_4hAkZJe85krAoD5hN50-2M0YuyGmgswr-cis3uap4FNnLMvSfOc4e1IcejWJmykujTnWAlQKRi9cct5k3IRqhu-wFBnDoe_QmwMjJI3FnQtFNp2u3jDo23THEEgKXHYqTMrLos="

dialog_update = {"count": -1, "percent": 50}

PROVIDER_COLORS = {
    "debrid": "FF1E90FF",  # dodger blue
    "direct": "FFFFA500",  # orange
    "stremio": "FF8A2BE2",  # blue-violet
    "torrent": "FFFFD700",  # gold
}

WEEKDAY_TRANSLATIONS = {
    "eng": {
        "Monday": "Monday",
        "Tuesday": "Tuesday",
        "Wednesday": "Wednesday",
        "Thursday": "Thursday",
        "Friday": "Friday",
        "Saturday": "Saturday",
        "Sunday": "Sunday",
    },
    "spa": {
        "Monday": "Lunes",
        "Tuesday": "Martes",
        "Wednesday": "Miércoles",
        "Thursday": "Jueves",
        "Friday": "Viernes",
        "Saturday": "Sábado",
        "Sunday": "Domingo",
    },
    "por": {
        "Monday": "Segunda-feira",
        "Tuesday": "Terça-feira",
        "Wednesday": "Quarta-feira",
        "Thursday": "Quinta-feira",
        "Friday": "Sexta-feira",
        "Saturday": "Sábado",
        "Sunday": "Domingo",
    },
}


def _general_attr(name, default):
    mod = sys.modules.get("lib.utils.general.utils")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return default


def _addon_path():
    mod = sys.modules.get("lib.utils.general.utils")
    if mod is not None and "ADDON_PATH" in mod.__dict__:
        return mod.__dict__["ADDON_PATH"]
    from lib.utils.kodi import utils as kodi_utils

    return kodi_utils.ADDON_PATH


class DialogListener:
    def __init__(self):
        from xbmcgui import DialogProgressBG

        cls = _general_attr("DialogProgressBG", DialogProgressBG)
        self._dialog = cls()

    @property
    def dialog(self):
        return self._dialog

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        with contextlib.suppress(BaseException):
            self._dialog.close()


def is_debrid_activated():
    getter = _general_attr("get_setting_fresh", get_setting_fresh)
    return (
        getter("real_debrid_enabled")
        or getter("premiumize_enabled")
        or getter("torbox_enabled")
        or getter("offcloud_enabled")
        or getter("debrider_enabled")
        or getter("alldebrid_enabled")
    )


def check_debrid_enabled(debrid_type):
    from lib.utils.general.utils import DebridType

    if debrid_type == DebridType.RD:
        return is_rd_enabled()
    elif debrid_type == DebridType.PM:
        return is_pm_enabled()
    elif debrid_type == DebridType.TB:
        return is_tb_enabled()
    elif debrid_type == DebridType.OC:
        return is_oc_enabled()
    elif debrid_type == DebridType.ED:
        return is_ed_enabled()
    elif debrid_type == DebridType.DB:
        return is_debrider_enabled()
    elif debrid_type == DebridType.AD:
        return is_ad_enabled()
    else:
        kodilog(f"Unknown debrid type: {debrid_type}", level=xbmc.LOGERROR)


def is_rd_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("real_debrid_enabled")


def is_ad_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("alldebrid_enabled")


def is_pm_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("premiumize_enabled")


def is_debrider_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("debrider_enabled")


def is_tb_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("torbox_enabled")


def is_oc_enabled():
    return _general_attr("get_setting_fresh", get_setting_fresh)("offcloud_enabled")


def is_ed_enabled():
    return _general_attr("get_setting", get_setting)("easydebrid_enabled")


def build_list_item(label, icon="", poster_path=""):
    addon_path = _addon_path()
    item = make_list_item(label=label)
    item.setArt(
        {
            "poster": poster_path,
            "icon": os.path.join(addon_path, "resources", "img", icon),
            "thumb": os.path.join(addon_path, "resources", "img", icon),
            "fanart": os.path.join(addon_path, "fanart.png"),
        }
    )
    return item


def get_provider_color(provider_name, formatted=True):
    key = provider_name.lower()

    if key in PROVIDER_COLORS:
        color = PROVIDER_COLORS[key]
    else:
        color = get_random_color(provider_name, formatted=False)

    if formatted:
        return f"[B][COLOR {color}]{provider_name}[/COLOR][/B]"
    else:
        return color


# This method was taken from script.elementum.jackett addon
def get_random_color(provider_name, formatted=True):
    import hashlib

    digest = hashlib.sha256(provider_name.encode("utf")).hexdigest()
    colors = []

    spec = 10
    for i in range(0, 3):
        offset = spec * i
        rounded = round(int(digest[offset : offset + spec], 16) / int("F" * spec, 16) * 255)
        colors.append(int(max(rounded, PROVIDER_COLOR_MIN_BRIGHTNESS)))

    while (sum(colors) / 3) < PROVIDER_COLOR_MIN_BRIGHTNESS:
        for i in range(0, 3):
            colors[i] += 10

    for i in range(0, 3):
        colors[i] = f"{colors[i]:02x}"

    color_format = "FF" + "".join(colors).upper()

    if formatted:
        return f"[B][COLOR {color_format}]{provider_name}[/COLOR][/B]"
    else:
        return color_format


def get_colored_languages(languages):
    if not languages:
        return ""
    return " ".join(get_random_color(lang) for lang in languages)


def execute_thread_pool(results, func, *args, **kwargs):
    from concurrent.futures import ThreadPoolExecutor, as_completed

    thread_number = _general_attr("get_setting", get_setting)("thread_number", 8)
    with ThreadPoolExecutor(max_workers=int(thread_number)) as executor:
        futures = [executor.submit(func, res, *args, **kwargs) for res in results]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                kodilog(f"Thread pool error: {e}")


def execute_thread_pool_collection(results, func, *args, **kwargs):
    from concurrent.futures import ThreadPoolExecutor

    thread_number = _general_attr("get_setting", get_setting)("thread_number", 6)
    collected = []

    def wrapper(res):
        try:
            result = func(res, *args, **kwargs)
            if result is not None:
                collected.append(result)
        except Exception as e:
            kodilog(f"Thread pool error: {e}")

    with ThreadPoolExecutor(max_workers=int(thread_number)) as executor:
        executor.map(wrapper, results)

    return collected


def paginate_list(data, page_size=10):
    for i in range(0, len(data), page_size):
        yield data[i : i + page_size]


def limit_results(results):
    limit = int(_general_attr("get_setting", get_setting)("indexers_total_results", 10))
    return results[:limit]


def get_description_length():
    return int(_general_attr("get_setting", get_setting)("indexers_desc_length", 0))


def truncate_text(text, max_length=None):
    if max_length is None:
        max_length = get_description_length()
    if not max_length or max_length <= 0:
        return text
    if not text:
        return text
    if len(text) <= max_length:
        return text
    return text[:max_length].rstrip() + "..."


def remove_duplicate(results):
    seen_values = []
    result_dict = []
    for res in results:
        if res not in seen_values:
            result_dict.append(res)
            seen_values.append(res)
    return result_dict


def unzip(zip_location, destination_location, destination_check):
    from zipfile import ZipFile

    try:
        zipfile = ZipFile(zip_location)
        zipfile.extractall(path=destination_location)
        status = os.path.exists(destination_check)
    except Exception:
        status = False
    return status


def pre_process(
    results,
    mode: str,
    episode_name: str,
    episode: int,
    season: int,
    skip_episode_filter: bool = False,
    anime_aliases=None,
    anime_range_context=None,
    *,
    settings_getter=None,
    recommendation_context=None,
):
    from lib.utils.general.processors import PreProcessBuilder

    setting = _general_attr("get_setting", get_setting) if settings_getter is None else settings_getter
    builder = PreProcessBuilder(
        results,
        settings_getter=settings_getter,
        recommendation_context=recommendation_context,
    ).remove_duplicates()
    builder.extract_codec_hdr()
    builder.filter_by_codec()
    builder.filter_by_hdr()
    if mode == "tv" and not skip_episode_filter:
        builder.filter_sources(
            episode_name,
            episode,
            season,
            anime_aliases=anime_aliases,
            anime_range_context=anime_range_context,
        )
    builder.filter_by_source()
    builder.filter_by_quality()
    if setting("filter_size_enabled"):
        builder.filter_by_size()
    results = builder.get_results()
    return results


def post_process(
    results,
    season: int = 0,
    recommendation_context=None,
    *,
    settings_getter=None,
    project_batch=None,
):
    from lib.utils.general.processors import PostProcessBuilder

    builder = PostProcessBuilder(results, settings_getter=settings_getter).check_season_pack(season)
    if project_batch is not None:
        return project_batch(builder.get_results())
    if recommendation_context is not None:
        from lib.utils.general.cinema_source_rank import rank_sources

        builder.results = rank_sources(builder.results, recommendation_context)
    else:
        builder.sort_results()
    return builder.limit_results().get_results()


def filter_debrid_episode(
    files, episode_num: int, season_num: int, strict: bool = True
) -> List[Dict]:
    str_season, str_episode = str(season_num), str(episode_num)
    season_fill, episode_fill = str_season.zfill(2), str_episode.zfill(2)
    ep_plus_1 = str(episode_num + 1).zfill(2)
    ep_minus_1 = str(episode_num - 1).zfill(2)

    def get_filename(file):
        return file.get("path") or file.get("filename") or file.get("name") or file.get("n") or ""

    # Normalize filenames for matching
    def normalize_title(title):
        title = unquote(title).replace("'", "")
        title = re.sub(r"[^A-Za-z0-9-]+", ".", title)
        return title.lower()

    string_list = []

    # SXXEYY variants and S2 - 11 / S02.11
    for s, e in [
        (season_fill, episode_fill),
        (str_season, episode_fill),
        (season_fill, str_episode),
        (str_season, str_episode),
    ]:
        string_list.append(rf"s{s}[.-]?e{e}")
        string_list.append(rf"s{s}[.\s-]?{e}")  # S2 - 11 or S02.11

    # Season X Episode Y or SxE patterns
    for s, e in [
        (season_fill, episode_fill),
        (str_season, episode_fill),
        (season_fill, str_episode),
        (str_season, str_episode),
    ]:
        string_list.append(rf"(season[.-]?{s}[.-]?episode[.-]?{e})")
        string_list.append(rf"{s}[x.]?{e}")  # 2x11 or 02.11

    # Episode +-1
    string_list.append(rf"s{season_fill}e{ep_minus_1}[.-]?e{episode_fill}")
    string_list.append(rf"s{season_fill}e{episode_fill}[.-]?e{ep_plus_1}")

    # Episode-only patterns
    string_list.append(rf"episode[.-]?{episode_fill}")
    string_list.append(rf"[.-]ep[.-]?{episode_fill}")
    string_list.append(r"cap\.")

    # Optional strict negative lookahead to avoid false positives like 10x11 matching 1x01
    if strict:
        lookahead = rf"^(?=.*\.e?0*{episode_fill}\.)(?:(?!((?:s|season)[.-]?\d+[.-x]?(?:ep?|episode)[.-]?\d+)|\d+x\d+).)*$"
        string_list.append(lookahead)

    combined_pattern = "|".join(string_list)
    try:
        regex = re.compile(combined_pattern, re.IGNORECASE)
    except re.error as e:
        kodilog(f"Regex compilation failed: {e}")
        return files

    filtered = [f for f in files if regex.search(normalize_title(get_filename(f)))]
    return filtered


def clean_auto_play_undesired(results):
    from lib.utils.general.utils import UNDESIRED_QUALITIES

    return [
        r
        for r in results
        if not getattr(r, "isPack", False)
        and not any(u.lower() in r.title.lower() for u in UNDESIRED_QUALITIES)
    ]


def is_torrent_url(uri):
    import requests

    res = requests.head(uri, timeout=20, headers=USER_AGENT_HEADER)
    return bool(
        res.status_code == 200 and res.headers.get("Content-Type") == "application/octet-stream"
    )


def supported_video_extensions():
    from xbmc import getSupportedMedia
    from lib.utils.general.utils import non_direct_exts

    get_supported_media = _general_attr("getSupportedMedia", getSupportedMedia)
    excluded = _general_attr("non_direct_exts", non_direct_exts)

    media_types = (ext.strip().lower() for ext in get_supported_media("video").split("|"))
    return [
        ext
        for ext in media_types
        if ext.startswith(".") and len(ext) > 1 and ext not in excluded
    ]


def is_video(s):
    from lib.utils.general.utils import video_extensions

    return s.lower().endswith(_general_attr("video_extensions", video_extensions))


def get_info_hash_from_magnet(magnet):
    from lib.vendor.torf._magnet import Magnet

    return Magnet.from_string(magnet).infohash


def is_magnet_link(link):
    if link.startswith("magnet:?"):
        return link


def is_url(url):
    return bool(re.match(URL_REGEX, url))


def info_hash_to_magnet(info_hash):
    return f"magnet:?xt=urn:btih:{info_hash}"


def get_state_string(state):
    if 0 <= state <= 9:
        return translation(30650 + state)
    return translation(30660)


def get_service_host():
    return get_jacktorr_setting("service_host")


def get_username():
    return get_jacktorr_setting("service_login")


def get_password():
    return get_jacktorr_setting("service_password")


def ssl_enabled():
    return bool(get_jacktorr_setting("ssl_connection"))


def get_port():
    return get_jacktorr_setting("service_port")


def unicode_flag_to_country_code(unicode_flag):
    import unicodedata

    if len(unicode_flag) != 2:
        return "Invalid flag Unicode"

    first_letter = unicodedata.name(unicode_flag[0]).replace(
        "REGIONAL INDICATOR SYMBOL LETTER ", ""
    )
    second_letter = unicodedata.name(unicode_flag[1]).replace(
        "REGIONAL INDICATOR SYMBOL LETTER ", ""
    )

    country_code = first_letter.lower() + second_letter.lower()
    return country_code


def debrid_dialog_update(type, total, dialog, lock):
    state = _general_attr("dialog_update", dialog_update)
    with lock:
        state["count"] += 1
        state["percent"] += 2

        dialog.update(
            state.get("percent"),
            f"bobbi TV [COLOR FFFF6B00]Debrid-{type}[/COLOR]",
            f"Checking: {state.get('count')}/{total}",
        )


def get_public_ip():
    from lib.db.cached import cache
    from lib.utils.kodi.settings import get_cache_expiration

    active_cache = _general_attr("cache", cache)
    public_ip = active_cache.get("public_ip")
    if public_ip:
        return public_ip

    import requests

    urls = ["https://ipconfig.io/ip", "https://api.ipify.org/"]

    for url in urls:
        try:
            response = requests.get(url, timeout=5)
            response.raise_for_status()
            public_ip = response.text.strip()
            active_cache.set(
                "public_ip",
                public_ip,
                timedelta(hours=_general_attr("get_cache_expiration", get_cache_expiration)()),
            )
            return public_ip
        except requests.RequestException as e:
            kodilog(f"Error getting public IP from {url}: {e}")

    return None


def export_to_kodi_paste(log_content):
    import requests

    try:
        response = requests.post(
            "https://paste.kodi.tv/documents",
            data=log_content,
            headers=USER_AGENT_HEADER,
        )
        kodilog(f"Paste.kodi.tv response: {response.status_code} - {response.text}")
        if response.status_code == 200 and response.text:
            paste_id = response.json().get("key", {})
            if paste_id:
                return f"https://paste.kodi.tv/{paste_id}"
        return None
    except Exception as e:
        kodilog(f"Error exporting logs to paste.kodi.tv: {e}")
        return None


def show_log_export_dialog(params):
    from collections import deque
    from xbmcgui import Dialog
    from lib.gui.qr_progress_dialog import QRProgressDialog

    dialog = Dialog()
    log_file = (params or {}).get("log_file")
    if not log_file:
        picked = dialog.select(
            "查看运行日志",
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
                from lib.utils.debrid.qrcode_utils import make_qrcode

                qr_code = make_qrcode(paste_url)
                copy2clip(paste_url)
                progressDialog = QRProgressDialog("qr_dialog.xml", _addon_path())
                progressDialog.setup(
                    translation(90569),
                    qr_code,
                    paste_url,
                    is_debrid=False,
                )
                count = 20
                progressDialog.show_dialog()
                while not progressDialog.iscanceled and count >= 0:
                    try:
                        count -= 1
                        progressDialog.update_progress(count)
                    except Exception:
                        pass
                    sleep(1000 * count)
            elif choice == 0:
                dialog_text(translation(90566), content)
        except Exception as e:
            notification(translation(90602) % e)
    else:
        notification(translation(90603))


def extract_publish_date(date):
    if not date:
        return ""
    match = re.search(r"\d{4}-\d{2}-\d{2}", date)
    return match.group() if match else ""


def extract_release_group(title):
    if not title:
        return ""
    # Remove file extension if present
    title = re.sub(r"\.[a-z0-9]{3,4}$", "", title, flags=re.IGNORECASE)
    # Search for -GroupName at the end (common in scene releases)
    match = re.search(r"-([a-zA-Z0-9]+)$", title)
    if match:
        return match.group(1)
    # Search for [GroupName] at the beginning (common in anime/p2p)
    match = re.search(r"^\[([a-zA-Z0-9]+)\]", title)
    if match:
        return match.group(1)
    return ""


def translate_weekday(weekday_name, lang="eng"):
    from lib.clients.subtitle.utils import get_language_code

    sub_language = str(_general_attr("get_setting", get_setting)("subtitle_language"))
    if sub_language and sub_language.lower() != "none":
        lang = get_language_code(sub_language)
    return WEEKDAY_TRANSLATIONS.get(lang, WEEKDAY_TRANSLATIONS["eng"]).get(
        weekday_name, weekday_name
    )


def format_season_episode(season, episode):
    def normalize(value):
        if value in (None, ""):
            return None
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return None
        try:
            numeric_value = float(value)
        except (TypeError, ValueError):
            return str(value)
        if numeric_value.is_integer():
            return int(numeric_value)
        return str(value)

    season_value = normalize(season)
    episode_value = normalize(episode)

    if isinstance(season_value, int) and isinstance(episode_value, int):
        return f"S{season_value:02d}E{episode_value:02d}"
    if season_value is not None and episode_value is not None:
        return f"S{season_value}E{episode_value}"
    if season_value is not None:
        if isinstance(season_value, int):
            return f"S{season_value:02d}"
        return f"S{season_value}"
    if episode_value is not None:
        if isinstance(episode_value, int):
            return f"E{episode_value:02d}"
        return f"E{episode_value}"
    return ""


def safe_json_loads(value, default=None):
    """Safely load JSON string. Returns default if parsing fails or value is None/empty."""
    if default is None:
        default = {}

    if not value:
        return default

    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def normalize_tv_data(tv_data):
    if not isinstance(tv_data, dict):
        return {}

    normalized = dict(tv_data)

    # URL-decode the name to handle & in episode titles (issue #198)
    name = normalized.get("name", "")
    if name and isinstance(name, str):
        normalized["name"] = unquote(name)

    for key in ("season", "episode"):
        raw = normalized.get(key)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
        if value is None:
            normalized.pop(key, None)
        else:
            normalized[key] = value
    return normalized
