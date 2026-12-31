"""Resolve adjacent episodes from the current registration. No resident playlist or stored URLs."""
from contextlib import closing
from urllib.parse import urlsplit
from uuid import uuid4

from bobbi_core import typed_ref
from bobbi_core.directory_episode import adjacent, bind
from bobbi_core.library_contract import SCHEMES, joined_path, public_vfs_path
from bobbi_core.next_episode_summary import NextResolution


MAX_FILES = 1024


def path_port(root, source, kind=None):
    from .network_sources import NetworkPort
    from .scan_sources import LocalPort, MountedPort
    if not kind:
        if urlsplit(source.location).scheme in SCHEMES:
            kind = 'network_path'
        else:
            mounted = MountedPort(root)
            scope = mounted.source_snapshot(source, mounted.mounts())
            kind = 'mounted_path' if scope['generation'] else 'local_path'
    port = {'local_path': LocalPort, 'mounted_path': MountedPort, 'network_path': NetworkPort}[kind](root)
    actual, authority = port.describe(source.id)
    if actual != source:
        raise ValueError('CATALOG_AUTHORITY_CHANGED')
    return port, authority


def observe_file(port, authority, path, current):
    """Capture the same observation as an indexed directory, without adding a catalog row."""
    import os
    if not current():
        raise ValueError('PROFILE_CHANGED')
    if authority['reference_kind'] == 'network_path':
        from bobbi_core.library_contract import MAX_DIRECTORY_ITEMS
        parent, _, name = path.rpartition('/')
        items = port.listing(authority, parent, MAX_DIRECTORY_ITEMS, lambda: port.require(authority))
        metadata = next((item['metadata'] for item in items if item['name']==name), None)
        if not metadata:
            raise ValueError('CATALOG_FILE_CHANGED')
    else:
        source = port.require(authority)
        metadata = os.stat(port.path(source, path), follow_symlinks=False)
        import stat
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError('CATALOG_FILE_CHANGED')
    if not current():
        raise ValueError('PROFILE_CHANGED')
    return typed_ref.observed(authority, path, metadata)


def file_meta(source_id, revision, fingerprint):
    return dict(provider='vfs', source_id=source_id, source_generation=revision,
                content_fingerprint=fingerprint)


def open_unindexed(binding, source, revision, path, handle, request, current, start_over):
    from .owned_playback import library_source_scope, reserve_playback
    from .playback import selected_identity
    scope = library_source_scope(source.id, revision)
    port, authority = path_port(binding.root(), source)
    with reserve_playback(selected_identity(path), scope, binding=binding, request_id=request,
                          allow_starting=True) as reservation:
        ref = observe_file(port, authority, path, current)
        # The reservation checks once before registering and once at the actual
        # handoff. Avoid an extra whole-directory NAS read in the first check.
        registered = False
        def ready():
            nonlocal registered
            if not current():
                return False
            if registered:
                port.stat_by_reference(authority, ref)
            registered = True
            return current()
        return reservation.submit(handle, joined_path(source, path), title=ref['name'],
            source_meta=file_meta(source.id, revision, typed_ref.digest(ref)), start_over=start_over,
            directory_relative=path, directory_kind=authority['reference_kind'], ready=ready)


def _source(host, account):
    from .libraries import ProfileRegistryGate
    with closing(ProfileRegistryGate(host.root).open()) as store:
        source, revision = store.source_snapshot(account['source_id'])
    if revision != account['generation'] or source.kind != 'vfs':
        raise ValueError('CATALOG_AUTHORITY_CHANGED')
    return source


def _directory_data(source, account, relative, kind, observation):
    if kind == 'strm':
        from .source_pointers import read
        _, value = read(source, relative)
        meta = dict(provider='strm', source_id=source.id, source_generation=account['generation'],
                    item_id=relative[:256], content_fingerprint=typed_ref.digest(relative, value))
        return meta, value
    return file_meta(source.id, account['generation'], typed_ref.digest(observation)), observation


def _library(current, host, anchor, request, direction, final, check):
    from .source_streams import local_media_url, check_stream_url
    account, meta = current['_account'], current['_owned_source']
    path = typed_ref.relative(current['_directory_relative'])
    source = _source(host, account)
    parent = path.rpartition('/')[0]
    pointer = meta['provider'] == 'strm'
    if pointer != path.lower().endswith('.strm'):
        raise ValueError('CATALOG_REFERENCE_INVALID')
    if pointer:
        check_stream_url(current.get('url'))
    if not pointer and public_vfs_path(joined_path(source, path)) != current['url']:
        raise ValueError('CATALOG_REFERENCE_INVALID')
    port, authority = path_port(host.root, source, current.get('_directory_kind'))
    kind = 'strm' if pointer else authority['reference_kind']
    rows = []
    with port.open_scan(authority, seconds=12, max_pages=53, max_items=MAX_FILES) as scan:
        while True:
            check()
            page = scan.list_page(parent)
            for row in page['items']:
                if row['directory']:
                    continue
                ref = row.get('reference')
                relative = row.get('relative') or (ref or {}).get('relative')
                if not relative or relative.rpartition('/')[0] != parent:
                    continue
                if pointer and relative.lower().endswith('.strm') or not pointer and ref:
                    rows.append((relative.rsplit('/', 1)[-1], (relative, ref)))
            if not page['has_more']:
                break
    check()
    matches = [ref for _, (relative, ref) in rows if relative == path]
    if len(matches) != 1:
        raise ValueError('CATALOG_FILE_CHANGED')
    original, _ = _directory_data(source, account, path, kind, matches[0])
    if original['content_fingerprint'] != meta['content_fingerprint']:
        raise ValueError('CATALOG_FILE_CHANGED')
    choose = adjacent(anchor, rows, direction)
    if not choose:
        return None
    relative, ref = choose
    check()
    target, observation = _directory_data(source, account, relative, kind, ref)
    title = relative.rsplit('/', 1)[-1]
    data = dict(_owned_source=target, _account=account, _directory_relative=relative,
                _directory_kind=authority['reference_kind'], title=title, source_title=title)
    bind(data)
    _check_expected(current, data)
    if not final:
        return data
    check()
    if pointer:
        result = host._dispatch('source_stream_open', dict(source_id=source.id, generation=account['generation'],
            request_id=request, selection=dict(kind='strm', relative=relative, observation=observation)))
        data.update(url=local_media_url(result), title=title[:-5])
        target['identity_mode'] = result.get('identity_mode', 'strong_etag')
    else:
        port.stat_by_reference(authority, ref, check)
        data.update(url=public_vfs_path(joined_path(source, relative)), _mounted_path=True)
    return data


def _check_expected(current, data):
    from .owned_playback import next_selection_identity
    previous = current.get('_continuation_owned_identity')
    if previous and previous != next_selection_identity(data):
        raise ValueError('CATALOG_FILE_CHANGED')


def _cloud(current, host, anchor, request, direction, final, check):
    from bobbi_core.file_ref import locator, validate
    from .scan_sources import NativePort
    from .pan_history import prepare_file_play
    from .pan_stream import body
    from .source_streams import check_stream_url
    source = validate(current['_file_history']['file_ref'])
    account = current['_account']
    check_stream_url(current.get('url'))
    if current.get('_pan_locator') != locator(source):
        raise ValueError('PAN_FILE_CHANGED')
    owner = host._file_history().get(source['id'])
    if (not owner or owner.get('file_ref') != source
            or any(owner.get(k) != current['_file_history'].get(k) for k in ('generation','session_id'))):
        raise ValueError('PAN_FILE_CHANGED')
    service = host._pans()
    port = NativePort(service)
    rows, seen, count, cursor, total = [], set(), 0, None, None
    with service.scan_operation(account, max_pages=52, max_items=MAX_FILES,
                                max_requests=65, seconds=12) as operation:
        for page in range(1,53):
            check()
            result = port.page(operation, account, source['parent'], page, cursor)
            count += len(result['items'])
            declared = result.get('declared_total')
            if declared is not None:
                if type(declared) is not int or declared > MAX_FILES or total not in (None, declared):
                    raise ValueError('PAN_PAGE_EXPIRED')
                total = declared
            for entry in result['items']:
                ref = entry.get('reference')
                if not ref:
                    continue
                if ref['id'] in seen or ref['parent'] != source['parent'] or ref['namespace'] != source['namespace']:
                    raise ValueError('PAN_PAGE_EXPIRED')
                seen.add(ref['id'])
                rows.append((ref['name'], (ref, dict(page=page, cursor=cursor, size=20))))
            if not result['has_more']:
                break
            cursor = result.get('next_cursor')
        else:
            raise ValueError('PAN_INCOMPLETE_PAGE')
    check()
    if total not in (None, count) or not any(ref == source for _, (ref, _) in rows):
        raise ValueError('PAN_FILE_CHANGED')
    chosen = adjacent(anchor, rows, direction)
    if not chosen:
        return None
    ref, hint = chosen
    data = dict(_account=account, _pan_file=True, _pan_locator=locator(ref), _file_history=dict(file_ref=ref),
                title=ref['name'], source_title=ref['name'], size=ref['size'], ids={})
    bind(data)
    _check_expected(current, data)
    if not final:
        return data
    check()
    ticket = prepare_file_play(service, ref, account, request, locator=hint)['ticket']
    check()
    if ticket != request:
        raise ValueError('PAN_SELECTION_INVALID')
    claim = host._dispatch('pan_claim_play', dict(ticket=ticket))
    if (claim.get('file_ref') != ref or claim.get('account') != account
            or claim.get('request_id') != request or not claim.get('history')):
        raise ValueError('PAN_FILE_CHANGED')
    check()
    selected = claim['selected']
    expected = body(account['provider'], selected, request)
    stream = service.open_stream(account, selected, request)
    if (stream.get('state') != 'ready' or stream.get('account') != account or stream.get('request_id') != request
            or stream.get('guid') != expected['guid'] or stream.get('media') != expected['media']
            or stream.get('bytes') != ref['size']):
        raise ValueError('PAN_REPLY_INVALID')
    history = dict(claim['history'], file_ref=ref)
    data.update(url=check_stream_url(stream['url']), _file_history=history)
    if current.get('_continuation_direction') and history['generation'] > 1:
        files = getattr(host, 'file_history', None)
        saved = files.get(ref['id']) if files is not None else None
        if (saved and saved.get('file_ref') == ref and saved.get('completion_reason') != 'NATURAL_EOF'
                and saved.get('session_id') == history['session_id'] and saved.get('generation') == history['generation']
                and saved.get('sequence') == 0 and 0 < saved['position'] < (saved['duration'] or 864001)):
            data['_file_resume_position'] = saved['position']
    return data


def release(host, data):
    request = data.get('request_id')
    if data.get('_next_recheck'):
        return  # Previews only enumerated the folder, no stream was opened.
    if request and data.get('_pan_file'):
        try:
            host._pans().close_stream(data['_account'], request)
        except (ValueError, RuntimeError, OSError):
            pass
    elif request and getattr(host, 'source_streams', None):
        host.source_streams.revoke(request)


def resolve(current, host, cancelled):
    """Preview lists only. A manual step or natural EOF obtains a new permit."""
    account = current['_account']
    direction = current.get('_continuation_direction', 1)
    final = bool(current.get('_continuation_final'))
    request = uuid4().hex
    def check():
        if (cancelled() or host.stopping.is_set() or not host.check_profile()
                or not host.playback_accounts.is_current(account)):
            raise ValueError('PLAYBACK_SELECTION_SUPERSEDED')
    accepted = False
    try:
        check()
        family = current['_folder_series']
        anchor = bind(current)
        if (not anchor or current.get('_folder_series') != family
                or type(direction) is not int or direction not in (-1, 1)):
            raise ValueError('CATALOG_REFERENCE_INVALID')
        resolver = _cloud if current.get('_pan_file') else _library
        child = resolver(current, host, anchor, request, direction, final, check)
        check()
        if not child:
            current['_continuation_result'] = NextResolution('confirmed_end')
            return
        if child.get('_folder_series') != family:
            raise ValueError('CATALOG_REFERENCE_INVALID')
        child.update(request_id=request, selection_policy='exact', direct_playback_handoff=True,
                     file_evidence='USER_CONFIRMED_FILE', _next_recheck=not final)
        accepted = True
        return child
    finally:
        if final and not accepted:
            release(host, dict(current, request_id=request))


def playback_data(host, data):
    """Only the final Kodi call receives a credential-bearing share path."""
    if data.get('_folder_series') and data.get('_directory_relative'):
        source = _source(host, data['_account'])
        relative, kind = data['_directory_relative'], data['_directory_kind']
        if kind == 'local_path':
            # A local rename or replacement may occur between worker completion
            # and the owner's submission. Keep NAS/CD2 IO in the worker.
            port, authority = path_port(host.root, source, kind)
            pointer = data['_owned_source']['provider'] == 'strm'
            observation = None if pointer else observe_file(port, authority, relative, host.check_profile)
            fresh, _ = _directory_data(source, data['_account'], relative, 'strm' if pointer else kind, observation)
            if fresh['content_fingerprint'] != data['_owned_source']['content_fingerprint']:
                raise ValueError('CATALOG_FILE_CHANGED')
        if data.get('_mounted_path'):
            url = joined_path(source, relative)
            if public_vfs_path(url) != data['url']:
                raise ValueError('CATALOG_FILE_CHANGED')
            return dict(data, url=url)
    return data
