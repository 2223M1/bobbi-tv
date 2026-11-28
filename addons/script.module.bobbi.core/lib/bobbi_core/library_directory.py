"""Profile-bound read model for a source service's cached public catalogue."""
import json
import sqlite3

from .library_labels import _alias_map, directory, memberships, public_facts, public_name, ref
from .sharelib_catalog import _cache


def _current(source):
    return bool(source and source.owner.current() == source and (source.root / 'catalog.sqlite3').is_file())


def _records(cache):
    lookup = directory(cache)
    row = cache.db.execute("SELECT value FROM maintenance WHERE key='directory'").fetchone()
    raw = json.loads(row[0]) if row else {}
    revoked = {r[0] for r in cache.db.execute('SELECT code FROM library_visibility WHERE revoked=1')}
    aliases = _alias_map(cache)
    result = {}
    for item in raw.get('items', [])[:1000]:
        if not isinstance(item, dict):
            continue
        code = item.get('shareCode')
        if not isinstance(code, str) or not code or code in revoked or item.get('isPublic', True) is not True:
            continue
        origin = 'shared:' + code
        key = ref(lookup[0], origin)
        result[key] = (code, dict(key=key, name=memberships([origin], lookup)[key], public_name=public_name(item),
                                  alias=public_name(dict(item, name=aliases.get(key))), **public_facts(item)))
    return result


def catalog_rows(source):
    if not _current(source):
        return []
    try:
        with _cache(source.root, readonly=True, cancelled=lambda: not _current(source)) as cache:
            rows = sorted((r for _, r in _records(cache).values()), key=lambda r: (r['name'].casefold(), r['key']))
        return rows if _current(source) else []
    except (ValueError, OSError, RuntimeError, sqlite3.Error, TypeError, KeyError, AttributeError):
        return []


PAGE_SIZE = 30


def library_titles(source, key, page=0):
    """Page through locally indexed works; a directory bookmark is never a playable file."""
    if not _current(source) or type(page) is not int or not 0 <= page <= 10000:
        return None
    try:
        with _cache(source.root, readonly=True, cancelled=lambda: not _current(source)) as cache:
            cache.db.execute('BEGIN')
            record = _records(cache).get(key)
            if not record:
                return None
            code = record[0]
            if not cache.db.execute('SELECT 1 FROM libraries WHERE code=?', (code,)).fetchone():
                return None
            # Pick one deterministic file as metadata witness per work, across all episodes.
            sql = """WITH works AS (
                       SELECT kind,tmdb,MIN(key) witness,COUNT(*) files FROM shared_rows
                       WHERE library=? GROUP BY kind,tmdb ORDER BY kind,tmdb LIMIT ? OFFSET ?)
                     SELECT w.kind,w.tmdb,w.files,s.payload FROM works w
                     JOIN shared_rows s ON s.library=? AND s.key=w.witness ORDER BY w.kind,w.tmdb"""
            sample = cache.db.execute(sql, (code, PAGE_SIZE+1, page*PAGE_SIZE, code)).fetchall()
            titles = []
            for kind, identifier, files, payload in sample[:PAGE_SIZE]:
                if kind not in ('movie','tv') or type(identifier) is not int or identifier < 1:
                    continue
                work = json.loads(payload)
                title = public_name(dict(name=work.get('work_title'), shareCode=code))
                titles.append(dict(kind=kind, id=identifier, title=title, files=files))
            return (titles, len(sample)>PAGE_SIZE) if _current(source) else None
    except (ValueError, OSError, RuntimeError, sqlite3.Error, TypeError, KeyError, AttributeError):
        return None


def set_alias(source, key, name):
    if not _current(source):
        return False
    with _cache(source.root, cancelled=lambda: not _current(source)) as cache, cache.db:
        cache.db.execute('BEGIN IMMEDIATE')
        record = _records(cache).get(key)
        if not record:
            return False
        names = _alias_map(cache)
        if name is None:
            names.pop(key, None)
        else:
            value = public_name(dict(shareCode=record[0], name=name))
            if not value:
                return False
            names[key] = value
        if not _current(source):
            return False
        cache.db.execute("INSERT OR REPLACE INTO maintenance VALUES('display-names-v1',?)",
                         (json.dumps(names, ensure_ascii=False),))
        return True
