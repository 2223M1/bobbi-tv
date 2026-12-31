"""OpenSubtitles v3 and The Subtitle DB. Only public IDs and episode coordinates go on the wire."""
import json
from pathlib import Path
import re
import time

from .subtitle_candidates import (
    LookupStopped, TEXT_EXTENSIONS, identity, inspect_text, publish, rank,
)
from .subtitle_language import CHINESE_CODES

MAX_BYTES = 2 * 1024 * 1024
LANGUAGES = CHINESE_CODES | {'ze'}


def _ranked(rows, context, guard, aliases, provider):
    from .subtitle_io_worker import PUBLIC_SUBTITLES

    choices, seen = [], set()
    languages = ('zh', 'ze', 'zt') if provider == 'subtitledb' else LANGUAGES
    for index, row in enumerate(rows):
        if index % 32 == 0:
            guard()
        if not isinstance(row, dict):
            continue
        url, name, release = (row.get(field) for field in ('url', 'subtitleFileName', 'movieReleaseName'))
        language = str(row.get('lang') or '').lower()
        if (language not in languages or not isinstance(url, str)
                or any(row.get(field) for field in ('foreign_parts_only', 'forced', 'machine_translated', 'ai_translated'))
                or not PUBLIC_SUBTITLES[provider + '_file'].fullmatch(url) or url in seen
                or not all(isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable()
                           and not re.search(r'[/\\?=|]', value) for value in (name, release))
                or Path(name).suffix.lower() not in TEXT_EXTENSIONS):
            continue
        # The ID query identifies the work. Conflicting edition, year or
        # episode declarations in the actual release still veto the file.
        if any(field in row and (type(row[field]) is not int or row[field] != (context.get(field) or 0))
               for field in ('season', 'episode')):
            continue
        desc = {'ze': '中文双语', 'zt': '繁体中文'}.get(language, '中文')
        source = dict(videoname=release, filename=name, lang={'desc': desc})
        score = rank(source, context, allow_incomplete=True)
        # Manual jobs receive names only, never the resident cache's typed
        # evidence. Match them locally without widening the ASSRT query plan.
        for alias in aliases:
            if score is not None:
                break
            score = rank(source, dict(context, title=alias), allow_incomplete=True)
        if score is not None:
            # Prefer a smaller transfer only among otherwise equal releases.
            size = row['bytes'] if provider == 'subtitledb' else 0
            choices.append(((language != 'zt', *score, -size), source, url))
            seen.add(url)
    return sorted(choices, key=lambda choice: choice[0], reverse=True)[:3]


def _external_id(context, read):
    """Resolve only a public movie or parent series ID. Never issue a title search."""
    from .project_metadata import tmdb_key
    number = context.get('tmdb')
    if type(number) is not int or not 0 < number < 10**9:
        return None
    key = tmdb_key()
    if not key:
        return None
    kind = 'tv' if context['mode'] == 'series' else 'movie'
    url = f'https://api.themoviedb.org/3/{kind}/{number}/external_ids?api_key={key}'
    try:
        row = json.loads(read(url, 'tmdb_external_ids', 65536))
    except (ValueError, RecursionError):
        return None
    if isinstance(row, dict) and type(row.get('id')) is int and row['id'] == number:
        return row.get('imdb_id')


def _subtitledb(context, read):
    """The API scopes the series by path. Each release must still name this episode."""
    number = context.get('tmdb')
    if type(number) is not int or not 0 < number < 10**9:
        raise LookupStopped('NO_MATCHED_CHINESE_TEXT')
    kind = 'tv' if context['mode'] == 'series' else 'movie'
    path = f'{kind}/{number}'
    if kind == 'tv':
        path += '/season/{season}/episode/{episode}'.format(**context)
    url = 'https://api.thesubtitledb.org/v1/by-tmdb/' + path + '?lang=zh,ze,zt'
    result = json.loads(read(url, 'subtitledb_index', 256 * 1024))
    title, group = (result.get('title'), result.get('subtitles')) if isinstance(result, dict) else (None, None)
    rows = group.get('items') if isinstance(group, dict) else None
    if (not isinstance(title, dict) or type(title.get('tmdb_id')) is not int or title['tmdb_id'] != number
            or title.get('media_type') != kind or not isinstance(rows, list) or len(rows) > 256
            or (context.get('imdb') and title.get('imdb') and title['imdb'] != context['imdb'])):
        raise ValueError('INVALID_RESPONSE')
    if kind == 'movie':
        from .movie_years import accepted_years
        if (type(title.get('year')) is not int or not 1888 <= title['year'] <= 2100
                or (context.get('year') is not None and title['year'] not in
                    accepted_years(context.get('_movie_years'), number, context['year']))):
            raise LookupStopped('NO_MATCHED_CHINESE_TEXT')
    choices = []
    for row in rows:
        if (not isinstance(row, dict) or row.get('ai') or row.get('ai_transcribed')
                or type(row.get('bytes')) is not int or not 0 < row['bytes'] <= MAX_BYTES
                or not isinstance(row.get('release_name'), str) or not isinstance(row.get('format'), str)):
            continue
        release, ext = row['release_name'], '.' + row['format'].lower()
        if ext in TEXT_EXTENSIONS:
            choices.append(dict(row, url=row.get('download_url'), movieReleaseName=release,
                                subtitleFileName=release + ext, lang=row.get('language')))
    return choices


def _opensubtitles(context, read, limits):
    imdb = context.get('imdb')
    if imdb is None:
        if limits and limits('opensubtitles'):
            raise LookupStopped('OPENSUBTITLES_RATE_LIMIT')
        imdb = _external_id(context, read)
    if not isinstance(imdb, str) or not re.fullmatch(r'tt[0-9]{5,12}', imdb):
        raise LookupStopped('NO_MATCHED_CHINESE_TEXT')
    path = ('series/{}:{}:{}'.format(imdb, context['season'], context['episode'])
            if context['mode'] == 'series' else 'movie/' + imdb)
    raw = read('https://opensubtitles-v3.strem.io/subtitles/' + path + '.json', 'opensubtitles_index')
    response = json.loads(raw)
    rows = response.get('subtitles') if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ValueError('INVALID_RESPONSE')
    return rows


def fetch(context, deadline, cancelled, *, root, clock=time.monotonic, aliases=(), limits=None,
          provider='opensubtitles'):
    """Inspect up to three text bodies under one budget. No personal key or retries."""
    from .subtitle_io import read_http, SubtitleIOStopped

    if provider not in ('opensubtitles', 'subtitledb'):
        raise ValueError('Unknown public subtitle provider')
    key = identity(context)
    # Subtitle DB's separate file origin adds a second DNS and TLS exchange.
    # Never extend the caller's startup or manual selection deadline.
    deadline = min(deadline, clock() + (18 if provider == 'subtitledb' else 10))

    def guard():
        if cancelled() or clock() >= deadline:
            raise LookupStopped('CANCELLED_OR_DEADLINE')
        return True

    def read(url, mode, maximum=MAX_BYTES):
        guard()
        source = 'tmdb' if mode == 'tmdb_external_ids' else provider
        if limits and limits(source):
            raise LookupStopped(source.upper() + '_RATE_LIMIT')
        try:
            raw = read_http(url, deadline, cancelled, maximum, mode=mode, clock=clock)
        except SubtitleIOStopped as error:
            guard()
            retry = re.fullmatch(r'OPENSUBTITLES_RATE_LIMIT_RETRY_([0-9]{1,5})', str(error))
            if retry:
                if limits:
                    limits(source, int(retry[1]))
                raise LookupStopped(source.upper() + '_RATE_LIMIT') from error
            if str(error) in ('SUBTITLE_IO_REAP_FAILED', 'SUBTITLE_IO_BUSY', 'SUBTITLE_IO_LIFETIME_FAILED'):
                raise LookupStopped(str(error)) from error
            if source == 'tmdb':
                raise LookupStopped('TMDB_ID_UNAVAILABLE') from error
            if mode == provider + '_file' and str(error) in (
                    'OPENSUBTITLES_HTTP_404', 'OPENSUBTITLES_HTTP_410'):
                raise ValueError('MISSING_FILE') from error
            raise LookupStopped(provider.upper() + '_UNAVAILABLE') from error
        guard()
        if not isinstance(raw, bytes) or not 0 < len(raw) <= maximum:
            raise ValueError('INVALID_RESPONSE')
        return raw

    guard()
    try:
        rows = _subtitledb(context, read) if provider == 'subtitledb' else _opensubtitles(context, read, limits)
    except (ValueError, RecursionError) as error:
        raise LookupStopped(provider.upper() + '_UNAVAILABLE') from error
    choices = _ranked(rows, context, guard, aliases, provider)
    guard()
    for _, source, url in choices:
        extension = Path(source['filename']).suffix.lower()
        try:
            raw = read(url, provider + '_file')
            if provider == 'subtitledb':
                from .fonts import subtitle_utf8
                raw = subtitle_utf8(raw, traditional=source['lang']['desc'] == '繁体中文')
            raw, bilingual = inspect_text(raw, extension, context.get('duration'), unlabelled=provider == 'subtitledb')
        except (LookupError, ValueError):
            guard()
            continue
        file = publish(raw, extension, root, current=guard, chinese=True)
        guard()
        return dict(media=key, source=source, file=file, bilingual=bilingual,
                    origin=provider, state='candidate')
    raise LookupStopped('MATCHED_SUBTITLE_UNAVAILABLE' if choices else 'NO_MATCHED_CHINESE_TEXT')
