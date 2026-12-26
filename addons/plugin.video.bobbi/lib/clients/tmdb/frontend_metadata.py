"""Cache-only UI projection and bounded background TMDb enrichment."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
import json
import time
from types import MappingProxyType
from urllib.parse import urlencode, urlsplit, parse_qsl
from bobbi_platform.artwork import image_batch

from lib.cinema.frontend_contract import chinese, clean_title, image_url, integer, season_name, text, translations

PREFIX = 'bobbi_frontend_v1:'
WAKE = 'Bobbi.Metadata.WakeUntil'
_pending = {}
_pending_queue = None
_page = ContextVar('bobbi_catalog_display', default=None)


@contextmanager
def catalog_page(works):
    """Prefetch display-only fields. Never reuse them across listings or for playback."""
    from lib.db.cached import cache
    keys = []
    for kind, identifier in works:
        if not identifier or kind not in ('tv', 'movie'):
            continue
        keys.extend((f'{PREFIX}{kind}:{identifier}', f'am6b_anime_titles_v1|{kind}|{identifier}'))
        if kind == 'tv':
            keys.append(f'am6b_season_card_v1:{identifier}')
        if len(keys) >= 300:
            break
    try:
        values = cache.db.display_values(keys) if keys else {}
    except Exception:
        values = {}  # Optional cache failure falls back to per-value lookup.
    token = _page.set(values)
    try:
        yield
    finally:
        _page.reset(token)


def display_value(key):
    page = _page.get()
    if page is not None and key in page:
        return page[key]
    from lib.db.cached import cache
    return cache.get(key)


def _record(key):
    try:
        value = display_value(PREFIX + key)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _request(key, urgent):
    global _pending_queue
    if not _pending or _pending_queue is None:
        from lib.clients.tmdb.metadata_queue import MetadataQueue
        try:
            _pending_queue = MetadataQueue('frontend-metadata')
        except (ImportError, OSError, RuntimeError, ValueError):
            return  # Optional metadata must never prevent a usable card.
    _pending[key] = _pending.get(key, False) or urgent


def _cached(key, urgent=False):
    record = _record(key)
    if record.get('refresh_after', 0) <= time.time():
        _request(key, urgent)
    return record.get('data') or {}


@dataclass(frozen=True)
class EpisodeProjection:
    """One directory's public display data, explicitly shared with its workers."""
    identifier: int
    season: int
    details: dict
    verified: dict
    title_pair: dict
    season_data: dict
    episodes: object
    pending: tuple


def episode_projection(identifier, season):
    """Read the shared work/season once, not once per episode card.

    This value belongs only to the current render. It is never persisted or
    reused by another directory, and contains no viewing/account/playback state.
    Copies separate the worker inputs from a cache producer's mutable objects.
    """
    try:
        return _episode_projection(identifier, season)
    except (TypeError, ValueError, AttributeError, RecursionError):
        # Optional presentation data must not move a malformed cache failure
        # outside the existing per-card isolation and drop the entire page.
        return None


def _episode_projection(identifier, season):
    identifier, season = integer(identifier), integer(season)
    if not identifier or season is None:
        return None
    keys = ('tv:{}'.format(identifier), 'tv:{}:season:{}'.format(identifier, season))
    details, season_data = (deepcopy(_cached(key)) for key in keys)
    verified = translations(details, 'tv') if details else {}
    pair = {}
    if not verified.get('zh') or not verified.get('en'):
        from lib.db.cached import cache
        value = cache.get('am6b_anime_titles_v1|tv|{}'.format(identifier))
        if isinstance(value, dict):
            pair = deepcopy(value)
    episodes = {}
    for row in season_data.get('episodes', []):
        if not isinstance(row, dict):
            continue
        # Preserve the first matching row, as the previous linear lookup did.
        # An unhashable provider number could never equal an integer episode.
        try:
            episodes.setdefault(row.get('episode_number'), row)
        except TypeError:
            continue
    return EpisodeProjection(identifier, season, details, verified, pair,
        season_data, MappingProxyType(episodes), tuple(key for key in keys if key in _pending))


def source_window(info):
    from lib.cinema.source_presentation import window_fields
    ids = info.get('ids') or {}
    if isinstance(ids, str):
        try:
            ids = json.loads(ids)
        except ValueError:
            ids = {}
    ids = ids if isinstance(ids, dict) else {}
    identifier = integer(ids.get('tmdb_id') or info.get('tmdb_id'))
    mode = info.get('mode') or info.get('media_type')
    kind = 'movie' if mode in ('movies', 'movie') else 'tv' if mode in ('tv', 'tvshow', 'episode', 'anime') else ''
    details, season_details = {}, {}
    if identifier and kind:
        details = _cached('{}:{}'.format(kind, identifier), urgent=True)
        tv = info.get('tv_data') if isinstance(info.get('tv_data'), dict) else {}
        season = integer(tv.get('season'))
        if kind == 'tv' and season is not None:
            season_details = _cached('tv:{}:season:{}'.format(identifier, season), urgent=True)
    return window_fields(info, details, season_details)


@image_batch()
def apply(item, identifier, mode, data=None, titles=None, projection=None, *, wall=False):
    """Set display metadata only; caller owns route/payload/search identity."""
    data, titles = data or {}, titles or {}
    identifier = integer(identifier)
    if mode not in ('movie', 'movies', 'tv', 'tvshow', 'season', 'episode'):
        return
    kind = 'movie' if mode in ('movie', 'movies') else 'tv'
    if identifier:
        from urllib.parse import urlencode
        item.setProperty('Bobbi.Relationships', 'plugin://plugin.video.bobbi/?' + urlencode(
            dict(action='bobbi_relationships', id=identifier, kind=kind)))
    season = integer(data.get('season', data.get('season_number')))
    view = (projection if isinstance(projection, EpisodeProjection)
            and mode == 'episode' and projection.identifier == identifier
            and projection.season == season else None)
    urgent = bool(data.get('continue_watching') or data.get('ready'))
    if view is not None and urgent:
        for key in view.pending:
            _request(key, True)
    details = view.details if view is not None else (
        _cached('{}:{}'.format(kind, identifier), urgent=urgent) if identifier else {})
    verified = view.verified if view is not None else (translations(details, kind) if details else {})
    zh = verified.get('zh') or chinese(clean_title(titles.get('zh')))
    en = verified.get('en') or clean_title(titles.get('en'))
    if identifier and (not zh or not en):
        pair = view.title_pair if view is not None else display_value('am6b_anime_titles_v1|{}|{}'.format(kind, identifier))
        if isinstance(pair, dict):
            zh = zh or chinese(clean_title(pair.get('zh')))
            en = en or clean_title(pair.get('en'))
    original = text(details.get('original_title') or details.get('original_name')
                    or data.get('original_title') or data.get('original_name'))
    work = zh or clean_title(data.get('show_title') or data.get('title') or data.get('name')) or en or original
    tag = item.getVideoInfoTag()
    dbtype = 'movie' if kind == 'movie' else mode if mode in ('season', 'episode') else 'tvshow'
    tag.setMediaType(dbtype)
    if dbtype in ('movie', 'tvshow'):
        from lib.clients.tmdb.trailers import card_trailer_url
        trailer = card_trailer_url(data, details, kind)
        if trailer:
            tag.setTrailer(trailer)
    for language, value in (('zh', zh), ('en', en)):
        item.setProperty('Bobbi.Title.' + language, value)
        item.setProperty('AM6B.Title.' + language, value)
    if original:
        tag.setOriginalTitle(original)
        item.setProperty('AM6B.Title.original', original)
    if en:
        item.setLabel2(en)
    if kind == 'tv':
        tag.setTvShowTitle(work)
    episode = integer(data.get('episode', data.get('episode_number')))
    season_data, ep_data = {}, {}
    if kind == 'tv' and season is not None:
        tag.setSeason(season)
        if identifier and dbtype in ('episode', 'season'):
            season_data = view.season_data if view is not None else _cached('tv:{}:season:{}'.format(identifier, season), urgent=urgent)
        if episode is not None:
            tag.setEpisode(episode)
            ep_data = (view.episodes.get(episode, {}) if view is not None else
                next((e for e in season_data.get('episodes', []) if e.get('episode_number') == episode), {}))
        name = season_name(season_data.get('name') or data.get('season_name'))
        item.setProperty('Bobbi.SeasonName', name)
    if dbtype == 'episode':
        title = text(ep_data.get('name') or data.get('episode_title') or data.get('name'))
        tag.setTitle(title)
        item.setLabel(work or title)
    elif dbtype == 'season':
        tag.setTitle(text(season_data.get('name') or data.get('name')) or work)
    else:
        tag.setTitle(work)
        item.setLabel(work)
    poster = text(season_data.get('poster_path') or details.get('poster_path') or data.get('poster_path') or data.get('poster'))
    fanart = text(details.get('backdrop_path') or data.get('backdrop_path') or data.get('fanart'))
    if wall:
        from bobbi_core.artwork import poster_art
        art = poster_art(poster, fanart)
        if identifier:
            tag.setUniqueIDs({'tmdb': str(identifier)}, 'tmdb')
        date = text(data.get('release_date' if kind == 'movie' else 'first_air_date'))
        if date and len(date) == 10 and date[:4].isdigit():
            if kind == 'movie':
                tag.setPremiered(date)
            else:
                tag.setFirstAired(date)
    else:
        poster, fanart = image_url(poster, 'w342'), image_url(fanart, 'w1280')
        art = {k: v for k, v in dict(poster=poster, fanart=fanart).items() if v}
        if dbtype == 'episode' or data.get('continue_watching'):
            still = image_url(ep_data.get('still_path') or data.get('still_path'), 'w780')
            if still or fanart:
                art.update(landscape=still or fanart, thumb=still or fanart)
        elif poster:
            art['thumb'] = poster
    if art:
        item.setArt(art)
    overview = text(ep_data.get('overview') or details.get('overview') or data.get('overview'))
    if overview:
        tag.setPlot(overview)
    release = text(details.get('release_date') or details.get('first_air_date')
                   or data.get('release_date') or data.get('first_air_date'))
    year = integer(release[:4]) if release else integer(data.get('year'))
    if year:
        tag.setYear(year)
    genres = [g.get('name') for g in details.get('genres', []) if isinstance(g, dict) and g.get('name')]
    if genres:
        tag.setGenres(genres)
    # Kodi's default rating is displayed as the rating of the selected item.
    # A missing episode score must never be filled with the series average.
    rated = ep_data if dbtype == 'episode' else season_data if dbtype == 'season' else details
    if dbtype == 'episode' and data.get('episode_vote_average') is not None:
        rated = {'vote_average': data['episode_vote_average'], 'vote_count': data.get('episode_vote_count')}
    score, votes = rated.get('vote_average'), rated.get('vote_count')
    if (type(score) in (int, float) and 0 < score <= 10
            and (votes is None or type(votes) is int and 0 < votes <= 2147483647)):
        tag.setRating(float(score), votes=votes or 0)


def _valid_key(key):
    import re
    return isinstance(key, str) and bool(re.fullmatch(r'(?:movie:[1-9]\d{0,8}|tv:[1-9]\d{0,8}(?::season:\d{1,3})?)', key))


def _queue(queue, add=(), take=False, urgent=()):
    with queue.lock('queue') as locked:
        if not locked:
            return None
        value = queue.read(32767)
        value = value if isinstance(value, list) else []
        pending = list(dict.fromkeys(k for k in list(urgent) + value + list(add) if _valid_key(k)))[:160]
        selected = pending.pop(0) if take and pending else None
        if (add or selected) and pending != value and not queue.replace(pending):
            return None
        return {'selected': selected, 'pending': pending}


def _wake():
    import xbmc
    import xbmcgui
    window = xbmcgui.Window(10000)
    try:
        if float(window.getProperty(WAKE) or 0) > time.monotonic():
            return
    except ValueError:
        pass
    window.setProperty(WAKE, str(time.monotonic() + 45))
    xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_refresh_metadata)')


def flush():
    """One short queue transaction after a directory, no foreground HTTP."""
    if not _pending:
        return
    queue = _pending_queue
    try:
        if queue is not None and queue.binding.is_current():
            result = _queue(queue, list(_pending), urgent=[k for k, urgent in _pending.items() if urgent])
            if result is not None and queue.binding.is_current():
                _pending.clear()
                _wake()
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    finally:
        if queue is None or not queue.binding.is_current():
            _pending.clear()


def _fetch(key):
    from lib.api.tmdbv3api.tmdb import TMDb

    class Client(TMDb):
        _session = None
        REQUEST_TIMEOUT = (2, 4)
        MAX_GET_ATTEMPTS = 1

    parts = key.split(':')
    path = '/' + '/'.join(parts)
    # The stateless metadata transport owns/closes each HTTP connection in
    # fetch(). A TMDb subclass does not own a requests.Session to close here.
    params = {'language':'zh-CN', 'append_to_response':'translations'}
    if len(parts) == 2 and parts[0] in ('movie','tv'):
        params.update(append_to_response='translations,videos', include_video_language='zh,en,null')
    result = Client(obj_cached=False)._request_obj(path, params=urlencode(params), call_cached=False, add_lang=False)
    result = result.to_dict() if hasattr(result, 'to_dict') else result
    if not isinstance(result, dict) or (len(parts) == 2 and result.get('id') != int(parts[1])) or (len(parts) == 4 and result.get('season_number') != int(parts[3])):
        raise ValueError('METADATA_IDENTITY')
    return result


def _refresh_catalog(start, current, selected_key, updated_keys, selected_season_key=''):
    """A completed public description may refresh only its still-visible directory."""
    if not start or start != current or not selected_key:
        return False
    season_updated = (selected_key.startswith('tv:')
        and selected_season_key.startswith(selected_key + ':season:')
        and _valid_key(selected_season_key) and selected_season_key in updated_keys)
    if selected_key not in updated_keys and not season_updated:
        return False
    try:
        url = urlsplit(current)
        params = dict(parse_qsl(url.query, max_num_fields=20))
        return (url.scheme == 'plugin' and url.netloc == 'plugin.video.bobbi'
                and params.get('action') == 'personal_catalog')
    except ValueError:
        return False


def hydrate(_params=None):
    import xbmc
    import xbmcgui
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    from lib.db.cached import cache, cache_profile
    from lib.utils.tmdb_init import ensure_tmdb_init
    from lib.utils.kodi.logging import kodilog
    acquired = False
    completed = False
    updated = False
    updated_keys = set()
    label = getattr(xbmc, 'getInfoLabel', lambda _: '')
    catalog_path = label('Container.FolderPath')
    try:
        queue = MetadataQueue('frontend-metadata')
        with queue.lock('worker') as acquired, cache_profile(queue.binding):
            if not acquired:
                return False
            ensure_tmdb_init()
            deadline = time.monotonic() + 24
            for _ in range(20):
                if (time.monotonic() + 6 > deadline or not queue.binding.is_current()
                        or xbmc.Player().isPlayingVideo()):
                    break
                row = _queue(queue, take=True)
                if not row or not row['selected']:
                    break
                key = row['selected']
                previous = _record(key)
                if previous.get('refresh_after', 0) > time.time():
                    continue
                try:
                    data = _fetch(key)
                    delay = 86400
                    if data != previous.get('data'):
                        updated = True
                        updated_keys.add(key)
                except Exception as error:
                    data, delay = previous.get('data'), 300
                    kodilog('Bobbi metadata deferred {} {}'.format(key, type(error).__name__), xbmc.LOGWARNING)
                if not queue.binding.is_current():
                    return False
                cache.set(PREFIX + key, dict(data=data, refresh_after=time.time() + delay), timedelta(days=7))
            completed = True
    finally:
        if acquired and queue.binding.is_current():
            window = xbmcgui.Window(10000)
            window.setProperty(WAKE, str(time.monotonic() + (0 if completed else 300)))
            remaining = _queue(queue) if completed else None
            if remaining and remaining['pending'] and not xbmc.Player().isPlayingVideo():
                _wake()
            if updated and not xbmc.Player().isPlayingVideo():
                home_ready = ((not remaining or not remaining['pending'])
                              and xbmc.getCondVisibility('Window.IsActive(home)'))
                catalog_ready = _refresh_catalog(
                    catalog_path, label('Container.FolderPath'),
                    label('ListItem.Property(Bobbi.Metadata.Key)'), updated_keys,
                    label('ListItem.Property(Bobbi.Metadata.SeasonKey)'))
                if (home_ready or catalog_ready) and queue.binding.is_current():
                    # Kodi reidentifies the CURRENT stable path. No SetFocus or
                    # window navigation can restore a previously selected card.
                    xbmc.executebuiltin('Container.Refresh')
    return updated
