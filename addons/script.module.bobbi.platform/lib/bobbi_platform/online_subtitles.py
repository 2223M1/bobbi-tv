"""One online fallback policy for startup, the cinema picker and Kodi's dialog."""
import re
import time

from bobbi_core.subtitle_candidates import LookupStopped, public_failure_reason


_FALLBACK = frozenset({
    'NO_MATCHED_CHINESE_TEXT', 'MATCHED_SUBTITLE_UNAVAILABLE', 'ASSRT_TOKEN_NOT_CONFIGURED',
    'ASSRT_RATE_LIMIT', 'ASSRT_HTTP_429', 'ASSRT_HTTP_403',
    'ASSRT_HTTP_509', 'ASSRT_HTTP_500', 'ASSRT_HTTP_502', 'ASSRT_HTTP_503', 'ASSRT_HTTP_504',
    'ASSRT_API_30002',
})
_PUBLIC_FALLBACK = frozenset({
    'NO_MATCHED_CHINESE_TEXT', 'MATCHED_SUBTITLE_UNAVAILABLE', 'TMDB_RATE_LIMIT', 'TMDB_ID_UNAVAILABLE',
    'OPENSUBTITLES_RATE_LIMIT', 'OPENSUBTITLES_UNAVAILABLE',
    'SUBTITLEDB_RATE_LIMIT', 'SUBTITLEDB_UNAVAILABLE',
})


def _settings():
    try:
        import xbmcaddon
        return xbmcaddon.Addon('plugin.video.bobbi')
    except (ImportError, AttributeError, RuntimeError, OSError, ValueError, TypeError):
        return None


def _enabled(settings, automatic, provider='opensubtitles'):
    try:
        return (settings.getSettingBool('stremio_opensubtitles_enabled') is True
                and (provider != 'subtitledb' or settings.getSettingBool('subtitledb_enabled') is True)
                and (not automatic or settings.getSettingBool('subtitle_automation') is True))
    except (AttributeError, KeyError, RuntimeError, OSError, ValueError, TypeError):
        return False


def find_chinese(provider, context, deadline, cancelled, *, root, automatic=False,
                 clock=time.monotonic, imdb_hint=None, public_aliases=()):
    """Keep the public TMDb-only service behind both the online and provider switches."""
    try:
        result = provider.candidates(context, deadline, cancelled, **({'root': root} if root is not None else {}))
        if result or root is None:
            return result
        raise LookupStopped('NO_MATCHED_CHINESE_TEXT')
    except LookupStopped as first:
        if str(first) not in _FALLBACK or root is None:
            raise
        imdb = context.get('imdb')
        if imdb in (None, ''):
            imdb = imdb_hint
        if imdb is not None and (not isinstance(imdb, str) or not re.fullmatch(r'tt[0-9]{5,12}', imdb)
                                 or (imdb_hint and imdb != imdb_hint)):
            raise
        if cancelled() or clock() >= deadline:
            raise LookupStopped('CANCELLED_OR_DEADLINE') from first
        settings = _settings()
        if not _enabled(settings, automatic):
            raise

        from bobbi_core.public_subtitles import fetch

        current = getattr(provider, 'current', lambda: True)

        # The caller already publishes bounded traversal counters. Only
        # constant status names belong there, never IDs or HTTP arguments.
        stats = getattr(provider, 'traversal', None)
        if not isinstance(stats, dict):
            stats = {}
        # A trusted cached or supplied IMDb ID keeps the existing fast path.
        # Otherwise use TMDb directly before spending a request converting IDs.
        number = context.get('tmdb')
        sources = ['opensubtitles']
        if type(number) is int and 0 < number < 10**9 and _enabled(settings, automatic, 'subtitledb'):
            sources.insert(0 if not imdb else 1, 'subtitledb')
        failure = first
        for name in sources:

            def stopped(source=name):
                return cancelled() or current() is not True or not _enabled(settings, automatic, source)

            stats[name + '_after'] = public_failure_reason(failure)
            try:
                result = fetch(dict(context, imdb=imdb), deadline, stopped, root=root, clock=clock,
                               aliases=public_aliases, limits=getattr(provider, 'retry_limits', None), provider=name)
                stats[name + '_result'] = 'candidate'
                return result
            except LookupStopped as last:
                stats[name + '_result'] = public_failure_reason(last)
                if str(last) not in _PUBLIC_FALLBACK:
                    raise
                # A service without a match cannot erase an earlier outage.
                if str(last) != 'NO_MATCHED_CHINESE_TEXT' or str(failure) == 'ASSRT_TOKEN_NOT_CONFIGURED':
                    failure = last
        raise failure
