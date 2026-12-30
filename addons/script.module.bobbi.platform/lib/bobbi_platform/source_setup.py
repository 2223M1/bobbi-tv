"""Task-oriented setup. Reuse the same readers, credential dialogs and save checks."""
from hashlib import sha256
from urllib.parse import urlsplit

from bobbi_core import source_intake, t4
from bobbi_core.library_contract import LibraryError, MAX_CATALOG_BYTES, import_catalog
from . import library_ui, t4_ui
from .account_dialog import profile_dialog
from .i18n import tr
from .paths import ProfileBinding
from .source_library_ui import operation

_ICONS = {'paste':'plus', 'phone_catalog':'control-center', 'server':'tv', 'cloud':'cloud',
          'folder':'folder', 'file':'download', 'manual':'sliders', 'local':'puzzle',
          'smb':'drive', 'nfs':'drive-outline', 'webdav':'cloud-outline', 'cd2':'stack',
          'library':'search', 'discover':'search', 'browse_zeroconf':'drive-outline', 'retry':'refresh'}


def _t(zh, en):
    return tr(None, zh, en)


def _pick(dialog, heading, rows, focus=None):
    keys = [row[0] for row in rows]
    index = keys.index(focus) if focus in keys else -1
    try:
        import xbmcgui
        items = []
        for key, title, detail in rows:
            item = xbmcgui.ListItem(label=title, label2=detail, offscreen=True)
            item.setArt({'icon': 'bobbi/glass/icons/' + _ICONS.get(key, 'tv') + '.png'})
            items.append(item)
        selected = dialog.select(heading, items, preselect=index, useDetails=True)
    except (ImportError, AttributeError, TypeError):
        selected = dialog.select(heading, [row[1] for row in rows])
    return keys[selected] if 0 <= selected < len(keys) else None


def personal_source(raw, name, origin=''):
    from bobbi_core.catalog_exchange import from_file
    if origin and not name.lower().endswith('.xlsx') and t4.document(raw).get('schema') == 'bobbi-library-v1':
        return import_catalog(raw, source_id=sha256(('url-catalog\n' + origin).encode()).hexdigest()[:32])
    return from_file(raw, name)


def _catalog(dialog, store, binding, raw, name, origin=''):
    from .catalog_transfer import import_source, snapshot
    source = personal_source(raw, name, origin)
    expected = snapshot(store, source.id)
    if expected[0] and expected[0].kind != 'catalog':
        raise LibraryError('CATALOG_AUTHORITY_CHANGED')
    return import_source(dialog, store, source, expected, binding.require_current)


def from_file(dialog, vfs, store, binding):
    path = dialog.browse(1, _t('选择片库或订阅文件', 'Choose a library or subscription file'),
                         'files', mask='.json|.xlsx|.txt|.png')
    if not path:
        return False
    f = vfs.File(path)
    try:
        raw = bytes(f.readBytes(MAX_CATALOG_BYTES + 1))
    finally:
        f.close()
    binding.require_current()
    if source_intake.personal(raw, path):
        return _catalog(dialog, store, binding, raw, path)
    return t4_ui.save_config(dialog, store, binding, raw, '', '', (None, None), None, operation)


def _server(dialog, store, kind, address, binding):
    from . import server_ui
    if kind == 'server' and address:
        # An imported link may only point at the shared web client or port.
        # A positive public response saves a provider prompt. Never infer from port alone.
        from .nearby_servers import identify
        binding.require_current()
        try:
            row = operation(lambda end, stop: identify(address, end, stop),
                            heading=_t('识别媒体服务器', 'Identify media server'),
                            message_text=urlsplit(address).netloc)
        except (LibraryError, OSError, RuntimeError):
            row = False
        if row is None:
            return False
        binding.require_current()
        if row and row.provider:
            return server_ui.add(dialog, store, address=row.address, selected=row.provider, quick=True,
                                 current=binding.require_current, discovered=row)
    if kind == 'server':
        names = ['Emby', 'Jellyfin', 'Plex']
        pick = dialog.select(_t('选择媒体服务器', 'Choose a media server'), names)
        if not 0 <= pick < len(names):
            return False
        kind = names[pick].lower()
    binding.require_current()
    return server_ui.add(dialog, store, address=address, selected=kind, quick=True,
                         current=binding.require_current)


def connect(dialog, store, binding, kind, address, source_store=None):
    """Continue an approved setup on TV. Always collect credentials separately."""
    binding.require_current()
    if kind == 'url':
        return _subscription(dialog, store, binding, address, source_store)
    if kind in ('emby', 'jellyfin', 'plex', 'server'):
        return _server(dialog, store, kind, address, binding)
    if kind == 'alist':
        kind = 'webdav'
    if kind in ('smb', 'nfs', 'webdav'):
        dialog = profile_dialog(dialog, binding)
        source = library_ui._network(dialog, kind, address=address)
        return library_ui.confirm_folder(dialog, store, source, binding.require_current)
    if kind == 'code':
        from .catalog_transfer import transfer
        return transfer(dialog, store, code=address, current=binding.require_current)
    if kind == 'library':
        from .source_library_ui import add
        if not dialog.yesno(_t('连接这个源库？', 'Connect this source library?'),
                            urlsplit(address).netloc + '\n' + _t('连接后会在这里搜索影片。', 'Include this library in searches.')):
            return False
        binding.require_current()
        return add(dialog, store, source_store=source_store, address=address)
    if kind == 'video':
        name = dialog.input(_t('影片名称', 'Video title'))
        if not name:
            return False
        from bobbi_core.t4 import compact
        raw = compact(dict(schema='bobbi-library-v1', name=name,
                           items=[dict(id='1', title=name, url=address)])).encode()
        return _catalog(dialog, store, binding, raw, 'video.json', address)
    raise LibraryError('INVALID_LOCATION')


def _other_address(dialog, store, binding, address, source_store):
    """A site root can be a catalog, a server or a subscription. Never guess a login."""
    parts = urlsplit(address)
    if parts.query:
        t4_ui._import_error(dialog, {'error_code':'INVALID_DOCUMENT'})
        return False
    rows = [('server', _t('媒体服务器', 'Media server'), 'Emby · Jellyfin'),
            ('webdav', _t('网盘或共享目录', 'Cloud or shared folder'), 'WebDAV · AList · OpenList')]
    if parts.scheme == 'https' and not parts.path.rstrip('/'):
        rows.append(('library', _t('在线源库', 'Online source library'), _t('加入影片搜索', 'Include in searches')))
    kind = _pick(dialog, _t('未识别到订阅，请选择连接方式', 'No subscription found. Choose a connection'), rows)
    return connect(dialog, store, binding, kind, address, source_store) if kind else False


def _subscription(dialog, store, binding, url, source_store):
    expected = t4_ui.import_snapshot(store, url)
    try:
        raw, effective = t4_ui._read_subscription(dialog, url)
    except LibraryError as exc:
        if (exc.code in ('T4_NETWORK', 'T4_AUTH') and not urlsplit(url).path.rstrip('/')
                and not urlsplit(url).query):
            return _other_address(dialog, store, binding, url, source_store)
        raise
    if raw is None:
        return False
    binding.require_current()
    name = source_intake.document_name(effective)
    if source_intake.personal(raw, name):
        return _catalog(dialog, store, binding, raw, name, url)
    if raw.lstrip()[:1] == b'<' or (not urlsplit(url).path.rstrip('/') and
                                    t4.diagnose_config(raw, effective).get('error_code') == 'T4_CONFIG'):
        return _other_address(dialog, store, binding, url, source_store)
    return t4_ui.save_config(dialog, store, binding, raw, effective, url, expected, expected[0], operation)


def _nearby(dialog, store, binding, handoff):
    from . import nearby_servers, server_ui
    while True:
        binding.require_current()
        found = operation(nearby_servers.find, heading=_t('查找媒体服务器', 'Find media servers'),
                          message_text=_t('正在查找局域网中的设备，按返回可取消。', 'Looking for nearby devices. Press Back to cancel.'))
        if found is None:
            return False
        binding.require_current()
        saved = [s for s in store.sources() if s.kind == 'media_server']
        choices = []
        for i, row in enumerate(found):
            provider = {'emby': 'Emby', 'jellyfin': 'Jellyfin', 'plex': 'Plex'}[row.provider]
            title = row.name.replace('[', '［').replace(']', '］')
            choices.append((str(i), title, provider + ' · ' + urlsplit(row.address).netloc))
        choices.extend([('manual', _t('手动输入地址', 'Enter address'), 'Emby · Jellyfin · Plex'),
                        ('retry', _t('重新查找', 'Search again'),
                         _t('请确认电视与服务器接入同一网络', 'Connect the TV and server to the same network'))])
        pick = _pick(dialog, _t('附近的服务器', 'Nearby servers') if found else
                     _t('未找到媒体服务器', 'No media servers found'), choices)
        if not pick:
            return False
        if pick == 'retry':
            continue
        if pick == 'manual':
            return _server(dialog, store, 'server', '', binding)
        row = found[int(pick)]
        binding.require_current()
        try:
            provider = operation(lambda end, stop: nearby_servers.verify(row, end, stop),
                                 heading=_t('连接服务器', 'Connect to server'),
                                 message_text=urlsplit(row.address).netloc)
        except (LibraryError, OSError, RuntimeError):
            dialog.ok(_t('未能确认服务器', 'Could not verify server'),
                      _t('服务器没有回应或身份已改变，请检查地址后重试。',
                         'The server did not respond or its identity changed. Check the address and try again.'))
            return False
        if not provider:
            return False
        binding.require_current()
        # Plex may have saved the secure plex.direct alias for the advertised IP.
        matches = [s for s in saved if (provider == 'plex' or s.location == row.address) and s.metadata['provider'] == provider
                   and s.metadata['server_id'] == row.identity]
        if matches:
            labels = [s.name for s in matches]
            labels.append(_t('添加其他账号', 'Add another account'))
            action = dialog.select(_t('选择账号', 'Choose an account'), labels)
            if not 0 <= action < len(labels):
                return False
            if action < len(matches):
                binding.require_current()
                saved_source = matches[action]
                if store.get(saved_source.id) != saved_source:
                    raise LibraryError('SOURCE_NOT_FOUND')
                if server_ui.browse(dialog, saved_source):
                    handoff.append('NAVIGATED')
                return False
        return server_ui.add(dialog, store, address=row.address, selected=provider, quick=True,
                             current=binding.require_current, discovered=row)


def _network_browser(dialog, store, binding, scheme):
    """Ask stock Kodi for a concrete share, never persist a discovery alias."""
    # An empty category includes Kodi's automatic network locations. "files"
    # only requests configured sources and may discard the starting URI.
    start = scheme + '://'
    dialog = profile_dialog(dialog, binding)
    path = dialog.browse(0, _t('选择共享文件夹', 'Choose a shared folder'), '', '', False, False, start)
    if not path or path == start:
        return False
    binding.require_current()
    if scheme == 'zeroconf' and path.startswith(start):
        dialog.ok(_t('请选择共享中的文件夹', 'Choose a folder inside the share'),
                  _t('先打开设备，再选取影片目录。也可以返回粘贴完整地址。',
                     'Open the device, then choose a video folder. You can also paste an address.'))
        return False
    root, user, password = library_ui.split_location(path)
    parts = urlsplit(root)
    allowed = ('smb', 'nfs', 'dav', 'davs') if scheme == 'zeroconf' else (scheme,)
    if parts.scheme not in allowed or not parts.hostname or not parts.path.strip('/'):
        raise LibraryError('INVALID_LOCATION')
    if parts.scheme in ('dav', 'davs') or user or password:
        # Discard credentials supplied by the browser. The shared flow asks
        # afresh and requires consent for any unencrypted WebDAV connection.
        source = library_ui.connect_share(dialog, root)
        binding.require_current()
    else:
        source = library_ui.vfs_source(parts.netloc[:80], root)
    return library_ui.confirm_folder(dialog, store, source, binding.require_current)


def _native_rows(local):
    rows = [
        ('paste', _t('粘贴地址或分享码', 'Paste a link or code'),
         _t('支持 Yatse 和 Kodi 官方遥控器的手机键盘', 'Use the Yatse or official Kodi Remote keyboard')),
        ('phone_catalog', _t('从手机上传文件', 'Upload a file from your phone'),
         _t('扫码上传片库或订阅文件，在电视上核对', 'Scan to upload a library or subscription file, then review on TV')),
        ('server', _t('连接媒体服务器', 'Connect a media server'), 'Emby · Jellyfin · Plex'),
        ('cloud', _t('登录网盘', 'Sign in to a cloud drive'),
         _t('选择网盘，扫码登录或管理账号', 'Choose a drive, sign in or manage accounts')),
        ('folder', _t('添加文件夹', 'Add a folder'),
         _t('本机、U 盘或家庭共享', 'This device, USB or home network')),
        ('file', _t('从文件导入', 'Import a file'),
         _t('选择片库表格或订阅配置', 'Library spreadsheet or subscription file')),
        ('browse_zeroconf', _t('浏览附近的共享', 'Find nearby shares'), 'SMB · NFS · WebDAV'),
        ('manual', _t('更多方式', 'More options'),
         _t('手动选择来源类型', 'Choose a source type manually')),
    ]
    if local:
        rows.insert(-1, ('local', _t('使用本机扩展', 'Use installed extension'),
                         _t('可添加 %d 个站点', '%d sites available') % len(local)))
    rows.insert(-1, ('discover', _t('查找媒体服务器', 'Find media servers'), 'Emby · Jellyfin · Plex'))
    return rows


def _selections(dialog, menu):
    """Continue after the first choice; remember a section only for this dialog session."""
    while menu.panels:
        if not menu.position:
            return
        yield menu.position[1]
        menu.select()
    rows, focus = _native_rows(menu.local), None
    while True:
        menu.binding.require_current()
        focus = _pick(dialog, _t('添加来源', 'Add source'), rows, focus)
        if not focus:
            return
        yield focus


def choose(dialog, vfs, store, source_store, handoff, *, menu=None):
    from .source_sections import AddMenu
    if menu is None:
        menu = AddMenu(ProfileBinding())
        menu.select()
    binding = menu.binding
    for focus in _selections(dialog, menu):
        binding.require_current()
        try:
            if focus == 'paste':
                # Prompt inside the plugin so the text never enters a RunPlugin URL.
                import xbmc
                xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)')
                handoff.append('NAVIGATED')
                return False
            elif focus == 'file':
                saved = from_file(dialog, vfs, store, binding)
            elif focus == 'local':
                raw = t4.compact({'sites': [dict(key=key, api='local', type=3) for key in menu.local]}).encode()
                saved = t4_ui.save_config(dialog, store, binding, raw, '', '', (None, None), None, operation)
            elif focus == 'discover':
                saved = _nearby(dialog, store, binding, handoff)
            elif focus in ('browse_smb', 'browse_nfs', 'browse_zeroconf'):
                saved = _network_browser(dialog, store, binding, focus[7:])
            elif focus in ('server', 'jellyfin', 'emby', 'plex'):
                saved = _server(dialog, store, focus, '', binding)
            elif focus == 'cloud':
                from .pan_ui import manage
                manage(dialog)
                return False
            else:
                kind = 'folder' if focus == 'local_folder' else focus
                if focus == 'folder':
                    ways = [('folder', _t('本机或 U 盘', 'Local or USB'), _t('浏览文件夹', 'Browse folders')),
                            ('smb', _t('家庭共享', 'Home share'), 'Windows · NAS · SMB'),
                            ('webdav', _t('网盘目录', 'Cloud folder'), 'WebDAV · AList · OpenList'),
                            ('nfs', _t('网络文件夹', 'Network folder'), 'Linux · NAS · NFS'),
                            ('saved_shares', _t('查找 Kodi 已保存的共享', 'Find saved Kodi shares'),
                             'SMB · NFS · WebDAV')]
                    if library_ui.cd2_mounts.discover():
                        ways.insert(0, ('cd2', _t('已连接的网盘', 'Mounted cloud drive'), 'CD2'))
                    kind = _pick(dialog, _t('文件夹在哪里？', 'Where is the folder?'), ways)
                    if not kind:
                        continue
                saved = library_ui.add_source(dialog, vfs, store, source_store=source_store,
                                              _handoff=handoff, kind_key=None if kind == 'manual' else kind)
            if saved or 'NAVIGATED' in handoff:
                return saved
        except LibraryError as exc:
            dialog.ok(_t('未添加来源', 'Source not added'), library_ui.message(exc))
    return False
