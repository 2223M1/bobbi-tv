"""Small local projection of explicitly matched, currently registered server files."""
from collections import Counter
import json
import re

from bobbi_core.catalog_query import REPLY_BYTES, opaque, wire
from .catalog_routes import scope_key

PROVIDERS = ('emby', 'jellyfin')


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


def project(index, expected, target, names, *, file_id=None):
    key, season, episode = target_key(target)
    if expected['provider'] not in PROVIDERS:
        raise ValueError('CATALOG_QUERY_INVALID')
    result = dict(scope=scope_key(expected), items=[], truncated=False)
    if not names:
        return result
    duplicates = Counter(label.strip().casefold() for label in names.values())
    # Apply the directory allowlist before limiting. Removed/absent members
    # of the same file must not acquire the live member's library label.
    _, kind, tmdb = key.split(':')
    # The work index is already partitioned by provider/account. The separate
    # confirmed metadata predicate remains mandatory; a derived ID is no grant.
    work = opaque(expected['provider'], expected['account_id'], kind, int(tmdb))
    args = [expected['provider'], expected['account_id'], work, key, season, episode, *names]
    clause = ''
    if file_id is not None:
        clause = ' AND p.id=?'
        args.append(file_id)
    with index.lock:
        rows = index.db.execute(
            'SELECT p.id,p.filename,o.ref,r.revision,r.mapping,m.source FROM catalog_rows p '
            'JOIN objects o ON o.id=p.id JOIN reviews r ON r.file=p.id '
            'JOIN memberships m ON m.file=p.id JOIN catalog_sources s ON s.source=m.source '
            "WHERE p.provider=? AND p.account=? AND p.work_id=? AND p.metadata_key=? AND p.review_state='confirmed' "
            'AND p.season IS ? AND p.episode IS ? AND m.available=1 AND s.active=1 '
            'AND NOT EXISTS(SELECT 1 FROM file_supplements e WHERE e.file=p.id) AND m.source IN ('
            + ','.join('?' for _ in names) + ')' + clause + ' ORDER BY p.id,m.source LIMIT 129', args)
        grouped = {}
        for i, row in enumerate(rows):
            if i == 128:
                result['truncated'] = True
                break
            item = grouped.get(row['id'])
            if item is None:
                ref = json.loads(row['ref'])
                item = grouped[row['id']] = dict(file=row['id'], name=row['filename'][:160],
                    size=ref['size'], version=(json.loads(row['mapping']).get('version') or '')[:80],
                    stamp=opaque(ref, row['revision']), libraries={})
            source = row['source']
            label = names[source]
            item['libraries'][source] = (label + ' · ' + source[:8].upper()
                if duplicates[label.strip().casefold()] > 1 else label)
        for item in grouped.values():
            if len(wire(dict(result, items=result['items'] + [item]))) > REPLY_BYTES:
                result['truncated'] = True
                break
            result['items'].append(item)
    return result


def registered(catalog, expected):
    store = catalog._registry()
    try:
        return {r['id']: r['name'] for r in store.directories() if
                (r['provider'], r['account_id']) == (expected['provider'], expected['account_id'])}
    finally:
        store.close()


def discover(host, provider, target):
    target_key(target)
    if provider not in PROVIDERS:
        raise ValueError('CATALOG_QUERY_INVALID')
    expected = host._pans().accounts.snapshot(provider)
    if not expected['authenticated']:
        return dict(items=[], truncated=False)
    catalog = host._catalog()
    return catalog.run_in_scope(expected, lambda: project(catalog.index, expected, target,
                                                        registered(catalog, expected)))


def require_match(catalog, expected, file_id, proof):
    from .pan_accounts import PanError
    if type(proof) is not dict or set(proof) != {'target', 'stamp', 'libraries'}:
        raise PanError('CATALOG_SINGLE_CHANGED')
    sources = proof['libraries']
    if (type(sources) is not list or not 1 <= len(sources) <= 128
            or any(type(s) is not str or not re.fullmatch('[0-9a-f]{32}', s) for s in sources)):
        raise PanError('CATALOG_SINGLE_CHANGED')
    rows = project(catalog.index, expected, proof['target'], registered(catalog, expected), file_id=file_id)['items']
    if not (len(rows) == 1 and rows[0]['stamp'] == proof['stamp']
            and set(sources).issubset(rows[0]['libraries'])):
        raise PanError('CATALOG_SINGLE_CHANGED')
