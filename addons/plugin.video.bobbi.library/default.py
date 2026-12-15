"""Unified user-library entrypoint. All writes affect bobbi local settings only."""
import sys
import json
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4
import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs
from bobbi_platform.library_ui import registry, message
from bobbi_platform.libraries import (LibraryError, MAX_DIRECTORY_ITEMS, directory_items,
                                      joined_path, relative_path)
from bobbi_platform.kodi import standard_handoff
from bobbi_platform.playback import selected_identity
from bobbi_platform.library_listing import source_presentation, native_listing, local_listing, file_info

PAGE_SIZE = 200
SELECTION = 'bobbi.portable_selection'
_CARD_DIRECTORIES = frozenset({
    'root', 'browse', 'catalog_search', 'emby_page', 'emby_search',
    't4_site', 't4_cat', 't4_search', 't4_detail',
})


def _media_cards(handle):
    setter = getattr(xbmcplugin, 'setProperty', None)
    if handle >= 0 and callable(setter):
        setter(handle, 'Bobbi.MediaCards', 'true')


def _first_card(ticket):
    # endOfDirectory hands the list to Kodi before its video panel has necessarily
    # switched directories. Yield at most two GUI turns, without a timer or service.
    monitor = xbmc.Monitor()
    for turn in range(3):
        if monitor.abortRequested():
            return
        if xbmc.getInfoLabel('Container.Property(Bobbi.FirstCard)') == ticket:
            # Never override a restored position, a dialog, or a user's later move
            # to the parent card. A different request owns a different ticket.
            # A newly submitted search may still have the query field focused.
            # Cancel and unchanged terms produce no new directory or ticket.
            if xbmc.getCondVisibility(
                'Window.IsActive(videos) + !System.HasModalDialog + !Container.IsUpdating + '
                '[Control.HasFocus(50) | [Control.HasFocus(9241) + !String.IsEmpty(Container.Property(Bobbi.SearchTerm))]] + '
                'Integer.IsGreater(Container(50).NumItems,0) + '
                'String.IsEqual(Container.Property(Bobbi.MediaCards),true) + '
                'String.IsEqual(Container.Property(Bobbi.FirstCard),' + ticket + ')'
            ):
                if xbmc.getCondVisibility('ListItem.IsParentFolder'):
                    xbmc.executebuiltin('SetFocus(50,1,absolute)')
                elif xbmc.getCondVisibility('Control.HasFocus(9241)'):
                    xbmc.executebuiltin('SetFocus(50)')
            return
        if turn < 2:
            xbmc.executebuiltin('noop', True)


def _dispatch(handle, params):
    ticket = None
    action = params.get('action', 'root')
    if (handle >= 0 and action in _CARD_DIRECTORIES and 'pick' not in params and hasattr(xbmcplugin, 'setProperty')
            and xbmc.getSkinDir() == 'skin.bobbi.cinema'):
        ticket = uuid4().hex
        xbmcplugin.setProperty(handle, 'Bobbi.FirstCard', ticket)
    execute(handle, params)
    if ticket:
        try:
            _first_card(ticket)
        except RuntimeError:
            # The window may have closed after the listing was delivered.
            return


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
    row = xbmcgui.ListItem(label=label)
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
    row.setContentLookup(False)
    row.setArt({'icon': 'DefaultFolder.png' if folder or not playable else 'DefaultVideo.png', **(art or {})})
    if not folder:
        # Kodi executes nonfolder, nonplayable plugin items as script actions.
        # A modal menu is not a directory and must not cancel a fake listing.
        row.setProperty('IsPlayable', 'true' if playable else 'false')
    return target, row, folder


def listing_with_metadata(path):
    # Kodi already obtains size/date while listing SMB/NFS/WebDAV. A single
    # native listing replaces listdir + up to 200 separate remote Stat calls.
    if urlsplit(path).scheme not in ('smb', 'nfs', 'dav', 'davs'):
        try:
            return local_listing(path)
        except LibraryError:
            raise
        except OSError:
            pass
    try:
        response = json.loads(xbmc.executeJSONRPC(json.dumps(dict(jsonrpc='2.0', id=1,
            method='Files.GetDirectory', params=dict(directory=path, media='files',
                properties=['size', 'lastmodified'], limits=dict(start=0, end=MAX_DIRECTORY_ITEMS + 1))))))
        return native_listing(response, path)
    except LibraryError:
        raise
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return directory_items(*xbmcvfs.listdir(path), pointers=True), {}


def execute(handle, params):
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
        else:
            raise LibraryError('INVALID_VALUE')
        if handle >= 0:  # Compatibility for previously saved folder URLs.
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    if action == 'native_files':
        from bobbi_platform.pan_ui import choose_files
        choose_files(xbmcgui.Dialog())
        if handle >= 0:
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    store = None
    try:
        store = registry(xbmcvfs.translatePath)
        rows = []
        category = _tr(32000, '云盘与片库', 'Cloud & Libraries')
        if action == 'root':
            if set(params) - {'action', 'kind'}:
                raise LibraryError('INVALID_VALUE')
            kind_filter = params.get('kind')
            if kind_filter is None:
                rows.append(item(_tr(32001, '管理片库来源', 'Manage Library Sources'), route(action='manage'), False, playable=False,
                                 label2=_tr(32002, '连接云盘账号、CD2 挂载与局域网共享', 'Connect cloud drives, CD2 mounts, and LAN shares'),
                                 properties={'Bobbi.Library.Manage': 'true'}))
                cards = store.catalog_cards()
                for source in sorted(store.sources(), key=lambda s: not cards.get(s.id, (False, ''))[0]):
                    kind, label2 = source_presentation(source)
                    favourite, poster = cards.get(source.id, (False, ''))
                    if favourite:
                        label2 = _tr(None, '已收藏', 'Favourite') + ' · ' + label2
                    row = item(source.name, route(action='browse', source=source.id),
                                     folder=(source.kind != 'media_server' or
                                             source.metadata.get('provider') == 'emby'), playable=False,
                                     label2=label2, properties={'Bobbi.Library.Kind': kind})
                    if poster:
                        row[1].setArt({'thumb': poster, 'poster': poster})
                    rows.append(row)
                rows.append(item(_tr(32003, '我的网盘', 'Personal Cloud Drives'), route(action='native_files'), False, playable=False,
                    label2=_tr(32004, '浏览已连接的网盘，或使用已有 CD2 挂载', 'Browse connected cloud drives or existing CD2 mounts'),
                    properties={'Bobbi.Library.Kind': 'native_pan'}))
                rows.append(item(_tr(32005, '影视海报库', 'Poster Library'), 'plugin://plugin.video.bobbi/?action=personal_catalog',
                    label2=_tr(32006, '已刮削电影、剧集与多版本片源', 'Indexed movies, series, and multi-release files'),
                    properties={'Bobbi.Library.Kind': 'personal_catalog'}))
            elif kind_filter == 'media_server':
                category = _tr(32013, '媒体服务器', 'Media Servers')
                active_emby = store.emby_binding()[0]
                rows.append(item(_tr(32014, '管理媒体服务器', 'Manage Media Servers'), route(action='manage', kind='media_server'), False, playable=False,
                                 label2=_tr(32015, '添加、核验或切换当前浏览的 Emby / Jellyfin / Plex 连接',
                                            'Add, verify, or switch Emby / Jellyfin / Plex connections'),
                                 properties={'Bobbi.Library.Manage': 'true'}))
                active_tag = _tr(32016, '当前浏览账号', 'Active Account')
                for source in store.sources():
                    if source.kind != 'media_server':
                        continue
                    kind, label2 = source_presentation(source)
                    if (source.metadata.get('provider') == 'emby'
                            and active_emby is not None and active_emby.id == source.id):
                        label2 = (label2 + ' · ' + active_tag) if label2 else active_tag
                    rows.append(item(source.name, route(action='browse', source=source.id),
                                     folder=source.metadata.get('provider') == 'emby', playable=False,
                                     label2=label2, properties={'Bobbi.Library.Kind': kind}))
            else:
                raise LibraryError('INVALID_VALUE')
        elif action in (
            'browse', 'catalog_search', 'play', 'play_pointer',
            'emby_page', 'emby_play', 'emby_search', 'emby_mark', 'emby_jump', 'emby_limit_notice',
            't4_site', 't4_cat', 't4_search', 't4_detail', 't4_play', 't4_line_queue',
        ):
            source = store.get(params.get('source', ''))
            if widget and source.kind != 'catalog':
                # Even local-looking VFS paths may be network mounts. Open them on selection only.
                rows = [item(source.name, route(action='browse', source=source.id))]
                xbmcplugin.addDirectoryItems(handle, rows, len(rows))
                xbmcplugin.endOfDirectory(handle, cacheToDisc=False)
                return
            searched = action == 'catalog_search'
            if searched:
                term = params.get('q', '')
                if (set(params) - {'action', 'source', 'rev', 'q', 'offset'} or source.kind != 'catalog'
                        or not isinstance(term, str) or not 1 <= len(term.strip()) <= 120
                        or not term.isprintable() or store.source_snapshot(source.id) != (source, params.get('rev'))):
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            if action.startswith('emby_') or (action == 'browse' and source.kind == 'media_server'
                                              and source.metadata.get('provider') == 'emby'):
                from bobbi_platform.emby_dynamic import execute as online
                if action in ('browse', 'emby_page', 'emby_search'):
                    _media_cards(handle)
                return online(handle, params, store, item)
            if action.startswith('t4_') or (action == 'browse' and source.kind == 't4'):
                from bobbi_platform.t4_ui import execute_directory as t4_directory
                return t4_directory(handle, params, store, item)
            if source.kind == 'media_server':
                if action != 'browse' or set(params) - {'action', 'source'}:
                    raise LibraryError('INVALID_VALUE')
                from bobbi_platform.server_ui import browse as browse_server
                browse_server(xbmcgui.Dialog(), source)
                if handle >= 0:
                    xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
                return
            relative = relative_path(params.get('relative', ''))
            category = source.name + (' / ' + relative if relative else '')
            if action in ('play', 'play_pointer'):
                request = uuid4().hex
                xbmcgui.Window(10000).setProperty(SELECTION, request)
                revision = None
                if action == 'play_pointer':
                    from bobbi_platform.source_pointers import read
                    from bobbi_platform.source_streams import local_media_url
                    from bobbi_platform.paths import ProfileBinding
                    from bobbi_platform.owned_playback import library_source_scope, reserve_playback
                    from bobbi_core.playback_request import SelectionChanged
                    binding = ProfileBinding()
                    current, revision = store.source_snapshot(source.id)
                    if current != source:
                        raise LibraryError('SOURCE_STREAM_CHANGED')
                    target, observation = read(source, relative)
                    origin = urlsplit(target)
                    if not xbmcgui.Dialog().yesno(
                        _tr(32007, '播放 STRM 指向的媒体？', 'Play Media Referenced by STRM?'),
                        _tr(32008, '将连接 %s://%s，不会发送片库账号密码。',
                            'Will connect to %s://%s without sending library credentials.') % (origin.scheme, origin.netloc),
                    ):
                        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
                        return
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
                                    'identity_mode': str(result.get('identity_mode', 'strong_etag')),
                                },
                                start_over=True,
                                ready=lambda: (
                                    not xbmc.Monitor().abortRequested()
                                    and xbmcgui.Window(10000).getProperty(SELECTION) == request
                                    and binding.is_current()
                                    and store.source_snapshot(source.id) == (source, revision)
                                ),
                            )
                        except SelectionChanged:
                            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
                    return
                elif source.kind == 'catalog':
                    from bobbi_platform.paths import ProfileBinding
                    from bobbi_core.catalog_exchange import entry_key
                    binding = ProfileBinding()
                    current, revision = store.source_snapshot(source.id)
                    if current != source:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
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
                    if not relative or not directory_items([], [relative.rsplit('/', 1)[-1]]):
                        raise LibraryError('INVALID_MEDIA_URL')
                    url, title = joined_path(source, relative), relative.rsplit('/', 1)[-1]
                identity = selected_identity(source.id + '\n' + url)
                def ready():
                    return (not xbmc.Monitor().abortRequested()
                            and xbmcgui.Window(10000).getProperty(SELECTION) == request
                            and (store.get(source.id) == source if revision is None else
                                 binding.is_current() and store.source_snapshot(source.id) == (source, revision)))
                handoff = standard_handoff(identity, handle, ready=ready)
                value = {'url': url, 'title': title}
                if action == 'play_pointer':
                    value['_bobbi_start_over'] = True
                result = handoff.submit(identity, value)
                if not result['opened']:
                    xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
                return
            try:
                offset = int(params.get('offset', '0'))
            except ValueError:
                raise LibraryError('INVALID_VALUE') from None
            if offset < 0 or offset >= MAX_DIRECTORY_ITEMS or offset % PAGE_SIZE:
                raise LibraryError('INVALID_VALUE')
            if source.kind == 'catalog':
                listing = ([e for e in source.items if term.strip().casefold() in e.title.casefold()]
                           if searched else source.items)
                for entry in listing[offset:offset + PAGE_SIZE]:
                    label = entry.title + (' (%d)' % entry.year if entry.year else '')
                    rows.append(item(label, route(action='play', source=source.id, entry=entry.id), False,
                                     info=file_info(entry.size, entry.modified)))
            else:
                path = joined_path(source, relative)
                # Kodi's exists() treats slashless paths as files. Nested
                # folders must keep directory syntax, including local FUSE.
                if not path.endswith(('/', '\\')):
                    path += '\\' if '\\' in path else '/'
                if not xbmcvfs.exists(path):
                    raise LibraryError('SOURCE_UNAVAILABLE')
                listing, metadata = listing_with_metadata(path)
                artwork = getattr(metadata, 'artwork', {})
                for folder, name in listing[offset:offset + PAGE_SIZE]:
                    child = relative + '/' + name if relative else name
                    play_action = 'play_pointer' if name.lower().endswith('.strm') else 'play'
                    rows.append(item(name, route(action='browse' if folder else play_action,
                        source=source.id, relative=child), folder, info=metadata.get(name) if not folder else None,
                        art=artwork.get(name)))
            if len(listing) > offset + PAGE_SIZE:
                more = dict(params) if searched else dict(action='browse', source=source.id, relative=relative)
                rows.append(item(_tr(32009, '下一页', 'Next Page'), route(**dict(more, offset=offset + PAGE_SIZE)),
                                 properties={'Bobbi.NextPage': 'true'}))
            if not listing and searched:
                category = source.name + ' · ' + _tr(None, '没有匹配的影片', 'No matching titles')
            elif not listing and not widget:
                xbmcgui.Dialog().ok(
                    _tr(32010, '没有找到视频', 'No Videos Found'),
                    _tr(32011, '目录可能为空或无法读取。请到“管理片库来源”检查连接。',
                        'Folder may be empty or unreadable. Check the connection in "Manage Library Sources".'),
                )
        else:
            raise LibraryError('INVALID_VALUE')
        if xbmc.Monitor().abortRequested():
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
            return
        xbmcplugin.setPluginCategory(handle, category)
        xbmcplugin.setContent(handle, 'files')
        if rows and not widget:
            _media_cards(handle)
        xbmcplugin.addDirectoryItems(handle, rows, len(rows))
        xbmcplugin.endOfDirectory(handle, cacheToDisc=False)
    except (LibraryError, OSError, RuntimeError, ValueError):
        if widget:
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
            return
        if action in ('play', 'play_pointer', 'emby_play', 't4_play') and (handoff is None or handoff.state in ('selected', 'cancelled')):
            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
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
        xbmc.log('[bobbi] library operation failed: ' + type(error).__name__, xbmc.LOGWARNING)
        xbmcgui.Dialog().ok(_tr(32012, '片库暂时不可用', 'Library Temporarily Unavailable'), message(error))
        # No alternate source or playback retry after an uncertain submission.
        if handle >= 0 and query.get('action') not in ('play', 'play_pointer', 'emby_play', 'emby_mark', 't4_play'):
            xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
