"""One indexed search over currently authorized files. Never opens a provider."""
from collections import Counter
import json
import re

from bobbi_core.catalog_query import REPLY_BYTES, VisibleSources, opaque, wire, work_id
from bobbi_core.file_ref import PROVIDERS
from bobbi_core.typed_ref import KINDS as PATH_KINDS
from .catalog_routes import scope_key, scope_params


def target_key(target):
    if type(target) is not dict or set(target) != {'key', 'season', 'episode'}:
        raise ValueError('CATALOG_QUERY_INVALID')
    key, season, episode = target['key'], target['season'], target['episode']
    if type(key) is not str or not re.fullmatch(r'tmdb:(movie|tv):[1-9][0-9]{0,8}', key):
        raise ValueError('CATALOG_QUERY_INVALID')
    if key.startswith('tmdb:movie:'):
        valid = season is None and episode is None
    else:
        valid = type(season) is int and 0 <= season <= 1000 and type(episode) is int and 1 <= episode <= 100000
    if not valid:
        raise ValueError('CATALOG_QUERY_INVALID')
    return key, season, episode


def _selection_revision(index, scope):
    # File stamps alone do not notice a second cut added to a different source.
    generation, revision = index.db.execute('SELECT generation,revision FROM catalog_meta WHERE singleton=1').fetchone()
    return opaque(scope, generation, revision)


def _variants(index, sources, target, *, file_id=None, owner=None):
    key, season, episode = target_key(target)
    result = dict(items=[], truncated=False)
    if owner is not None:
        result['scope'] = scope_key(owner)
    if not sources.owners:
        return result

    args = []

    def bind(value):
        args.append(value)
        return '?'

    tables, memberships = sources.memberships(bind)
    work = work_id(key)
    args.extend((work, key, season, episode))
    clause = ''
    if episode is not None:
        clause += ' AND p.episode_id=?'
        args.append(opaque(work, 'episode', season, episode))
    if file_id is not None:
        clause += ' AND p.id=?'
        args.append(file_id)
    # A work id only positions the index. Recheck its actual metadata, episode,
    # state and registered memberships before limiting or exposing any labels.
    with index.lock:
        rows = index.db.execute(
            f'WITH {tables}, matches AS ('
            'SELECT p.id,p.filename,p.review_state,r.revision,r.mapping,coalesce(o.ref,t.ref) AS ref,'
            f'(SELECT group_concat(wm.source) {memberships}) AS libraries '
            'FROM catalog_rows p JOIN reviews r ON r.file=p.id '
            'LEFT JOIN objects o ON o.id=p.id LEFT JOIN typed_objects t ON t.id=p.id '
            'WHERE p.work_id=? AND p.metadata_key=? AND p.season IS ? AND p.episode IS ? '
            "AND p.review_state IN ('confirmed','auto_matched') "
            'AND NOT EXISTS(SELECT 1 FROM file_supplements e WHERE e.file=p.id)' + clause +
            ') SELECT * FROM matches WHERE libraries IS NOT NULL ORDER BY id LIMIT 129', args).fetchall()
        if rows and file_id is None:
            first = sources.owners[rows[0]['libraries'].split(',')[0]]
            result['auto_group'] = _selection_revision(index, scope_key(first))

    repeated = Counter(label.strip().casefold() for label in sources.names.values())
    # One explicit choice can cover copies of the exact same 115 file.
    # Neither a common movie id nor similar release names prove a cut.
    copies = set()
    remaining = REPLY_BYTES - len(wire(result))
    for row in rows:
        ids = sorted(row['libraries'].split(','))
        ref = json.loads(row['ref'])
        labels = {}
        for source in ids:
            label = sources.names[source]
            if repeated[label.strip().casefold()] > 1:
                label += ' · ' + source[:8].upper()
            labels[source] = label
        item = dict(file=row['id'], name=row['filename'][:160], size=ref['size'],
                    version=(json.loads(row['mapping'] or '{}').get('version') or '')[:80],
                    stamp=opaque(ref, row['revision'], row['review_state']), libraries=labels,
                    reviewed=row['review_state'] == 'confirmed')
        if len(rows) > 1:
            digest = ref.get('fingerprint') or {}
            if (ref.get('provider') == '115' and digest.get('kind') == '115_sha1'
                    and re.fullmatch('[0-9a-f]{40}', digest.get('value', ''))):
                copies.add((ref['account_id'], ref['size'], digest['value'], item['version']))
            else:
                copies.add(row['id'])
        if owner is None:
            item['route'] = scope_params(sources.owners[ids[0]])
        remaining -= len(wire(item)) + bool(result['items'])
        if remaining < 0 or len(result['items']) >= 128:
            result['truncated'] = True
            break
        result['items'].append(item)
    if result['truncated'] or len(copies) > 1 or not all(item['reviewed'] for item in result['items']):
        result['auto_group'] = ''
    return result


def project(index, expected, target, names, *, file_id=None):
    if expected.get('provider') not in PROVIDERS and expected.get('reference_kind') not in PATH_KINDS:
        raise ValueError('CATALOG_QUERY_INVALID')
    sources = VisibleSources(dict.fromkeys(names, expected), names, '')
    return _variants(index, sources, target, file_id=file_id, owner=expected)


def registered(catalog, expected):
    store = catalog._registry()
    try:
        if expected.get('reference_kind') in PATH_KINDS:
            source = store.get(expected['source_id'])
            return {source.id: source.name} if source.kind == 'vfs' else {}
        return {r['id']: r['name'] for r in store.directories() if
                (r['provider'], r['account_id']) == (expected['provider'], expected['account_id'])}
    finally:
        store.close()


def discover(host, target, provider=None):
    target_key(target)
    if provider is not None:
        # Existing invokers may still be completing a provider-specific search.
        if provider not in PROVIDERS:
            raise ValueError('CATALOG_QUERY_INVALID')
        expected = host._pans().accounts.snapshot(provider)
        if not expected['authenticated']:
            return dict(items=[], truncated=False)
        catalog = host._catalog()
        return catalog.run_in_scope(expected, lambda: project(
            catalog.index, expected, target, registered(catalog, expected)))
    catalog = host._catalog()
    visible = catalog.visible_sources()
    result = _variants(catalog.index, visible, target)
    if result['items']:
        catalog.visible_sources(stamp=visible.stamp)
    return result


def require_match(catalog, expected, file_id, proof):
    from .pan_accounts import PanError
    if type(proof) is not dict or set(proof) - {'auto_group'} != {'target', 'stamp', 'libraries'}:
        raise PanError('CATALOG_SINGLE_CHANGED')
    sources = proof['libraries']
    if (type(sources) is not list or not 1 <= len(sources) <= 128
            or any(type(s) is not str or not re.fullmatch('[0-9a-f]{32}', s) for s in sources)):
        raise PanError('CATALOG_SINGLE_CHANGED')
    names = registered(catalog, expected)
    with catalog.index.lock:
        if 'auto_group' in proof and proof['auto_group'] != _selection_revision(catalog.index, scope_key(expected)):
            raise PanError('CATALOG_SINGLE_CHANGED')
        rows = project(catalog.index, expected, proof['target'], names, file_id=file_id)['items']
    if not (len(rows) == 1 and rows[0]['stamp'] == proof['stamp']
            and set(sources).issubset(rows[0]['libraries'])):
        raise PanError('CATALOG_SINGLE_CHANGED')
