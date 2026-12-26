"""On-demand stock Kodi remote setup. Nothing in this module listens on the LAN."""
from .device_health import RemoteStatus


PASTE = 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)'

# Yatse's "Built-In" field takes the entire Kodi action, including parentheses.
# Free clients can still reach each operation via the TV and Kodi's keyboard.
SHORTCUTS = (
    ('搜索', 'Search', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section=multi)'),
    ('粘贴地址或分享码', 'Paste a link or share code', PASTE),
    ('播放时找中文字幕', 'Find Chinese subtitles during playback', 'RunScript(script.bobbi.opensubtitles)'),
    ('设备与信号体检', 'Device and signal check', 'RunScript(script.bobbi.setup,device_health)'),
    ('播放信息与 DV FEL/MEL 信号', 'Playback information and DV FEL/MEL', 'ActivateWindow(PlayerProcessInfo)'),
    ('字幕轨道（波比皮肤）', 'Subtitle tracks (Bobbi skin)', 'ActivateWindow(1144)'),
    ('音轨（波比皮肤）', 'Audio tracks (Bobbi skin)', 'ActivateWindow(1145)'),
    ('VS10 菜单（波比皮肤，需设备支持）', 'VS10 menu (Bobbi skin, supported devices)', 'ActivateWindow(1116)'),
    ('控制中心', 'Control center', 'ActivateWindow(ShutdownMenu)'),
    ('资料库', 'Library', 'ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)'),
    ('全部作品', 'All titles', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=works)'),
    ('批量整理片库', 'Organize library', 'RunPlugin(plugin://plugin.video.bobbi/?action=personal_catalog_manage&mode=batch)'),
    ('继续观看', 'Continue watching', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=watch)'),
    ('播放控制', 'Playback controls', 'ActivateWindow(VideoOSD)'),
    ('字幕延迟', 'Subtitle delay', 'Action(SubtitleDelay)'),
    ('音频延迟', 'Audio delay', 'Action(AudioDelay)'),
    ('书签与章节', 'Bookmarks and chapters', 'ActivateWindow(VideoBookmarks)'),
    ('播放速度（波比皮肤）', 'Playback speed (Bobbi skin)', 'ActivateWindow(1115)'),
)


def _details(state, t):
    def flag(value):
        if value is None:
            return t('未报告', 'Unknown')
        return t('开', 'On') if value else t('关', 'Off')

    return '\n'.join((
        'IP  {}     MAC  {} (WOL)'.format(state.ip or '—', state.mac or '—'),
        '{} {}  ·  {}  ·  {}'.format('HTTPS' if state.ssl else 'HTTP', state.port or t('默认 8080', 'default 8080'), flag(state.http),
                                     t('要求认证 ', 'Require authentication ') + flag(state.auth)),
        t('本机应用控制 ', 'Local applications ') + flag(state.local_control)
        + t('  ·  其他系统的应用控制 ', '  ·  Other systems ') + flag(state.network_control),
        'EventServer UDP {}  ·  JSON-RPC TCP {}  ·  Zeroconf {}'.format(
            state.event_port or t('默认 9777', 'default 9777'), t('默认 9090', 'default 9090'), flag(state.zeroconf)),
        '',
        t('在 Kodi「服务 → 控制」设置专用密码，保留认证，再启用 HTTP。请勿暴露到公网。',
          'In Kodi → Services → Control, set a unique password, keep authentication on and enable HTTP. Keep ports off the internet.'),
        t('手机连到同一可信局域网。在 Android Yatse 或 iOS Official Kodi Remote 添加 Kodi，填上方 IP、端口和 Kodi 用户名密码。自动发现可选。',
          'Connect to the same trusted LAN. Add Kodi in Yatse for Android or Official Kodi Remote for iOS. Use the IP, port and Kodi credentials. Discovery is optional.'),
        t('完整遥控可能需要启用本机和其他系统应用控制。TCP 和 EventServer 无需密码，网络内任何人都能控制 Kodi。请自行在「控制」中选择。',
          'Full controls may need both application switches. TCP and EventServer allow anyone on the network to control Kodi without a password. Review them in Control.'),
        t('在手机上测试连接，再打开“粘贴地址或分享码”使用手机键盘。这里仅读取设置，未探测端口或验证网络唤醒。',
          'Test from the phone, then open Paste a link or share code to use its keyboard. These are settings only. Ports and wake-on-LAN have not been tested.'),
    ))


def _commands(t):
    return '\n'.join((
        t('在 Android Yatse 的自定义指令中添加 Built-In，逐条输入完整指令。部分功能需要 Unlocker。',
          'In Yatse for Android, add each command as a Built-In, including parentheses. Some features require Unlocker.'),
        t('也可直接用电视菜单和手机键盘。', 'You can also use the TV menus and phone keyboard.'),
        '',
        *(t(zh, en) + '\n' + action for zh, en, action in SHORTCUTS),
    ))


def _enable(dialog, host, before, switch):
    """One switch per consent, on the same host, profile and LAN. No credentials in Python."""
    t = host.text
    if not host.can_manage_device() or not before.private_lan:
        dialog.ok(t('请检查权限与网络', 'Check access and network'),
                  t('请在已解锁的主档案和可信的家庭局域网中设置。', 'Use an unlocked master profile on a trusted home LAN.'))
        return
    if switch == 'http' and before.http is False and before.auth is True and before.port:
        key = 'services.webserver'
        title = t('启用带认证的 Kodi 网页服务？', 'Enable authenticated Kodi web access?')
        message = t('端口 %d。仅限可信局域网，HTTP 不加密。Kodi 将检查密码并再次询问。不会打开未认证的应用控制。',
                    'Port %d. Trusted LAN only. HTTP is unencrypted. Kodi checks the password and asks again. LAN application control stays unchanged.') % before.port
    elif switch == 'discovery' and before.zeroconf is False:
        key = 'services.zeroconf'
        title = t('启用 Zeroconf 自动发现？', 'Enable Zeroconf discovery?')
        message = t('同一网络的设备可发现本机服务。也可保持关闭，在手机上手动输入 IP。',
                    'Other devices on this LAN can discover services. You can leave this off and enter the IP manually.')
    else:
        return
    if not dialog.yesno(title, message, t('取消', 'Cancel'), t('启用', 'Enable')):
        return
    if not host.current() or RemoteStatus.inspect(host.info, host.rpc) != before or not host.can_manage_device():
        return
    # Kodi 21.3 refuses startup with required authentication and no password.
    # Keep its own password validation, port check, and consent dialog.
    try:
        accepted = host.rpc('Settings.SetSettingValue', {'setting': key, 'value': True}) is True
    except (ValueError, RuntimeError, OSError):
        accepted = False
    if not host.current():
        return
    after = RemoteStatus.inspect(host.info, host.rpc)
    verified = (after.http and after.auth and after.port == before.port if switch == 'http' else after.zeroconf)
    if not host.current():
        return
    if accepted and verified:
        dialog.ok(t('Kodi 已确认开启', 'Confirmed by Kodi'),
                  t('请在手机上测试连接。', 'Test the connection on your phone.'))
    else:
        dialog.ok(t('未确认开启', 'Could not confirm'),
                  t('请在 Kodi「服务」中检查认证、密码、端口或自动发现设置。',
                    'Check authentication, password, port or discovery in Kodi service settings.'))


def show(dialog, host):
    t = host.text
    last = 'details'
    while host.current():
        state = RemoteStatus.inspect(host.info, host.rpc)
        if not host.current():
            return
        title = 'Yatse / iOS  ·  ' + (state.ip or t('未获取 IP', 'IP unavailable'))
        rows = [('details', t('连接步骤与设置状态', 'Connection guide and settings')
                 + '  ·  MAC  ' + (state.mac or '—'))]
        if state.http is False and state.auth is True and state.port:
            rows.append(('http', t('启用 Kodi 认证遥控', 'Enable authenticated Kodi access')
                         + '  ·  ' + str(state.port)))
        if state.http and state.auth is not True:
            label = t('检查 HTTP 认证风险 · 打开 Kodi 服务设置', 'Check HTTP authentication · Open Kodi services')
        else:
            label = t('设置密码和应用控制 · 打开 Kodi 服务设置', 'Set password and application control · Open Kodi services')
        rows.append(('settings', label))
        if state.zeroconf is False:
            rows.append(('discovery', t('启用自动发现（可选）', 'Enable discovery (optional)')))
        rows.append(('paste', t('试用手机键盘 · 粘贴地址或分享码', 'Try the phone keyboard · Paste a link or share code')))
        rows.append(('commands', t('Yatse 快捷指令（可选）', 'Yatse shortcuts (optional)')))
        selected = next((i for i, row in enumerate(rows) if row[0] == last), 0)
        pick = dialog.select(title, [label for _, label in rows], preselect=selected)
        if not 0 <= pick < len(rows) or not host.current():
            return
        last = action = rows[pick][0]
        if action == 'paste':
            host.execute(PASTE)
            return 'NAVIGATED'
        if action == 'settings':
            if dialog.yesno(t('打开 Kodi 服务设置？', 'Open Kodi service settings?'),
                            t('在“控制”中保留 HTTP 认证，设置专用密码。允许其他系统控制会开放无密码访问，仅限可信网络。',
                              'In Control, keep HTTP authentication on and set a unique password. Other systems can control Kodi without a password if allowed. Trusted LAN only.'),
                            t('取消', 'Cancel'), t('打开设置', 'Open Settings')) and host.current():
                # Kodi's native category focuses Control and keeps credential
                # prompts and unauthenticated LAN access under Kodi's own UI.
                host.execute('ActivateWindow(ServiceSettings,control)')
                return 'NAVIGATED'
        elif action in ('http', 'discovery'):
            _enable(dialog, host, state, action)
        elif action == 'details':
            dialog.textviewer(title, _details(state, t))
        elif action == 'commands':
            dialog.textviewer(rows[pick][1], _commands(t))
