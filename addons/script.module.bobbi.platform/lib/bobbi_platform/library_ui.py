"""Kodi-native dialogs inherit the active cinema skin and remote navigation."""
from urllib.parse import urlsplit, urlencode, unquote
from . import cd2_mounts
from .account_dialog import profile_dialog
from .environment import private_path
from .i18n import action_labels, is_english, tr, toast
from .libraries import (ProfileRegistryGate, LibraryError, MAX_CATALOG_BYTES, import_catalog,
                        vfs_source, joined_path, directory_items, split_location)

ERRORS = {
    'INVALID_SPREADSHEET': '请选择单页 Excel 表格，首行填写“片名”和“直链”。',
    'CATALOG_AUTHORITY_CHANGED': '资料库已更改，请刷新后重试',
    'CATALOG_NOT_PORTABLE': '请选择使用长期直链的个人资料库。',
    'CATALOG_EXPORT_CONFLICT': '文件已存在，请换个目录。',
    'CATALOG_DAV_FAILED': '请检查 WebDAV 网络和目录权限。',
    'INVALID_LOCATION': '请按示例填写地址。',
    'INVALID_MEDIA_URL': '请输入不含账号密码的 HTTP 或 HTTPS 视频直链。',
    'INVALID_DOCUMENT': '请选择有效的 JSON 资料库文件。',
    'DUPLICATE_ITEM': '请移除重复条目后再导入。',
    'CATALOG_TOO_LARGE': '每份资料库最多 2 MB、2000 项。',
    'SOURCE_NOT_FOUND': '连接已更改，请刷新资料库。',
    'SOURCE_UNAVAILABLE': '请检查网络、账号和共享权限。',
    'DIRECTORY_TOO_LARGE': '文件太多，请选择子目录。',
    'TOO_MANY_SOURCES': '最多添加 32 个来源，请先移除一个。',
    'STORAGE_UNAVAILABLE': '保存失败，请稍后重试。',
    'UNKNOWN_STORAGE_VERSION': '请更新波比 TV 后再打开资料库。',
    'INVALID_SOURCE': '无法读取资料库，请检查来源。',
}

ERRORS_EN = {
    'INVALID_SPREADSHEET': 'Use one .xlsx sheet with title and url in the first row.',
    'CATALOG_AUTHORITY_CHANGED': 'Library changed. Refresh and try again.',
    'CATALOG_NOT_PORTABLE': 'Choose a personal library with permanent links.',
    'CATALOG_EXPORT_CONFLICT': 'File already exists. Choose another folder.',
    'CATALOG_DAV_FAILED': 'Check WebDAV connectivity and folder access.',
    'INVALID_LOCATION': 'Follow the address example.',
    'INVALID_MEDIA_URL': 'Use a direct HTTP or HTTPS video link without sign-in details.',
    'INVALID_DOCUMENT': 'Choose a valid JSON library file.',
    'DUPLICATE_ITEM': 'Remove duplicate items and import again.',
    'CATALOG_TOO_LARGE': 'Limit each library to 2 MB and 2,000 items.',
    'SOURCE_NOT_FOUND': 'Connection changed. Refresh the library.',
    'SOURCE_UNAVAILABLE': 'Check the network, account and sharing permissions.',
    'DIRECTORY_TOO_LARGE': 'Too many files. Select a subfolder.',
    'TOO_MANY_SOURCES': 'Limit of 32 sources. Remove one to continue.',
    'STORAGE_UNAVAILABLE': 'Save failed. Try again later.',
    'UNKNOWN_STORAGE_VERSION': 'Update Bobbi TV to open this library.',
    'INVALID_SOURCE': 'Cannot read the library. Check its sources.',
}


def message(error):
    from .source_media_http import MESSAGES, localized_message
    code = getattr(error, 'code', '')
    if code in MESSAGES:
        return localized_message(code)
    if is_english():
        return ERRORS_EN.get(code, 'Check the address, access and file format.')
    return ERRORS.get(code, '请检查地址、权限和文件格式。')


def registry(translate):
    return ProfileRegistryGate(private_path(translate)).open()


def registry_for(binding):
    """Use the root captured on entry, even if Kodi remaps special://profile."""
    binding.require_current()
    return registry(lambda _: binding.root())


def _cd2_source(dialog, store):
    en = is_english()
    mounts = cd2_mounts.discover()
    if not mounts:
        dialog.ok(
            tr(None, '找不到 CD2 网盘', 'No CD2 drives'),
            tr(None, '请先在 CloudDrive 中连接网盘。',
               'Connect a drive in CloudDrive first.'),
        )
        return None
    choice = dialog.select(tr(None, '选择 CD2 目录', 'Choose a CD2 folder'), list(mounts)) if len(mounts) > 1 else 0
    if choice < 0 or choice >= len(mounts):
        return None
    path = mounts[choice]
    sources = store.sources()
    source = next((row for row in sources if row.kind == 'vfs'
                   and row.location.rstrip('/') == path), None)
    # A mount can disappear while the selector is open. Do not
    # silently save a stale path or label an ordinary directory as live CD2.
    if path not in cd2_mounts.discover():
        dialog.ok(
            tr(None, 'CD2 目录已更改', 'CD2 folder changed'),
            tr(None, '请检查 CloudDrive 后重试。',
               'Check CloudDrive and try again.'),
        )
        return None
    if source is None:
        names = {row.name for row in sources}
        base_name = 'CD2 Drive' if en else 'CD2 网盘'
        name, suffix = base_name, 2
        while name in names:
            name, suffix = '%s %d' % (base_name, suffix), suffix + 1
        source = vfs_source(name, path)
        dialog.binding.require_current()
        store.save(source)
    return source


def open_existing_cd2(dialog=None):
    """Reuse the existing library owner; no alternate account or player stack."""
    import xbmc
    import xbmcgui
    dialog = dialog or xbmcgui.Dialog()
    if not xbmc.getCondVisibility('System.HasAddon(plugin.video.bobbi.library)'):
        dialog.ok(
            tr(None, '缺少资料库组件', 'Library unavailable'),
            tr(None, '请重新安装波比 TV。',
               'Reinstall Bobbi TV.'),
        )
        return False
    store = None
    binding = None
    try:
        dialog = profile_dialog(dialog)
        binding = dialog.binding
        store = registry_for(dialog.binding)
        source = _cd2_source(dialog, store)
        if source is None:
            return False
        target = 'plugin://plugin.video.bobbi.library/?' + urlencode(
            dict(action='browse', source=source.id))
    except (LibraryError, OSError, RuntimeError, ValueError) as error:
        if binding is None or binding.is_current():
            dialog.ok(tr(None, '无法打开 CD2 网盘', 'Cannot open CD2'), message(error))
        return False
    finally:
        if store is not None:
            store.close()
    if not binding.is_current():
        return False
    xbmc.executebuiltin('ActivateWindow(Videos,' + target + ',return)')
    return True


def open_library(dialog):
    """Open existing sources without requiring a native cloud account."""
    import xbmc
    if not xbmc.getCondVisibility('System.HasAddon(plugin.video.bobbi.library)'):
        dialog.ok(
            tr(None, '缺少资料库组件', 'Library unavailable'),
            tr(None, '请重新安装波比 TV。',
               'Reinstall Bobbi TV.'),
        )
        return False
    xbmc.executebuiltin('ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)')
    return True


def _credential_input(heading, *, hidden=False):
    """Return confirmed text (including empty), or None when cancelled."""
    import xbmc
    keyboard = xbmc.Keyboard('', heading, hidden)
    keyboard.doModal()
    return keyboard.getText() if keyboard.isConfirmed() else None


def _network_root(dialog, kind, location):
    if kind == 'webdav':
        if location.startswith('https://'):
            location = 'davs://' + location[8:]
        elif location.startswith('http://'):
            location = 'dav://' + location[7:]
    if '://' not in location:
        prefix = {'smb': 'smb://', 'nfs': 'nfs://', 'webdav': 'davs://'}[kind]
        location = prefix + location
    root, embedded_user, embedded_password = split_location(location)
    if urlsplit(root).scheme not in ({'dav', 'davs'} if kind == 'webdav' else {kind}):
        raise LibraryError('INVALID_LOCATION')
    return root, embedded_user, embedded_password


def _network(dialog, kind, previous=None, *, address=''):
    dialog = profile_dialog(dialog)
    location = address
    if not location:
        question = {
            'smb': (32104, 'NAS 地址和共享目录，例如 nas.local/Movies', 'NAS host and shared folder, e.g. nas.local/Movies'),
            'nfs': (32105, 'NFS 地址和导出目录，例如 nas.local/volume1/video', 'NFS host and export path, e.g. nas.local/volume1/video'),
            'webdav': (32106, 'WebDAV 地址，例如 https://nas.example/dav/', 'WebDAV URL, e.g. https://nas.example/dav/'),
        }[kind]
        location = dialog.input(tr(*question), defaultt=previous.location if previous else '')
        if not location:
            return None
    root, user, password = _network_root(dialog, kind, location)
    name = previous.name if previous else urlsplit(root).netloc[:80]
    if user or password:
        return vfs_source(name, root, user, password, source_id=previous.id if previous else None)
    if previous:
        name = dialog.input(tr(32107, '名称', 'Name'), defaultt=name)
    return _network_account(dialog, kind, root, name, previous) if name else None


def _network_account(dialog, kind, root, name, previous=None):
    username = password = ''
    if kind != 'nfs':
        credential_action = 1
        if previous:
            credential_action = dialog.select(
                tr(None, '连接账号', 'Connection Credentials'),
                [
                    tr(None, '使用当前账号', 'Use current account'),
                    tr(None, '修改账号密码', 'Change Username & Password'),
                    tr(None, '访客访问', 'Guest access'),
                ],
            )
            if credential_action < 0:
                return None
        if credential_action == 0:
            username, password = previous.username, previous.password
        elif credential_action == 1:
            username = dialog.ask(_credential_input, tr(None, '账号（访客留空）', 'Username (blank for guests)'))
            if username is None:
                return None
            if username:
                password = dialog.ask(_credential_input, tr(None, '密码', 'Password'), hidden=True)
                if password is None:
                    return None
    return vfs_source(name, root, username, password, source_id=previous.id if previous else None)


def paste_share(dialog, binding, kind, address):
    """A pasted address can be added as a guest in a single attended step."""
    from contextlib import closing

    dialog = profile_dialog(dialog, binding)
    kind = 'webdav' if kind == 'alist' else kind
    root, user, password = _network_root(dialog, kind, address)
    source = vfs_source(urlsplit(root).netloc[:80], root, user, password)
    with closing(registry_for(binding)) as store:
        return _save_folder(dialog, store, source, binding.require_current)


def _saved_share(dialog, binding):
    """Show only public locations. Bind credentials to the selected source."""
    from .kodi import rpc
    shares = {}
    for media in ('video', 'files'):
        binding.require_current()
        try:
            result = rpc('Files.GetSources', dict(media=media, limits=dict(start=0, end=64)))
            rows = result['sources']
        except (ImportError, AttributeError, KeyError, TypeError, ValueError, RuntimeError, OSError):
            continue
        binding.require_current()
        for row in rows[:64] if isinstance(rows, list) else ():
            try:
                root, user, password = split_location(row['file'])
                parts = urlsplit(root)
            except (KeyError, ValueError, TypeError):
                continue
            if parts.scheme not in ('smb', 'nfs', 'dav', 'davs') or not parts.path.strip('/'):
                continue
            label = parts.netloc + unquote(parts.path).rstrip('/')
            if not label.isprintable() or any(c in label for c in ('?', '#', '|', '@')):
                continue
            scheme = {'dav': 'WebDAV', 'davs': 'WebDAV HTTPS'}.get(parts.scheme, parts.scheme.upper())
            if root not in shares or user:
                shares[root] = (scheme + ' · ' + label.replace('[', '［').replace(']', '］'), user, password)
    binding.require_current()
    title = tr(None, 'Kodi 已保存的共享', 'Saved Kodi Shares')
    if not shares:
        dialog.ok(title, tr(None, '找不到共享，请手动输入地址。',
                            'No shares found. Enter the address manually.'))
        return None
    selected = dialog.select(title, [entry[0] for entry in shares.values()])
    if not 0 <= selected < len(shares):
        return None
    binding.require_current()
    root = list(shares)[selected]
    _, user, password = shares[root]
    return vfs_source(urlsplit(root).netloc[:80], root, user, password)


def connect_share(dialog, root):
    """Use a concrete, credential-free share selected in the current Kodi profile."""
    scheme = urlsplit(root).scheme
    return _network(dialog, 'webdav' if scheme in ('dav', 'davs') else scheme, address=root)


def _catalog(dialog, vfs, source_id=None):
    from bobbi_core.catalog_exchange import from_file
    path = dialog.browse(1, tr(None, '选择资料库文件（JSON 或 Excel）', 'Choose a JSON or Excel library'), 'files', mask='.json|.xlsx')
    if not path:
        return None
    file = vfs.File(path)
    try:
        raw = bytes(file.readBytes(MAX_CATALOG_BYTES + 1))
    finally:
        file.close()
    return from_file(raw,path,source_id)


def edit_source(dialog, vfs, store, previous):
    dialog = profile_dialog(dialog)
    binding = dialog.binding
    en = is_english()
    observed=store.source_snapshot(previous.id)
    if observed[0]!=previous:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
    if previous.kind == 'catalog':
        from .catalog_transfer import import_source
        source = _catalog(dialog, vfs, previous.id)
        return bool(source and import_source(dialog,store,source,observed,binding.require_current))
    else:
        scheme = urlsplit(previous.location).scheme
        if scheme in ('smb', 'nfs', 'dav', 'davs'):
            source = _network(dialog, 'webdav' if scheme in ('dav', 'davs') else scheme, previous)
        else:
            path = dialog.browse(0, tr(None, '选择媒体目录', 'Select Media Folder'), 'files', defaultt=previous.location)
            if not path:
                return False
            name = dialog.input(tr(None, '资料库名称', 'Library name'), defaultt=previous.name)
            source = vfs_source(name, path, source_id=previous.id) if name else None
    if source is None:
        return False
    # The whole document is validated before replacing any existing record.
    binding.require_current()
    store.save(source, expected_snapshot=observed)
    toast(dialog, tr(None, '已保存', 'Saved'))
    return True


def add_source(dialog, vfs, store, *, source_store=None, _handoff=None, kind_key=None):
    """Manual picker and explicit destinations shared with the task-first chooser."""
    dialog = profile_dialog(dialog)
    if not kind_key:
        kind_key = _choose_type(dialog)
    if not kind_key:
        return False
    dialog.binding.require_current()
    return _add_kind(dialog, vfs, store, kind_key, source_store, _handoff)


def _choose_type(dialog):
    en = is_english()
    entries = [
        ('smb', tr(32096, 'SMB 共享', 'SMB Share')),
        ('nfs', tr(32097, 'NFS 共享', 'NFS Share')),
        ('webdav', tr(32098, 'WebDAV 网盘', 'WebDAV Cloud')),
        ('folder', tr(32099, '本机、U 盘或已存目录', 'Device, USB or saved folders')),
        ('catalog', tr(32100, '导入直链资料库', 'Import direct links')),
    ]
    if cd2_mounts.discover():
        entries.append(('cd2', tr(32101, '打开 CD2 网盘', 'Open CD2')))
    entries.append(('source_library', tr(32102, '源库网址', 'Source Library URL')))
    entries.append(('media_server', tr(32103, '媒体服务器', 'Media servers')))
    entries.append(('t4', tr(32094, '小雅 / TVBox（T3 / T4）', 'Xiaoya / TVBox (T3 / T4)')))
    entries.append(('share_code',tr(None,'通过 WebDAV 分享码导入','Import a WebDAV catalog code')))
    entries.append(('phone_catalog',tr(None,'从手机上传文件','Upload from phone')))
    choice = dialog.select(tr(32082, '添加来源', 'Add Source'), [label for _, label in entries])
    if choice < 0 or choice >= len(entries):
        return False
    return entries[choice][0]


def _add_kind(dialog, vfs, store, kind_key, source_store, _handoff):
    binding = dialog.binding
    en = is_english()
    if kind_key=='phone_catalog':
        import xbmc
        xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=source_import_manage_phone)')
        if isinstance(_handoff,list):_handoff.append('NAVIGATED')
        return False
    if kind_key=='share_code':
        from .catalog_transfer import transfer
        return transfer(dialog, store, current=binding.require_current)
    if kind_key == 'source_library':
        from .source_library_ui import add
        return add(dialog, store, source_store=source_store)
    if kind_key == 'media_server':
        from .server_ui import add
        return add(dialog, store, current=binding.require_current)
    if kind_key == 't4':
        from .t4_ui import add
        return add(dialog, vfs, store, _handoff=_handoff)
    if kind_key == 'cd2':
        return _cd2_source(dialog, store) is not None
    if kind_key == 'saved_shares':
        source = _saved_share(dialog, binding)
    elif kind_key in ('smb', 'nfs', 'webdav'):
        source = _network(dialog, kind_key)
    elif kind_key == 'folder':
        from .removable_media import offer
        usb_result = offer(dialog, store, confirm_folder)
        if usb_result is not None:
            return usb_result
        path = dialog.browse(0, tr(None, '选择媒体目录', 'Select Media Folder'), 'files')
        if not path:
            return False
        name = dialog.input(tr(None, '资料库名称', 'Library name'), defaultt='My Videos' if en else '我的视频')
        source = vfs_source(name, path) if name else None
    else:
        from .catalog_transfer import import_source, snapshot
        source = _catalog(dialog, vfs)
        if source is None:return False
        observed=snapshot(store,source.id)
        if observed[0] is not None and observed[0].kind!='catalog':raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        return import_source(dialog,store,source,observed,binding.require_current)
    binding.require_current()
    return confirm_folder(dialog, store, source, binding.require_current)


def _offer_index(dialog, store, source, current):
    """Schedule one background scan for the exact source just saved."""
    from bobbi_core.typed_ref import action_prefix, request_scope
    from .runtime import bind_call

    runtime = store.path.parent / 'runtime.json'
    if not runtime.is_file():
        return False
    try:
        current()
        saved = store.source_snapshot(source.id)
        if saved[0] != source:
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        rpc = bind_call(runtime)
        if urlsplit(source.location).scheme in ('smb', 'nfs', 'dav', 'davs'):
            kind = 'network_path'
        elif any(source.location.startswith(path.rstrip('/') + '/') for path in cd2_mounts.discover()):
            kind = 'mounted_path'
        else:
            kind = 'local_path'
        prefix = action_prefix(kind)
        scope = rpc(prefix + 'scope', dict(source_id=source.id))
        current()
        if (scope['source_id'] != source.id or scope['reference_kind'] != kind
                or saved != store.source_snapshot(source.id)):
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        task = rpc(prefix + 'scan', request_scope(scope))
        current()
        if not task.get('task_id'):
            raise LibraryError('SOURCE_UNAVAILABLE')
        detail = tr(None, '正在扫描', 'Scanning')
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        detail = tr(None, '可在资料库重新扫描', 'Rescan from Library')
    current()
    toast(dialog, tr(None, '来源已保存', 'Source saved'), detail)
    return True


def confirm_folder(dialog, store, source, current=lambda: None):
    if source is None:
        return False
    return _save_folder(dialog, store, source, current)


def _save_folder(dialog, store, source, current):
    current()
    store.save(source)
    if source.kind == 'vfs' and _offer_index(dialog, store, source, current):
        return True
    toast(dialog, tr(None, '来源已保存', 'Source saved'))
    return True


def check_source(dialog, vfs, source):
    if source.kind == 'catalog':
        dialog.ok(
            tr(None, '资料库格式正确', 'Valid library'),
            (tr(None, '共 %d 个视频', '%d videos')
             % len(source.items)),
        )
        return
    path = joined_path(source)
    if not vfs.exists(path):
        dialog.ok(
            tr(None, '连接失败', 'Connection Failed'),
            tr(None, '请检查地址、账号和共享权限。',
               'Check the address, account and share access.'),
        )
        return
    rows = directory_items(*vfs.listdir(path))
    if not rows:
        dialog.ok(
            tr(None, '目录为空', 'Empty folder'),
            tr(None, '请检查视频文件和读取权限。',
               'Check the video files and folder access.'),
        )
    else:
        dialog.ok(
            tr(None, '连接成功', 'Connection Successful'),
            (tr(None, '找到 %d 个文件夹或视频',
                'Found %d folders or videos')
             % len(rows)),
        )


def manage_outcome(legacy_root='', *, add_only=False, menu=None):
    import xbmc
    import xbmcgui
    import xbmcvfs
    from .server_ui import CANCELLED, CHANGED, NAVIGATED
    from .paths import ProfileBinding
    dialog = xbmcgui.Dialog()
    store = None
    changed = False
    navigated = False
    binding = None
    try:
        binding = menu.binding if menu is not None else ProfileBinding()
        dialog = profile_dialog(dialog, binding)
        store = registry_for(binding)
        binding.require_current()
        from .source_libraries import capture
        source_store = capture(binding)
        # Keep the earlier single-directory preference. Do not rewrite Kodi's
        # sources.xml/passwords.xml or overwrite unrelated addon settings.
        if legacy_root:
            try:
                changed = store.migrate_legacy(legacy_root)
            except LibraryError:
                dialog.ok(
                    tr(None, '导入目录失败', 'Cannot import folder'),
                    tr(None, '请在“添加来源”中重新选择。',
                       'Choose the folder again in Add source.'),
                )
        if add_only:
            # The empty Home screen already identified the user's intent.
            # The normal chooser still owns confirmation and account checks.
            from .source_setup import choose
            handoff = []
            if not xbmc.Monitor().abortRequested():
                binding.require_current()
                changed = choose(dialog, xbmcvfs, store, source_store, handoff, menu=menu) or changed
                navigated = 'NAVIGATED' in handoff
            return NAVIGATED if navigated else CHANGED if changed else CANCELLED
        from .source_sections import choose_library
        position = None
        monitor = xbmc.Monitor()
        while not monitor.abortRequested():
            binding.require_current()
            en = is_english()
            online = source_store.current()
            cards = store.catalog_cards()
            sources = sorted(store.sources(), key=lambda s: not cards.get(s.id, (False, ''))[0])
            active_ids = {source.id for source, selected in store.server_directory() if selected}
            binding.require_current()
            position = choose_library(dialog, sources, cards, active_ids, online, position)
            if not position:
                return CHANGED if changed else CANCELLED
            try:
                binding.require_current()
                choice = position[1]
                if choice == 'add':
                    handoff = []
                    from .source_setup import choose
                    changed = choose(dialog, xbmcvfs, store, source_store, handoff) or changed
                    if 'NAVIGATED' in handoff:
                        navigated = True
                        return NAVIGATED
                elif choice == 'open':
                    if open_library(dialog):
                        navigated = True
                        return NAVIGATED  # Tell enclosing menus not to cover navigation.
                elif online and choice == 'online':
                    from .source_library_ui import manage as manage_online
                    changed = manage_online(dialog, store, online) or changed
                elif choice == 'tasks':
                    from .catalog_ui import manage as manage_index
                    if manage_index():
                        navigated = True
                        return NAVIGATED
                else:
                    source = next((s for s in sources if 'source:' + s.id == choice), None)
                    if not source or store.get(source.id) != source:
                        raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                    if source.kind == 't4':
                        from .t4_ui import manage as manage_t4
                        handoff = []
                        changed = manage_t4(dialog, xbmcvfs, store, source, _handoff=handoff) or changed
                        if 'NAVIGATED' in handoff:
                            navigated = True
                            return NAVIGATED
                        continue
                    if source.kind == 'media_server':
                        from .server_ui import manage as manage_server
                        outcome = manage_server(dialog, store, source)
                        if outcome == NAVIGATED:
                            navigated = True
                            return NAVIGATED
                        changed = (outcome in (CHANGED, True)) or changed
                        continue
                    actions = [
                        (tr(None, '检查连接', 'Check Connection') if source.kind == 'vfs' else tr(None, '检查资料库格式', 'Check library format')),
                        (tr(None, '修改连接', 'Edit Connection') if source.kind == 'vfs' else tr(None, '重新导入资料库', 'Import library again')),
                        tr(None, '移除来源', 'Remove Source'),
                    ]
                    if source.kind=='catalog':
                        actions.extend([tr(None,'复制资料库','Copy library'),tr(None,'导出 STRM','Export STRM'),
                            tr(None,'分享至 HTTPS WebDAV','Share to HTTPS WebDAV'),tr(None,'导出资料库文件','Export library file')])
                        fav, poster = cards.get(source.id, (False, ''))
                        actions.extend([tr(None, '取消收藏', 'Remove from favourites') if fav else tr(None, '收藏资料库', 'Favorite library'),
                                        tr(None, '选择本机海报', 'Choose a local poster')])
                        if poster:
                            actions.append(tr(None, '移除本机海报', 'Remove local poster'))
                    observed=store.source_snapshot(source.id)
                    if observed[0]!=source:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                    local_source = False
                    network_source = False
                    if source.kind == 'vfs':
                        from .scan_sources import LocalPort
                        try:
                            LocalPort.source_scope(source)
                            local_source = True
                            actions.append(tr(None, '作品、整理与扫描', 'Works, Organize & Scan'))
                        except ValueError:
                            from .network_sources import NetworkPort
                            try:
                                NetworkPort.source_scope(source)
                                network_source = True
                                actions.append(tr(None, '整理与扫描', 'Organize and scan'))
                            except ValueError:
                                pass
                    action = dialog.select(source.name, actions)
                    if action == 0:
                        check_source(dialog, xbmcvfs, source)
                    elif action == 1:
                        changed = edit_source(dialog, xbmcvfs, store, source) or changed
                    elif action == 2 and dialog.yesno(
                        tr(None, '移除来源？', 'Remove Source?'),
                        (f'Remove the connection and saved account for "{source.name}"? Media files are kept.'
                         if en else ('将移除“' + source.name + '”的连接和已存账号，媒体文件保留。')),
                        *action_labels('移除', 'Remove'),
                    ):
                        binding.require_current()
                        store.remove(source.id, expected_snapshot=observed)
                        changed = True
                        dialog.ok(
                            tr(None, '来源已移除', 'Source Removed'),
                            tr(None, '需要时可重新添加。', 'You can add it again later.'),
                        )
                    elif source.kind=='catalog' and action in (7,8,9):
                        selected = poster
                        if action == 8:
                            path = dialog.browse(2, tr(None, '选择海报图片', 'Choose a poster'),
                                                 'files', '.jpg|.jpeg|.png|.webp', True)
                            if not path:
                                continue
                            selected = xbmcvfs.translatePath(path)
                        binding.require_current()
                        store.set_catalog_card(observed, (fav, poster), not fav if action == 7 else fav, '' if action == 9 else selected)
                        changed = True
                    elif source.kind=='catalog' and action in (3,4,5,6):
                        from .catalog_transfer import export_strm,export_document,transfer
                        if action==3:
                            from dataclasses import replace
                            from uuid import uuid4
                            name=dialog.input(tr(None,'副本名称','Name the copy'),defaultt=source.name)
                            if name:
                                binding.require_current()
                                if store.source_snapshot(source.id)!=observed:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                                store.save(replace(source,id=uuid4().hex,name=name),expected_snapshot=(None,None))
                                changed=True
                        elif action in (4,6):
                            directory=dialog.browse(0,tr(None,'选择导出目录','Choose export folder'),'files')
                            if directory:
                                binding.require_current()
                                if store.source_snapshot(source.id)!=observed:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                                folder=xbmcvfs.translatePath(directory)
                                if action==4:
                                    written,kept=export_strm(source,folder)
                                    dialog.ok('STRM',tr(None,'已导出 %d 项 · 已有 %d 项','Exported %d · Already present %d')%(written,kept))
                                else:
                                    filename=export_document(source,folder)
                                    dialog.ok(tr(None,'在另一台设备导入此文件','Import this file on the other device'),filename)
                        else:
                            transfer(dialog,store,source=source,current=binding.require_current)
                    elif action == 3 and (local_source or network_source):
                        # The sole personal catalog chooses the proven source
                        # lane. Immediate browsing remains unchanged.
                        params = dict(action='personal_catalog', source=source.id)
                        if network_source:
                            params['reference_kind'] = 'network_path'
                        else:
                            # Only local paths can be ambiguous with CD2.
                            from .runtime import bind_call
                            call = bind_call(binding.root() / 'runtime.json')
                            rows = call('catalog_local_sources', {}, timeout=2)['items']
                            if any(row['id'] == source.id for row in rows):
                                params['reference_kind'] = 'local_path'
                        binding.require_current()
                        target = 'plugin://plugin.video.bobbi/?' + urlencode(params)
                        xbmc.executebuiltin('ActivateWindow(Videos,"' + target + '",return)')
                        navigated = True
                        return NAVIGATED
            except (LibraryError, OSError, RuntimeError) as error:
                dialog.ok(tr(None, '未完成', 'Not Completed'), message(error))
    except (LibraryError, OSError, RuntimeError, ValueError) as error:
        if binding is None or binding.is_current():
            dialog.ok(tr(None, '无法打开资料库设置', 'Library settings unavailable'), message(error))
    finally:
        if store is not None:
            store.close()
        if changed and not navigated and binding.is_current():
            xbmc.executebuiltin('Container.Refresh')
    return CHANGED if changed else CANCELLED


def manage(legacy_root=''):
    from .server_ui import NAVIGATED
    return True if manage_outcome(legacy_root) == NAVIGATED else None
