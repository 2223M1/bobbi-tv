"""Comparable viewing evidence only. A match never moves a playback position."""
from datetime import datetime
import re
from typing import NamedTuple


class Resume(NamedTuple):
    when: float
    work: tuple | None
    file: tuple | None
    payload: object
    remote: bool = False


def server_file(provider, account_id, server_id, entry, part):
    # Identifiers for matching only. Neither this tuple nor a winning row's
    # time or position is ever passed to another entry's playback handler.
    return 'server', provider, account_id, server_id, entry, part


def personal_file(ref):
    from .server_ref import PROVIDERS, parts
    if ref['provider'] in PROVIDERS:
        entry, media, part, index, count = parts(ref['file_id'])
        if index == count == 1 and (ref['provider'] == 'plex' or media == part):
            return server_file(ref['provider'], ref['account_id'], ref['namespace'], entry, part)
    return 'file', ref['id']


def work(kind, tmdb, season=None, episode=None):
    if type(tmdb) not in (int, str) or not re.fullmatch(r'[1-9][0-9]{0,8}', str(tmdb)):
        return None
    if kind == 'movie':
        return kind, int(tmdb)
    if (kind == 'tv' and type(season) is int and 0 <= season <= 9999
            and type(episode) is int and 1 <= episode <= 99999):
        return kind, int(tmdb), season, episode
    return None


def server_work(row):
    kind = {'Episode': 'tv', 'Movie': 'movie'}.get(row.get('Type'))
    # An episode's own ProviderIds belongs to the episode, never the series.
    ids = row.get('SeriesProviderIds' if kind == 'tv' else 'ProviderIds')
    if not kind or not isinstance(ids, dict):
        return None
    evidence = {work(kind, value, row.get('ParentIndexNumber'), row.get('IndexNumber'))
                for key, value in ids.items() if isinstance(key, str) and key.casefold() == 'tmdb'}
    return evidence.pop() if len(evidence) == 1 else None


def server_time(row):
    data = row.get('UserData')
    text = data.get('LastPlayedDate') if isinstance(data, dict) else None
    if not isinstance(text, str) or len(text) > 40:
        return 0
    stamp = re.fullmatch(r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})'
                         r'(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})', text)
    if not stamp:
        return 0
    try:
        # Normalize .NET's seven fractional digits for older embedded Python.
        normalized = stamp[1] + '.' + ((stamp[2] or '') + '000000')[:6] + stamp[3].replace('Z', '+00:00')
        seconds = datetime.fromisoformat(normalized).timestamp()
        return seconds if 0 < seconds < 4102444800 else 0
    except (ValueError, OSError, OverflowError):
        return 0
