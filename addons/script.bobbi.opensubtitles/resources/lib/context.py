# Modified for bobbi portability and explicit credentials, 2026-10-19.
"""Read-only playback context; no snapshot grants permission to change playback."""
import math
from pathlib import Path
import re
import struct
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


def keyword(value):
    """Never forward a locator, signed query or opaque token as a search title."""
    if (isinstance(value, str) and value.isprintable() and 2 <= len(value.strip()) <= 128
            and not re.search(r'(?i)[/\\?&=|#]|https?:|magnet:|token\b|password|api[_-]?key|[a-f0-9]{24}', value)):
        return value.strip()
    return ''


def _local_hash(path):
    """OpenSubtitles movie hash. Read only the two 64 KiB ends of a playing local file."""
    try:
        source = Path(path)
        if (not source.is_absolute() or path.startswith(('//', '\\\\')) or not source.suffix
                or any(p.is_symlink() for p in (source, *source.parents)) or not source.is_file()):
            return None
        size = source.stat().st_size
        if size < 131072:
            return None
        with source.open('rb') as stream:
            head = stream.read(65536)
            stream.seek(size - 65536)
            tail = stream.read(65536)
        if len(head) == len(tail) == 65536:
            return f'{(size + sum(struct.unpack("<16384Q", head + tail))) & 0xffffffffffffffff:016x}'
    except (OSError, ValueError):
        pass


def search_query(context, query):
    if context['mode'] == 'tv':
        suffix = r'S0*{}E0*{}'.format(context['season'], context['episode'])
    else:
        suffix = str(context.get('year') or '')
    if suffix:
        query = re.sub(r'(?i)[\s._-]+(?:{0}|\({0}\))$'.format(suffix), '', query)
    if not keyword(query):
        raise ContextUnavailable('CONTEXT_INVALID')
    if context['mode'] == 'movie' and not context.get('year'):
        match = re.fullmatch(r'(.+?)[ ._-]+\(?((?:19|20)\d{2})\)?', query)
        if match and keyword(match[1]):
            context['_query_year'] = int(match[2])
            query = match[1]
        else:
            context.pop('_query_year', None)
    context['_manual_query'] = keyword(query)


def capture(rpc, visit, *, hash_local=False):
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
    path = item.get("file")
    visit_path = getattr(visit, 'path', None)
    local_path = (visit_path if isinstance(path, str) and path.startswith('plugin://plugin.video.bobbi.library/')
                  and isinstance(visit_path, str) and visit_path and '://' not in visit_path and '|' not in visit_path
                  else path)
    release = text(extra.get('release')) or _release(local_path)
    show = keyword(item.get("showtitle")) or keyword(extra.get('showtitle'))
    series = item.get("type") == "episode" or bool(show)
    title = show or keyword(item.get("originaltitle")) or keyword(item.get("title")) or keyword(extra.get('title'))
    # Only a local filename can supply a missing title. A remote path may be a credential.
    local = isinstance(local_path, str) and local_path and '://' not in local_path and '|' not in local_path
    year = _integer(item.get("year"), 1888, 2100) or _integer(extra.get('year'), 1888, 2100)
    season, episode = _integer(item.get("season"), 0, 999), _integer(item.get("episode"), 1, 99999)
    if season is None:
        season = _integer(extra.get('season'), 0, 999)
    episode = episode or _integer(extra.get('episode'), 1, 99999)
    if local and (not title or title == release or title == Path(release).stem or (not series and not year)):
        from bobbi_core.filename_semantics import parse_filename
        parts = parse_filename(release)
        pairs = parts.episode_pairs()
        if len(pairs) == 1 and not series and not year:
            series = True
            season, episode = next(iter(pairs))
        if not title or title in (release, Path(release).stem):
            stem = Path(release).stem
            if series and parts.strong:
                stem = stem[:parts.strong[0].start()]
            stem = re.split(r'(?i)[ ._-]+(?:2160p|1080p|720p|4k|bluray|web[ ._-]?dl|x26[45])\b', stem)[0]
            match = re.search(r'[ ._-]+\(?((?:19|20)\d{2})\)?$', stem)
            if match:
                year = year or int(match[1])
                stem = stem[:match.start()]
            title = keyword(re.sub(r'[._]+', ' ', stem).strip(' -'))
            if series:
                show = title
    if series and (season is None or episode is None):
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
    moviehash = None
    if not (tmdb or imdb) and local and hash_local and local_path == visit_path:
        moviehash = _local_hash(local_path)
        if not visit.current():
            raise ContextUnavailable('PLAYBACK_CHANGED')
    return dict(mode="tv" if series else "movie", title=title, showtitle=show,
                year=year, season=season if series else None, episode=episode if series else None,
                tmdb=tmdb, imdb=imdb, release=release, moviehash=moviehash, duration=_duration(properties))
