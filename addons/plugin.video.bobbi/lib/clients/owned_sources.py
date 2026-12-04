"""In-memory picker rows. Only the indexed player may open these files."""
from dataclasses import dataclass, field
import re

from bobbi_core.library_labels import ref, visible_name
from bobbi_core.search_completion import SearchCompletion, SearchResults
from lib.domain.torrent import TorrentStream

LABELS = {'emby': 'Emby', 'jellyfin': 'Jellyfin'}


@dataclass
class OwnedFile(TorrentStream):
    indexed_params: dict = field(default_factory=dict)
    match: dict = field(default_factory=dict)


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


def registered_providers(binding):
    from bobbi_platform.libraries import Registry
    path = binding.root() / 'libraries.sqlite3'
    if not path.is_file():
        return ()
    store = Registry(path, read_only=True, timeout=.1)
    try:
        registered = {row['provider'] for row in store.directories()}
    finally:
        store.close()
    binding.require_current()
    return tuple(p for p in LABELS if p in registered)


def candidates(transport, provider, target):
    page = transport[2]('catalog_picker_variants', dict(provider=provider, target=target), timeout=2)
    rows = []
    identity = dict(tmdb_id=target['key'].rsplit(':', 1)[1],
                    mode='tv' if target['episode'] is not None else 'movies',
                    season=target['season'], episode=target['episode'])
    for record in page['items']:
        params = dict(provider=provider, scope=page['scope'], object_id=record['file'])
        labels = {ref('owned:' + provider, k): (visible_name(v) or '片库 ' + k[:8]) + ' · ' + LABELS[provider]
                  for k, v in record['libraries'].items()}
        proof = dict(target=dict(target), stamp=record['stamp'], libraries=sorted(record['libraries']))
        rows.append(OwnedFile(type='Direct', indexer=LABELS[provider], provider=LABELS[provider],
            guid='owned:' + provider + ':' + page['scope'] + ':' + record['file'],
            title=record['name'], size=record['size'], sourceReleaseNote=record['version'],
            sourceLibraries=labels, catalogIdentity=identity, indexed_params=params, match=proof))
    return SearchResults(rows, SearchCompletion(planned=1, succeeded=1, truncated=int(page['truncated'])))


def play_selected(window, source, *, return_window_id=None, request_sink=None):
    from lib.pan_playback import indexed
    session = getattr(window, 'source_session', None)
    transport = getattr(session, 'indexed_transport', None)
    if not transport or not transport[0].is_current():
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
