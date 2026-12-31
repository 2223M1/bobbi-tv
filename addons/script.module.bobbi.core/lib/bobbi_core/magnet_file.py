"""Resolve one cloud object under a completed 115 task, independent of BT metadata."""
from .cloud_mapping import task_root
from .preparation import scope_path
from .prepared_transport import resolve_address
from .source_intent import next_pack_file, select_release_file
from .torrent_selection import select_exact_file


def native_tasks(provider):
    read = getattr(provider, 'magnet_tasks', None)
    return read() if read else None


def matching_tasks(provider, destination, source, *, foreground=True):
    """The account list may find a task, but cannot authorize a new one."""
    from .manual_magnet import MagnetLoginRequired
    try:
        native = native_tasks(provider)
    except MagnetLoginRequired:
        if foreground:
            raise
        native = None
    rows = [row for row in native or () if row['info_hash'] == source]
    if len(rows) > 1 or rows and rows[0]['status'] is not None:
        return rows
    # A known hash with unusable IDs may still have a valid CD2 mapping.
    # A folder miss cannot turn that positive account hit into write permission.
    return [row for row in provider.offline_tasks(destination) if row['info_hash'] == source] or rows


def _directories(provider, root, cancelled, target=''):
    """Yield one fully checked directory at a time, root children first."""
    seen, paths = set(), set()

    def check(item, depth):
        path, key = scope_path(item['path']), item['file_id']
        if (cancelled() or depth > 8 or len(seen) >= 4096 or item.get('forbidden')
                or not isinstance(key, str) or not key.strip() or key in seen or path in paths
                or len(path) > 4096 or any(ord(ch) < 32 for ch in path)):
            raise ValueError('MAGNET_PACK_UNAVAILABLE')
        seen.add(key)
        paths.add(path)

    check(root, 0)
    if not root['directory']:
        yield root['path'].rsplit('/', 1)[0], [root]
        return
    pending = [(root['path'], 0)]
    directories = 0
    while pending:
        path, depth = pending.pop()
        directories += 1
        if directories > 32 or cancelled():
            raise ValueError('MAGNET_PACK_UNAVAILABLE')
        children = provider.identified_files(path)
        if len(children) + len(seen) > 4096:
            raise ValueError('MAGNET_PACK_TOO_LARGE')
        files = []
        for child in children:
            if '/' in child['name'] or child['path'] != path + '/' + child['name']:
                raise ValueError('MAGNET_PACK_INVALID_CHILD')
            check(child, depth + 1)
            if not child['directory']:
                files.append(child)
            elif not target or target.startswith(child['path'] + '/'):
                pending.append((child['path'], depth + 1))
        yield path, files


def _choose(files, destination, root, source, media, catalog):
    # These ordinals are private to one in-memory search. They never leave
    # this function or enter a torrent file table, history or preparation.
    stats = [dict(id=n, path=item['path'][len(destination) + 1:], length=item['bytes'])
             for n, item in enumerate(files)]
    metadata = dict(hash=source, title=root['name'], file_stats=stats)
    chosen = select_release_file(media, metadata, select_exact_file, catalog, manual=True)
    return files[chosen['id']], metadata


def _identity(item):
    return item['file_id'], item['path'], item['bytes']


def _probe_member(provider, destination, root, source, media, catalog, expected, cancelled):
    # A sibling already has an exact path. A cold pack needs only a provisional
    # match to inspect a header. Neither result can authorize playback.
    target = expected['path'] if expected else ''
    visited, files = set(), []
    for directory, children in _directories(provider, root, cancelled, target):
        visited.add(directory)
        if not children:
            continue
        files.extend(children)
        if expected:
            item = next((f for f in children if f['path'] == target), None)
            if item is None:
                continue
            if _identity(item) not in expected['members'] or item['file_id'] != expected['next_id']:
                raise ValueError('MAGNET_SUCCESSOR_CHANGED')
        else:
            try:
                item, _ = _choose(files, destination, root, source, media, catalog)
            except ValueError:
                continue
        return item, visited, {_identity(f) for f in files}
    raise ValueError('MAGNET_MEMBER_UNAVAILABLE')


def _recheck(provider, destination, observation, root, cancelled, foreground):
    """Start both independent live checks after the probe. Join before issuing an address."""
    def directory():
        fresh = task_root(provider, destination, observation)
        if fresh['path'] != root['path'] or fresh['directory'] != root['directory']:
            raise ValueError('MAGNET_ROOT_CHANGED')
        return [f for _, files in _directories(provider, fresh, cancelled) for f in files]

    def task(client):
        rows = matching_tasks(client, destination, observation['info_hash'], foreground=foreground)
        if (len(rows) != 1 or cancelled() or rows[0]['status'] != 2
                or any(rows[0][key] != observation[key] for key in ('file_id', 'parent_id'))):
            raise ValueError('MAGNET_TASK_CHANGED')

    peer = getattr(provider, 'magnet_peer', None)
    if not peer:
        task(provider)
        return directory()
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    # Each scoped client owns a requests session, with the original lease
    # and shared auth renewal. No SQLite or owner calls on the helper thread.
    reader = peer()
    with closing(reader.session), ThreadPoolExecutor(max_workers=1, thread_name_prefix='bobbi-task-check') as pool:
        pending = pool.submit(task, reader)
        verified = directory()
        pending.result()
        return verified


def resolve_file(provider, destination, observation, media, catalog, qualifier, cancelled, *, capture=None, expected=None):
    source = observation['info_hash']
    root = task_root(provider, destination, observation)
    if media['kind'] == 'movie':
        from .movie_identity import year_status
        from .movie_years import accepted_years
        years = accepted_years(catalog.get('_movie_years'), media['tmdb_id'], catalog['year'])
        if year_status([media['release_title'], root['name']], catalog['aliases'], years)['status'] == 'conflict':
            raise ValueError('MAGNET_RELEASE_CONFLICT')
    item, visited, observed = _probe_member(provider, destination, root, source, media, catalog, expected, cancelled)
    if not qualifier.inspect_video(provider, item, cancelled):
        raise ValueError('MAGNET_MEDIA_UNAVAILABLE')
    # A partial listing is never a selection. After the probe all branches
    # must be present, unambiguous, and agree with every observed member.
    verified = _recheck(provider, destination, observation, root, cancelled, expected is None)
    members = {_identity(f) for f in verified}
    if expected and members != expected['members']:
        raise ValueError('MAGNET_SUCCESSOR_CHANGED')
    if observed != {f for f in members if f[1].rsplit('/', 1)[0] in visited}:
        raise ValueError('MAGNET_DIRECTORY_CHANGED')
    selected, metadata = _choose(verified, destination, root, source, media, catalog)
    if _identity(selected) != _identity(item) or cancelled():
        raise ValueError('MAGNET_FILE_CHANGED')
    if capture is not None:
        from .prepared_subtitles import siblings
        capture['siblings'] = siblings(item, verified)
    if capture is not None and expected is None and root['directory'] and media['kind'] == 'tv':
        # One in-memory pack on the account lease. No URL, provider session
        # or temporary search ordinal is stored in history or sent to a plugin.
        from .metadata_cache import LIMIT
        if sum(len(f['path'].encode()) + len(f['file_id'].encode()) for f in verified) <= LIMIT:
            capture['pack'] = dict(metadata=metadata, catalog=catalog, observation=observation, members=members,
                                   ids=tuple(f['file_id'] for f in verified))
    return dict(path=resolve_address(provider, item, qualifier), bytes=item['bytes'], filename=item['name'])


def successor(pack, media, destination, request, provider_factory, qualifier, cancelled, *, final, capture, reverse=False):
    from contextlib import closing
    candidate = next_pack_file(media, pack['metadata'], select_exact_file, pack['catalog'], reverse=reverse)
    if not candidate or cancelled():
        return None
    target, item = candidate
    result = dict(season=target['season'], episode=target['episode'], filename=item['path'].split('/')[-1],
                  size=item['length'], info_hash=pack['metadata']['hash'], request_id=request)
    if final:
        provider = provider_factory()
        with closing(provider.session):
            expected = dict(members=pack['members'], next_id=pack['ids'][item['id']],
                            path=destination + '/' + item['path'])
            file = resolve_file(provider, destination, pack['observation'], target, pack['catalog'],
                                qualifier, cancelled, expected=expected, capture=capture)
        result['url'] = file['path']
    return result
