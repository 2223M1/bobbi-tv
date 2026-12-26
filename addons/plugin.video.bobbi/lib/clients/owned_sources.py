"""In-memory picker rows. Only the indexed player may open these files."""
import re

from bobbi_core.library_labels import ref, visible_name
from bobbi_core.search_completion import SearchCompletion, SearchResults
from lib.domain.torrent import OwnedFile, catalog_identity

PATH_LABELS = {'local_path': '本地', 'network_path': 'NAS', 'mounted_path': 'CD2'}


def target_for(ids, mode, tv):
    tmdb = str((ids or {}).get('tmdb_id', ''))
    if not re.fullmatch('[1-9][0-9]{0,8}', tmdb) or mode not in ('movies', 'tv'):
        return None
    if mode == 'movies':
        return dict(key='tmdb:movie:' + tmdb, season=None, episode=None)
    se, ep = str(tv.get('season')), str(tv.get('episode'))
    if (not re.fullmatch('[0-9]{1,4}', se) or not re.fullmatch('[0-9]{1,6}', ep)
            or int(se) > 1000 or not 1 <= int(ep) <= 100000):
        return None
    return dict(key='tmdb:tv:' + tmdb, season=int(se), episode=int(ep))


def has_index(binding):
    # No owner startup or SQLite opens on a device with no personal index.
    try:
        root = binding.root()
        return ((root / 'media-index.sqlite3').is_file()
                and (root / 'libraries.sqlite3').is_file() and binding.is_current())
    except (OSError, RuntimeError, ValueError):
        return False


def candidates(transport, provider, target):
    from bobbi_platform.pan_accounts import ALL_NAMES
    query = dict(target=target)
    if provider is not None:
        query['provider'] = provider
    page = transport[2]('catalog_picker_variants', query, timeout=2)
    rows = []
    identity = catalog_identity(target['key'].rsplit(':', 1)[1],
                                'tv' if target['episode'] is not None else 'movies',
                                target['season'], target['episode'])
    for record in page['items']:
        route = record.get('route') or dict(provider=provider, scope=page['scope'])
        kind = route.get('provider') or route.get('reference_kind', 'mounted_path')
        label = ALL_NAMES.get(kind) or PATH_LABELS[kind]
        labels = {ref('owned:' + kind, k): (visible_name(v) or '片库 ' + k[:8]) + ' · ' + label
                  for k, v in record['libraries'].items()}
        proof = dict(target=dict(target), stamp=record['stamp'], libraries=sorted(record['libraries']))
        rows.append(OwnedFile(type='Direct', indexer=label, provider=label,
            guid='owned:' + kind + ':' + route['scope'] + ':' + record['file'],
            title=record['name'], size=record['size'], sourceReleaseNote=record['version'],
            sourceLibraries=labels, catalogIdentity=identity, indexed_params=dict(route, object_id=record['file']),
            match=proof, reviewed=record.get('reviewed', True)))
    return SearchResults(rows, SearchCompletion(planned=1, succeeded=1, truncated=int(page['truncated'])))


def play_selected(window, source, *, return_window_id=None, request_sink=None):
    from lib.pan_playback import indexed
    session = getattr(window, 'source_session', None)
    transport = getattr(session, 'indexed_transport', None)
    if not transport or not transport[0] or not transport[0].is_current():
        return False
    # This is a manual file selection. Do not enter the general URL resolver,
    # or inherit a cloud account/selection reserved for a different card.
    kwargs = dict(single={'picker_match': source.match},
                  transport=transport, playback_adapter='native' if window._native_owner else 'standard',
                  control_snapshot=window._control_snapshot if window._native_owner else None)
    if type(return_window_id) is int and 13000 <= return_window_id <= 13099:
        kwargs['return_window_id'] = return_window_id
    if isinstance(request_sink, dict):
        kwargs['request_sink'] = request_sink
    return bool(indexed(source.indexed_params, **kwargs))
