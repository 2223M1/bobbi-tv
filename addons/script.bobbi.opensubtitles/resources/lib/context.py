# Modified for bobbi portability and explicit credentials, 2026-10-19.
"""Read-only playback context; no snapshot grants permission to change playback."""
import math
import re
from urllib.parse import unquote, urlsplit


class ContextUnavailable(RuntimeError):
    pass


def _integer(value, minimum=0, maximum=99999):
    if type(value) is str and re.fullmatch(r"[0-9]{1,12}", value):
        value = int(value)
    return value if type(value) is int and minimum <= value <= maximum else None


def text(value, limit=256):
    """Display/search text only, not Kodi markup or a transport URL."""
    if not isinstance(value, str) or "://" in value:
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split())[:limit]


def _duration(properties):
    total = properties.get("totaltime") if isinstance(properties, dict) else None
    if not isinstance(total, dict):
        raise ContextUnavailable("DURATION_UNAVAILABLE")
    values = [_integer(total.get(key), maximum=maximum) for key, maximum in
              (("hours", 6), ("minutes", 59), ("seconds", 59), ("milliseconds", 999))]
    if None in values:
        raise ContextUnavailable("DURATION_UNAVAILABLE")
    hours, minutes, seconds, millis = values
    value = hours * 3600 + minutes * 60 + seconds + millis / 1000.0
    if not math.isfinite(value) or not 60 <= value <= 21600:
        raise ContextUnavailable("DURATION_UNAVAILABLE")
    return value


def _imdb(value):
    return value if isinstance(value, str) and re.fullmatch(r"tt[0-9]{5,12}", value) else None


def _release(path):
    if not isinstance(path, str) or len(path) > 16384:
        return ""
    try:
        parsed = urlsplit(path.split("|", 1)[0])
        if parsed.scheme.lower() in {"plugin", "stack"}:
            return ""
        return text(unquote(parsed.path.replace("\\", "/").rsplit("/", 1)[-1]), 256)
    except ValueError:
        return ""


def capture(rpc, visit):
    """Read Kodi metadata inside the visit bound to the original video and tracks."""
    if not visit.current():
        raise ContextUnavailable('PLAYBACK_CHANGED')
    players = rpc("Player.GetActivePlayers", {})
    video = [p for p in players if isinstance(p, dict) and p.get("type") == "video"
             and type(p.get("playerid")) is int] if isinstance(players, list) else []
    if len(video) != 1:
        raise ContextUnavailable("NO_ACTIVE_PLAYBACK")
    player_id = video[0]["playerid"]
    result = rpc("Player.GetItem", {"playerid": player_id, "properties": [
        "title", "originaltitle", "showtitle", "year", "season", "episode",
        "uniqueid", "imdbnumber", "file"]})
    properties = rpc("Player.GetProperties", {"playerid": player_id, "properties": ["totaltime"]})
    if not visit.current():
        raise ContextUnavailable('PLAYBACK_CHANGED')
    item = result.get("item") if isinstance(result, dict) else None
    if not isinstance(item, dict):
        raise ContextUnavailable("MEDIA_CONTEXT_UNAVAILABLE")
    extra = visit.metadata
    show = text(item.get("showtitle") or extra.get('showtitle'))
    series = item.get("type") == "episode" or bool(show)
    title = show if series else text(item.get("originaltitle") or item.get("title") or extra.get('title'))
    if not title:
        raise ContextUnavailable("MEDIA_CONTEXT_UNAVAILABLE")
    year = _integer(item.get("year"), 1888, 2100) or _integer(extra.get('year'), 1888, 2100)
    season, episode = _integer(item.get("season"), 0, 999), _integer(item.get("episode"), 1, 99999)
    if season is None:
        season = _integer(extra.get('season'), 0, 999)
    episode = episode or _integer(extra.get('episode'), 1, 99999)
    if (series and (season is None or episode is None)) or (not series and year is None):
        raise ContextUnavailable("MEDIA_CONTEXT_UNAVAILABLE")
    ids = item.get("uniqueid") if isinstance(item.get("uniqueid"), dict) else {}
    if series:
        # Generic episode IDs do not identify the series.
        tmdb = _integer(ids.get("tmdb.tv") or ids.get("tvshow.tmdb"), 1, 999999999)
        imdb = _imdb(ids.get("imdb.tv") or ids.get("tvshow.imdb"))
    else:
        tmdb = _integer(ids.get("tmdb"), 1, 999999999)
        imdb = _imdb(ids.get("imdb")) or _imdb(item.get("imdbnumber"))
    tmdb = tmdb or _integer(extra.get('tmdb'), 1, 999999999)
    imdb = imdb or _imdb(extra.get('imdb'))
    return dict(mode="tv" if series else "movie", title=title, showtitle=show,
                   year=year, season=season if series else None, episode=episode if series else None,
                   tmdb=tmdb, imdb=imdb, release=text(extra.get('release')) or _release(item.get("file")),
                   duration=_duration(properties))
