"""Resume, explicit playback and update actions retained by saved Kodi URLs."""
import json

from lib.clients.stremio.playback import resolve_stremio_playback_url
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
    # A new source search carries work/episode details only. The exact-file
    # resume check belongs to ordinary replay, after the picker has resolved.
    file_bound = (data.get("resolved_backend") == "local_torrserver"
                  or "_bt_history_key" in data or "_torrent" in data
                  or ("info_hash" in data and "torrent_path" in data))
    if file_bound or params.get("start_over") == "true" or data.get("_bobbi_start_over") is True:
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
    # No old proof is rewritten or reserved for the child URL.
    _open_resume_picker(data, params)
    return True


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
    return _play_selected(data)


def play_from_pack(params):
    return _play_selected(json.loads(params["data"]))


def _play_selected(data):
    from bobbi_platform.playback_client import capture
    from lib.player import play_selection

    try:
        if not play_selection(data, resolve_stremio_playback_url, client=capture()):
            notification("本次未确认打开所选片源，请返回后重试。")
    except (OSError, RuntimeError, TypeError, ValueError):
        notification("本次播放未完成确认，不会自动重试。")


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
