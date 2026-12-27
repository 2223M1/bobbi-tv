"""Kodi-native dialogs inherit the active cinema skin and remote navigation."""
from urllib.parse import urlsplit, urlencode, unquote
from . import cd2_mounts
from .account_dialog import profile_dialog
from .environment import private_path
from .i18n import action_labels, is_english, tr
from .libraries import (ProfileRegistryGate, LibraryError, MAX_CATALOG_BYTES, import_catalog,
                        vfs_source, joined_path, directory_items, split_location)

ERRORS = {
    'INVALID_SPREADSHEET': '请选择含一张工作表的 .xlsx 文件。首行填“片名、直链”，可加“编号、年份”；请把公式转为值。',
    'CATALOG_AUTHORITY_CHANGED': '片库在预览后已改变。请重新预览，再决定是否保存。',
    'CATALOG_NOT_PORTABLE': '只能分享自己导入的直链片库；含查询参数的链接请先换成长期地址。',
    'CATALOG_EXPORT_CONFLICT': '导出目录有不同内容的同名文件。原文件已保留，请选择其他目录。',
    'CATALOG_DAV_FAILED': '未能确认 WebDAV 结果。请检查网络与目录权限后重试。',
    'CATALOG_DAV_ETAG': '服务器未提供可核对的版本标识，无法安全更新已有片库。',
    'INVALID_LOCATION': '地址格式不正确，请按输入框中的示例填写。',
    'INVALID_MEDIA_URL': '片库只接受 HTTP(S) 视频直链，不接受插件命令、脚本或带账号密码的链接。',
    'INVALID_DOCUMENT': '无法读取片库文件，请选择 bobbi-library-v1 格式的 JSON 文件。',
    'DUPLICATE_ITEM': '片库文件中有重复条目，请修正后重新导入。',
    'CATALOG_TOO_LARGE': '片库文件过大；每份最多 2 MB、2000 个条目。',
    'SOURCE_NOT_FOUND': '此连接已移除或变更，请返回“资料库”刷新。',
    'SOURCE_UNAVAILABLE': '无法打开目录，请检查网络、账号及共享权限。',
    'DIRECTORY_TOO_LARGE': '目录条目过多，请把连接指向更具体的子目录。',
    'TOO_MANY_SOURCES': '已达到 32 个连接上限，请移除不再使用的连接。',
    'STORAGE_UNAVAILABLE': '无法保存片库设置，请稍后重试。',
    'UNKNOWN_STORAGE_VERSION': '片库需要较新版波比 TV，请更新后再打开，勿删除配置。',
    'INVALID_SOURCE': '片库配置无法读取，请保留原文件并联系维护者。',
}

ERRORS_EN = {
    'INVALID_SPREADSHEET': 'Select a single-sheet .xlsx file with title and url columns, optional id and year. Use values instead of formulas.',
    'CATALOG_AUTHORITY_CHANGED': 'The catalog changed after preview. Review it again before saving.',
    'CATALOG_NOT_PORTABLE': 'Only personal direct catalogs can be shared. Replace addresses containing a query with permanent links first.',
    'CATALOG_EXPORT_CONFLICT': 'The destination contains a different pointer with the same name. Choose another folder.',
    'CATALOG_DAV_FAILED': 'Could not confirm the WebDAV result. Check the network and folder permissions, then retry.',
    'CATALOG_DAV_ETAG': 'The server did not supply a strong version identifier for this existing catalog.',
    'INVALID_LOCATION': 'Invalid address format. Follow the example shown in the input prompt.',
    'INVALID_MEDIA_URL': 'Catalogs accept direct HTTP(S) media URLs only — no plugin commands, scripts, or embedded credentials.',
    'INVALID_DOCUMENT': 'Cannot read catalog file. Select a valid bobbi-library-v1 JSON file.',
    'DUPLICATE_ITEM': 'Catalog file contains duplicate items. Fix them and import again.',
    'CATALOG_TOO_LARGE': 'Catalog file is too large; each catalog supports up to 2 MB and 2000 items.',
    'SOURCE_NOT_FOUND': 'This connection was removed or changed. Return to "Library" and refresh.',
    'SOURCE_UNAVAILABLE': 'Cannot open folder. Check network connectivity, credentials, and share permissions.',
    'DIRECTORY_TOO_LARGE': 'Folder has too many entries. Point the connection to a more specific subfolder.',
    'TOO_MANY_SOURCES': 'Reached the 32-connection limit. Remove unused connections first.',
    'STORAGE_UNAVAILABLE': 'Cannot save library settings right now. Please try again later.',
    'UNKNOWN_STORAGE_VERSION': 'Library requires a newer version of bobbi TV. Update before opening; do not delete your config.',
    'INVALID_SOURCE': 'Library configuration cannot be read. Keep the file and contact maintainers.',
}


def message(error):
    from .source_media_http import MESSAGES, localized_message
    code = getattr(error, 'code', '')
    if code in MESSAGES:
        return localized_message(code)
    if is_english():
        return ERRORS_EN.get(code, 'This step did not finish. Check the address, permissions, or file format and retry.')
    return ERRORS.get(code, '这一步未完成，请检查地址、权限或文件格式后重试。')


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
            tr(None, '未发现 CD2 挂载', 'No CD2 Mounts Found'),
            tr(None, '请先在 CloudDrive 挂载网盘。远程 CD2 可通过 SMB 或 WebDAV 添加。',
               'Mount your cloud drive in CloudDrive first. Remote CD2 instances can be added via SMB or WebDAV.'),
        )
        return None
    choice = dialog.select(tr(None, '选择 CD2 挂载目录', 'Select CD2 Mount Folder'), list(mounts)) if len(mounts) > 1 else 0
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
            tr(None, 'CD2 挂载已变化', 'CD2 Mount Changed'),
            tr(None, '请检查 CloudDrive 后重新打开。未修改片库来源。',
               'Check CloudDrive and reopen. Library sources were not modified.'),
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
            tr(None, '片库组件未安装', 'Library Add-on Not Installed'),
            tr(None, '请用波比 TV 完整安装包修复，CD2 设置保留。',
               'Repair using the full bobbi TV release bundle; CD2 settings are kept.'),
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
            dialog.ok(tr(None, '未能打开 CD2 网盘', 'Could Not Open CD2 Drive'), message(error))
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
            tr(None, '片库组件未安装', 'Library Add-on Not Installed'),
            tr(None, '请用波比 TV 完整安装包修复，已保存的来源保留。',
               'Repair using the full bobbi TV release bundle; saved sources are kept.'),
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
    if embedded_user or embedded_password:
        dialog.ok(
            tr(None, '请单独填写账号', 'Enter Credentials Separately'),
            tr(None, '请从地址中移除账号密码，下一步再填写。',
               'Remove username and password from the URL; you will enter them in the next step.'),
        )
        return None
    return root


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
    root = _network_root(dialog, kind, location)
    if not root:
        return None
    if address:
        name = urlsplit(root).netloc[:80]
    else:
        default = tr(None, '我的网盘', 'My Cloud') if kind == 'webdav' else tr(None, '我的 NAS', 'My NAS')
        name = dialog.input(tr(32107, '给这个连接起名', 'Name this connection'), defaultt=previous.name if previous else default)
    return _network_account(dialog, kind, root, name, previous) if name else None


def _network_account(dialog, kind, root, name, previous=None):
    username = password = ''
    if kind != 'nfs':
        credential_action = 1
        if previous:
            credential_action = dialog.select(
                tr(None, '连接账号', 'Connection Credentials'),
                [
                    tr(None, '保留当前账号', 'Keep Current Credentials'),
                    tr(None, '修改账号密码', 'Change Username & Password'),
                    tr(None, '匿名访问', 'Anonymous Access'),
                ],
            )
            if credential_action < 0:
                return None
        if credential_action == 0:
            username, password = previous.username, previous.password
        elif credential_action == 1:
            username = dialog.ask(_credential_input, tr(None, '账号（匿名访问可以留空）', 'Username (leave empty for anonymous access)'))
            if username is None:
                return None
            if username:
                password = dialog.ask(_credential_input, tr(None, '密码', 'Password'), hidden=True)
                if password is None:
                    return None
    if root.startswith('dav://') and not dialog.yesno(
        tr(32108, '保存未加密连接？', 'Save Unencrypted Connection?'),
        tr(32109,
           'HTTP 会明文传输账号密码。仅建议在可信家庭网络使用，远程访问请改用 HTTPS。',
           'HTTP sends username and password in plaintext. Use only on a trusted home network; use HTTPS for remote access.'),
        *action_labels('继续', 'Continue'),
    ):
        return None
    return vfs_source(name, root, username, password, source_id=previous.id if previous else None)


def paste_share(dialog, binding, kind, address):
    """A pasted address can be added as a guest in a single attended step."""
    from contextlib import closing

    dialog = profile_dialog(dialog, binding)
    protocol = {'smb': 'SMB', 'nfs': 'NFS', 'webdav': 'WebDAV', 'alist': 'AList / OpenList'}[kind]
    kind = 'webdav' if kind == 'alist' else kind
    # Normalize and reject embedded credentials before showing an origin.
    root = _network_root(dialog, kind, address)
    if not root:
        return False
    server = urlsplit(root)
    name = server.netloc[:80]
    title = tr(None, '添加 %s 共享？', 'Add %s share?') % protocol
    message = server.netloc + '\n' + tr(None, '仅保存到当前档案，扫描需另行确认。',
                                      'Save in this profile only. Scanning is a separate choice.')
    if server.scheme == 'dav':
        message += tr(None, '\nHTTP 未加密，仅限可信局域网。', '\nHTTP is unencrypted. Trusted LAN only.')
    account = False
    if kind == 'nfs':
        if not dialog.yesno(title, message, *action_labels('添加', 'Add')):
            return False
    else:
        choice = dialog.yesnocustom(title, message, tr(None, '使用账号', 'Sign In'),
                                    *action_labels('匿名添加', 'Add as Guest'))
        if type(choice) is not int or choice not in (1, 2):
            return False
        account = choice == 2
    source = _network_account(dialog, kind, root, name) if account else vfs_source(name, root)
    if not source:
        return False
    save = confirm_folder if account else _save_folder
    with closing(registry_for(binding)) as store:
        return save(dialog, store, source, binding.require_current)


def _saved_share(dialog, binding):
    """Kodi's existing shares only. Never enumerate hosts or inherit login data."""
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
                root, _, _ = split_location(row['file'])
                parts = urlsplit(root)
            except (KeyError, ValueError, TypeError):
                continue
            if parts.scheme not in ('smb', 'nfs', 'dav', 'davs') or not parts.path.strip('/'):
                continue
            label = parts.netloc + unquote(parts.path).rstrip('/')
            if not label.isprintable() or any(c in label for c in ('?', '#', '|', '@')):
                continue
            scheme = {'dav': 'WebDAV', 'davs': 'WebDAV HTTPS'}.get(parts.scheme, parts.scheme.upper())
            shares[root] = scheme + ' · ' + label.replace('[', '［').replace(']', '］')
    binding.require_current()
    title = tr(None, 'Kodi 已保存的共享', 'Saved Kodi Shares')
    if not shares:
        dialog.ok(title, tr(None, '未找到 SMB、NFS 或 WebDAV 共享。可以返回手动输入地址。',
                            'No SMB, NFS or WebDAV shares found. Go back to enter an address.'))
        return None
    selected = dialog.select(title, list(shares.values()))
    if not 0 <= selected < len(shares):
        return None
    binding.require_current()
    return connect_share(dialog, list(shares)[selected])


def connect_share(dialog, root):
    """Use a concrete, credential-free share selected in the current Kodi profile."""
    scheme = urlsplit(root).scheme
    return _network(dialog, 'webdav' if scheme in ('dav', 'davs') else scheme, address=root)


def _catalog(dialog, vfs, source_id=None):
    from bobbi_core.catalog_exchange import from_file
    path = dialog.browse(1, tr(None, '选择自己的片库 JSON 或 Excel 文件', 'Choose a personal JSON or Excel catalog'), 'files', mask='.json|.xlsx')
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
            name = dialog.input(tr(None, '给这个片库起名', 'Name this library'), defaultt=previous.name)
            source = vfs_source(name, path, source_id=previous.id) if name else None
    if source is None:
        return False
    confirm_body = (
        f'Update connection settings for "{previous.name}"? Media files are kept.'
        if en else ('更新“' + previous.name + '”的连接设置，媒体文件保留。')
    )
    if not dialog.yesno(tr(None, '保存修改？', 'Save Changes?'), confirm_body, *action_labels('保存', 'Save')):
        return False
    # The whole document is validated before replacing any existing record.
    binding.require_current()
    store.save(source, expected_snapshot=observed)
    dialog.ok(
        tr(None, '已保存', 'Saved'),
        (tr(None, '可到“资料库”选片。', 'Open "Library" to browse titles.')
         if source.kind == 'catalog' else
         tr(None, '请选择“检查连接”，或到“资料库”选片。', 'Choose "Check Connection" or open "Library" to browse.')),
    )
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
        ('folder', tr(32099, '本机 / U盘 / 已保存目录', 'Local / USB / Saved Folder')),
        ('catalog', tr(32100, '导入直链片库', 'Import Direct-Link Catalog')),
    ]
    if cd2_mounts.discover():
        entries.append(('cd2', tr(32101, '已有 CD2 网盘（无需扫码）', 'Existing CD2 Mount (No QR Needed)')))
    entries.append(('source_library', tr(32102, '源库网址', 'Source Library URL')))
    entries.append(('media_server', tr(32103, '媒体服务器 · Plex / Jellyfin / Emby', 'Media Server · Plex / Jellyfin / Emby')))
    entries.append(('t4', tr(32094, '小雅 / TVBox（T3 / T4）', 'Xiaoya / TVBox (T3 / T4)')))
    entries.append(('share_code',tr(None,'通过 WebDAV 分享码导入','Import a WebDAV catalog code')))
    entries.append(('phone_catalog',tr(None,'从手机发送片库或配置','Send a catalog or configuration from a phone')))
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
        name = dialog.input(tr(None, '给这个片库起名', 'Name this library'), defaultt='My Videos' if en else '我的视频')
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
    """An explicit second choice. Saving a connection never implies a recursive read."""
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
        if not dialog.yesno(
            tr(None, '来源已保存，加入海报墙？', 'Source saved. Add to the poster library?'),
            tr(None, '扫描“%s”和子目录，在本机整理影片。文件保持原样，也可以稍后再扫描。',
               'Scan “%s” and its subfolders to organize videos locally. Files are untouched. You can scan later.') % source.name,
            *action_labels('扫描', 'Scan'),
        ):
            return True
        current()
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
        detail = tr(None, '已提交后台扫描。可在“片库索引与任务”查看进度或取消扫描。',
                    'Scan submitted. View progress or cancel in Library Index & Tasks.')
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        detail = tr(None, '未确认扫描结果。可直接浏览文件，或到“片库索引与任务”查看状态。',
                    'Scan not confirmed. Browse files directly, or check Library Index & Tasks.')
    current()
    dialog.ok(tr(None, '来源已保存', 'Source Saved'), detail)
    return True


def confirm_folder(dialog, store, source, current=lambda: None):
    en = is_english()
    if source is None:
        return False
    detail = (source.location if source.kind == 'vfs'
              else (f'{len(source.items)} direct-link items' if en else str(len(source.items)) + ' 个视频直链条目'))
    confirm_title = f'Add "{source.name}"' if en else ('添加“' + source.name + '”')
    confirm_body = detail + ('\nSaved locally only; media files are untouched.' if en else '\n仅保存到本机，不改动媒体文件。')
    if not dialog.yesno(confirm_title, confirm_body, *action_labels('添加', 'Add')):
        return False
    return _save_folder(dialog, store, source, current)


def _save_folder(dialog, store, source, current):
    current()
    store.save(source)
    if source.kind == 'vfs' and _offer_index(dialog, store, source, current):
        return True
    dialog.ok(
        tr(None, '来源已保存', 'Source Saved'),
        tr(None, '到“资料库”打开此来源即可选片。尚未检查连接。',
           'Open this source in "Library" to browse. Connection has not been checked yet.'),
    )
    return True


def check_source(dialog, vfs, source):
    if source.kind == 'catalog':
        dialog.ok(
            tr(None, '片库格式正确', 'Catalog Format Valid'),
            (tr(None, '共 %d 个视频条目，尚未逐个试播。', '%d video items found; individual playback not tested yet.')
             % len(source.items)),
        )
        return
    path = joined_path(source)
    if not vfs.exists(path):
        dialog.ok(
            tr(None, '连接失败', 'Connection Failed'),
            tr(None, '请确认设备在线，并检查地址、账号和共享权限。',
               'Verify the host is online and check the address, credentials, and share permissions.'),
        )
        return
    rows = directory_items(*vfs.listdir(path))
    if not rows:
        dialog.ok(
            tr(None, '目录中没有可显示的内容', 'No Visible Items in Folder'),
            tr(None, '请检查目录是否有视频，以及当前账号是否有读取权限。',
               'Check whether the folder contains videos and whether the account has read permission.'),
        )
    else:
        dialog.ok(
            tr(None, '连接成功', 'Connection Successful'),
            (tr(None, '找到 %d 个文件夹或视频，可以到“资料库”选片。',
                'Found %d folders or videos. Open "Library" to browse.')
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
                    tr(None, '原目录未能导入', 'Could Not Import Previous Folder'),
                    tr(None, '原设置保留，请用“添加来源”重新选择。',
                       'Previous setting kept; reselect it via "Add Source".'),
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
                        (tr(None, '检查连接', 'Check Connection') if source.kind == 'vfs' else tr(None, '检查片库格式', 'Check Catalog Format')),
                        (tr(None, '修改连接', 'Edit Connection') if source.kind == 'vfs' else tr(None, '重新导入片库', 'Re-import Catalog')),
                        tr(None, '移除来源', 'Remove Source'),
                    ]
                    if source.kind=='catalog':
                        actions.extend([tr(None,'复制片库','Duplicate catalog'),tr(None,'导出 STRM','Export STRM'),
                            tr(None,'分享至 HTTPS WebDAV','Share to HTTPS WebDAV'),tr(None,'导出可共享的片库文件','Export a shareable catalog file')])
                        fav, poster = cards.get(source.id, (False, ''))
                        actions.extend([tr(None, '取消收藏', 'Remove from favourites') if fav else tr(None, '收藏片库', 'Add to favourites'),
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
                                actions.append(tr(None, '作品、整理与扫描（网络实验）', 'Works, Organize & Scan (Network Experimental)'))
                            except ValueError:
                                pass
                    action = dialog.select(source.name, actions)
                    if action == 0:
                        check_source(dialog, xbmcvfs, source)
                    elif action == 1:
                        changed = edit_source(dialog, xbmcvfs, store, source) or changed
                    elif action == 2 and dialog.yesno(
                        tr(None, '移除来源？', 'Remove Source?'),
                        (f'Remove connection and saved credentials for "{source.name}"? Media files are kept.'
                         if en else ('将移除“' + source.name + '”的连接和已存账号，媒体文件保留。')),
                        *action_labels('移除', 'Remove'),
                    ):
                        binding.require_current()
                        store.remove(source.id, expected_snapshot=observed)
                        changed = True
                        dialog.ok(
                            tr(None, '来源已移除', 'Source Removed'),
                            tr(None, '媒体文件保留，需要时可重新添加。', 'Media files are kept; you can add it again anytime.'),
                        )
                    elif source.kind=='catalog' and action in (7,8,9):
                        selected = poster
                        if action == 8:
                            path = dialog.browse(2, tr(None, '选择保留在本机或 U 盘的海报', 'Choose a poster kept on this device or USB'),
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
                            directory=dialog.browse(0,tr(None,'选择本机或 U 盘导出目录','Choose a local or USB export folder'),'files')
                            if directory:
                                binding.require_current()
                                if store.source_snapshot(source.id)!=observed:raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                                folder=xbmcvfs.translatePath(directory)
                                if action==4:
                                    written,kept=export_strm(source,folder)
                                    dialog.ok('STRM',tr(None,'已导出 %d，已有 %d。目标 Kodi 需导入同一片库。','Exported %d, already present %d. Import the same catalog on the target Kodi.')%(written,kept))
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
            dialog.ok(tr(None, '片库设置暂时不可用', 'Library Settings Temporarily Unavailable'), message(error))
    finally:
        if store is not None:
            store.close()
        if changed and not navigated and binding.is_current():
            xbmc.executebuiltin('Container.Refresh')
    return CHANGED if changed else CANCELLED


def manage(legacy_root=''):
    from .server_ui import NAVIGATED
    return True if manage_outcome(legacy_root) == NAVIGATED else None
