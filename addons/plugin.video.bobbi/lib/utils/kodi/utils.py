#!/usr/bin/env python3
import contextlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Union
from urllib.parse import quote, urlencode

import xbmc
import xbmcaddon
import xbmcgui
from xbmcgui import ListItem, Window
from xbmcplugin import addDirectoryItems, endOfDirectory, setResolvedUrl
from xbmcvfs import (
    File as xbmcvfs_File,
)
from xbmcvfs import (
    delete as xbmc_delete,
)
from xbmcvfs import (
    listdir,
)
from xbmcvfs import (
    translatePath as translate_path,
)

from bobbi_core.ui_properties import SettingsProperties
from lib.utils.kodi.logging import kodilog


class _LazyCacheProxy:
    """Defer importing lib.db.cached (and sqlite3/pickle) until cache is used."""

    def _target(self):
        from lib.db.cached import cache as _real_cache

        return _real_cache

    def get(self, *args, **kwargs):
        return self._target().get(*args, **kwargs)

    def set(self, *args, **kwargs):
        return self._target().set(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._target().delete(*args, **kwargs)

    def delete_like(self, *args, **kwargs):
        return self._target().delete_like(*args, **kwargs)

    def clean_all(self, *args, **kwargs):
        return self._target().clean_all(*args, **kwargs)

    def close(self):
        cached_mod = sys.modules.get("lib.db.cached")
        if cached_mod is not None and hasattr(cached_mod, "cache"):
            return cached_mod.cache.close()
        return None

    def __getattr__(self, name):
        return getattr(self._target(), name)


cache = _LazyCacheProxy()

MOVIES_TYPE = "movies"
SHOWS_TYPE = "tvshows"
SEASONS_TYPE = "seasons"
EPISODES_TYPE = "episodes"
TITLES_TYPE = "titles"

TORREST_ADDON_ID = "plugin.video.torrest"
JACKTORR_ADDON_ID = "plugin.video.jacktorr"
BOBBI_TORRENT_ADDON_ID = "plugin.video.bobbi.torrent"
ELEMENTUM_ADDON_ID = "plugin.video.elementum"
YOUTUBE_ADDON_ID = "plugin.video.youtube"
JACKTOOK_BURST_ADOON_ID = "script.bobbi.burst"


def _get_jacktorr_addon():
    try:
        if xbmc.getCondVisibility(f"System.HasAddon({JACKTORR_ADDON_ID})"):
            return xbmcaddon.Addon(JACKTORR_ADDON_ID)
    except Exception:
        pass
    return None


def _resolve_jacktorr_addon():
    if "JACKTORR_ADDON" in globals():
        return globals()["JACKTORR_ADDON"]
    return _get_jacktorr_addon()


class _LazyAddonProxy:
    """Zero-import-IO proxy resolving xbmcaddon.Addon() lazily on demand."""

    def _target(self):
        return xbmcaddon.Addon()

    def __getattr__(self, name):
        return getattr(self._target(), name)


class _LazyPlayListProxy:
    """Zero-import-IO proxy resolving xbmc.PlayList(PLAYLIST_VIDEO) on demand."""

    def _target(self):
        return xbmc.PlayList(xbmc.PLAYLIST_VIDEO)

    def __getitem__(self, index):
        return self._target()[index]

    def __len__(self):
        return len(self._target())

    def __getattr__(self, name):
        return getattr(self._target(), name)


class _LazyProgressDialogProxy:
    """Zero-import-IO proxy constructing xbmcgui.DialogProgress() on first use."""

    def __init__(self):
        self._dialog = None

    def _target(self):
        if self._dialog is None:
            self._dialog = xbmcgui.DialogProgress()
        return self._dialog

    def close(self):
        dialog = self._dialog
        self._dialog = None
        if dialog is not None:
            return dialog.close()
        return None

    def __getattr__(self, name):
        return getattr(self._target(), name)


_LAZY_ADDON = _LazyAddonProxy()
_LAZY_PLAYLIST = _LazyPlayListProxy()
_LAZY_PROGRESS_DIALOG = _LazyProgressDialogProxy()


def _get_addon():
    override = globals().get("ADDON")
    if override is not None:
        return override
    return _LAZY_ADDON


def _get_addon_info(key: str) -> str:
    return _get_addon().getAddonInfo(key)


def _get_addon_id() -> str:
    override = globals().get("ADDON_ID")
    if isinstance(override, str) and override:
        return override
    return _get_addon_info("id") or "plugin.video.bobbi"


def _get_addon_path() -> str:
    override = globals().get("ADDON_PATH")
    if isinstance(override, str) and override:
        return override
    return _get_addon_info("path")


def get_addon_handle() -> int:
    """Read this invocation's plain int for Kodi, even when Python is reused."""
    try:
        return int(sys.argv[1])
    except (AttributeError, IndexError, TypeError, ValueError):
        # Scripts and services may import the plugin without a directory handle.
        return 0


def _get_addon_profile_path() -> str:
    override = globals().get("ADDON_PROFILE_PATH")
    if isinstance(override, str) and override:
        return override
    return translate_path(_get_addon_info("profile"))


def _get_changelog_path() -> str:
    override = globals().get("CHANGELOG_PATH")
    if isinstance(override, str) and override:
        return override
    return translate_path("special://home/addons/plugin.video.bobbi/CHANGELOG.md")


def __getattr__(name: str):
    """Lazily resolve Kodi singletons & paths so importing utils.py does zero IO."""
    if name == "ADDON":
        return _LAZY_ADDON
    if name == "PLAYLIST":
        return _LAZY_PLAYLIST
    if name == "progressDialog":
        return _LAZY_PROGRESS_DIALOG
    if name == "JACKTORR_ADDON":
        return _get_jacktorr_addon()
    if name == "ADDON_PATH":
        return _get_addon_path()
    if name == "ADDON_PROFILE_PATH":
        return translate_path(_get_addon_info("profile"))
    if name == "IMAGES_PATH":
        return f"{_get_addon_path()}/resources/images/"
    if name == "DEFAULT_LOGO":
        return f"{_get_addon_path()}/resources/images/tv.png"
    if name == "ADDON_ICON":
        return _get_addon_info("icon")
    if name == "ADDON_ID":
        return _get_addon_id()
    if name == "ADDON_VERSION":
        return _get_addon_info("version")
    if name == "ADDON_NAME":
        return _get_addon_info("name")
    if name == "CHANGELOG_PATH":
        return translate_path("special://home/addons/plugin.video.bobbi/CHANGELOG.md")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_jacktorr_setting(value, default=None):
    jacktorr_addon = _resolve_jacktorr_addon()
    if not jacktorr_addon:
        notification(translation(30253))
        return
    value = jacktorr_addon.getSetting(value)
    if not value:
        return default
    if isinstance(value, str):
        if value.lower() == "true":
            return True
        elif value.lower() == "false":
            return False
    return value


def _profile_settings_xml_path() -> str:
    return os.path.join(_get_addon_profile_path(), "settings.xml")


@lru_cache(maxsize=1)
def _read_settings(path, stamp):
    # Only this interpreter owns the values. Window(10000) is shared across
    # profiles and must never contain a serialized copy of account settings.
    if stamp is None:
        return {}
    import xml.etree.ElementTree as ET

    # Older Kodi profiles may contain the former default of zero. Let the
    # installed add-on supply the current default, preserving an explicit 0.
    return {item.get("id"): item.get("value", item.text or "")
            for item in ET.parse(path).getroot().iter("setting") if item.get("id")
            and not (item.get("default") == "true" and item.get("id") in (
                "playnext_threshold", "cinema_continuity_enabled", "autoscrape_next_episode",
                "auto_audio", "silent_resume", "skip_intro_enabled"))}


def _load_settings_snapshot():
    try:
        path = _profile_settings_xml_path()
        try:
            info = os.stat(path)
            stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
        except FileNotFoundError:
            stamp = None
        return _read_settings(path, stamp)
    except (OSError, RuntimeError, ValueError, SyntaxError):
        return None


def rebuild_settings_snapshot():
    _read_settings.cache_clear()
    return _load_settings_snapshot()


def get_cached_setting_property(setting_id: str):
    values = _load_settings_snapshot()
    return values.get(setting_id, "") if values is not None else None


def set_cached_setting_property(setting_id: str, value: Any):
    values = _load_settings_snapshot()
    if values is not None:
        values[setting_id] = str(value)


def clear_cached_settings():
    _read_settings.cache_clear()
    # Remove any unscoped snapshot left by an older resident.
    Window(10000).clearProperty(SettingsProperties.SNAPSHOT)


def _normalize_setting_value(val, default=None):
    if not val:
        return default
    if isinstance(val, str):
        if val.lower() == "true":
            return True
        if val.lower() == "false":
            return False
    return val


def capture_settings(profile_root, current):
    """One entry-owned snapshot; never reads the interpreter's Window cache."""
    from pathlib import Path
    import xml.etree.ElementTree as ET

    profile = Path(profile_root)
    if not profile.is_absolute() or current() is not True:
        raise ValueError('SEARCH_SETTINGS_PROFILE_UNAVAILABLE')
    settings_path = profile / 'settings.xml'
    if any(part.is_symlink() for part in (settings_path, *settings_path.parents)):
        raise ValueError('SEARCH_SETTINGS_PRIVATE_PATH_REQUIRED')
    defaults = Path(__file__).resolve().parents[3] / 'resources/settings.xml'
    values = {item.get('id'): item.findtext('default', '')
              for item in ET.parse(defaults).getroot().iter('setting') if item.get('id')}
    if settings_path.exists():
        if settings_path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('SEARCH_SETTINGS_TOO_LARGE')
        values.update({item.get('id'): item.get('value', item.text or '')
                       for item in ET.parse(settings_path).getroot().iter('setting') if item.get('id')})
    if current() is not True:
        raise ValueError('SEARCH_SETTINGS_PROFILE_CHANGED')
    def read(setting_id, default=None):
        if current() is not True:
            raise ValueError('SEARCH_SETTINGS_PROFILE_CHANGED')
        return _normalize_setting_value(values.get(setting_id), default)
    return read


def _setting(values, key, default):
    value = values.get(key) if values is not None else None
    if not value:
        value = _get_addon().getSetting(key)
        if value and values is not None:
            values[key] = value
    return _normalize_setting_value(value, default)


def get_setting(id, default=None):
    return _setting(_load_settings_snapshot(), id, default)


def get_setting_fresh(id, default=None):
    return _setting(rebuild_settings_snapshot(), id, default)


def set_setting(id, value):
    values = _load_settings_snapshot()
    _get_addon().setSetting(id, value)
    if values is not None:
        values[id] = str(value)


def get_property_no_fallback(prop: str):
    return Window(10000).getProperty(prop)


# These are session labels/actions, never durable playback authority. A disk
# fallback can revive an old request after clear/restart, and synchronous cache
# writes needlessly delay each episode handoff on removable storage.
TRANSIENT_PLAYBACK_PROPERTIES = frozenset({
    'bobbi_active_player_session', 'bobbi_cinema_selection',
    'bobbi_next_dialog_action', 'bobbi_cinema_terminal', 'script.trakt.ids',
    'bobbi_cinema_started', 'bobbi_cinema_handoff', 'bobbi_cinema_presentation_status',
})


def _private_property(prop):
    # Home survives profile changes. Read the existing per-profile SQLite row
    # directly so a previous login or search is never taken from that window.
    return prop in ("trakt_token", "trakt_refresh", "trakt_expires") or prop.startswith("bobbitv.search.last.")


def get_property(prop: str):
    if _private_property(prop):
        return cache.db.get(prop)
    value = Window(10000).getProperty(prop)
    if prop in TRANSIENT_PLAYBACK_PROPERTIES:
        return value or None
    kodilog(f"Get property: {prop} = {value}", xbmc.LOGDEBUG)
    if not value:
        value = cache.get(prop)
        kodilog(f"Get property from cache: {prop} = {value}", xbmc.LOGDEBUG)
        if not value:
            return None
    return value


def set_property_no_fallback(prop: str, value: Any):
    Window(10000).setProperty(prop, value)


def set_property(prop: str, value: Any):
    if _private_property(prop):
        return cache.db.set(prop, value, timedelta(days=30))
    Window(10000).setProperty(prop, value)
    if prop not in TRANSIENT_PLAYBACK_PROPERTIES:
        cache.set(prop, value, timedelta(days=30))


def clear_property(prop):
    if _private_property(prop):
        return cache.db.delete(prop)
    if prop not in TRANSIENT_PLAYBACK_PROPERTIES:
        cache.delete(prop)
    return Window(10000).clearProperty(prop)


def burst_addon_settings():
    close_all_dialog()
    xbmc.executebuiltin(f"Addon.OpenSettings({JACKTOOK_BURST_ADOON_ID})")


def get_kodi_version():
    build = xbmc.getInfoLabel("System.BuildVersion")
    kodi_version = int(build.split()[0][:2])
    return kodi_version


def is_torrest_addon():
    return xbmc.getCondVisibility(f"System.HasAddon({TORREST_ADDON_ID})")


def is_bobbi_torrent_addon():
    """Only the signed current adapter may service exact bobbi requests."""
    try:
        if not xbmc.getCondVisibility(f"System.HasAddon({BOBBI_TORRENT_ADDON_ID})"):
            return False
        xbmcaddon.Addon(BOBBI_TORRENT_ADDON_ID)
        return True
    except Exception:
        return False


def is_jacktorr_addon():
    return xbmc.getCondVisibility(f"System.HasAddon({JACKTORR_ADDON_ID})")


def is_jacktorr_addon_enabled():
    try:
        if not xbmc.getCondVisibility(f"System.HasAddon({JACKTORR_ADDON_ID})"):
            return False
        xbmcaddon.Addon(JACKTORR_ADDON_ID)
        # If the addon is disabled, this will raise RuntimeError
        return True
    except RuntimeError:
        # Addon exists but is disabled
        return False


def is_youtube_addon_enabled():
    try:
        if not xbmc.getCondVisibility(f"System.HasAddon({YOUTUBE_ADDON_ID})"):
            return False
        xbmcaddon.Addon(YOUTUBE_ADDON_ID)
        # If the addon is disabled, this will raise RuntimeError
        return True
    except RuntimeError:
        # Addon exists but is disabled
        return False


def is_elementum_addon():
    return xbmc.getCondVisibility(f"System.HasAddon({ELEMENTUM_ADDON_ID})")


def is_burst_addon():
    return xbmc.getCondVisibility(f"System.HasAddon({JACKTOOK_BURST_ADOON_ID})")


def enable_addon(addon_id: str):
    """
    Enable a Kodi addon using JSON-RPC.

    Returns True if successful, False otherwise.
    """
    request = {
        "jsonrpc": "2.0",
        "method": "Addons.SetAddonEnabled",
        "params": {"addonid": addon_id, "enabled": True},
        "id": 1,
    }

    try:
        result = xbmc.executeJSONRPC(json.dumps(request))
        response = json.loads(result)
        return "error" not in response
    except Exception as e:
        xbmc.log(f"Failed to enable addon {addon_id}: {e}", level=xbmc.LOGERROR)
        return False


def translation(id_value):
    return _resolve_plugin_translation(id_value)


def logger(message, level=xbmc.LOGINFO):
    xbmc.log("[JACKTOOK] " + str(message), level)


def get_url(**kwargs):
    argv = getattr(sys, "argv", None)
    url = argv[0] if argv else f"plugin://{_get_addon_id()}/"
    return f"{url}?{urlencode(kwargs)}"


def set_art(list_item, artwork_url):
    if artwork_url:
        list_item.setArt({"poster": artwork_url, "thumb": artwork_url})


def slugify(text):
    text = text.lower()
    text = re.sub(r"\[.*?\]", "", text)
    text = text.replace("(", "").replace(")", "")
    text = text.replace("'", "").replace("’", "")
    text = text.replace("+", "").replace("@", "")
    text = re.sub(r"[^a-zA-Z0-9_]+", "-", text)
    text = text.strip("-")
    return text


def compat(line1, line2, line3):
    message = line1
    if line2:
        message += "\n" + line2
    if line3:
        message += "\n" + line3
    return message


def kodi_refresh():
    execute_builtin("UpdateLibrary(video,special://skin/foo)")


def refresh():
    xbmc.executebuiltin("Container.Refresh")


def notification(message, heading=None, icon=None, time=2000, sound=True):
    if heading is None:
        heading = _get_addon_info("name")
    if icon is None:
        icon = _get_addon_info("icon")
    xbmcgui.Dialog().notification(heading, message, icon, time, sound)


def dialog_ok(heading, line1, line2="", line3=""):
    return xbmcgui.Dialog().ok(heading, compat(line1=line1, line2=line2, line3=line3))


def dialog_text(heading: str, content: str = "", file=None):
    dialog = xbmcgui.Dialog()
    if file:
        try:
            with open(file, encoding="utf-8") as r:
                content = r.read()
        except Exception as e:
            logger(f"Error reading file {file}: {e}", xbmc.LOGERROR)
            notification(translation(91165))
            return
    dialog.textviewer(heading, content, False)
    return dialog


def dialogyesno(header, text):
    dialog = xbmcgui.Dialog()
    confirmed = dialog.yesno(
        header,
        text,
    )
    return bool(confirmed)


def dialog_select(heading, _list):
    dialog = xbmcgui.Dialog()
    return dialog.select(heading, _list)


def close_all_dialog():
    execute_builtin("Dialog.Close(all,true)")


def container_update(name, **kwargs):
    """
    Update the container to the specified path.

    :param path: The path where to update.
    :type path: str
    """
    return f"Container.Update({build_url(name, **kwargs)})"


def container_refresh():
    execute_builtin("Container.Refresh")


def action_url_run(name, **kwargs):
    return f"RunPlugin({build_url(name, **kwargs)})"


def build_url(action, **params):
    for key, value in params.items():
        if isinstance(value, (dict, list)):
            params[key] = json.dumps(value)
    query = urlencode(params)
    return f"plugin://{_get_addon_id()}/?action={action}&{query}"


def url_for(action, **kwargs):
    qs_kwargs = dict(((k, v) for k, v in list(kwargs.items())))
    query = "?" + urlencode(qs_kwargs) if qs_kwargs else ""
    return f"plugin://{_get_addon_id()}/?action={action}&{query}"


def play_info_hash(info_hash):
    url = f"plugin://{JACKTORR_ADDON_ID}/play_info_hash?info_hash={quote(info_hash)}"
    return f"PlayMedia({url})"


def buffer_and_play(info_hash, file_id, path):
    url = f"plugin://{JACKTORR_ADDON_ID}/buffer_and_play?info_hash={info_hash}&file_id={file_id}&path={quote(path)}"
    return f"PlayMedia({url})"


def kodi_play_media(name, *args, **kwargs):
    return f"PlayMedia({build_url(name, *args, **kwargs)})"


def show_busy_dialog():
    execute_builtin("ActivateWindow(busydialognocancel)")


def show_picture(url):
    xbmc.executebuiltin(f'ShowPicture("{url}")')


def close_busy_dialog():
    execute_builtin("Dialog.Close(busydialognocancel)")
    execute_builtin("Dialog.Close(busydialog)")


def execute_builtin(command, block=False):
    return xbmc.executebuiltin(command, block)


def get_visibility():
    return xbmc.getCondVisibility


def delete_file(file):
    xbmc_delete(file)


def update_local_addons():
    execute_builtin("UpdateLocalAddons", True)
    sleep(2500)


def disable_enable_addon(addon_id=None):
    if addon_id is None:
        addon_id = _get_addon_id()
    try:
        xbmc.executeJSONRPC(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "Addons.SetAddonEnabled",
                    "params": {"addonid": addon_id, "enabled": False},
                }
            )
        )
        xbmc.executeJSONRPC(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "Addons.SetAddonEnabled",
                    "params": {"addonid": addon_id, "enabled": True},
                }
            )
        )
    except Exception:
        pass


def update_kodi_addons_db(addon_id=None):
    if addon_id is None:
        addon_id = _get_addon_id()
    try:
        import sqlite3 as database

        date = time.strftime("%Y-%m-%d %H:%M:%S")
        dbcon = database.connect(translate_path("special://database/Addons33.db"), timeout=40.0)
        dbcon.execute(
            "INSERT OR REPLACE INTO installed (addonID, enabled, lastUpdated) VALUES (?, ?, ?)",
            (addon_id, 1, date),
        )
        dbcon.close()
    except Exception:
        pass


def bytes_to_human_readable(size: int, unit: str = "B") -> str:
    units = {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4, "PB": 5}

    while size >= 1024 and unit != "PB":
        size /= 1024
        unit = list(units.keys())[list(units.values()).index(units[unit] + 1)]

    return f"{size:.3g} {unit}"


def convert_size_to_bytes(size_str: str) -> int:
    """Convert size string to bytes.

    Supports:
      - Standard units: GB, MB, KB, B
      - European units: Go, Mo, Ko (Gigaoctet, Megaoctet, Kilooctet)
      - European decimal comma: 1,5 GB → treated as 1.5 GB
    """
    # Normalize European decimal comma (only between digits, not a thousands separator)
    size_str = re.sub(r"(\d),(\d)", r"\1.\2", size_str)
    match = re.match(
        r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|B|Go|Mo|Ko)", size_str, re.IGNORECASE
    )

    if match:
        size, unit = match.groups()
        size = float(size)
        unit = unit.upper()
        if unit in ("GB", "GO"):
            return int(size * 1024**3)
        if unit in ("MB", "MO"):
            return int(size * 1024**2)
        if unit in ("KB", "KO"):
            return int(size * 1024)
        return int(size)
    return 0


def sleep(miliseconds):
    xbmc.sleep(miliseconds)


def show_keyboard(id, default="", hidden=False):
    keyboard = xbmc.Keyboard(default, translation(id), hidden)
    keyboard.doModal()
    if keyboard.isConfirmed():
        return keyboard.getText()


def get_current_view_id():
    return xbmcgui.Window(xbmcgui.getCurrentWindowId()).getFocusId()


SECTION_VIEW_KEYS = (
    "view.main",
    "view.movies",
    "view.tvshows",
    "view.seasons",
    "view.episodes",
    "view.library",
    "view.history",
    "view.downloads",
)


def get_view_setting_key(view_key):
    return "saved_{}".format(view_key.replace(".", "_"))


def get_view_property_key(view_key):
    return SettingsProperties.view_key(view_key)


def _get_named_view_id(name, default="current"):
    if xbmc.getSkinDir() == "skin.bobbi.cinema":
        return 50
    views_dict = {
        "list": 50,
        "poster": 51,
        "iconwall": 52,
        "shift": 53,
        "infowall": 54,
        "widelist": 55,
        "wall": 500,
        "banner": 501,
        "fanart": 502,
        "current": get_current_view_id(),
    }
    return views_dict.get(name, views_dict.get(default))


def _normalize_container_content(content_type):
    content_map = {
        "": "",
        "files": "files",
        "tv": SHOWS_TYPE,
        "tvshow": SHOWS_TYPE,
        "shows": SHOWS_TYPE,
        "movie": MOVIES_TYPE,
        "season": SEASONS_TYPE,
        "episode": EPISODES_TYPE,
        "title": TITLES_TYPE,
        "video": "videos",
    }
    return content_map.get(content_type, content_type)


def _resolve_view_name(name, content_type=""):
    normalized_content = _normalize_container_content(content_type or container_content())
    if name in {"banner", "fanart"} and normalized_content in {
        MOVIES_TYPE,
        SHOWS_TYPE,
        SEASONS_TYPE,
        EPISODES_TYPE,
        TITLES_TYPE,
        "videos",
    }:
        return "poster"
    return name


def set_saved_view_property(view_key, view_id):
    set_property_no_fallback(get_view_property_key(view_key), str(view_id))


def save_view_id(view_key, view_id):
    if view_id in (None, "", 0, "0"):
        return False
    value = str(view_id)
    set_setting(get_view_setting_key(view_key), value)
    set_saved_view_property(view_key, value)
    return True


def get_saved_view_id(view_key):
    view_id = get_property_no_fallback(get_view_property_key(view_key))
    if not view_id:
        view_id = _get_addon().getSetting(get_view_setting_key(view_key))
    return str(view_id) if view_id else None


def load_saved_view_properties():
    addon = _get_addon()
    for view_key in SECTION_VIEW_KEYS:
        view_id = addon.getSetting(get_view_setting_key(view_key))
        if view_id:
            set_saved_view_property(view_key, view_id)
        else:
            Window(10000).clearProperty(get_view_property_key(view_key))


def capture_current_view_id():
    view_id = get_current_view_id()
    if view_id in (None, 0):
        return None
    return str(view_id)


def _wait_for_container_content(content_type, timeout_ms=2000):
    expected = _normalize_container_content(content_type)
    if not expected:
        return True
    elapsed = 0
    while elapsed <= timeout_ms:
        if _normalize_container_content(container_content()) == expected:
            return True
        sleep(50)
        elapsed += 50
    return False


def apply_section_view(view_key, content_type=""):
    if xbmc.getSkinDir() == "skin.bobbi.cinema":
        # The independent skin owns a single adaptive native view. Legacy skin
        # view IDs are not portable. Headless widget/JSON-RPC requests must not
        # wait for a foreground container or change its focus/view.
        if xbmc.getCondVisibility("Window.IsActive(videos)"):
            execute_builtin("Container.SetViewMode(50)")
            return "50"
        return None
    _wait_for_container_content(content_type)
    saved_view_id = get_saved_view_id(view_key)
    if saved_view_id:
        execute_builtin(f"Container.SetViewMode({saved_view_id})")
        return saved_view_id
    return None


def reset_saved_views():
    addon = _get_addon()
    for view_key in SECTION_VIEW_KEYS:
        setting_key = get_view_setting_key(view_key)
        property_key = get_view_property_key(view_key)
        addon.setSetting(setting_key, "")
        clear_property(property_key)


def set_view(name, default="current"):
    view_id = _get_named_view_id(_resolve_view_name(name), default)
    execute_builtin(f"Container.SetViewMode({view_id})")


def container_content():
    return xbmc.getInfoLabel("Container.Content")


def copy2clip(txt):
    import subprocess

    platform = sys.platform
    if platform == "win32":
        try:
            cmd = f"echo {txt.strip()}|clip"
            return subprocess.check_call(cmd, shell=True)
        except Exception:
            pass
    elif platform == "linux2":
        try:
            from subprocess import PIPE, Popen

            p = Popen(["xsel", "-pi"], stdin=PIPE)
            p.communicate(input=txt)
        except Exception:
            pass


def get_datetime(string: bool = False, dt: bool = False) -> Union[date, datetime]:
    """
    Returns the current date/time in various formats.

    :param dt: If True, returns the full datetime object.
    :return: By default, returns a date object.
    """
    now = datetime.now()

    if dt:
        return now
    else:
        return now.date()


def list_dirs(location):
    return listdir(location)


def translatePath(_path):
    return translate_path(_path)


def open_file(_file, mode="r"):
    return xbmcvfs_File(_file, mode)


def cancel_playback():
    # Portable cancellation must never stop global playback or clear playlists.
    return None


def finish_action():
    setResolvedUrl(get_addon_handle(), False, ListItem(offscreen=True))


def make_list_item(label):
    return ListItem(label=label or "", offscreen=True)


def add_directory_items_batch(items):
    if items:
        if get_setting("simkl_enabled"):
            from lib.utils.simkl_indicators import apply_simkl_indicators
            apply_simkl_indicators(items)
        return addDirectoryItems(get_addon_handle(), items)


def is_widget():
    return "jacktook" not in xbmc.getInfoLabel("Container.PluginName")


def end_of_directory(cache=True, *, series_title=None):
    handle = get_addon_handle()
    cache_to_disc = not (is_widget() or not cache)
    if series_title is not None and xbmc.getSkinDir() == 'skin.bobbi.cinema':
        from lib.utils.kodi.directory_focus import finish_results
        if series_title:
            from xbmcplugin import setPluginCategory
            setPluginCategory(handle, series_title)
        finish_results(handle, cache_to_disc=cache_to_disc)
    else:
        endOfDirectory(handle, cacheToDisc=cache_to_disc)
    # Only a rendered metadata card can have queued enrichment.
    metadata = sys.modules.get("lib.clients.tmdb.frontend_metadata")
    if metadata is not None:
        metadata.flush()


def _resolve_plugin_translation(id_value):
    code = int(id_value)
    try:
        localized = _get_addon().getLocalizedString(code)
        if isinstance(localized, str) and localized:
            return localized
    except Exception:
        pass
    try:
        from bobbi_platform.i18n import addon_po_string, current_locale
        return addon_po_string("plugin.video.bobbi", code, lang=current_locale())
    except Exception:
        return ""

