"""Direct playback, autoscrape, and trailer playback actions."""
import json

from xbmcgui import ListItem


def play_autoscraped(params):
    from lib.db.cached import cache
    from lib.stock_player import JacktookPLayer
    from lib.utils.kodi.settings import auto_play_enabled
    from lib.utils.player.utils import get_autoscrape_cache_key

    ids = json.loads(params.get("ids", "{}"))
    tv_data = json.loads(params.get("tv_data", "{}"))
    autoplay_context = params.get("autoplay_context")

    id_value = ids.get("original_id") or ids.get("imdb_id") or ids.get("tmdb_id")
    season = tv_data.get("season")
    episode = tv_data.get("episode")

    if id_value is not None and season is not None and episode is not None:
        cache_key = get_autoscrape_cache_key(id_value, season, episode)
        cached_data = cache.get(cache_key)
        if cached_data:
            if auto_play_enabled():
                play_data = dict(cached_data)
                if autoplay_context:
                    play_data["autoplay"] = True
                    play_data["playnext_context"] = True
                    play_data["direct_play"] = True
                player = JacktookPLayer()
                player.run(data=play_data)
                del player
                return
            # Manual selection always enters the shared query/cache core.
            # An old aggregate must not suppress missing or expired queries.
    from lib.search import run_search_entry

    run_search_entry(params)


def play_url(params):
    url = params.get("url")
    from xbmc import Player

    list_item = ListItem(label=params.get("name"), path=url)
    list_item.setPath(url)
    list_item.setProperty("IsPlayable", "true")
    Player().play(url, list_item)


def play_trailer(params):
    from lib.clients.youtube_resolver import extract_video_id, resolve_item_trailer
    from lib.utils.kodi.utils import (
        execute_builtin, get_addon_handle, is_youtube_addon_enabled,
        kodilog, notification, translation,
    )

    resolve_handle = params.get("resolve") == "1" and get_addon_handle() >= 0
    if resolve_handle:
        from xbmcplugin import setResolvedUrl
    ids = json.loads(params.get("ids", "{}")) if params.get("ids") else {}
    media_type = params.get("media_type") or params.get("mode")
    tmdb_id = params.get("tmdb_id") or ids.get("tmdb_id")
    yt_id = params.get("yt_id") or ids.get("trailer_yt_id") or ids.get("yt_id")
    youtube_url = params.get("youtube_url") or ids.get("trailer_url") or ids.get("youtube_url")
    title = params.get("title") or ids.get("title") or ids.get("name")

    kodilog(
        f"Trailer: resolving title={title!r} media_type={media_type!r} tmdb_id={tmdb_id!r} yt_id={yt_id!r} youtube_url={youtube_url!r}"
    )
    resolved = resolve_item_trailer(
        yt_id=yt_id,
        youtube_url=youtube_url,
        tmdb_id=tmdb_id,
        media_type=media_type,
    )
    playback = (resolved or {}).get("playback") or {}
    trailer = (resolved or {}).get("trailer") or {}
    video_url = playback.get("video_url") if playback else None
    if playback.get("source_type") == "dash":
        from xbmc import getCondVisibility

        if not getCondVisibility("System.AddonIsEnabled(inputstream.adaptive)"):
            video_url = None
    if not video_url:
        fallback_yt_id = extract_video_id(
            trailer.get("yt_id") or trailer.get("youtube_url") or yt_id or youtube_url
        )
        kodilog(
            f"Trailer: fallback attempt title={title!r} media_type={media_type!r} tmdb_id={tmdb_id!r} fallback_yt_id={fallback_yt_id!r}"
        )
        addon_available = is_youtube_addon_enabled() if fallback_yt_id else False
        if fallback_yt_id and addon_available:
            if resolve_handle:
                target = f"plugin://plugin.video.youtube/play/?video_id={fallback_yt_id}"
                setResolvedUrl(get_addon_handle(), True, ListItem(label=title or "", path=target))
                return
            execute_builtin(
                f"PlayMedia(plugin://plugin.video.youtube/play/?video_id={fallback_yt_id})"
            )
            return
        if fallback_yt_id and not addon_available:
            kodilog(
                f"Trailer: youtube addon unavailable title={title!r} media_type={media_type!r} tmdb_id={tmdb_id!r} fallback_yt_id={fallback_yt_id!r}"
            )
        kodilog(
            f"Trailer: unavailable title={title!r} media_type={media_type!r} tmdb_id={tmdb_id!r} yt_id={yt_id!r} youtube_url={youtube_url!r}"
        )
        if resolve_handle:
            setResolvedUrl(get_addon_handle(), False, ListItem(offscreen=True))
        notification(translation(90673))
        return

    kodilog(f"Trailer: resolved source_type={playback.get('source_type')!r}")
    list_item = ListItem(label=title or "", path=video_url)
    list_item.setPath(video_url)
    list_item.setProperty("IsPlayable", "true")
    if playback.get("source_type") == "dash":
        list_item.setMimeType("application/dash+xml")
        list_item.setContentLookup(False)
        list_item.setProperty("inputstream", "inputstream.adaptive")
    if resolve_handle:
        setResolvedUrl(get_addon_handle(), True, list_item)
        return
    from xbmc import Player

    Player().play(video_url, list_item)
