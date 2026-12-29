"""Find an inspected Chinese subtitle in the current Kodi profile."""
from copy import deepcopy
import re
import time


def playback_context(data, duration):
    ids = data.get('ids') or {}
    tv = data.get('tv_data') or {}
    release = str(data.get('source_title') or data.get('release_title') or '')[:1024]
    title = str(data.get('showtitle') or data.get('title') or '')[:256]
    mode = 'series' if data.get('mode') in ('tv', 'series', 'episode', 'anime') else 'movie'
    year = data.get('year')
    if isinstance(year, str) and re.fullmatch(r'[0-9]{4}', year):
        year = int(year)
    if type(year) is not int or not 1888 <= year <= 2100:
        from bobbi_core.movie_identity import declared_years
        years = declared_years(release, [title])
        year = next(iter(years)) if len(years) == 1 else None
    def number(value):
        return int(value) if isinstance(value, (int, str)) and str(value).isdigit() else None
    result = dict(title=title, mode=mode, year=year, release=release, duration=duration,
                imdb=ids.get('imdb_id'), tmdb=number(ids.get('tmdb_id')),
                season=number(tv.get('season')) if mode == 'series' else None,
                episode=number(tv.get('episode')) if mode == 'series' else None)
    if isinstance(data.get('_share'), dict):
        result['_share'] = deepcopy(data['_share'])
    return result


def discover_candidate(context, deadline, cancelled, provider, share_provider=None,
                       torrent_receipt=None, clock=time.monotonic, *, root=None):
    """Discovery is read-only with respect to Kodi playback."""
    context = dict(context)
    context.pop('_movie_years', None)
    context.pop('_subtitle_single_season', None)
    context.pop('_subtitle_titles', None)
    imdb_hint = None
    try:
        if context.get('mode') == 'series':
            from lib.clients.tmdb.subtitle_scope import cached_identity
            evidence = cached_identity(context.get('tmdb'))
            if evidence is not None:
                context.update(_subtitle_titles=evidence['titles'], _subtitle_single_season=evidence['scope'])
                imdb_hint = evidence.get('imdb_id')
        if context.get('mode') == 'movie':
            from lib.clients.tmdb.movie_years import cached_movie_identity
            from bobbi_core.subtitle_candidates import titles_from_catalog
            catalog = cached_movie_identity(context.get('tmdb'))
            if catalog is not None:
                evidence = catalog['evidence']
                context.update(year=evidence.primary_year, _movie_years=evidence,
                               _subtitle_titles=titles_from_catalog('movie', catalog))
                imdb_hint = catalog.get('imdb_id')
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        pass  # Optional local cache never fetches TMDb or holds up playback.
    candidate = None
    if context.get('_share') and share_provider is not None:
        try:
            candidate = share_provider(context['_share'], context, deadline, cancelled)
        except (ValueError, OSError, RuntimeError):
            if cancelled() or clock() >= deadline:
                raise
    if candidate is None and context.get('_torrent') and torrent_receipt is not None:
        started = clock()
        try:
            from bobbi_core.torrent_subtitles import fetch_candidate
            from bobbi_torrent.backend import subtitle_connection
            base, auth = subtitle_connection()
            candidate = fetch_candidate(None, base, auth, context['_torrent'], torrent_receipt,
                context, deadline, cancelled, root=root, for_playback=True)
        except (ImportError, OSError, ValueError, RuntimeError) as error:
            try:
                elapsed_ms = int((clock() - started) * 1000)
                from bobbi_core.subtitle_candidates import public_failure_reason
                reason = public_failure_reason(error)
                if not re.fullmatch(r'[A-Za-z0-9_]{1,80}', reason):
                    reason = 'INVALID_CANDIDATE'
                if hasattr(provider, 'note'):
                    provider.note('inspect', reason)
                import xbmc
                xbmc.log('[AM6B subtitle-torrent] reason={} elapsed_ms={}'.format(reason, elapsed_ms), xbmc.LOGINFO)
            except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError):
                pass
    if candidate is None:
        try:
            from bobbi_platform.online_subtitles import find_chinese
            candidate = find_chinese(provider, context, deadline, cancelled, root=root, automatic=True,
                                     clock=clock, imdb_hint=imdb_hint)
        finally:
            # A bounded observation of the query.
            # Hashes/counts only: no titles, response bodies, URLs or credentials.
            try:
                import json
                import xbmc
                for observation in getattr(provider, 'search_observations', ())[-9:]:
                    xbmc.log('[AM6B subtitle-query] ' + json.dumps(observation, sort_keys=True), xbmc.LOGINFO)
                traversal = getattr(provider, 'traversal', {})
                if traversal:
                    xbmc.log('[AM6B subtitle-traversal] ' + json.dumps(traversal, sort_keys=True), xbmc.LOGINFO)
            except (ImportError, AttributeError, TypeError, ValueError):
                pass
    return candidate


def kodi_candidate(record, provider, root, cancelled):
    """Convert an inspected immutable publication into one real ListItem path."""
    from pathlib import Path
    from bobbi_core.manual_subtitle import matches
    if not isinstance(record, dict) or cancelled() or not provider.candidate_current(record):
        return None
    descriptor = record.get('file')
    if not isinstance(descriptor, dict) or not isinstance(descriptor.get('path'), str):
        return None
    path = Path(descriptor['path'])
    if root is None or path.parent != Path(root) or not matches(str(path), descriptor):
        return None
    if cancelled() or not provider.candidate_current(record):
        return None
    return dict(file=str(path), bytes=descriptor['bytes'], sha256=descriptor['sha256'],
                account_scope=record.get('account_scope'))
