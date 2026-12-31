"""Unified user-library entrypoint. All writes affect bobbi local settings only."""
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4
import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.libraries import (ProfileRegistryGate, LibraryError, MAX_DIRECTORY_ITEMS, directory_items,
                                      joined_path, relative_path)
from bobbi_platform.directory import DirectoryDelivery
from bobbi_platform.emby_directory_fence import VISIBLE_PAGE_HANDOFF, profile_tag
from bobbi_platform.library_listing import source_presentation, local_listing, file_card, file_info

PAGE_SIZE = 200
SELECTION = 'bobbi.portable_selection'
_CARD_DIRECTORIES = frozenset({
    'root', 'browse', 'catalog_search', 'emby_page', 'emby_search',
    'native_files', 'pan_folder',
    't4_site', 't4_cat', 't4_search', 't4_detail',
})


def _media_cards(handle):
    setter = getattr(xbmcplugin, 'setProperty', None)
    if handle >= 0 and callable(setter):
        setter(handle, 'Bobbi.MediaCards', 'true')


def _take_emby_page():
    # A reused invoker must consume the previous page even when this call
    # aborts early, targets another provider or no longer has a source.
    return VISIBLE_PAGE_HANDOFF.take()


def _dispatch(handle, params):
    # Only the visible skin may consume this ticket. Waiting for a GUI
    # message after delivery can deadlock Kodi while Back stops this script.
    action = params.get('action', 'root')
    if action in ('browse', 'native_files', 'pan_folder') and 'visit' in params:
        # The skin varies only the window entry URL. Never carry navigation
        # state into a provider request, pagination, or a playback identity.
        visit = params['visit']
        fields = set(params) - {'action', 'visit'}
        required = {'browse': ({'source'}, {'source', 'profile', 'revision'}),
                    'native_files': (set(),), 'pan_folder': ({'entry'},)}
        if (fields not in required[action] or len(visit) != 32
                or any(c not in '0123456789abcdef' for c in visit)):
            _take_emby_page()
            raise LibraryError('INVALID_VALUE')
        params = {key: value for key, value in params.items() if key != 'visit'}
    if handle >= 0 and action in _CARD_DIRECTORIES and 'pick' not in params:
        if xbmc.Monitor().abortRequested():
            _take_emby_page()
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
            return
        if hasattr(xbmcplugin, 'setProperty') and xbmc.getSkinDir() == 'skin.bobbi.cinema':
            xbmcplugin.setProperty(handle, 'Bobbi.FirstCard', uuid4().hex)
    return execute(handle, params)


def _tr(msg_id, zh_text, en_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(msg_id, zh_text, en_text, addon_id='plugin.video.bobbi.library')
    except Exception:
        return zh_text


def route(**values):
    # Only local source IDs and relative item keys cross Kodi plugin URLs.
    return 'plugin://plugin.video.bobbi.library/?' + urlencode(values)


def item(label, target, folder=True, label2='', properties=None, info=None, *, playable=True, art=None):
    row = xbmcgui.ListItem(label=label, offscreen=True)
    if label2:
        row.setLabel2(label2)
        # Kodi's native file window reapplies its %D secondary label mask.
        # Keep the location in a dedicated field too; do not abuse video tags
        # (production code / duration) or change native sorting to carry it.
        row.setProperty('Bobbi.Library.Location', label2)
    for key, value in (properties or {}).items():
        row.setProperty(key, value)
    if not folder and playable:
        # Kodi initializes size to zero. Unknown is -1, not a fabricated 0 B.
        row.setInfo('video', dict({'size': -1}, **(info or {})))
    # Resolve card presentation once, outside Kodi's per-frame expression tree.
    if art:
        images = {k: value for k, value in art.items() if k in ('poster', 'thumb', 'fanart', 'landscape')
                  and value and not str(value).startswith('Default')}
        if images:
            portrait = 'poster' in images and not (images.keys() & {'fanart', 'landscape'}) and (
                not images.get('thumb') or images['thumb'] == images['poster'])
            row.setProperty('Bobbi.Preview.Art', 'portrait' if portrait else 'wide')
    if playable and not folder:
        extension = str(label).rpartition('.')[2].upper()
        if extension in ('MKV', 'MP4', 'MOV', 'M4V', 'STRM', 'M3U8'):
            row.setProperty('Bobbi.Preview.Mark', 'HLS' if extension == 'M3U8' else extension)
    row.setContentLookup(False)
    row.setArt({'icon': 'DefaultFolder.png' if folder or not playable else 'DefaultVideo.png', **(art or {})})
    if not folder:
        # Kodi executes nonfolder, nonplayable plugin items as script actions.
        # A modal menu is not a directory and must not cancel a fake listing.
        row.setProperty('IsPlayable', 'true' if playable else 'false')
    return target, row, folder


def _source_row(source, revision, profile, *, badge='', favourite=False, poster=''):
    kind, detail = source_presentation(source)
    star = _tr(None, '已收藏', 'Favourite') if favourite else ''
    if star:
        detail = star + ' · ' + detail
    if badge:
        detail = ' · '.join(filter(None, (detail, badge)))
    # Only legacy Plex bindings need the explicit login dialog.
    folder = source.kind != 'media_server' or bool(source.password)
    ownership = dict(profile=profile, revision=revision) if source.kind == 'media_server' and folder and revision else {}
    target = route(action='browse', source=source.id, **ownership)
    props = {'Bobbi.Library.Kind': kind}
    if kind == 'media_server':
        provider = source.metadata['provider'].capitalize()
        props['Bobbi.Library.Caption'] = ' · '.join(filter(None, (provider, badge or star)))
    if folder:
        props['Bobbi.Library.Open'] = target
    art = {'thumb': poster, 'poster': poster} if poster else None
    return item(source.name, target, folder=folder, playable=False, label2=detail, properties=props, art=art)


def listing_with_metadata(path, page, cancelled, *, after=''):
    # Kodi already obtains size/date while listing SMB/NFS/WebDAV. A single
    # native listing replaces listdir + up to 200 separate remote Stat calls.
    if urlsplit(path).scheme not in ('smb', 'nfs', 'dav', 'davs'):
        try:
            return local_listing(path, page=page, cancelled=cancelled, after=after)
        except LibraryError:
            raise
        except OSError:
            if after:
                raise LibraryError('SOURCE_UNAVAILABLE') from None
    from bobbi_platform.shared_directory import kodi_listing
    return kodi_listing(path)


def _drives_card():
    target = route(action='native_files')
    return item(_tr(32003, '我的网盘', 'Personal Cloud Drives'), target,
                label2=_tr(32004, '浏览已连接的网盘，或使用已有 CD2 挂载',
                           'Browse connected cloud drives or existing CD2 mounts'),
                properties={'Bobbi.Library.Kind': 'native_pan', 'Bobbi.Library.Open': target})


def execute(handle, params):
    previous = _take_emby_page()
    action = params.get('action', 'root')
    widget = action == 'home_browse'
    if widget:
        if set(params) != {'action', 'source'}:
            raise LibraryError('INVALID_VALUE')
        action = 'browse'
    handoff = None
    if action.startswith('mounted_'):
        from bobbi_platform.mounted_catalog_ui import execute as mounted_execute
        return mounted_execute(handle, params, item)
    if action == 'manage':
        if set(params) - {'action', 'kind'}:
            raise LibraryError('INVALID_VALUE')
        manage_kind = params.get('kind')
        if manage_kind is None:
            xbmc.executebuiltin('RunScript(script.bobbi.setup,libraries)')
        elif manage_kind == 'media_server':
            xbmc.executebuiltin('RunScript(script.bobbi.setup,accounts,servers)')
        elif manage_kind == 'drives':
            from bobbi_platform.pan_ui import manage
            manage(xbmcgui.Dialog())
        elif manage_kind == 'cd2':
            from bobbi_platform.library_ui import open_existing_cd2
            open_existing_cd2()
        else:
            raise LibraryError('INVALID_VALUE')
        if handle >= 0:  # Compatibility for previously saved folder URLs.
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    if action == 'pan_catalog' and handle < 0 and set(params) == {'action', 'entry'}:
        from bobbi_platform.pan_directory_ui import add_folder
        return add_folder(params['entry'])
    if action in ('native_files', 'pan_folder') and handle >= 0:
        from bobbi_platform.pan_directory_ui import execute as drives
        _media_cards(handle)
        return drives(handle, params, item, route)
    if action == 'native_files' and params == {'action': action}:
        # Older saved RunPlugin actions do not have a directory handle.
        from bobbi_platform.pan_ui import choose_files
        choose_files(xbmcgui.Dialog())
        return
    store = None
    try:
        binding = ProfileBinding()
        rows = []
        stopped = xbmc.Monitor().abortRequested
        observed = None
        def current():
            if not binding.is_current():
                return False
            try:
                return observed is None or store.source_snapshot(observed[0].id) == observed
            except LibraryError:
                return False
        listing_owner = DirectoryDelivery(
            lambda batch: xbmcplugin.addDirectoryItems(handle, batch, len(batch)),
            lambda ok: xbmcplugin.endOfDirectory(handle, succeeded=ok, cacheToDisc=False),
            stopped, current, probe=lambda: xbmcplugin.addDirectoryItems(handle, [], 0))
        aborted = listing_owner.cancelled
        if params == {'action': 'home_drives'}:
            return listing_owner.publish([_drives_card()])
        store = ProfileRegistryGate.for_binding(binding).open()
        binding.require_current()
        category = _tr(32000, '云盘与片库', 'Cloud & Libraries')
        if action == 'root':
            if set(params) - {'action', 'kind'}:
                raise LibraryError('INVALID_VALUE')
            kind_filter = params.get('kind')
            profile = profile_tag(binding.root())
            if kind_filter is None:
                rows.append(item(_tr(32001, '管理片库来源', 'Manage Library Sources'), route(action='manage'), False, playable=False,
                                 label2=_tr(32002, '连接云盘账号、CD2 挂载与局域网共享', 'Connect cloud drives, CD2 mounts, and LAN shares'),
                                 properties={'Bobbi.Library.Manage': 'true'}))
                cards = store.catalog_cards()
                sources = store.directory_rows()
                sources.sort(key=lambda row: not cards.get(row[0].id, (False, ''))[0])
                for source, revision, _ in sources:
                    favourite, poster = cards.get(source.id, (False, ''))
                    rows.append(_source_row(source, revision, profile, favourite=favourite, poster=poster))
                rows.append(_drives_card())
                rows.append(item(_tr(32005, '影视海报库', 'Poster Library'), 'plugin://plugin.video.bobbi/?action=personal_catalog',
                    label2=_tr(32006, '已刮削电影、剧集与多版本片源', 'Indexed movies, series, and multi-release files'),
                    properties={'Bobbi.Library.Kind': 'personal_catalog'}))
            elif kind_filter == 'media_server':
                category = _tr(32013, '媒体服务器', 'Media Servers')
                rows.append(item(_tr(32014, '管理媒体服务器', 'Manage Media Servers'), route(action='manage', kind='media_server'), False, playable=False,
                                 label2=_tr(32015, '添加、核验或切换当前浏览的 Emby / Jellyfin / Plex 连接',
                                            'Add, verify, or switch Emby / Jellyfin / Plex connections'),
                                 properties={'Bobbi.Library.Manage': 'true'}))
                active_tag = _tr(32016, '当前浏览账号', 'Active Account')
                rows.extend(_source_row(source, revision, profile, badge=active_tag if active else '')
                            for source, revision, active in store.directory_rows(servers_only=True))
            else:
                raise LibraryError('INVALID_VALUE')
        elif action in (
            'browse', 'catalog_search', 'play', 'play_pointer',
            'emby_page', 'emby_play', 'emby_search', 'emby_mark', 'emby_jump', 'emby_limit_notice',
            't4_site', 't4_cat', 't4_search', 't4_detail', 't4_play', 't4_line_queue',
        ):
            source_id = params.get('source', '')
            if action in ('play', 'play_pointer', 'catalog_search', 'browse'):
                source, revision = store.source_snapshot(source_id)
            else:
                source = store.get(source_id)
            if widget and source.kind != 'catalog':
                # Even local-looking VFS paths may be network mounts. Open them on selection only.
                rows = [item(source.name, route(action='browse', source=source.id))]
                return listing_owner.publish(rows)
            searched = action == 'catalog_search'
            if searched:
                term = params.get('q', '')
                if (set(params) - {'action', 'source', 'rev', 'q', 'offset'} or source.kind != 'catalog'
                        or not isinstance(term, str) or not 1 <= len(term.strip()) <= 120
                        or not term.isprintable() or revision != params.get('rev')):
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            if action.startswith('emby_') or (action == 'browse' and source.kind == 'media_server'
                                              and source.password):
                from bobbi_platform.emby_dynamic import execute as online
                if action in ('browse', 'emby_page', 'emby_search'):
                    _media_cards(handle)
                return online(handle, params, store, item, binding=binding, previous=previous)
            if action.startswith('t4_') or (action == 'browse' and source.kind == 't4'):
                from bobbi_platform.t4_ui import execute_directory as t4_directory
                return t4_directory(handle, params, store, item, binding=binding)
            if source.kind == 'media_server':
                if action != 'browse' or set(params) - {'action', 'source'}:
                    raise LibraryError('INVALID_VALUE')
                from bobbi_platform.server_ui import browse as browse_server
                browse_server(xbmcgui.Dialog(), source)
                if handle >= 0:
                    xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
                return
            if source.kind == 'vfs':
                if 'rev' in params and params['rev'] != revision:
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                observed = source, revision
            relative = relative_path(params.get('relative', ''))
            category = source.name + (' / ' + relative if relative else '')
            if action in ('play', 'play_pointer'):
                request = uuid4().hex
                xbmcgui.Window(10000).setProperty(SELECTION, request)
                if action == 'play_pointer':
                    from bobbi_platform.source_pointers import read
                    from bobbi_platform.source_streams import local_media_url
                    from bobbi_platform.owned_playback import library_source_scope, reserve_playback
                    from bobbi_core.playback_request import SelectionChanged
                    binding.require_current()
                    from bobbi_core.typed_ref import digest
                    _, observation = read(source, relative)
                    if not binding.is_current() or store.source_snapshot(source.id) != (source, revision):
                        raise LibraryError('SOURCE_STREAM_CHANGED')
                    src_scope = library_source_scope(source.id, revision)
                    with reserve_playback(
                        f'strm://{source.id}/{relative}',
                        src_scope,
                        binding=binding,
                        request_id=request,
                        allow_starting=True,
                    ) as reservation:
                        result = reservation.host_call('source_stream_open', dict(
                            source_id=source.id,
                            generation=revision,
                            request_id=request,
                            selection=dict(kind='strm', relative=relative, observation=observation),
                        ), timeout=18)
                        url = local_media_url(result)
                        title = relative.rsplit('/', 1)[-1][:-5]
                        try:
                            reservation.submit(
                                handle,
                                url,
                                title=title,
                                source_meta={
                                    'provider': 'strm',
                                    'source_id': source.id,
                                    'source_generation': revision,
                                    'item_id': relative[:256],
                                    'content_fingerprint': digest(relative, observation),
                                    'identity_mode': str(result.get('identity_mode', 'strong_etag')),
                                },
                                directory_relative=relative,
                                start_over=params.get('start_over') == 'true',
                                ready=lambda: (
                                    not xbmc.Monitor().abortRequested()
                                    and xbmcgui.Window(10000).getProperty(SELECTION) == request
                                    and binding.is_current()
                                    and store.source_snapshot(source.id) == (source, revision)
                                ),
                            )
                        except SelectionChanged:
                            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
                    return
                elif source.kind == 'catalog':
                    from bobbi_core.catalog_exchange import entry_key
                    if 'key' in params:
                        if set(params) != {'action','source','key'}:raise LibraryError('INVALID_VALUE')
                        chosen = next((e for e in source.items if entry_key(source.id,e)==params['key']),None)
                    else:
                        chosen = next((entry for entry in source.items if entry.id == params.get('entry')), None)
                    if chosen is None:
                        raise LibraryError('SOURCE_NOT_FOUND')
                    url, title = chosen.url, chosen.title
                else:
                    # A forged route must not invoke a script/.strm even if
                    # that file is present beneath a user-selected directory.
                    if not relative:
                        raise LibraryError('INVALID_MEDIA_URL')
                    url, title = joined_path(source, relative), relative.rsplit('/', 1)[-1]
                    if not directory_items([], [title]):
                        from bobbi_platform.library_listing import verify_disc
                        verify_disc(url)
                from bobbi_platform.kodi import standard_handoff
                from bobbi_platform.playback import selected_identity
                identity = selected_identity(source.id + '\n' + url)
                def ready():
                    return (not xbmc.Monitor().abortRequested()
                            and xbmcgui.Window(10000).getProperty(SELECTION) == request
                            and store.source_snapshot(source.id) == (source, revision)
                            and binding.is_current())
                if source.kind == 'vfs' and (binding.root() / 'runtime.json').is_file():
                    from bobbi_platform.directory_playback import open_unindexed
                    open_unindexed(binding, source, revision, relative, handle, request, ready,
                                   params.get('start_over') == 'true')
                    return
                handoff = standard_handoff(identity, handle, ready=ready)
                value = {'url': url, 'title': title}
                result = handoff.submit(identity, value)
                if not result['opened']:
                    xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
                return
            try:
                offset = int(params.get('offset', '0'))
            except ValueError:
                raise LibraryError('INVALID_VALUE') from None
            after = params.get('after', '')
            network = source.kind == 'vfs' and urlsplit(source.location).scheme in ('smb', 'nfs', 'dav', 'davs')
            if after and (source.kind != 'vfs' or network
                          or after[0] not in 'df' or not relative_path(after[1:]) or '/' in after or not offset):
                raise LibraryError('INVALID_VALUE')
            if offset < 0 or (offset >= MAX_DIRECTORY_ITEMS and not after) or (not network and offset % PAGE_SIZE):
                raise LibraryError('INVALID_VALUE')
            page = slice(0, PAGE_SIZE) if after else slice(offset, offset + PAGE_SIZE)
            next_offset = None
            if source.kind == 'catalog':
                needle = term.strip().casefold() if searched else ''
                listing = ([e for e in source.items if needle in e.title.casefold()]
                           if searched else source.items)
                for entry in listing[page]:
                    if aborted():
                        break
                    label = entry.title + (' (%d)' % entry.year if entry.year else '')
                    rows.append(item(label, route(action='play', source=source.id, entry=entry.id), False,
                                     info=file_info(entry.size, entry.modified)))
            else:
                path = joined_path(source, relative)
                # Kodi's exists() treats slashless paths as files. Nested
                # folders must keep directory syntax, including local FUSE.
                if not path.endswith(('/', '\\')):
                    path += '\\' if '\\' in path else '/'
                remote = None
                if network:
                    from bobbi_platform.shared_directory import read_page
                    remote = read_page(binding, source.id, revision, relative, offset, PAGE_SIZE, aborted)
                if remote is not None:
                    listing, metadata, next_offset = remote
                    page = slice(0, PAGE_SIZE)
                else:
                    if not xbmcvfs.exists(path):
                        raise LibraryError('SOURCE_UNAVAILABLE')
                    listing, metadata = listing_with_metadata(path, page, aborted, after=after)
                for folder, name in listing[page]:
                    if aborted():
                        break
                    child, card = file_card(path, relative, folder, name, metadata)
                    play_action = 'play_pointer' if name.lower().endswith('.strm') else 'play'
                    target = route(action='browse' if card['folder'] else play_action,
                                   source=source.id, rev=revision, relative=child)
                    rendered = item(target=target, **card)
                    if not card['folder'] and hasattr(rendered[1], 'addContextMenuItems'):
                        restart = route(action=play_action, source=source.id, rev=revision, relative=child, start_over='true')
                        rendered[1].addContextMenuItems([(_tr(None, '从头播放', 'Play from Beginning'),
                                                          'PlayMedia("' + restart + '")')])
                    rows.append(rendered)
            if not aborted() and (next_offset is not None or len(listing) > page.stop):
                more = dict(params) if searched else dict(action='browse', source=source.id, relative=relative)
                if source.kind == 'vfs':
                    more['rev'] = revision
                    if getattr(metadata, 'after', ''):
                        more['after'] = metadata.after
                rows.append(item(_tr(32009, '下一页', 'Next Page'), route(**dict(more, offset=next_offset or offset + PAGE_SIZE)),
                                 properties={'Bobbi.NextPage': 'true'}))
            if not listing and searched:
                category = source.name + ' · ' + _tr(None, '没有匹配的影片', 'No matching titles')
            elif not listing and not widget and not aborted():
                category += ' · ' + _tr(32010, '没有找到视频', 'No Videos Found')
        else:
            raise LibraryError('INVALID_VALUE')
        if aborted():
            return listing_owner.finish()
        xbmcplugin.setPluginCategory(handle, category)
        xbmcplugin.setContent(handle, 'files')
        if rows and not widget:
            _media_cards(handle)
        return listing_owner.publish(rows)
    except (LibraryError, OSError, RuntimeError, ValueError):
        if widget:
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
            return
        if action in ('play', 'play_pointer', 'emby_play', 't4_play') and (handoff is None or handoff.state in ('selected', 'cancelled')):
            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
        raise
    finally:
        if store is not None:
            store.close()


if __name__ == '__main__':
    handle = int(sys.argv[1])
    query = {}
    try:
        query = dict(parse_qsl(sys.argv[2].lstrip('?'), keep_blank_values=True, max_num_fields=8))
        _dispatch(handle, query)
    except (LibraryError, OSError, RuntimeError, ValueError) as error:
        _take_emby_page()
        xbmc.log('[bobbi] library operation failed: ' + type(error).__name__, xbmc.LOGWARNING)
        if not xbmc.Monitor().abortRequested():
            from bobbi_platform.library_ui import message
            title = _tr(32012, '片库暂时不可用', 'Library Temporarily Unavailable')
            dialog = xbmcgui.Dialog()
            if handle >= 0 and query.get('action') in ('browse', 'native_files', 'pan_folder', 'play', 'play_pointer'):
                # A remote Files.GetDirectory request must not wait for a TV acknowledgement.
                notify = getattr(dialog, 'notification', None)
                if notify:
                    notify(title, message(error))
            else:
                dialog.ok(title, message(error))
        # No alternate source or playback retry after an uncertain submission.
        if handle >= 0 and query.get('action') not in ('play', 'play_pointer', 'emby_play', 'emby_mark', 't4_play'):
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
