"""Integrated OpenSubtitles v3. Only a public work ID and episode go on the wire."""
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


def _ranked(rows, context, guard, aliases):
    from .subtitle_io_worker import PUBLIC_SUBTITLES

    choices, seen = [], set()
    for index, row in enumerate(rows):
        if index % 32 == 0:
            guard()
        if not isinstance(row, dict):
            continue
        url, name, release = (row.get(field) for field in ('url', 'subtitleFileName', 'movieReleaseName'))
        language = str(row.get('lang') or '').lower()
        if (language not in LANGUAGES or not isinstance(url, str)
                or any(row.get(field) for field in ('foreign_parts_only', 'forced', 'machine_translated', 'ai_translated'))
                or not PUBLIC_SUBTITLES['opensubtitles_file'].fullmatch(url) or url in seen
                or not all(isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable()
                           and not re.search(r'[/\\?=|]', value) for value in (name, release))
                or Path(name).suffix.lower() not in TEXT_EXTENSIONS):
            continue
        # The ID query identifies the work. Conflicting edition, year or
        # episode declarations in the actual release still veto the file.
        if any(field in row and (type(row[field]) is not int or row[field] != (context.get(field) or 0))
               for field in ('season', 'episode')):
            continue
        source = dict(videoname=release, filename=name, lang={'desc': '中文双语' if language == 'ze' else '中文'})
        score = rank(source, context, allow_incomplete=True)
        # Manual jobs receive names only, never the resident cache's typed
        # evidence. Match them locally without widening the ASSRT query plan.
        for alias in aliases:
            if score is not None:
                break
            score = rank(source, dict(context, title=alias), allow_incomplete=True)
        if score is not None:
            choices.append((score, source, url))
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


def fetch(context, deadline, cancelled, *, root, clock=time.monotonic, aliases=(), limits=None):
    """Inspect up to three text bodies under one budget. No personal key or retries."""
    from .subtitle_io import read_http, SubtitleIOStopped

    key = identity(context)
    deadline = min(deadline, clock() + 10)

    def guard():
        if cancelled() or clock() >= deadline:
            raise LookupStopped('CANCELLED_OR_DEADLINE')
        return True

    def read(url, mode, maximum=MAX_BYTES):
        guard()
        source = 'tmdb' if mode == 'tmdb_external_ids' else 'opensubtitles'
        if limits and limits(source):
            raise LookupStopped('TMDB_RATE_LIMIT' if source == 'tmdb' else 'OPENSUBTITLES_RATE_LIMIT')
        try:
            raw = read_http(url, deadline, cancelled, maximum, mode=mode, clock=clock)
        except SubtitleIOStopped as error:
            guard()
            retry = re.fullmatch(r'OPENSUBTITLES_RATE_LIMIT_RETRY_([0-9]{1,5})', str(error))
            if retry:
                if limits:
                    limits(source, int(retry[1]))
                raise LookupStopped('TMDB_RATE_LIMIT' if source == 'tmdb' else 'OPENSUBTITLES_RATE_LIMIT') from error
            if source == 'tmdb':
                raise LookupStopped('TMDB_ID_UNAVAILABLE') from error
            if mode == 'opensubtitles_file' and str(error) in (
                    'OPENSUBTITLES_HTTP_404', 'OPENSUBTITLES_HTTP_410'):
                raise ValueError('MISSING_FILE') from error
            raise LookupStopped('OPENSUBTITLES_UNAVAILABLE') from error
        guard()
        if not isinstance(raw, bytes) or not 0 < len(raw) <= maximum:
            raise ValueError('INVALID_RESPONSE')
        return raw

    guard()
    imdb = context.get('imdb')
    if imdb is None:
        if limits and limits('opensubtitles'):
            raise LookupStopped('OPENSUBTITLES_RATE_LIMIT')
        imdb = _external_id(context, read)
    if not isinstance(imdb, str) or not re.fullmatch(r'tt[0-9]{5,12}', imdb):
        raise LookupStopped('NO_MATCHED_CHINESE_TEXT')
    path = ('series/{}:{}:{}'.format(imdb, context['season'], context['episode'])
            if context['mode'] == 'series' else 'movie/' + imdb)
    try:
        raw = read('https://opensubtitles-v3.strem.io/subtitles/' + path + '.json', 'opensubtitles_index')
        response = json.loads(raw)
        rows = response.get('subtitles') if isinstance(response, dict) else None
        if not isinstance(rows, list) or len(rows) > 4096:
            raise ValueError('INVALID_RESPONSE')
    except (ValueError, RecursionError) as error:
        raise LookupStopped('OPENSUBTITLES_UNAVAILABLE') from error
    choices = _ranked(rows, context, guard, aliases)
    guard()
    for _, source, url in choices:
        extension = Path(source['filename']).suffix.lower()
        try:
            raw = read(url, 'opensubtitles_file')
            raw, bilingual = inspect_text(raw, extension, context.get('duration'))
        except (LookupError, ValueError):
            guard()
            continue
        file = publish(raw, extension, root, current=guard, chinese=True)
        guard()
        return dict(media=key, source=source, file=file, bilingual=bilingual,
                    origin='opensubtitles', state='candidate')
    raise LookupStopped('MATCHED_SUBTITLE_UNAVAILABLE' if choices else 'NO_MATCHED_CHINESE_TEXT')
