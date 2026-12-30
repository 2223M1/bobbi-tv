"""Resolve one cloud object under a completed 115 task, independent of BT metadata."""
from .cloud_mapping import task_root
from .preparation import scope_path
from .prepared_transport import resolve_address
from .source_intent import select_release_file
from .torrent_selection import select_exact_file


def _files(provider, root, cancelled):
    # Never select from the prefix of a pack. A skipped branch may contain
    # another cut of the film or a second copy of the requested episode.
    pending = [(root, 0)]
    files, seen, paths = [], set(), set()
    directories = 0
    while pending:
        item, depth = pending.pop()
        path, key = scope_path(item['path']), item['file_id']
        if (cancelled() or depth > 8 or len(seen) >= 4096 or item.get('forbidden')
                or not isinstance(key, str) or not key.strip() or key in seen or path in paths
                or len(path) > 4096 or any(ord(ch) < 32 for ch in path)):
            raise ValueError('MAGNET_PACK_UNAVAILABLE')
        seen.add(key)
        paths.add(path)
        if item['directory']:
            directories += 1
            if directories > 32:
                raise ValueError('MAGNET_PACK_TOO_LARGE')
            children = provider.identified_files(path)
            if len(children) + len(pending) + len(seen) > 4096:
                raise ValueError('MAGNET_PACK_TOO_LARGE')
            for child in children:
                if '/' in child['name'] or child['path'] != path + '/' + child['name']:
                    raise ValueError('MAGNET_PACK_INVALID_CHILD')
                pending.append((child, depth + 1))
        else:
            files.append(item)
    return files


def resolve_file(provider, destination, observation, media, catalog, qualifier, cancelled):
    root = task_root(provider, destination, observation)
    files = _files(provider, root, cancelled)
    # These ordinals are private to one in-memory search. They never leave
    # this function or enter a torrent file table, history or preparation.
    stats = [dict(id=n, path=item['path'][len(destination) + 1:], length=item['bytes'])
             for n, item in enumerate(files)]
    source = observation['info_hash']
    metadata = dict(hash=source, title=root['name'], file_stats=stats)
    chosen = select_release_file(media, metadata, select_exact_file, catalog)
    item = files[chosen['id']]
    if media['kind'] == 'movie':
        from .movie_identity import year_status
        from .movie_years import accepted_years
        years = accepted_years(catalog.get('_movie_years'), media['tmdb_id'], catalog['year'])
        if year_status([media['release_title'], root['name']], catalog['aliases'], years)['status'] == 'conflict':
            raise ValueError('MAGNET_RELEASE_CONFLICT')
    if not qualifier.inspect_video(provider, item, cancelled):
        raise ValueError('MAGNET_MEDIA_UNAVAILABLE')
    rows = [row for row in provider.offline_tasks(destination) if row['info_hash'] == source]
    if (len(rows) != 1 or cancelled() or rows[0]['status'] != 2
            or any(rows[0][key] != observation[key] for key in ('file_id', 'parent_id'))):
        raise ValueError('MAGNET_TASK_CHANGED')
    fresh = task_root(provider, destination, rows[0])
    if fresh['path'] != root['path'] or fresh['directory'] != root['directory']:
        raise ValueError('MAGNET_ROOT_CHANGED')
    def identities(rows):
        return {(f['file_id'], f['path'], f['bytes']) for f in rows}
    # A newly added competing cut invalidates an earlier unique selection.
    if identities(_files(provider, fresh, cancelled)) != identities(files) or cancelled():
        raise ValueError('MAGNET_FILE_CHANGED')
    return dict(path=resolve_address(provider, item, qualifier), bytes=item['bytes'], filename=item['name'])
