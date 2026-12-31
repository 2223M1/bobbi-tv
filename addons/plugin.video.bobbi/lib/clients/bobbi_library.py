"""波比TV personal source index. Fast local listing; no cloud scan in the UI."""
import json
import os
import sys
import time
from urllib.parse import urlencode

INDEX_LIMIT = 4 * 1024 * 1024
_CAPTURE = object()


def _session(session):
    if session is _CAPTURE:
        from bobbi_platform.prepared_sessions import capture
        return capture()
    return session


def local_path(root, path):
    if root != '/storage/videos/Clouddrive/CloudDrive' or not isinstance(path, str) or not path.startswith('/115open/') or any(p in {'.', '..'} for p in path.split('/')) or '\x00' in path:
        raise ValueError('Invalid personal library path')
    return root + path


def mounted_subtitles(video, paths):
    """Validate legacy index names without opening or statting the FUSE mount."""
    from bobbi_core.prepared_index import MOUNT_ROOT
    from bobbi_core.torrent_subtitles import sidecar_rank
    if (not isinstance(video, str) or not video.startswith(MOUNT_ROOT + '/115open/')
            or not isinstance(paths, list)):
        return []
    parent, name = video.rsplit('/', 1)
    ranked = []
    for path in paths[:64]:
        if not isinstance(path, str):
            continue
        if path.startswith('/115open/'):
            path = MOUNT_ROOT + path
        if (path.rpartition('/')[0] != parent
                or any(part in ('.', '..', '') for part in path.split('/')[1:])
                or any(c in path for c in ('\\', '|', '\x00', '\r', '\n'))):
            continue
        rank = sidecar_rank(name, path.rsplit('/', 1)[-1], allow_unlabelled=True)
        if rank is not None:
            ranked.append((rank, path))
    return [path for _, path in sorted(ranked)[:4]]


def load_prepared_index(*, session=_CAPTURE):
    session = _session(session)
    if session is None:
        return {'titles': [], 'generation': 0}
    try:
        return session.load_index()
    except FileNotFoundError:
        return {'titles': [], 'generation': 0}


def load_ready_index(*, session=_CAPTURE):
    """Read the one published projection; never promote legacy/unqualified rows."""
    from datetime import datetime, timezone
    session = _session(session)
    if session is None:
        return {'titles': [], 'generation': 0, 'snapshot_published_at': ''}
    try:
        data = session.load_index()
        # Historical prepared rows without a per-resource qualification token
        # remain visible in the legacy library, but not on the ready shelf.
        titles = []
        for title in data['titles']:
            sources = [s for s in title['sources'] if s.get('prepared_qualification')]
            if sources:
                titles.append(dict(title, sources=sources))
        # Publication is atomic; this timestamp describes the snapshot only,
        # not a promise about present cloud availability or successful playback.
        stamp = datetime.fromtimestamp(os.stat(session.index_path).st_mtime, timezone.utc).isoformat(timespec='seconds')
        return dict(data, titles=titles, snapshot_published_at=stamp)
    except FileNotFoundError:
        return {'titles': [], 'generation': 0, 'snapshot_published_at': ''}


def prepared_generation(*, session=_CAPTURE):
    session = _session(session)
    try:
        return session.generation() if session is not None else None
    except (OSError, RuntimeError, ValueError):
        return None


class PreparedSourceUnavailable(RuntimeError):
    """The owned cloud object could not be verified for playback."""


def _load_prepared_raw(session):
    """Read bobi-prepared.json locally under the captured profile without an extra IPC."""
    from bobbi_core.prepared_index import load as load_prepared_file
    if hasattr(session, '_profile'):
        session._profile()
    try:
        return load_prepared_file(
            session.index_path,
            account_current=lambda scope: scope == session.account,
        )
    except FileNotFoundError:
        return {'titles': [], 'generation': 0}


def _merge_prepared(data, prepared):
    groups = {(str(t.get('tmdb_id')), t['kind']): dict(t, sources=list(t['sources'])) for t in data['titles']}
    for title in prepared['titles']:
        key = (str(title.get('tmdb_id')), title['kind'])
        if key not in groups:
            groups[key] = dict(title, sources=[])
        additions = title['sources']
        identifiers = {entry['key'] for entry in additions}
        groups[key]['sources'] = additions + [entry for entry in groups[key]['sources'] if entry.get('key') not in identifiers]
    if len(groups) > 1000:
        raise ValueError('Combined library title budget exceeded')
    return dict(data, titles=list(groups.values()), prepared_generation=prepared['generation'])


def _load_session_index(session, *, defer_account_check=False):
    """Load legacy + prepared indexes while coalescing redundant account_status IPCs."""
    empty = {'schema_version': 1, 'titles': [], 'mount_root': '/storage/videos/Clouddrive/CloudDrive'}
    if session is None:
        return empty, True
    if hasattr(session, '_profile'):
        try:
            session._profile()
        except RuntimeError:
            return empty, True
    data = _load_legacy_index(session.root / 'bobi-library.json')
    account_verified = False
    is_real_session = hasattr(session, '_account') and hasattr(session, 'index_path')
    use_raw_prepared = (
        defer_account_check
        and is_real_session
        and load_prepared_index is _DEFAULT_LOAD_PREPARED_INDEX
    )
    try:
        if use_raw_prepared:
            prepared = _load_prepared_raw(session)
        elif is_real_session and load_prepared_index is _DEFAULT_LOAD_PREPARED_INDEX:
            try:
                prepared = session.load_index()
                # PreparedSession.load_index() verified account_status AFTER reading.
                account_verified = True
            except FileNotFoundError:
                prepared = {'titles': [], 'generation': 0}
        else:
            prepared = load_prepared_index(session=session)
        merged = _merge_prepared(data, prepared)
    except RuntimeError:
        # PreparedSession revokes with RuntimeError when profile/account changed.
        return dict(data, titles=[]), True
    except (OSError, ValueError, KeyError, TypeError):
        # Do not make the user's original library inaccessible if the separate
        # prepared snapshot is missing/corrupt. Never promote its invalid rows.
        merged = data
    if not merged.get('titles'):
        return merged, True
    if not defer_account_check and not account_verified:
        if not session.account_current(session.account):
            return dict(data, titles=[]), True
        account_verified = True
    return merged, account_verified


def _picker_health(session, cancelled):
    """A starting provider can become ready while other sources arrive."""
    from bobbi_core.prepared_retry import transient_read_failure
    for index, delay in enumerate((0, .12, .28)):
        if delay and not cancelled():
            time.sleep(delay)
        if cancelled():
            raise RuntimeError('SEARCH_CANCELLED')
        try:
            health = session.call('ping', {})
        except OSError as error:
            if index < 2 and transient_read_failure(error):
                continue
            raise
        if health.get('state') == 'STARTING' and health.get('account') in (None, session.account):
            continue
        if health.get('account') != session.account or health.get('state') != 'RUNNING':
            return False
        dependency = health.get('dependency') or {}
        if dependency.get('ready') is True:
            return True
        if dependency.get('state') not in ('CHECKING', 'UNVERIFIED'):
            return False
    return False


def searchable_index(session, *, cancelled=lambda: False):
    """The ready shelf is historical. A source picker needs a live transport."""
    if load_index is not _DEFAULT_LOAD_INDEX:
        data = load_index(session=session)
        account_verified = True
    else:
        data, account_verified = _load_session_index(session, defer_account_check=True)
    if not data.get('titles'):
        return data
    has_qualified = any(
        s.get('state') == 'qualified'
        for title in data['titles']
        for s in title['sources']
    )
    has_legacy = any(
        s.get('state') != 'qualified'
        for title in data['titles']
        for s in title['sources']
    )
    ready = False
    if has_qualified:
        try:
            ready = _picker_health(session, cancelled)
            # The captured Host has revalidated the account before ping.
            account_verified = True
        except (AttributeError, OSError, RuntimeError, ValueError, TypeError):
            ready = False
    if has_legacy and not account_verified:
        if not session.account_current(session.account):
            return dict(data, titles=[])
    # Legacy entries play from the mount; qualified entries require an owned
    # CD2 verification even when a similarly named local file exists.
    mounted = os.path.isdir(os.path.join(data['mount_root'], '115open')) if has_legacy else False
    titles = []
    for title in data['titles']:
        sources = [s for s in title['sources'] if (ready if s.get('state') == 'qualified' else mounted)]
        if sources:
            titles.append(dict(title, sources=sources))
    return dict(data, titles=titles)


def load_index(path=None, *, session=_CAPTURE):
    if path is not None:
        return _load_legacy_index(path)
    session = _session(session)
    data, _ = _load_session_index(session, defer_account_check=False)
    return data


_DEFAULT_LOAD_PREPARED_INDEX = load_prepared_index
_DEFAULT_LOAD_INDEX = load_index


def _load_legacy_index(path=None):
    if path is None:
        import xbmcvfs
        path = xbmcvfs.translatePath('special://profile/addon_data/plugin.video.bobbi/bobi-library.json')
    try:
        if os.path.getsize(path) > INDEX_LIMIT:
            raise ValueError('Library index exceeds budget')
        with open(path, encoding='utf-8') as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or data.get('schema_version') != 1 or not isinstance(data.get('titles'), list) or len(data['titles']) > 1000:
            raise ValueError('Unsupported library index')
        for title in data.get('titles', []):
            if not isinstance(title, dict) or title.get('kind') not in {'movie', 'tv'} or not isinstance(title.get('sources'), list):
                raise ValueError('Invalid library title')
            for source in title.get('sources', []):
                if not isinstance(source, dict):
                    raise ValueError('Invalid library source')
                local_path(data.get('mount_root'), source['path'])
        return data
    except FileNotFoundError:
        return {'schema_version': 1, 'titles': [], 'mount_root': '/storage/videos/Clouddrive/CloudDrive'}


def _picker_files(rows):
    """Prefer a unique live prepared copy over an alias from the personal index.

    This runs after availability filtering and never edits either index.
    A folder, basename or byte count alone cannot identify the same file.
    """
    if len(rows) < 2:
        return rows
    from collections import Counter
    prepared = [row for row in rows if row.get('state') == 'qualified']
    if not prepared or len(prepared) == len(rows):
        return rows
    counts = Counter(row['path'] for row in prepared)
    required = ('prepared_qualification', 'prepared_file_id', 'prepared_account',
                'prepared_source_info_hash', 'prepared_version_key')
    confirmed = {(row['path'], row['bytes']) for row in prepared
                 if counts[row['path']] == 1 and type(row.get('bytes')) is int and row['bytes'] > 0
                 and all(row.get(key) for key in required)}
    return [row for row in rows if row.get('state') == 'qualified' or type(row.get('bytes')) is not int
            or (row['path'], row['bytes']) not in confirmed]


def find_sources(data, tmdb_id, mode, season=None, episode=None):
    if not tmdb_id:
        return []
    from lib.domain.torrent import catalog_identity
    kind = 'tv' if mode in {'tv', 'anime', 'episode'} else 'movie'
    results = []
    for title in data.get('titles', []):
        if str(title.get('tmdb_id', '')) != str(tmdb_id) or title['kind'] != kind:
            continue
        rows = [s for s in title['sources'] if kind == 'movie' or (
            str(s.get('season')) == str(season) and str(s.get('episode')) == str(episode))]
        for source in _picker_files(rows):
            identity = catalog_identity(tmdb_id, 'movies' if kind == 'movie' else 'tv', season, episode)
            results.append(to_source(data, source, identity))
    return results


def to_source(data, entry, identity=None):
    from lib.domain.torrent import TorrentStream
    from lib.utils.general.processors import PreProcessBuilder
    url = local_path(data['mount_root'], entry['path'])
    source = TorrentStream(title=entry['title'], type='Direct', indexer='115 · CD2',
                           bobbiAnimeRelease=entry.get('origin') == 'bt-anime',
                           size=entry['bytes'], url=url,
                           guid='bobi:' + entry['key'],
                           catalogIdentity=identity or {},
                           localSubtitles=mounted_subtitles(url, entry.get('subtitles')))
    source.preparedResourceId = entry.get('key', '') if entry.get('state') == 'qualified' else ''
    source.preparedVersionKey = entry.get('prepared_version_key', '')
    source.preparedInfoHash = entry.get('prepared_source_info_hash', '')
    from lib.utils.general.source_resolution import bind_prepared_profile
    source.preparedMediaProfile = bind_prepared_profile(source, entry)
    if source.preparedResourceId and entry.get('prepared_subtitle'):
        from bobbi_core.video_context import checked_video
        from bobbi_core.subtitle_projection import checked
        try:
            video = checked_video(entry.get('video_context'))
            if (video['release_key'] == source.preparedVersionKey
                    and video['selected']['source_info_hash'] == source.preparedInfoHash):
                source.preparedSubtitle = checked(entry['prepared_subtitle'], video)
        except (ValueError, KeyError, TypeError):
            pass  # Invalid optional subtitle projection does not hide the video.
    # Existing resolver accepts native filesystem Direct sources. No debrid
    # "cached" claim or signed URL persistence. Explicit BT-anime provenance
    # preserves preference after the verified release is copied into 115.
    PreProcessBuilder([source]).extract_codec_hdr().filter_by_quality()
    return source


def _url(action, **params):
    return 'plugin://plugin.video.bobbi/?' + urlencode({'action': action, **params})


def handle(params):
    import xbmcgui
    import xbmcplugin
    handle_id = int(sys.argv[1])
    try:
        ready_view = params.get('view') == 'ready'
        data = load_ready_index() if ready_view else load_index()
        title = next((t for t in data['titles'] if t['key'] == params.get('key')), None)
        if params.get('action') == 'bobbi_open':
            if title is None:
                raise ValueError('Unknown library title')
            season, episode = params.get('season'), params.get('episode')
            entries = [s for s in title['sources'] if title['kind'] == 'movie' or (str(s['season']) == season and str(s['episode']) == episode)]
            if not entries:
                raise ValueError('Episode file not indexed')
            from lib.search import run_search_entry
            info = {k: title[k] for k in ('title', 'original_title', 'year', 'first_air_date', 'overview', 'poster', 'fanart', 'thumb') if k in title}
            info.update({'mode': 'movies' if title['kind'] == 'movie' else 'tv',
                    'query': title['original_title'], 'display_title': title['title'],
                    'ids': {'tmdb_id': str(title.get('tmdb_id', ''))},
                    'genre_ids': [16] if title.get('anime') else [],
                    'tv_data': {'season': int(season), 'episode': int(episode)} if season and episode else {}})
            # Sidecars remain associated with each exact selected file.
            from lib.domain.torrent import catalog_identity
            identity = catalog_identity(info['ids']['tmdb_id'], info['mode'], season, episode)
            sources = [to_source(data, entry, identity) for entry in entries]
            import xbmc
            if xbmc.getSkinDir() != 'skin.bobbi.cinema':
                from lib.search import show_source_select
                from lib.utils.general.utils import set_watched_title
                set_watched_title(info['query'], info['ids'], info['mode'], media_type=title['kind'])
                show_source_select(sources, info['mode'], info['ids'], info['tv_data'],
                                   info['query'], title['kind'], False, source_metadata=info)
                return
            # Keep qualified file/sidecar bindings, but use the same full source
            # pool as ordinary title playback rather than a cloud-only island.
            run_search_entry(dict(query=info['query'], mode=info['mode'],
                ids=json.dumps(info['ids']), tv_data=json.dumps(info['tv_data']),
                media_type=title['kind'], force_select=params.get('force_select', False)),
                catalog_sources=sources)
            return
        rows = []
        if title and title['kind'] == 'tv':
            pairs = sorted({(s['season'], s['episode']) for s in title['sources']})
            records = [(title, '第 {} 季 · 第 {} 集'.format(s, e), False, {'key': title['key'], 'season': s, 'episode': e}) for s, e in pairs]
            content = 'episodes'
        else:
            section = params.get('section', 'all')
            records = [(t, t['title'], t['kind'] == 'tv', {'key': t['key']}) for t in data['titles']
                       if section == 'all' or (section == 'movie' and t['kind'] == 'movie' and not t['anime'])
                       or (section == 'tv' and t['kind'] == 'tv' and not t['anime'])
                       or (section == 'anime' and t['anime'])]
            content = 'movies' if section == 'movie' else 'videos'
        for record, label, folder, query in records:
            item = xbmcgui.ListItem(label=label, offscreen=True)
            item.setLabel2(record['original_title'])
            item.setContentLookup(False)
            item.setInfo('video', {'title': label, 'originaltitle': record['original_title'], 'year': record['year'], 'plot': record.get('overview', '')})
            item.setArt({key: record.get(key, '') for key in ('poster', 'fanart', 'thumb')})
            from lib.clients.tmdb.frontend_metadata import apply
            mode = 'episode' if 'episode' in query else 'movie' if record['kind'] == 'movie' else 'tv'
            apply(item, record.get('tmdb_id'), mode, dict(record, ready=ready_view, **query))
            item.setProperty('Bobbi.SourceState', '已建索引' if ready_view else '已有文件')
            if ready_view:
                query['view'] = 'ready'
                item.setProperty('Bobbi.SnapshotPublishedAt', data.get('snapshot_published_at', ''))
            # bobbi_open is a UI playback action. It does not fulfill a
            # Kodi setResolvedUrl callback, regardless of the active skin.
            item.setProperty('IsPlayable', 'false')
            rows.append((_url('bobbi_library' if folder else 'bobbi_open', **query), item, folder))
        xbmcplugin.setContent(handle_id, content)
        if ready_view:
            stamp = data.get('snapshot_published_at') or '尚无快照'
            xbmcplugin.setPluginCategory(handle_id, '已准备资源 · 索引更新 ' + stamp)
        xbmcplugin.addDirectoryItems(handle_id, rows)
        xbmcplugin.endOfDirectory(handle_id, cacheToDisc=False)
        from lib.clients.tmdb.frontend_metadata import flush
        flush()
    except (ValueError, OSError, KeyError, TypeError):
        from bobbi_platform.i18n import tr
        xbmcgui.Dialog().notification(tr(None, '波比 TV', 'Bobbi TV'),
                                      tr(92303, addon_id='plugin.video.bobbi'))
        if handle_id >= 0:
            xbmcplugin.endOfDirectory(handle_id, succeeded=False, cacheToDisc=False)
