"""Unified 4-domain Accounts & Sources Center and thin cloud settings UI."""
from .runtime import call
from . import cd2_mounts
from .account_dialog import profile_dialog, select_returning
from .i18n import is_english, tr
from .server_ui import CANCELLED, CHANGED, NAVIGATED

ACCOUNT_DOMAINS = ('services', 'servers', 'cloud', 'devices')


def validate_account_domain(domain):
    if domain is None:
        return None
    if type(domain) is not str or domain not in ACCOUNT_DOMAINS:
        raise ValueError('INVALID_ACCOUNT_DOMAIN')
    return domain


def _normalize_outcome(result):
    if result in (NAVIGATED, CHANGED, CANCELLED):
        return result
    return NAVIGATED if result else CANCELLED


def status():
    try:
        value = call('cloud_status', {}, timeout=.5)
        if (not isinstance(value, dict) or type(value.get('authenticated')) is not bool
                or not isinstance(value.get('preparation'), dict)):
            raise ValueError('CLOUD_STATUS_INVALID')
        return value
    except (ValueError, OSError, RuntimeError):
        return dict(authenticated=None, preparation={'state': 'HOST_UNAVAILABLE'})


def _cd2_ready(value):
    return value.get('state') == 'RUNNING' and value.get('dependency') == 'READY' and value.get('ready') is True


def cd2_label(value):
    en = is_english()
    state = value.get('state')
    if state == 'RUNNING':
        dependency = value.get('dependency')
        if _cd2_ready(value):
            return 'Last check passed' if en else '最近检查通过'
        if dependency == 'CHECKING':
            return 'Checking in background' if en else '正在后台检查'
        if dependency == 'ACCOUNT_MISMATCH':
            return 'Cloud account mismatch' if en else '网盘账号不一致'
        if dependency == 'DEPENDENCY_UNAVAILABLE':
            return 'Connection failed, check sign-in' if en else '连接失败，请检查登录'
        return 'Check connection' if en else '连接待检查'
    if en:
        return {
            'NOT_CONFIGURED': 'Not configured (optional)',
            'STARTING': 'Starting',
            'WAITING_ACCOUNT': 'Waiting for 115 sign-in',
            'REVOKING': 'Switching account',
            'UNAVAILABLE': 'Check configuration',
            'STOPPED': 'Service stopped',
            'HOST_UNAVAILABLE': 'Cinema service unavailable',
        }.get(state, 'Status unavailable')
    return {
        'NOT_CONFIGURED': '未设置（可选）',
        'STARTING': '正在启动',
        'WAITING_ACCOUNT': '等待登录 115',
        'REVOKING': '正在切换账号',
        'UNAVAILABLE': '配置需要检查',
        'STOPPED': '后台已停止',
        'HOST_UNAVAILABLE': '影院后台暂不可用',
    }.get(state, '状态暂不可用')


def cd2_details(value):
    if is_english():
        return ('115 preload (CD2) · ' + cd2_label(value) + '\n\n'
                'Sign in to 115 for shared videos or browse CD2 in Library.\n'
                'To preload, use the same 115 account in CloudDrive and Bobbi TV.\n'
                'Turn on Preload next episode in Playback preferences.')
    return ('115 预加载（CD2） · ' + cd2_label(value) + '\n\n'
            '播放分享请登录 115。已挂载的 CD2 可在资料库浏览。\n'
            '预加载请在 CloudDrive 和波比 TV 登录同一 115 账号。\n'
            '在“播放偏好”中开启“预加载下一集”。')


def transport(dialog):
    import xbmcvfs
    from .environment import private_path
    from .transport_preferences import load, save
    root = private_path(xbmcvfs.translatePath, 'config.json').parent
    mode = load(root)
    selected = dialog.select(
        tr(None, '115 读取方式', '115 streaming mode'),
        [
            tr(None, '兼容模式', 'Compatibility mode'),
            tr(None, '边下边播', 'Progressive playback'),
        ],
        preselect=1 if mode else 0,
    )
    if selected in (0, 1):
        save(root, selected == 1)
        dialog.ok(
            tr(None, '已保存', 'Saved'),
            tr(None, '重启 Kodi 后生效。',
               'Restart Kodi to apply.'),
        )
        return True
    return False


def account_label(value):
    if is_english():
        return {True: 'Signed in', False: 'Not signed in', None: 'Service unavailable'}[value['authenticated']]
    return {True: '已登录', False: '未登录', None: '后台暂不可用'}[value['authenticated']]


def connection_details(value, mounts):
    if is_english():
        return ('115 · ' + account_label(value) + '\n'
                '115 preload (CD2) · ' + cd2_label(value['preparation']) + '\n'
                'CD2 drives · %d\n\n' % len(mounts) +
                'Open files in Library or add a remote drive via WebDAV or SMB.')
    return ('115 · ' + account_label(value) + '\n'
            '115 预加载（CD2） · ' + cd2_label(value['preparation']) + '\n'
            'CD2 网盘 · %d 个\n\n' % len(mounts) +
            '在“资料库”中浏览文件，或通过 WebDAV、SMB 添加远程网盘。')


def _configure_cd2(dialog, value):
    dialog.textviewer(tr(None, '115 预加载（CD2）', '115 preload (CD2)'), cd2_details(value['preparation']))


def _manage_library():
    import xbmcvfs
    from .environment import private_path, load_config
    from .library_ui import manage_outcome
    config = load_config(private_path(xbmcvfs.translatePath, 'config.json'))
    return manage_outcome(config['library_root'])


def _plugin_setting(setting_id):
    try:
        import xbmcaddon
        return str(xbmcaddon.Addon('plugin.video.bobbi').getSetting(setting_id) or '').strip()
    except Exception:
        return ''


def _plugin_flag(setting_id):
    return _plugin_setting(setting_id).lower() == 'true'


def _run_plugin_action(action):
    import xbmc
    xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=' + action + ')')


def _services_summary():
    count = sum((
        _plugin_flag('is_trakt_auth'),
        _plugin_flag('simkl_authenticated'),
        _plugin_flag('stremio_loggedin'),
        _plugin_flag('nuvio_authenticated'),
        _plugin_flag('real_debid_authorized'),
        _plugin_flag('alldebrid_authorized'),
        bool(_plugin_setting('torbox_token')),
        bool(_plugin_setting('premiumize_token')),
        bool(_plugin_setting('offcloud_token')),
    ))
    if is_english():
        return ('%d connected' % count) if count else 'Trakt / Stremio / Nuvio / Debrid'
    return ('已连接 %d 项' % count) if count else 'Trakt / Stremio / Nuvio / Debrid'


def _servers_summary():
    import xbmcvfs
    from .library_ui import registry
    en = is_english()
    store = None
    try:
        store = registry(xbmcvfs.translatePath)
        servers = store.server_directory()
        active = [source.name for source, selected in servers if selected]
    except Exception:
        return 'Emby / Jellyfin / Plex'
    finally:
        if store is not None:
            store.close()
    if not servers:
        return 'None saved' if en else '未保存连接'
    if active:
        names = ' / '.join(active)
        return ('%d saved · Active %s' % (len(servers), names)) if en else ('已存 %d 个 · 当前 %s' % (len(servers), names))
    return ('%d saved' % len(servers)) if en else ('已存 %d 个连接' % len(servers))


def _devices_summary():
    import xbmcvfs
    from .environment import private_path
    from .pairing import load as load_pairing
    try:
        paired = load_pairing(private_path(xbmcvfs.translatePath, 'helper-pairing.json')) is not None
    except Exception:
        paired = False
    if is_english():
        return 'Helper paired · Phone connection' if paired else 'BT Helper and phone connection'
    return '助手已配对 · 手机连接' if paired else 'BT 助手与手机连接'


def _manage_service_item(dialog, service_key):
    if service_key == 'search_sources':
        _run_plugin_action('manage_search_sources')
        return NAVIGATED
    en = is_english()
    specs = {
        'trakt': ('Trakt', _plugin_flag('is_trakt_auth'), [
            ('trakt_auth', 'Sign in or re-authorize Trakt' if en else '登录或重新授权 Trakt'),
            ('trakt_auth_revoke', 'Sign out of Trakt' if en else '退出 Trakt'),
        ]),
        'simkl': ('Simkl', _plugin_flag('simkl_authenticated'), [
            ('simkl_auth', 'Sign in or re-authorize Simkl' if en else '登录或重新授权 Simkl'),
            ('simkl_logout', 'Sign out of Simkl' if en else '退出 Simkl'),
        ]),
        'stremio': ('Stremio', _plugin_flag('stremio_loggedin'), [
            ('stremio_login', 'Sign in to Stremio account' if en else '登录 Stremio 账号'),
            ('stremio_update', 'Sync account add-ons' if en else '同步账号插件源'),
            ('stremio_toggle_addons', 'Select stream add-ons' if en else '选择播放插件源'),
            ('stremio_toggle_catalogs', 'Select catalog add-ons' if en else '选择目录插件源'),
            ('stremio_toggle_tv_addons', 'Select live TV add-ons' if en else '选择直播插件源'),
            ('add_custom_stremio_addon', 'Add custom add-on URL' if en else '添加自定义插件源网址'),
            ('remove_custom_stremio_addon', 'Remove custom add-on' if en else '移除自定义插件源'),
            ('stremio_logout', 'Sign out of Stremio account' if en else '退出 Stremio 账号'),
        ]),
        'nuvio': ('Nuvio', _plugin_flag('nuvio_authenticated'), [
            ('nuvio_auth', 'Sign in to Nuvio account' if en else '登录 Nuvio 账号'),
            ('nuvio_toggle_addons', 'Select imported Nuvio sources' if en else '选择已导入的 Nuvio 来源'),
            ('nuvio_logout', 'Sign out of Nuvio account' if en else '退出 Nuvio 账号'),
        ]),
        'debrid': ('Debrid & Download Services' if en else 'Debrid 与下载加速服务', any((
            _plugin_flag('real_debid_authorized'),
            _plugin_flag('alldebrid_authorized'),
            bool(_plugin_setting('torbox_token')),
            bool(_plugin_setting('premiumize_token')),
            bool(_plugin_setting('offcloud_token')),
        )), [
            ('rd_auth', 'Real-Debrid · Authorize' if en else 'Real-Debrid · 授权登录'),
            ('rd_remove_auth', 'Real-Debrid · Remove Authorization' if en else 'Real-Debrid · 移除授权'),
            ('ad_auth', 'AllDebrid · Authorize' if en else 'AllDebrid · 授权登录'),
            ('ad_remove_auth', 'AllDebrid · Remove Authorization' if en else 'AllDebrid · 移除授权'),
            ('tb_auth', 'TorBox · Authorize' if en else 'TorBox · 授权登录'),
            ('tb_remove_auth', 'TorBox · Remove Authorization' if en else 'TorBox · 移除授权'),
            ('pm_auth', 'Premiumize · Authorize' if en else 'Premiumize · 授权登录'),
            ('pm_remove_auth', 'Premiumize · Remove Authorization' if en else 'Premiumize · 移除授权'),
            ('oc_auth', 'Offcloud · Authorize' if en else 'Offcloud · 授权登录'),
            ('oc_remove_auth', 'Offcloud · Remove Authorization' if en else 'Offcloud · 移除授权'),
            ('offcloud_info', 'Offcloud · Account Info' if en else 'Offcloud · 查看账号详情'),
            ('easynews_info', 'Easynews · Account Info' if en else 'Easynews · 查看账号详情'),
        ]),
    }
    title, authed, actions = specs[service_key]
    state_str = ('Signed in' if authed else 'Not signed in') if en else ('已登录' if authed else '未登录')
    heading = title + ' · ' + state_str
    choice = dialog.select(heading, [label for _, label in actions])
    if 0 <= choice < len(actions):
        _run_plugin_action(actions[choice][0])
        return NAVIGATED
    return CANCELLED


def _manage_services_domain(dialog):
    def build():
        en = is_english()
        rows = [
            ('service:trakt', 'Trakt · ' + (('Authorized' if _plugin_flag('is_trakt_auth') else 'Not signed in') if en else ('已授权' if _plugin_flag('is_trakt_auth') else '未登录'))),
            ('service:simkl', 'Simkl · ' + (('Authorized' if _plugin_flag('simkl_authenticated') else 'Not signed in') if en else ('已授权' if _plugin_flag('simkl_authenticated') else '未登录'))),
            ('service:stremio', 'Stremio · ' + (('Signed in' if _plugin_flag('stremio_loggedin') else 'Not signed in / custom add-ons') if en else ('已登录' if _plugin_flag('stremio_loggedin') else '未登录或仅自定义源'))),
            ('service:nuvio', 'Nuvio · ' + (('Signed in' if _plugin_flag('nuvio_authenticated') else 'Not signed in') if en else ('已登录' if _plugin_flag('nuvio_authenticated') else '未登录'))),
            ('service:debrid', ('Debrid services' if en else '下载加速服务')),
            ('service:search_sources', tr(32077, '管理搜索来源', 'Search providers')),
        ]
        return tr(32071, '用户服务', 'User Services'), rows, (None, ())
    return _menu_loop(dialog, build)


def _open_media_servers_view(dialog):
    import xbmc
    if not xbmc.getCondVisibility('System.HasAddon(plugin.video.bobbi.library)'):
        dialog.ok(
            tr(None, '缺少资料库组件', 'Library unavailable'),
            tr(None, '请重新安装波比 TV。',
               'Reinstall Bobbi TV.'),
        )
        return CANCELLED
    xbmc.executebuiltin('ActivateWindow(Videos,plugin://plugin.video.bobbi.library/?action=root&kind=media_server,return)')
    return NAVIGATED


def _manage_servers_domain(dialog):
    import xbmc
    from .libraries import LibraryError
    from .library_ui import message, registry_for
    from .pan_accounts import SERVER_PROVIDERS
    from .server_ui import add as add_server, manage as manage_server

    provider_labels = dict(SERVER_PROVIDERS)
    monitor = xbmc.Monitor()
    dialog = profile_dialog(dialog)
    binding = dialog.binding
    store = None
    changed = False
    navigated = False
    previous = None
    try:
        store = registry_for(binding)
        while not monitor.abortRequested():
            en = is_english()
            states = store.server_directory()
            servers = [source for source, _ in states]
            rows = [
                ('Add media server' if en else '＋ 添加媒体服务器'),
                ('Browse servers' if en else '浏览媒体服务器'),
            ]
            for src, is_active in states:
                prov = provider_labels.get(src.metadata.get('provider'), 'Media Server' if en else '媒体服务器')
                active_tag = (' · Active Account' if en else ' · 当前浏览账号') if is_active else ''
                rows.append(src.name + ' · ' + prov + active_tag)
            keys = ['add', 'browse'] + [('server', s.id) for s in servers]
            choice = select_returning(dialog, tr(32072, '媒体服务器', 'Media Servers'), rows, keys, previous)
            if choice < 0 or choice >= len(rows):
                return CHANGED if changed else CANCELLED
            previous = keys[choice]
            if choice == 0:
                if add_server(dialog, store, current=binding.require_current):
                    navigated = True
                    return NAVIGATED
            elif choice == 1:
                if _open_media_servers_view(dialog) == NAVIGATED:
                    navigated = True
                    return NAVIGATED
            else:
                outcome = _normalize_outcome(manage_server(dialog, store, servers[choice - 2]))
                if outcome == NAVIGATED:
                    navigated = True
                    return NAVIGATED
                if outcome == CHANGED:
                    changed = True
    except (LibraryError, OSError, RuntimeError, ValueError) as error:
        if binding.is_current():
            dialog.ok(tr(None, '媒体服务器设置暂不可用', 'Media Server Settings Unavailable'), message(error))
    finally:
        if store is not None:
            store.close()
        if changed and not navigated and binding.is_current():
            xbmc.executebuiltin('Container.Refresh')
    return CHANGED if changed else CANCELLED


def _manage_devices_domain(dialog):
    # Opening this menu strictly reads local state only and NEVER creates a phone session.
    def build():
        en = is_english()
        rows = [
            ('device:helper', ('BT Helper & Engine · ' if en else 'BT 助手与下载后台 · ') + _devices_summary()),
            ('device:paste', 'Paste a link or share code' if en else '粘贴地址或分享码'),
            ('device:import_phone', 'Upload from phone' if en else '从手机上传文件'),
            ('device:info', 'Phone connection help' if en else '手机连接说明'),
        ]
        return tr(32074, '设备与手机', 'Devices & Phone'), rows, (None, ())
    return _menu_loop(dialog, build)


def _dispatch_action(action, dialog, value, mounts=()):
    """Single account/connection navigation dispatcher across all hub views."""
    if action == 'mounted':
        from .library_ui import open_existing_cd2
        return NAVIGATED if open_existing_cd2(dialog) else CANCELLED
    if action == 'status':
        dialog.textviewer(
            tr(None, '网盘状态', 'Cloud drive status'),
            connection_details(value, mounts),
        )
        return CANCELLED
    if action == 'account':
        from .cloud_ui import login
        return CHANGED if login() else CANCELLED
    if action == 'library':
        return _normalize_outcome(_manage_library())
    if action == 'cd2':
        _configure_cd2(dialog, value)
        return CANCELLED
    if action == 'playback_prefs':
        import xbmc
        xbmc.executebuiltin('RunScript(script.bobbi.setup,playback_prefs)')
        return NAVIGATED
    if action == 'transport':
        return CHANGED if transport(dialog) else CANCELLED
    if action == 'native':
        from .pan_ui import manage
        return NAVIGATED if manage(dialog) else CANCELLED
    if action == 'preparation_tasks':
        from .catalog_ui import watch_preparation
        watch_preparation(dialog=dialog)
        return CANCELLED
    if action == 'files':
        from .pan_ui import choose_files
        return NAVIGATED if choose_files(dialog) else CANCELLED
    if action == 'offline':
        from .pan_ui import open_offline_tasks
        return NAVIGATED if open_offline_tasks(dialog) else CANCELLED
    if action == 'details':
        return details_outcome(dialog)
    if action == 'domain_services':
        return _manage_services_domain(dialog)
    if action == 'domain_servers':
        return _manage_servers_domain(dialog)
    if action == 'domain_cloud':
        return show_outcome(dialog)
    if action == 'domain_devices':
        return _manage_devices_domain(dialog)
    if isinstance(action, str) and action.startswith('service:'):
        return _manage_service_item(dialog, action.partition(':')[2])
    if action == 'device:helper':
        import xbmc
        xbmc.executebuiltin('RunScript(script.bobbi.setup,helper)')
        return NAVIGATED
    if action in ('device:paste', 'device:stremio_phone'):
        _run_plugin_action('bobbi_paste_intake')
        return NAVIGATED
    if action == 'device:import_phone':
        _run_plugin_action('source_import_manage_phone')
        return NAVIGATED
    if action == 'device:info':
        dialog.ok(
            tr(None, '手机连接', 'Phone connection'),
            tr(None, '关闭二维码即可断开手机连接。',
               'Close the QR code to disconnect the phone.'),
        )
        return CANCELLED
    return CANCELLED


def _menu_loop(dialog, build_menu):
    import xbmc
    import xbmcgui
    dialog = profile_dialog(dialog or xbmcgui.Dialog())
    try:
        return _run_menu(dialog, build_menu, xbmc.Monitor())
    except ValueError:
        if dialog.binding.is_current():
            raise
        return CANCELLED


def _run_menu(dialog, build_menu, monitor):
    changed = False
    previous = None
    while not monitor.abortRequested():
        dialog.binding.require_current()
        heading, rows, context = build_menu()
        keys = [key for key, _ in rows]
        choice = select_returning(dialog, heading, [label for _, label in rows], keys, previous)
        if choice < 0 or choice >= len(rows):
            return CHANGED if changed else CANCELLED
        previous = keys[choice]
        outcome = _normalize_outcome(_dispatch_action(previous, dialog, *context))
        if outcome == NAVIGATED:
            return NAVIGATED
        if outcome == CHANGED:
            changed = True
    return CHANGED if changed else CANCELLED


def details_outcome(dialog):
    def build():
        en = is_english()
        value = status()
        mounts = cd2_mounts.discover()
        rows = [
            ('status', 'Drive status' if en else '网盘状态'),
            ('account', ('115 Account · ' + account_label(value) + ' · Sign In / Switch / Sign Out') if en else ('115 账号 · ' + account_label(value) + ' · 登录 / 切换 / 退出')),
            ('library', 'Cloud drives and NAS' if en else '网盘与 NAS'),
            ('cd2', ('115 preload (CD2) · ' if en else '115 预加载（CD2） · ') + cd2_label(value['preparation'])),
            ('transport', 'Advanced · 115 Read Mode' if en else '高级 · 115 读取方式'),
            ('refresh', 'Refresh Status' if en else '刷新状态'),
            ('native', 'Cloud accounts' if en else '网盘账号'),
            ('preparation_tasks', '115 task progress' if en else '115 任务进度'),
        ]
        return tr(32076, '网盘详细管理', 'Cloud Advanced Management'), rows, (value, mounts)
    return _menu_loop(dialog, build)


def details(dialog):
    """Optional management layer sharing the single hub loop and action dispatcher."""
    return True if details_outcome(dialog) == NAVIGATED else None


def show_outcome(dialog=None):
    def build():
        en = is_english()
        value = status()
        account = account_label(value)
        rows = [
            ('account', ('115 Share Playback · ' if en else '115 分享播放 · ') + account),
            ('cd2', ('115 preload (CD2) · ' if en else '115 预加载（CD2） · ') + cd2_label(value['preparation'])),
            ('library', 'Library · Multi-Cloud / NAS' if en else '资料库 · 多网盘 / NAS'),
            ('details', 'Advanced Management' if en else '详细管理'),
            ('refresh', 'Refresh Status' if en else '刷新状态'),
            ('files', 'My cloud files' if en else '我的网盘文件'),
        ]
        if value['authenticated'] is True:
            rows.append(('offline', '115 Offline Tasks' if en else '115 离线任务'))
            if _cd2_ready(value['preparation']):
                rows.append(('playback_prefs', tr(None, '预加载下一集',
                                                 'Preload next episode')))
        if cd2_mounts.discover():
            rows.insert(0, ('mounted', 'Open CD2' if en else '打开 CD2 网盘'))
        return tr(32075, '网盘账号与连接', 'Cloud Accounts & Connections'), rows, (value,)
    return _menu_loop(dialog, build)


def show(dialog=None):
    return True if show_outcome(dialog) == NAVIGATED else None


def show_accounts(dialog=None, domain=None):
    """Unified 4-domain Accounts & Sources Center returning NAVIGATED / CHANGED / CANCELLED."""
    import xbmcgui
    checked = validate_account_domain(domain)
    dialog = dialog or xbmcgui.Dialog()
    if checked == 'services':
        return _manage_services_domain(dialog)
    if checked == 'servers':
        return _manage_servers_domain(dialog)
    if checked == 'cloud':
        return show_outcome(dialog)
    if checked == 'devices':
        return _manage_devices_domain(dialog)

    def build():
        value = status()
        rows = [
            ('domain_services', tr(32071, '用户服务', 'User Services') + ' · ' + _services_summary()),
            ('domain_servers', tr(32072, '媒体服务器', 'Media Servers') + ' · ' + _servers_summary()),
            ('domain_cloud', tr(32073, '网盘与共享来源', 'Cloud Drives & Shared Sources') + ' · 115 ' + account_label(value)),
            ('domain_devices', tr(32074, '设备与手机', 'Devices & Phone') + ' · ' + _devices_summary()),
        ]
        return tr(32070, '账号与来源中心', 'Accounts & Sources Center'), rows, (value,)

    return _menu_loop(dialog, build)
