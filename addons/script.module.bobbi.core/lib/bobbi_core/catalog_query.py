"""Rebuildable SQL read model; never a file identity or playback authority.

No JSON1/FTS extension is required. Contains searches scan normalized scalar
text, not serialized FileRefs. Only MediaIndex owns writes to these tables.
"""
from bobbi_core.typed_ref import KINDS as PATH_KINDS
from .catalog_review import STATES, description_origin
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import re
import time
import unicodedata
from uuid import uuid4

DEFAULT_LIMIT = 20
MAX_LIMIT = 32
REPLY_BYTES = 15000
CURSOR_SECONDS = 600
DIRECTORY_TTL = 20
DETAIL_TTL = 60
PROJECTION_SCHEMA = 9  # Reject conflicting episode numbers in automatic groupings.
VIEWS = ('works', 'seasons', 'episodes', 'files', 'supplements')
AVAILABILITY = ('observed_present', 'observed_absent', 'source_unavailable', 'unverified')
ROW_SCHEMA = ('id TEXT PRIMARY KEY,provider TEXT NOT NULL,account TEXT NOT NULL,'
    'work_id TEXT NOT NULL,season_id TEXT,episode_id TEXT,title TEXT NOT NULL,'
    'filename TEXT NOT NULL,title_sort TEXT NOT NULL,search_text TEXT NOT NULL,'
    'media_kind TEXT NOT NULL,season INTEGER,episode INTEGER,review_state TEXT NOT NULL,'
    'first_seen REAL,updated REAL NOT NULL,group_key TEXT NOT NULL,namespace TEXT NOT NULL,authority_generation TEXT NOT NULL,'
    'metadata_key TEXT,year INTEGER,filename_sort TEXT NOT NULL')


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


class _DisplayCache:
    """Private to one MediaIndex, under its lock. Never stores grants or cursors."""
    def __init__(self, ttl, limit, max_bytes):
        self.ttl, self.limit, self.max_bytes = ttl, limit, max_bytes
        self.entries = OrderedDict()

    def get(self, key, now):
        entry = self.entries.get(key)
        if entry is None:
            return None
        if not 0 <= now - entry[0] < self.ttl:
            del self.entries[key]
            return None
        self.entries.move_to_end(key)
        return json.loads(entry[1])

    def put(self, key, value, now):
        data = wire(value)
        if len(data) > self.max_bytes or re.search(
                rb'://|%2f%2f|(?:api[_-]?key|token|authorization|password|cookie)\s*[:=]', data, re.I):
            return
        self.entries[key] = (now, data)
        self.entries.move_to_end(key)
        while len(self.entries) > self.limit:
            self.entries.popitem(last=False)


def normalized(value):
    return unicodedata.normalize('NFKC', value).casefold()


def opaque(*parts):
    return hashlib.sha256(wire(parts)).hexdigest()


def work_id(metadata_key):
    """A public work has one key. Never use this key to authorize a file."""
    return opaque(metadata_key)


def _parent(db, expected, entity):
    # Old Kodi links and saved views carry account-specific work/season/episode
    # hashes. An alias is resolved only inside its original scope, then the
    # ordinary membership and metadata checks run on the new identity.
    row = db.execute('SELECT current FROM catalog_aliases WHERE legacy=? AND provider=? AND account=?',
                     (entity, *scope_key(expected)[:2])).fetchone()
    return row[0] if row else entity


def scope_key(value):
    # SQL partition labels are not a fabricated authenticated cloud account.
    # Host checks the corresponding native-account or mounted authority first.
    if value.get('reference_kind') in PATH_KINDS:
        return (value['reference_kind'], value['source_id'], value['namespace'])
    native = (value['provider'], value['account_id'], value['epoch'])
    return native + (value['source_id'], value['generation']) if 'generation' in value else native


def revision_key(value):
    """Persistent local scope; native login epochs remain cursor-only CAS."""
    if value.get('reference_kind') in PATH_KINDS:
        return scope_key(value)
    return (value['provider'], value['account_id'], '')


@dataclass(frozen=True)
class VisibleSources:
    """One Host-captured read. Never construct this from URL or RPC arguments."""
    owners: dict  # Registered source id -> current account or typed source scope.
    names: dict
    stamp: str

    def permissions(self):
        for source, owner in self.owners.items():
            provider, account, namespace = revision_key(owner)
            yield source, provider, account, namespace or None, owner.get('generation', '')

    def groups(self):
        grouped = {}
        for source, owner in self.owners.items():
            _, names = grouped.setdefault(revision_key(owner), (owner, {}))
            names[source] = self.names[source]
        return tuple(grouped.values())

    def memberships(self, bind):
        """SQL matching only the live memberships of the current catalog row."""
        values = ','.join('(' + ','.join(map(bind, row)) + ')' for row in self.permissions())
        prefix = 'visible(source,provider,account,namespace,generation) AS (VALUES ' + values + ')'
        visible = ('FROM memberships wm JOIN catalog_sources ws ON ws.source=wm.source '
                   'JOIN visible v ON v.source=wm.source WHERE wm.file=p.id AND wm.available=1 AND ws.active=1 '
                   'AND v.provider=p.provider AND v.account=p.account AND (v.namespace IS NULL OR v.namespace=p.namespace) '
                   "AND (v.provider!='network_path' OR v.generation=p.authority_generation)")
        return prefix, visible

    def sql(self, bind):
        prefix, memberships = self.memberships(bind)
        return prefix, f'EXISTS(SELECT 1 {memberships})'


def parameters(value):
    fields = {'view', 'source_id', 'review_state', 'availability', 'media_kind',
              'text', 'parent_entity_id', 'sort'}
    if type(value) is not dict or set(value) - fields:
        raise ValueError('CATALOG_QUERY_INVALID')
    result = dict(view='works', source_id=None, review_state=None, availability=None,
                  media_kind=None, text='', parent_entity_id=None, sort='name')
    result.update(value)
    for key, values in (('view', VIEWS), ('review_state', (None,) + STATES),
            ('availability', (None,) + AVAILABILITY), ('media_kind', (None, 'movie', 'tv', 'unknown')),
            ('sort', ('name', 'recent_added', 'recent_edited'))):
        if result[key] not in values:
            raise ValueError('CATALOG_QUERY_INVALID')
    for key, size in (('source_id', 32), ('parent_entity_id', 64)):
        if result[key] is not None and (type(result[key]) is not str or
                not re.fullmatch('[0-9a-f]{%d}' % size, result[key])):
            raise ValueError('CATALOG_QUERY_INVALID')
    text = result['text']
    if type(text) is not str or len(text) > 160 or re.search(r'[\x00-\x1f\x7f]', text):
        raise ValueError('CATALOG_QUERY_INVALID')
    result['text'] = normalized(text.strip())
    if result['view'] in ('seasons', 'episodes', 'supplements') and result['parent_entity_id'] is None:
        raise ValueError('CATALOG_QUERY_INVALID')
    return result


def create_projection(db, table='catalog_rows'):
    # Table names are private constants, not RPC parameters.
    assert table in ('catalog_rows', 'catalog_rows_build')
    db.execute('CREATE TABLE IF NOT EXISTS ' + table + '(' + ROW_SCHEMA + ')')
    db.execute('CREATE TABLE IF NOT EXISTS catalog_aliases(legacy TEXT PRIMARY KEY,'
               'provider TEXT NOT NULL,account TEXT NOT NULL,current TEXT NOT NULL) WITHOUT ROWID')


PROJECT_ROWS = ('SELECT o.id,o.provider,o.account,o.ref,r.state,r.mapping,r.candidates,r.provenance,r.reason,t.first_seen,t.updated '
        "FROM (SELECT id,provider,account,ref FROM objects UNION ALL SELECT id,'mounted_path',source,ref FROM typed_objects) o "
        'LEFT JOIN reviews r ON r.file=o.id LEFT JOIN object_times t ON t.file=o.id ')


def project(db, file_id, table='catalog_rows', row=None, *, previous_state=None):
    assert table in ('catalog_rows', 'catalog_rows_build')
    if row is None:
        row = db.execute(PROJECT_ROWS + 'WHERE o.id=?', (file_id,)).fetchone()
    if row is None or row['state'] is None:
        raise ValueError('CATALOG_STORAGE_UNSAFE')
    ref = json.loads(row['ref'])
    provider = ref.get('reference_kind', row['provider'])
    mapping = json.loads(row['mapping']) if row['mapping'] else None
    from .catalog_match import automatic, release_name
    title, kind, season, episode = release_name(ref), 'unknown', None, None
    work, season_id, episode_id = file_id, None, None
    metadata_key = None
    candidates = json.loads(row['candidates'])
    years = {candidate.get('year') for candidate in candidates
             if type(candidate.get('year')) is int}
    year = next(iter(years)) if len(years) == 1 else None
    from .server_description import effective
    state = row['state']
    origin = description_origin(row)
    description = effective(candidates, origin, provider)
    if description:
        title = description['title'] or title
        year = description['year']  # Missing current server year is unknown, not an old claim.
    if not mapping and origin != 'manual':
        nfo = next((c['description'] for c in candidates if c.get('origin') == 'nfo'), None)
        if nfo:
            title, year = nfo.get('title') or title, nfo.get('year') or year
        decision = automatic(ref, candidates, description)
        if decision:
            state, mapping = decision['state'], decision.get('mapping')
    if state == previous_state:
        return  # v8 -> v9 can only invalidate an automatic episode grouping.
    if mapping:
        title = mapping['title']
        if state in ('confirmed', 'auto_matched') and mapping['kind'] in ('movie', 'tv'):
            kind, season, episode = mapping['kind'], mapping['season'], mapping['episode']
            metadata_key = 'tmdb:%s:%d' % (kind, mapping['tmdb_id'])
            work = work_id(metadata_key)
            if kind == 'tv':
                season_id = opaque(work, 'season', season)
                episode_id = opaque(work, 'episode', season, episode)
            if table == 'catalog_rows_build' and row['state'] == 'confirmed':
                legacy = opaque(provider, row['account'], kind, mapping['tmdb_id'])
                aliases = [(legacy, work)]
                if kind == 'tv':
                    aliases += [(opaque(legacy, 'season', season), season_id),
                                (opaque(legacy, 'episode', season, episode), episode_id)]
                db.executemany('INSERT OR IGNORE INTO catalog_aliases VALUES(?,?,?,?)',
                               ((old, provider, row['account'], new) for old, new in aliases))
    version = (mapping or {}).get('version') or ''
    db.execute('INSERT OR REPLACE INTO ' + table + ' VALUES(' + ','.join('?' for _ in range(22)) + ')',
        (file_id, provider, row['account'], work, season_id, episode_id, title,
         ref['name'], normalized(title), normalized(title + '\n' + ref['name'] + '\n' + version), kind,
         season, episode, state, row['first_seen'], row['updated'] or 0,
         opaque(provider, row['account'], ref['namespace'], ref['parent']),
         ref['namespace'], ref.get('mount_generation', ref.get('source_generation', '')), metadata_key, year, normalized(ref['name'])))


class CatalogQuery:
    """Finite process-local cursors. Restart and writes invalidate continuation."""
    def __init__(self, index):
        self.index = index
        self.cursors = OrderedDict()
        self.clock = time.monotonic
        self.directories = _DisplayCache(DIRECTORY_TTL, 32, 32768)
        self.details = _DisplayCache(DETAIL_TTL, 256, 4096)

    @staticmethod
    def _partition(expected):
        where, args = 'p.provider=? AND p.account=?', list(scope_key(expected)[:2])
        if expected.get('reference_kind') in PATH_KINDS:
            where += ' AND p.namespace=?'
            args.append(expected['namespace'])
        return where, args

    def parent_descriptor(self, expected, parent_id):
        """Describe a confirmed group; persistent views retain meaning, not a grant."""
        if type(parent_id) is not str or not re.fullmatch('[0-9a-f]{64}', parent_id):
            raise ValueError('CATALOG_ID_INVALID')
        where, args = self._partition(expected)
        with self.index.lock:
            current = _parent(self.index.db, expected, parent_id)
            row = self.index.db.execute('SELECT p.* FROM catalog_rows p WHERE ' + where +
                " AND p.review_state IN ('confirmed','auto_matched') AND p.metadata_key IS NOT NULL AND "
                'NOT EXISTS(SELECT 1 FROM file_supplements s WHERE s.file=p.id) AND '
                '(p.work_id=? OR p.season_id=? OR p.episode_id=?) LIMIT 1',
                args + [current] * 3).fetchone()
            if row is None:
                raise ValueError('CATALOG_PARENT_CHANGED')
            kind = ('work' if row['work_id'] == current else
                    'season' if row['season_id'] == current else 'episode')
            return dict(entity_id=parent_id, entity_kind=kind, metadata_key=row['metadata_key'],
                season=row['season'] if kind != 'work' else None,
                episode=row['episode'] if kind == 'episode' else None)

    def describe_files(self, expected, file_ids):
        """One bounded local batch, without remote lookups, FileRefs or tickets."""
        if (type(file_ids) is not list or not 1 <= len(file_ids) <= DEFAULT_LIMIT or
                any(type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value) for value in file_ids)):
            raise ValueError('CATALOG_PAGE_INVALID')
        with self.index.lock:
            db = self.index.db
            ids = sorted(set(file_ids))
            use_cache = expected.get('authenticated') is True and not db.in_transaction
            now = self.clock()
            items = {}
            if use_cache:
                meta = db.execute('SELECT generation,revision FROM catalog_meta WHERE singleton=1').fetchone()
                binding = scope_key(expected), meta['generation'], meta['revision']
                for key in ids:
                    cached = self.details.get((binding, key), now)
                    if cached is not None:
                        items[key] = cached
            missing = [key for key in ids if key not in items]
            refs = []
            # Reload history evidence on every read, including a warm poster
            # page. Keep FileRefs out of the display cache.
            if items and self.index.file_facts is not None:
                refs = [json.loads(row[0]) for row in db.execute(
                    'SELECT ref FROM objects WHERE id IN (' + ','.join('?' for _ in items) + ')', list(items))]
            if missing:
                where, args = self._partition(expected)
                rows = db.execute('SELECT p.*,p.id AS entity_id FROM catalog_rows p WHERE ' +
                    where + ' AND p.id IN (' + ','.join('?' for _ in missing) + ') ORDER BY p.id',
                    args + missing).fetchall()
                details = self._file_details(db, rows, {}, expected, defer_facts=refs)
                for row in rows:
                    detail = details[row['id']]
                    detail.pop('_detail_truncated', None)
                    item = dict(detail, entity_id=row['id'], entity_kind='file',
                        display_title=row['filename'][:160], work_title=row['title'][:160],
                        media_kind=row['media_kind'], metadata_key=row['metadata_key'],
                        season=row['season'], episode=row['episode'], review_state=row['review_state'],
                        parent_entity_id=(row['episode_id'] or row['work_id']) if row['metadata_key'] else None)
                    items[row['id']] = item
                    if use_cache:
                        self.details.put((binding, row['id']), item, now)
            self._attach_facts(items, refs)
            result = dict(items=[], truncated=False)
            for key in sorted(items):
                item = items[key]
                if len(wire(dict(result, items=result['items'] + [item]))) > REPLY_BYTES:
                    result['truncated'] = True
                    break
                result['items'].append(item)
            return result

    def holdings(self, expected, identities, *, wall=None):
        """Public identities in one SQL batch; membership never grants playback."""
        if (type(identities) is not list or not 1 <= len(identities) <= DEFAULT_LIMIT or
                any(type(key) is not str or not re.fullmatch(r'tmdb:(movie|tv):[1-9]\d{0,8}', key)
                    for key in identities)):
            raise ValueError('CATALOG_PAGE_INVALID')
        prefix = ''
        if wall:
            if not wall.owners:
                return dict(items=[dict(metadata_key=key, state='unknown', file_count=None)
                                   for key in dict.fromkeys(identities)])
            args = []
            def bind(value):
                args.append(value)
                return '?'
            sources, visible = wall.sql(bind)
            prefix = 'WITH ' + sources + ' '
            where = visible
        else:
            where, args = self._partition(expected)
        with self.index.lock:
            # An absent/unbuilt local index is unknown, not evidence of no files.
            known = bool(self.index.db.execute(prefix + 'SELECT 1 FROM catalog_rows p WHERE ' + where +
                ' LIMIT 1', args).fetchone())
            keys = list(dict.fromkeys(identities))
            rows = self.index.db.execute(prefix + 'SELECT p.metadata_key,p.work_id,COUNT(DISTINCT p.id) AS file_count,'
                'COUNT(DISTINCT p.episode_id) AS episode_count FROM catalog_rows p WHERE ' + where +
                " AND p.review_state IN ('confirmed','auto_matched') AND NOT EXISTS(SELECT 1 FROM file_supplements s WHERE s.file=p.id) AND p.metadata_key IN (" +
                ','.join('?' for _ in keys) + ') AND p.work_id IN (' + ','.join('?' for _ in keys) +
                ') GROUP BY p.metadata_key,p.work_id', args + keys + list(map(work_id, keys))).fetchall()
            found = {row['metadata_key']: dict(metadata_key=row['metadata_key'], entity_id=row['work_id'],
                entity_kind='work', media_kind=row['metadata_key'].split(':')[1],
                file_count=row['file_count'], episode_count=row['episode_count'], state='observed') for row in rows}
            return dict(items=[found.get(key, dict(metadata_key=key, state='not_indexed' if known else 'unknown',
                file_count=0 if known else None)) for key in dict.fromkeys(identities)])

    def query(self, expected, query=None, cursor=None, limit=DEFAULT_LIMIT, source_names=None, *, wall=None):
        query = parameters({} if query is None else query)
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError('CATALOG_PAGE_INVALID')
        if cursor is not None and (type(cursor) is not str or not re.fullmatch('[0-9a-f]{32}', cursor)):
            raise ValueError('CATALOG_CURSOR_STALE')
        if wall and (query['view'] == 'supplements' or query.get('source_id')):
            raise ValueError('CATALOG_QUERY_INVALID')
        scope = ('wall', wall.stamp) if wall else scope_key(expected)
        digest = opaque(query)
        with self.index.lock:
            db = self.index.db
            meta = db.execute('SELECT generation,revision FROM catalog_meta WHERE singleton=1').fetchone()
            revision = meta['revision'] if wall else self.index.scope_revision(expected)
            # Mount availability is an observation, not the descriptor scope.
            binding = (scope, digest, meta['generation'], revision, None if wall else expected.get('generation'))
            after = None
            if cursor:
                saved = self.cursors.get(cursor)
                if saved is None or saved[0] != binding or self.clock() >= saved[2]:
                    raise ValueError('CATALOG_CURSOR_STALE')
                after = saved[1]
            if not wall and query['parent_entity_id']:
                query['parent_entity_id'] = _parent(db, expected, query['parent_entity_id'])
            result = dict(schema=1, items=[], next_cursor=None,
                          projection_revision=revision, truncated=False)
            if wall:
                result['stamp'] = wall.stamp
                if not wall.owners:
                    return result
            file_view = query['view'] in ('files', 'supplements')
            # Reuse only grouped display rows after validating the caller's
            # cursor. File selection, live availability and facts stay fresh.
            cacheable = not file_view and not db.in_transaction and (
                wall is not None or expected.get('authenticated') is True)
            key = binding, after, limit
            rows = self.directories.get(key, self.clock()) if cacheable else None
            miss = rows is None
            if miss:
                sql, args = self._sql(expected, query, after, limit + 1, wall)
                rows = db.execute(sql, args).fetchall()
            continuation = uuid4().hex
            size = len(wire(dict(result, next_cursor=continuation)))
            last = None
            details = self._file_details(db, rows[:limit], source_names or {}, expected, wall) if file_view else {}
            descriptions = self._server_descriptions(db, rows[:limit], expected) if not wall and query['view'] == 'works' else {}
            for row in rows[:limit]:
                item = self._summary(row, query['view'])
                if row['entity_id'] in descriptions:
                    item['server_description'] = descriptions[row['entity_id']]
                if file_view:
                    item.update(details[row['entity_id']])
                    detail_truncated = item.pop('_detail_truncated')
                    item['truncated'] |= len(row['filename']) > 160 or detail_truncated
                size += len(wire(item)) + bool(result['items'])
                if size > REPLY_BYTES:
                    if not result['items']:
                        raise ValueError('CATALOG_REPLY_LIMIT')
                    result['truncated'] = True
                    break
                result['items'].append(item)
                last = (row['sort_key'], row['entity_id'])
                result['truncated'] |= item['truncated']
            if len(rows) > len(result['items']):
                result['next_cursor'] = continuation
                self.cursors[continuation] = (binding, last, self.clock() + CURSOR_SECONDS)
                while len(self.cursors) > 128:
                    self.cursors.popitem(last=False)
            if len(wire(result)) > REPLY_BYTES:
                raise ValueError('CATALOG_REPLY_LIMIT')
            if miss and cacheable and rows:
                self.directories.put(key, [dict(row) for row in rows], self.clock())
            return result

    @staticmethod
    def _server_descriptions(db, rows, expected):
        from .server_ref import PROVIDERS
        from .server_description import effective
        if expected.get('provider') not in PROVIDERS:
            return {}
        # A single file's bounded description can also decorate its automatic
        # work card. Never pick a private server claim to describe a mixed group.
        ids = {row['only_file']: row['entity_id'] for row in rows
               if row['variant_count'] == 1 and row['review_state'] != 'confirmed'}
        if not ids:
            return {}
        result = {}
        for row in db.execute('SELECT file,candidates,provenance,reason FROM reviews WHERE file IN (' +
                              ','.join('?' for _ in ids) + ')', list(ids)):
            value = effective(json.loads(row['candidates']), description_origin(row), expected['provider'])
            if value:
                result[ids[row['file']]] = value
        return result

    def _file_details(self, db, rows, source_names, expected, wall=None, *, defer_facts=None):
        # Decode only the bounded file page. Works/seasons/episodes retain the
        # scalar read path; no new schema or second metadata authority is needed.
        ids = [row['entity_id'] for row in rows]
        if not ids:
            return {}
        marks = ','.join('?' for _ in ids)
        names = {identifier: [] for identifier in ids}
        if wall:
            # The Registry has at most 32 sources. Retired memberships never
            # contribute even a count or a label to this cross-account page.
            source_names = wall.names
            sources = db.execute('SELECT m.file,m.source FROM memberships m '
                'JOIN catalog_sources s ON s.source=m.source WHERE s.active=1 AND m.available=1 '
                'AND m.file IN (' + marks + ') AND m.source IN (' + ','.join('?' for _ in wall.owners)
                + ') ORDER BY m.source', ids + list(wall.owners))
            totals = {}
        else:
            totals = {row['file']: row['total'] for row in db.execute(
                'SELECT file,COUNT(*) AS total FROM memberships WHERE file IN (' + marks + ') GROUP BY file', ids)}
            # Single-account management retains historical membership counts.
            source_select = ('SELECT file,source FROM (SELECT m.file,m.source FROM memberships m '
                'LEFT JOIN catalog_sources s ON s.source=m.source WHERE m.file=? '
                'ORDER BY COALESCE(s.active,0) DESC,m.source LIMIT 3)')
            sources = db.execute(' UNION ALL '.join(source_select for _ in ids), ids)
        for membership in sources:
            source = membership['source']
            names[membership['file']].append((source, source_names.get(source, '已移除或未命名来源')))
        references = db.execute('SELECT o.id,o.ref,r.mapping,r.revision,r.candidates,r.provenance,r.reason,s.detail AS supplement_detail FROM (SELECT id,ref FROM objects WHERE id IN (' + marks +
            ') UNION ALL SELECT id,ref FROM typed_objects WHERE id IN (' + marks +
            ')) o JOIN reviews r ON r.file=o.id LEFT JOIN file_supplements s ON s.file=o.id', ids + ids)
        result, native_refs = {}, []
        for row in references:
            ref = json.loads(row['ref'])
            mapping = json.loads(row['mapping']) if row['mapping'] else {}
            version = (mapping or {}).get('version') or ''
            sources = names[row['id']]
            if wall:
                file_scope = ((ref['reference_kind'], ref['source_id'], ref['namespace'])
                              if 'reference_kind' in ref else (ref['provider'], ref['account_id'], ''))
                sources = [(key, name) for key, name in sources if revision_key(wall.owners[key]) == file_scope]
                if not sources:
                    raise ValueError('CATALOG_AUTHORITY_CHANGED')
                totals[row['id']] = len(sources)
            detail = dict(file_name=ref['name'][:160], file_size=ref['size'], version_label=version[:80],
                review_revision=row['revision'], observation_key=opaque(ref),
                sources=[dict(id=source, name=name[:80]) for source, name in sources[:3]],
                source_total=totals.get(row['id'], 0), _detail_truncated=len(version) > 80 or totals.get(row['id'], 0) > 3 or any(len(name) > 80 for _, name in sources))
            if wall:
                detail['owner'] = dict(wall.owners[sources[0][0]])
            from .disc_media import disc_entry
            disc = disc_entry(ref.get('relative', ''))
            if disc:
                from .catalog_match import release_name
                detail.update(disc=disc, disc_title=release_name(ref)[:160])
            elif ref['name'].lower().endswith('.iso'):
                detail['disc'] = 'ISO'
            from .server_description import effective
            description = effective(json.loads(row['candidates']), description_origin(row), ref.get('provider'))
            if description:
                detail['server_description'] = description
            if ref.get('reference_kind') != 'mounted_path' and 'provider' in ref:
                # Display-only match with the saved observation, never a play permit.
                detail['history_key'] = opaque(ref['id'], ref['size'], ref.get('fingerprint'))
                native_refs.append(ref)
            from .catalog_supplements import summary
            relation = json.loads(row['supplement_detail']) if row['supplement_detail'] else None
            if relation:
                detail['supplement'] = summary(self.index, expected, relation)
            result[row['id']] = detail
        if defer_facts is not None:
            defer_facts.extend(native_refs)
        else:
            self._attach_facts(result, native_refs)
        return result

    def _attach_facts(self, result, native_refs):
        if native_refs and self.index.file_facts is not None:
            # One captured-profile history snapshot for this bounded page, not
            # per-file IO. Optional unavailable/corrupt evidence stays unknown.
            from .file_media_facts import checked
            try:
                facts = self.index.file_facts(native_refs)
                if type(facts) is not dict:
                    raise ValueError('FILE_MEDIA_FACTS_INVALID')
            except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
                facts = {}
            for ref in native_refs:
                try:
                    evidence = facts.get(ref['id'])
                    if evidence is not None:
                        result[ref['id']]['media_facts'] = checked(evidence, result[ref['id']]['observation_key'])
                except (ValueError, TypeError, KeyError):
                    pass  # No fallback to a filename, work runtime or other file.

    @staticmethod
    def _summary(row, view):
        title = row['filename'] if view in ('files', 'supplements') else row['title']
        if view == 'seasons':
            title = '%s · S%02d' % (title, row['season'])
        elif view == 'episodes':
            title = '%s · S%02dE%02d' % (title, row['season'], row['episode'])
        # A display-only limit. Stable identities, mapping and cursor are intact.
        return dict(entity_id=row['entity_id'], entity_kind={
            'works': 'work', 'seasons': 'season', 'episodes': 'episode', 'files': 'file', 'supplements': 'file'}[view],
            display_title=title[:160], media_kind=row['media_kind'],
            season=row['season'] if view != 'works' else None,
            episode=row['episode'] if view in ('episodes', 'files', 'supplements') else None,
            review_state=row['review_state'], availability=row['availability'],
            variant_count=row['variant_count'], available_count=row['available_count'],
            source_count=row['source_count'], truncated=len(title) > 160,
            metadata_key=row['metadata_key'], year=row['year'], art={})

    @staticmethod
    def _sql(expected, query, after, fetch_limit, wall=None):
        view = query['view']
        key = {'works': 'work_id', 'seasons': 'season_id', 'episodes': 'episode_id', 'files': 'id', 'supplements': 'id'}[view]
        args = {}
        def bind(value):
            name = 'v' + str(len(args))
            args[name] = value
            return ':' + name
        prefix = ''
        conditions = ['p.' + key + ' IS NOT NULL']
        if wall:
            sources, visible = wall.sql(bind)
            prefix = sources + ', '
            # Filter *before* grouping, ordering and paging. An old account's
            # opposite title, availability or version count must not leak in.
            conditions += ["p.review_state!='ignored'", visible]
        else:
            provider, account = scope_key(expected)[:2]
            conditions += ['p.provider=' + bind(provider), 'p.account=' + bind(account)]
        if view != 'supplements':
            # The flat review workbench still reaches every original file.
            # Filtering a work/season/episode's versions must not turn extras
            # back into main-media files merely because a state was selected.
            if not (view == 'files' and query.get('review_state') and not query.get('parent_entity_id')):
                conditions.append('NOT EXISTS(SELECT 1 FROM file_supplements s WHERE s.file=p.id)')
        if not wall and expected.get('reference_kind') in PATH_KINDS:
            conditions.append('p.namespace=' + bind(expected['namespace']))
        for field, column in (('review_state', 'review_state'), ('media_kind', 'media_kind')):
            if query[field] is not None:
                conditions.append('p.' + column + '=' + bind(query[field]))
        if query['source_id']:
            conditions.append('EXISTS(SELECT 1 FROM memberships f WHERE f.file=p.id AND f.source=' + bind(query['source_id']) + ')')
        if query['text']:
            # A title typed with spaces can occur in a dotted release name.
            # Keep punctuation typed by the viewer literal, including % and _.
            text = query['text']
            terms = [text]
            if ' ' in text:
                terms.extend(text.replace(' ', mark) for mark in ('.', '_', '-'))
            matches = ['instr(p.search_text,' + bind(term) + ')>0' for term in terms]
            conditions.insert(0, '(' + ' OR '.join(matches) + ')')
        parent = query['parent_entity_id']
        if parent:
            parent_arg = bind(parent)
            if view == 'supplements':
                conditions.append(f'EXISTS(SELECT 1 FROM file_supplements s WHERE s.file=p.id AND '
                    f'(s.work_id={parent_arg} OR s.parent_file={parent_arg} OR '
                    f'EXISTS(SELECT 1 FROM catalog_aliases a WHERE a.legacy=s.work_id AND a.current={parent_arg} '
                    f'AND a.provider=p.provider AND a.account=p.account) OR (s.parent_file IS NULL AND '
                    f'COALESCE((SELECT current FROM catalog_aliases a WHERE a.legacy=s.work_id AND '
                    f'a.provider=p.provider AND a.account=p.account),s.work_id) IN '
                    f'(SELECT work_id FROM catalog_rows WHERE id={parent_arg}))))')
            else:
                columns = ('work_id',) if view == 'seasons' else ('season_id',) if view == 'episodes' else ('work_id', 'season_id', 'episode_id')
                conditions.append('(' + ' OR '.join('p.' + column + '=' + parent_arg for column in columns) + ')')
        availability = ("CASE WHEN EXISTS(SELECT 1 FROM memberships m JOIN catalog_sources s ON s.source=m.source "
            "WHERE m.file=p.id AND s.active=1 AND m.available=1) THEN 'observed_present' "
            "WHEN EXISTS(SELECT 1 FROM memberships m JOIN catalog_sources s ON s.source=m.source "
            "WHERE m.file=p.id AND s.active=1) THEN 'observed_absent' "
            "WHEN EXISTS(SELECT 1 FROM memberships m WHERE m.file=p.id) THEN 'source_unavailable' "
            "ELSE 'unverified' END")
        if wall:
            availability = ("CASE WHEN p.provider='mounted_path' AND EXISTS(SELECT 1 FROM visible v "
                "WHERE v.source=p.account AND v.generation='') THEN 'source_unavailable' "
                "WHEN p.provider IN ('mounted_path','local_path') AND EXISTS(SELECT 1 FROM visible v "
                "WHERE v.source=p.account AND v.generation!=p.authority_generation) THEN 'unverified' "
                "ELSE 'observed_present' END")
        elif expected.get('reference_kind') in PATH_KINDS:
            generation = expected.get('generation', '')
            if generation:
                # Only hex digests produced by the mounted port reach this
                # internal read model; use parameters even for those digests.
                availability = (f"CASE WHEN p.authority_generation!={bind(generation)} AND EXISTS(SELECT 1 FROM memberships m "
                    "JOIN catalog_sources s ON s.source=m.source WHERE m.file=p.id AND s.active=1) "
                    "THEN 'unverified' ELSE " + availability + ' END')
            else:
                availability = "'source_unavailable'"
        if query['availability']:
            conditions.append('(' + availability + ')=' + bind(query['availability']))
        elif not wall and (view in ('works', 'seasons', 'episodes') or parent):
            # Only a completed enumeration withdraws membership. Keep unavailable
            # sources and flat review pages accessible, including prior edits.
            conditions.append("NOT EXISTS(SELECT 1 FROM memberships m JOIN catalog_sources s ON s.source=m.source "
                              "WHERE m.file=p.id AND s.active=1 AND m.available=0 AND NOT EXISTS("
                              "SELECT 1 FROM memberships n JOIN catalog_sources t ON t.source=n.source "
                              "WHERE n.file=p.id AND t.active=1 AND n.available=1))")
        where = ' AND '.join(conditions)
        leaf = view in ('files', 'supplements')  # id is unique; no GROUP BY is needed to find its page.
        if leaf:
            sort = {'name':'p.filename_sort', 'recent_added':'-COALESCE(p.first_seen,0)', 'recent_edited':'-p.updated'}[query['sort']]
        else:
            sort = {'name':'MIN(p.title_sort)', 'recent_added':'-COALESCE(MAX(p.first_seen),0)', 'recent_edited':'-MAX(p.updated)'}[query['sort']]
            if query['sort'] == 'name' and view in ('seasons','episodes'):
                sort = "printf('%06d:%06d',MIN(p.season),COALESCE(MIN(p.episode),0))"
        if view == 'works' and query['sort'] in ('name', 'recent_added') and not query['text']:
            # Walk the sort index up to the page limit. The first matching
            # variant represents each work, including ties and mixed labels.
            # Looking up peers by work avoids sorting every episode on every page.
            ordered = 'catalog_rows_title' if wall else 'catalog_rows_scope'
            first = 'p.title_sort'
            if query['sort'] == 'recent_added':
                ordered, first = 'catalog_rows_added', '-COALESCE(p.first_seen,0)'
            peer_first = first.replace('p.', 'peer.')
            page = (f'SELECT p.work_id AS entity_id,{first} AS sort_key '
                    f'FROM catalog_rows p INDEXED BY {ordered} WHERE ' + where)
            if after is not None:
                page += f' AND ({first},p.work_id)>({bind(after[0])},{bind(after[1])})'
            page += (' AND NOT EXISTS(SELECT 1 FROM catalog_rows peer INDEXED BY catalog_rows_identity '
                     f'WHERE peer.work_id=p.work_id AND ({peer_first},peer.rowid)<({first},p.rowid) '
                     'AND ' + where.replace('p.', 'peer.') + ')')
        else:
            page = f'SELECT p.{key} AS entity_id,{sort} AS sort_key FROM catalog_rows p WHERE {where}'
            if not leaf:
                page += ' GROUP BY p.' + key
            if after is not None:
                page += (' AND ' if leaf else ' HAVING ') + f'({sort},p.{key})>({bind(after[0])},{bind(after[1])})'
        # Limit entity keys before hydrating files or counting memberships. Reapply exactly
        # the same filters so a different scope, extra or non-matching variant cannot leak in.
        page += ' ORDER BY sort_key,entity_id LIMIT ' + bind(fetch_limit)
        sql = (f'WITH {prefix}page AS ({page}), filtered AS (SELECT p.*,k.sort_key page_sort,{availability} AS availability '
               f'FROM page k CROSS JOIN catalog_rows p ON p.{key}=k.entity_id WHERE {where})')
        # Count source memberships separately. Joining them into file aggregation
        # repeats the correlated presence checks once per historical membership.
        sql += (', source_counts AS (SELECT p.' + key + ' AS entity_id,'
            'COUNT(DISTINCT CASE WHEN m.available=1 AND s.active=1 THEN m.source END) AS source_count '
            'FROM filtered p LEFT JOIN memberships m ON m.file=p.id '
            'LEFT JOIN catalog_sources s ON s.source=m.source ' +
            ('JOIN visible v ON v.source=m.source AND v.provider=p.provider AND v.account=p.account ' if wall else '') +
            'GROUP BY p.' + key + ')')
        sql += (', grouped AS (SELECT p.' + key + ' AS entity_id,'
            "COALESCE(MIN(CASE WHEN p.review_state='confirmed' THEN p.title END),MIN(p.title)) AS title,"
            'MIN(p.filename) AS filename,'
            'MIN(p.media_kind) AS media_kind,MIN(p.season) AS season,MIN(p.episode) AS episode,'
            'MIN(p.id) AS only_file,MIN(p.metadata_key) AS metadata_key,MIN(p.year) AS year,'
            'MIN(p.review_state) AS review_state,COUNT(DISTINCT p.id) AS variant_count,'
            "COUNT(DISTINCT CASE WHEN p.availability='observed_present' THEN p.id END) AS available_count,"
            "CASE WHEN MAX(p.availability='observed_present') THEN 'observed_present' "
            "WHEN MAX(p.availability='observed_absent') THEN 'observed_absent' "
            "WHEN MAX(p.availability='source_unavailable') THEN 'source_unavailable' ELSE 'unverified' END AS availability,"
            + 'MIN(p.page_sort) AS sort_key FROM filtered p GROUP BY p.' + key + ') '
            'SELECT g.*,COALESCE(sc.source_count,0) AS source_count FROM grouped g '
            'LEFT JOIN source_counts sc ON sc.entity_id=g.entity_id')
        return sql + ' ORDER BY g.sort_key,g.entity_id', args
