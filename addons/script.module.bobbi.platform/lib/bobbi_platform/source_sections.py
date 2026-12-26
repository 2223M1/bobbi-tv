"""Shared task wording and destinations for Bobbi's library and source chooser."""
from .i18n import is_english, tr
from .source_picker import Row, Section


def _menu_text():
    """Take one language reading for these rows only. Reopen in the current locale."""
    english = is_english()
    return lambda zh, en: en if english else zh


class AddMenu:
    """One picker session. Opening or cancelling it never opens an account or database."""

    def __init__(self, binding):
        from . import cd2_mounts, source_picker
        self.binding = binding
        self.local = _local_sites()
        self.panels = setup(self.local, bool(cd2_mounts.discover())) if source_picker.available() else None
        self.position = None

    def select(self):
        from . import source_picker
        self.binding.require_current()
        if self.panels:
            try:
                self.position = source_picker.select(tr(None, '添加来源', 'Add source'), self.panels, self.position)
            except RuntimeError:
                self.panels = None  # Use the native Kodi dialog on this visit.
        self.binding.require_current()


def _local_sites():
    # The optional companion imports process, HTTP and subscription support.
    # Avoid the import entirely on ordinary installations.
    try:
        import xbmc
        if not xbmc.getCondVisibility('System.AddonIsEnabled(script.module.bobbi.spiders)'):
            return {}
    except (ImportError, AttributeError, RuntimeError):
        return {}
    from .local_spider import installed_sites
    return installed_sites()


def start_add(paste=None):
    """Render the common first screen before the optional clients are needed."""
    import xbmc
    from .paths import ProfileBinding
    monitor = xbmc.Monitor()
    if monitor.abortRequested():
        return False
    try:
        menu = AddMenu(ProfileBinding())
        menu.select()
        if monitor.abortRequested() or menu.panels and not menu.position:
            return False
        if menu.position and menu.position[1] == 'paste' and paste:
            return paste(menu.binding)
        from .library_ui import manage_outcome
        menu.binding.require_current()
        return manage_outcome(add_only=True, menu=menu)
    except (OSError, ValueError, RuntimeError):
        # A profile change must never open the old selection under a new owner.
        if not monitor.abortRequested():
            import xbmcgui
            xbmcgui.Dialog().ok(tr(None, '添加来源', 'Add source'),
                                tr(None, '请在当前档案重新打开。', 'Reopen in the current profile.'))
        return False


def setup(local, mounted):
    t = _menu_text()
    search = Row('discover', t('查找媒体服务器', 'Find media servers'),
                 t('在当前网络查找 Emby、Jellyfin 和 Plex', 'Find Emby, Jellyfin and Plex on this network'), 'search')
    shared = Row('browse_zeroconf', t('浏览附近的共享', 'Find nearby shares'),
                 t('通过 Kodi 发现 SMB、NFS 或 WebDAV 目录', 'Browse SMB, NFS or WebDAV with Kodi'), 'drive-outline')
    phone = Row('phone_catalog', t('从手机上传文件', 'Upload a file from your phone'),
                t('扫码上传片库或订阅文件，在电视上核对', 'Scan to upload a library or subscription file, then review on TV'), 'control-center')
    paste = Row('paste', t('粘贴地址或分享码', 'Paste a link or code'),
                t('支持 Yatse 和 Kodi 官方遥控器的手机键盘', 'Use the Yatse or official Kodi Remote keyboard'), 'plus')
    file = Row('file', t('从文件导入', 'Import a file'),
               t('选择片库表格或订阅文件', 'Choose a library spreadsheet or subscription file'), 'download')
    dav = Row('webdav', t('连接网盘目录', 'Connect a cloud folder'), 'WebDAV · AList · OpenList', 'cloud-outline')
    cd2 = Row('cd2', t('使用已挂载的网盘', 'Use a mounted drive'),
              t('通过 CD2 打开，无需再次登录', 'Use CD2 without signing in again'), 'drive')
    network = Row('browse_smb', t('浏览家庭共享', 'Browse shared folders'), 'Windows · NAS · SMB', 'drive')
    nfs = Row('browse_nfs', t('浏览网络文件夹', 'Browse network folders'), 'Linux · NAS · NFS', 'drive-outline')
    groups = [
        Section('quick', t('快速添加', 'Quick Add'), t('用遥控器粘贴地址，或查找附近的设备。', 'Paste a link or find a device on your network.'), 'plus',
                (paste, search, shared, file, phone)),
        Section('server', t('媒体服务器', 'Media Servers'),
                t('查找附近的服务器，或选择要登录的服务。', 'Find a nearby server or choose a service.'), 'tv',
                (search, Row('emby', 'Emby', t('输入服务器地址，支持多个账号', 'Enter a server address and sign in'), 'play-outline'),
                 Row('jellyfin', 'Jellyfin', t('输入服务器地址，支持多个账号', 'Enter a server address and sign in'), 'film-outline'),
                 Row('plex', 'Plex', t('使用短码登录，选择用户和服务器', 'Link a TV code and choose a user and server'), 'tv-outline'))),
        Section('cloud', t('网盘', 'Cloud Drives'), t('登录账号，或打开已连接的网盘。', 'Sign in or open a connected drive.'), 'cloud',
                (Row('cloud', t('登录或管理账号', 'Sign in or manage accounts'),
                     t('选择网盘，查看可用的登录方式', 'Choose a drive to see sign-in options'), 'person-circle'),
                 *((cd2,) if mounted else ()), dav)),
        Section('folder', t('文件夹', 'Folders'), t('选择存放影片的文件夹。', 'Choose the folder containing your videos.'), 'folder',
                (Row('local_folder', t('本机或 U 盘', 'Local or USB'), t('浏览设备上的文件夹', 'Browse folders on this device'), 'folder'),
                 network, nfs, Row('smb', t('手动连接 SMB', 'Enter an SMB address'), t('输入主机名和共享目录', 'Enter the host and share name'), 'plus'),
                 Row('nfs', t('手动连接 NFS', 'Enter an NFS address'), t('输入主机名和导出目录', 'Enter the host and export path'), 'plus'))),
    ]
    if local:
        groups.append(Section('local', t('本机扩展', 'Extensions'), t('已在本机安装并启用。', 'Installed and enabled on this device.'), 'puzzle',
                              (Row('local', t('添加扩展站点', 'Add extension sites'),
                                   t('可添加 %d 个站点', '%d sites available') % len(local), 'puzzle'),)))
    groups.append(Section('more', t('更多方式', 'More Options'),
                          t('按来源类型添加。', 'Choose a source type.'), 'sliders', (
        Row('saved_shares', t('查找 Kodi 已保存的共享', 'Find saved Kodi shares'), 'SMB · NFS · WebDAV', 'search'),
        Row('source_library', t('连接源库', 'Connect a source library'), t('将源库加入影片搜索', 'Include the library in searches'), 'search'),
        Row('t4', t('小雅与 TVBox', 'Xiaoya and TVBox'), t('添加订阅或选择配置文件', 'Add a subscription or select a file'), 'stack'),
        Row('share_code', t('使用分享码', 'Use a library code'), t('从 WebDAV 导入共享片库', 'Import a shared library from WebDAV'), 'person'),
        Row('manual', t('手动设置', 'Manual setup'), t('查看全部连接方式', 'See all connection types'), 'gear'))))
    return groups


def library(sources, cards, active_ids, online):
    """Share stable action keys across the two-pane and native Kodi choosers."""
    t = _menu_text()
    add = Row('add', t('添加来源', 'Add Source'),
              t('粘贴地址、用手机添加或查找服务器', 'Paste a link, use your phone or find a server'), 'plus')
    browse = Row('open', tr(32083, '打开资料库', 'Open Library'),
                 t('浏览影片、剧集和文件夹', 'Browse movies, TV shows and folders'), 'stack')
    tasks = Row('tasks', tr(32084, '片库索引与任务', 'Library Index & Tasks'),
                t('更新片库，查看扫描进度', 'Update your library and check scan progress'), 'refresh')
    saved = []
    for source in sources:
        if source.kind == 'media_server':
            provider = source.metadata.get('provider')
            kind = {'emby':'Emby', 'jellyfin':'Jellyfin', 'plex':'Plex'}.get(provider, t('媒体服务器','Media Server'))
            if active_ids and source.id in active_ids:
                kind += t(' · 当前账号', ' · Active account')
            icon = 'tv'
        elif source.kind == 'vfs':
            scheme = getattr(source, 'location', '').partition('://')[0].lower()
            kind = {'smb':t('家庭共享', 'Shared folder'), 'nfs':t('网络文件夹', 'Network folder'),
                    'dav':t('网盘目录', 'Cloud folder'), 'davs':t('网盘目录', 'Cloud folder')}.get(
                        scheme, t('本机或 U 盘', 'Local or USB'))
            icon = 'folder'
        elif source.kind == 't4':
            kind, icon = 'TVBox', 'stack'
        else:
            kind, icon = t('直链片库', 'Direct catalog'), 'film'
        if cards.get(source.id, (False, ''))[0]:
            kind += t(' · 已收藏', ' · Favourite')
        saved.append(Row('source:' + source.id, source.name, kind, icon))
    if online:
        saved.append(Row('online', online.name, t('源库', 'Source Library'), 'search'))
    groups = [Section('main', t('片库管理', 'Manage Library'),
                      t('选择要浏览或管理的内容。', 'Choose what to browse or manage.') if saved else
                      t('添加第一个来源，即可在这里浏览影片。', 'Add a source to start browsing here.'),
                      'stack', (browse, add, tasks) if saved else (add, browse, tasks))]
    if saved:
        groups.append(Section('saved', t('已添加的来源', 'Your Sources'),
                              t('共 %d 个来源，选择一个进行管理。', '%d sources. Choose one to manage.') % len(saved),
                              'folder', tuple(saved)))
    return groups, (add, browse, *saved, tasks)


def choose_library(dialog, sources, cards, active_ids, online, position):
    from . import source_picker
    title = tr(32081, '资料库', 'Library')
    groups, ordered = library(sources, cards, active_ids, online)
    if source_picker.available():
        try:
            return source_picker.select(title, groups, position)
        except RuntimeError:
            pass
    labels = [row.title if row.key in ('open', 'add', 'tasks') else row.title + ' · ' + row.detail
              for row in ordered]
    picked = dialog.select(title, labels)
    if 0 <= picked < len(ordered):
        return 'main', ordered[picked].key
    return None
