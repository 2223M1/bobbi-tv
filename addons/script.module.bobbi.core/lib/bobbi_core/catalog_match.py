"""Private scan evidence in, display-only work identity out. No network or file IO."""
import re
from xml.etree import ElementTree

from .catalog_identity import normalized, release_title
from .catalog_review import mapping, text
from .disc_media import disc_entry, disc_root
from .filename_semantics import parse_filename

NFO_BYTES = 128 * 1024
_ID = re.compile(r'[1-9][0-9]{0,8}')
_TAG = re.compile(r'(?i)[\[{]tmdb(?:id)?[- =:]+(?:(movie|tv)[- =:]+)?([1-9][0-9]{0,8})[}\]]')


def parse_nfo(raw):
    """Read only scalar fields. Never follow URLs, artwork paths or XML declarations."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= NFO_BYTES or b'\x00' in raw:
        return None
    try:
        data = raw.decode('utf-8-sig')
        if re.search(r'<!\s*(?:doctype|entity)', data, re.I):
            return None
        root = ElementTree.fromstring(data)
        if root.tag not in ('movie', 'tvshow', 'episodedetails'):
            return None
        episode = root.tag == 'episodedetails'
        # TMDb numbers in episode <uniqueid> are episode IDs, not series IDs.
        ids = {node.text.strip() for node in root if node.text and
               (node.tag == ('showtmdbid' if episode else 'tmdbid') or
                not episode and node.tag == 'uniqueid' and node.get('type', '').lower() == 'tmdb')}
        if len(ids) > 1 or any(not _ID.fullmatch(value) for value in ids):
            return None

        def number(tag, low, high):
            values = {(node.text or '').strip() for node in root.findall(tag)}
            if not values:
                return None
            value = values.pop()
            if values or not re.fullmatch('[0-9]{1,6}', value) or not low <= int(value) <= high:
                raise ValueError
            return int(value)

        title = root.findtext('showtitle' if episode else 'title')
        title = text(title) if title else None
        if not (title or ids or episode) or title and re.search(r'[/\\|]', title):
            return None
        return dict(kind='movie' if root.tag == 'movie' else 'tv', title=title,
                    tmdb_id=int(ids.pop()) if ids else None, year=number('year', 1800, 2200),
                    season=number('season', 0, 1000) if episode else None,
                    episode=number('episode', 1, 100000) if episode else None)
    except (ElementTree.ParseError, ValueError, UnicodeError, LookupError):
        return None


def release_name(ref):
    path = ref.get('relative', '')
    if disc_entry(path):
        return disc_root(path).rsplit('/', 1)[-1] or disc_entry(path)
    return ref['name']


class PublicTitles:
    """One scan's exact, year-qualified aliases from this profile's public cache."""
    def __init__(self, records):
        self.entries = {}
        for row in records:
            for title in row['aliases']:
                key = row['kind'], normalized(title), row['year']
                if self.entries.setdefault(key, row['tmdb_id']) != row['tmdb_id']:
                    self.entries[key] = None  # Never let an ambiguous alias pick a remake.

    def match(self, ref):
        if not self.entries:
            return None
        name = release_name(ref)
        if _TAG.search(name):
            return None
        if disc_entry(ref.get('relative', '')):
            name += '.iso'
        try:
            kind = 'tv' if parse_filename(name).markers else 'movie'
            title, year = release_title(name, kind)
        except ValueError:
            return None
        key = (kind, title, year)
        if year is not None and key in self.entries:
            return dict(kind=kind, tmdb_id=self.entries[key], year=year)


def search_key(name):
    """A deliberately small subset of releases is safe for an opt-in title lookup."""
    if (type(name) is not str or not re.fullmatch(r"[\w .()'’\-]{5,180}", name)
            or re.search(r'(?i)https?|www|\.com\b|magnet|password|token|secret|credential|api.?key|'
                         r'密码|密钥|账号|邀请码|\d{6}|[0-9a-f]{16}', name)):
        return None
    parsed = parse_filename(name)
    if parsed.markers and len(parsed.episode_pairs()) != 1:
        return None
    kind = 'tv' if parsed.markers else 'movie'
    try:
        title, year = release_title(name, kind)
    except ValueError:
        return None
    if (year is None or not 2 <= len(title) <= 60 or len(title.split()) > 9
            or not any(c.isalpha() for c in title)
            or any(len(token) > 24 or re.search(r'[a-z]\d+[a-z]', token) for token in title.split())):
        return None
    return kind, title, year


def exact_result(key, response):
    """Require a complete result set and a unique kind, title and year match."""
    kind, title, year = key
    rows = response.get('results') if isinstance(response, dict) else None
    if (type(rows) is not list or not 1 <= len(rows) <= 20
            or any(type(response.get(k)) is not int for k in ('total_pages', 'page', 'total_results'))
            or response.get('total_pages') != 1
            or response.get('page') != 1 or response.get('total_results') != len(rows)):
        return None
    names = ('name', 'original_name') if kind == 'tv' else ('title', 'original_title')
    date = 'first_air_date' if kind == 'tv' else 'release_date'
    found = set()
    for row in rows:
        if type(row) is not dict or row.get('media_type') != kind:
            continue
        if not any(type(row.get(k)) is str and normalized(row[k]) == title for k in names):
            continue
        released = row.get(date)
        if type(released) is not str or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', released):
            return None
        from datetime import date as calendar_date
        try:
            released_year = calendar_date.fromisoformat(released).year
        except ValueError:
            return None
        if released_year == year:
            value = row.get('id')
            if type(value) is not int or not 0 < value < 10**9:
                return None
            found.add(value)
    if len(found) == 1:
        return dict(kind=kind, tmdb_id=found.pop(), year=year)


def _display_title(name):
    stem = name.rpartition('.')[0] or name
    stem = _TAG.sub(' ', stem)
    first = re.split(r'(?i)(?:[ ._(\[]+)(?:19\d{2}|20\d{2}|S\d+E\d+|(?:2160|1080|720)p)\b', stem)[0]
    return re.sub(r'[._]+', ' ', first).strip(' -') or name


def automatic(ref, candidates, description):
    """Resolve explicit sidecars, server IDs, release tags or exact local aliases.

    A single conflict beats every positive hint. No automatic outcome is copied
    into reviews.mapping, used as file evidence, or exported as a human edit.
    """
    evidence = {row['origin']: row['description'] for row in candidates
                if row.get('origin') in ('nfo', 'public_cache') and isinstance(row.get('description'), dict)}
    nfo = evidence.get('nfo') or {}
    name = release_name(ref)
    tags = _TAG.findall(name)
    server = description or {}
    movie_id = server.get('ids', {}).get('tmdb') if server.get('item_type') == 'movie' else None
    series_id = server.get('ids', {}).get('series_tmdb') if server.get('item_type') == 'episode' else None
    sibling = next((c['description'] for c in candidates if c.get('origin') == 'folder_series'), None)
    if not (tags or movie_id or series_id or evidence or sibling):
        return None
    parsed = parse_filename(name)
    pairs = parsed.episode_pairs()
    if nfo.get('season') is not None and nfo.get('episode') is not None:
        pairs.add((nfo['season'], nfo['episode']))
    conflict = dict(state='ambiguous', reason='IDENTITY_CONFLICT')
    if series_id:
        if server.get('season') is None or server.get('episode') is None:
            return conflict
        pairs.add((server['season'], server['episode']))
    if len(pairs) > 1 or parsed.markers and not pairs:
        return conflict
    kind = 'tv' if pairs else 'movie'
    season, episode = next(iter(pairs), (None, None))
    if pairs:
        from .pack_parser import release_season_markers
        from .torrent_episode_matching import _season_contexts
        # Partial sidecars and episode-level IDs can contradict a trusted
        # pair, but cannot complete one or identify the parent series.
        if (parsed.contradicts_episode(episode) or _season_contexts(name) - {season}
                or any(number != season for _, _, number in release_season_markers(name))
                or any(row.get('season') not in (None, season) or row.get('episode') not in (None, episode)
                       for row in (nfo, server))):
            return conflict
    claims = []
    if nfo.get('tmdb_id'):
        claims.append(('nfo', nfo['kind'], nfo['tmdb_id']))
    if movie_id and server.get('title'):
        claims.append(('server', 'movie', int(movie_id)))
    if series_id:
        claims.append(('server', 'tv', int(series_id)))
    claims.extend(('tag', tag_kind.lower() or kind, int(number)) for tag_kind, number in tags)
    cached = evidence.get('public_cache')
    if cached and cached.get('tmdb_id'):
        claims.append(('public_cache', cached['kind'], cached['tmdb_id']))
    if not claims and not cached and sibling and kind == 'tv':
        claims.append(('folder_series', 'tv', sibling['tmdb_id']))
    if not claims:
        return conflict if cached else None
    origin, media, identifier = claims[0]
    if (media != kind or nfo.get('kind', kind) != kind
            or server.get('item_type') == 'episode' and kind != 'tv'
            or any((other, value) != (media, identifier) for _, other, value in claims)):
        return conflict
    title = nfo.get('title') or server.get('series_title' if kind == 'tv' else 'title') or (sibling or {}).get('title') or _display_title(name)
    try:
        value = mapping(dict(title=title, kind=kind, tmdb_id=identifier,
                             season=season, episode=episode, version=None))
    except ValueError:
        return conflict
    return dict(state='auto_matched', reason=origin, mapping=value)


def group_series(db, source):
    """Share one unambiguous series ID within one fully enumerated folder.

    Only exact filename title, year and season keys qualify. Derived rows can
    never become anchors, and a later scan can withdraw their hint.
    """
    from .catalog_query import project
    import json
    rows = db.execute(
        "SELECT p.id,p.filename,p.group_key,p.metadata_key,p.title,r.candidates,p.review_state "
        "FROM memberships m JOIN catalog_rows p ON p.id=m.file JOIN reviews r ON r.file=p.id "
        "WHERE m.source=? AND m.available=1 AND r.provenance!='manual' "
        "AND (p.review_state='proposed' OR p.metadata_key LIKE 'tmdb:tv:%') "
        "AND NOT EXISTS(SELECT 1 FROM file_supplements x WHERE x.file=p.id)", (source,))
    anchors, pending = {}, []
    for file, name, folder, key, title, raw, state in rows:
        if key and 'folder_series' not in raw and not _TAG.search(name) and 'public_cache' not in raw and 'nfo' not in raw:
            continue
        base = _TAG.sub(' ', name)
        parsed = parse_filename(base)
        pairs = parsed.episode_pairs()
        if len(pairs) != 1:
            continue
        season, episode = next(iter(pairs))
        if parsed.contradicts_episode(episode):
            continue
        try:
            show, year = release_title(base, 'tv')
        except ValueError:
            continue
        identity = (folder, show, year, season)
        if key and 'folder_series' not in raw:
            anchors.setdefault(identity, {})[int(key.split(':')[-1])] = title
        elif state == 'proposed' or 'folder_series' in raw:
            pending.append((file, identity, raw))
    changed = False
    for file, identity, raw in pending:
        candidates = json.loads(raw)
        clean = [c for c in candidates if c['origin'] != 'folder_series']
        found = anchors.get(identity, {})
        if len(found) == 1 and all(c['origin']=='filename' for c in clean):
            number, title = next(iter(found.items()))
            clean.append(dict(origin='folder_series', description=dict(tmdb_id=number, title=title)))
        if clean != candidates:
            db.execute('UPDATE reviews SET candidates=? WHERE file=?',
                       (json.dumps(clean, ensure_ascii=False, separators=(',', ':')), file))
            project(db, file)
            changed = True
    return changed
