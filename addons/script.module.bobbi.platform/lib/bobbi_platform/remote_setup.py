"""On-demand stock Kodi remote setup. Nothing in this module listens on the LAN."""
from .device_health import RemoteStatus
from .i18n import toast
from .remote_commands import PASTE, SHORTCUTS


def _details(state, t):
    def flag(value):
        return t('未知', 'Unknown') if value is None else t('开', 'On') if value else t('关', 'Off')

    return '\n'.join((
        t('手机连接同一网络，在 Yatse 或 Official Kodi Remote 中添加 Kodi。',
          'Connect to the same network and add Kodi in Yatse or Official Kodi Remote.'),
        'IP  {}    MAC  {} (WOL)'.format(state.ip or '—', state.mac or '—'),
        '{} {}  ·  {}  ·  {}'.format('HTTPS' if state.ssl else 'HTTP', state.port or '—', flag(state.http),
                                     t('认证 ', 'Authentication ') + flag(state.auth)),
        'Zeroconf  ' + flag(state.zeroconf),
        'UDP {}  ·  TCP {}'.format(state.event_port or '—', t('默认 9090', 'default 9090')),
        t('局域网应用控制 ', 'LAN application control ') + flag(state.application_control),
        t('局域网应用控制无需密码。', 'LAN application control does not require a password.'),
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
    """Configure only Kodi's authenticated web control. Never read back a secret."""
    t = host.text
    title = t('手机遥控', 'Phone remote')

    def current():
        from ipaddress import ip_address
        return host.can_manage_device() and str(ip_address(host.info('Network.IPAddress'))) == before.ip

    def put(key, value):
        if not current() or host.rpc('Settings.SetSettingValue', {'setting': 'services.' + key, 'value': value}) is not True:
            raise ValueError('REMOTE_SETUP_FAILED')

    if not host.can_manage_device() or not before.private_lan:
        dialog.ok(title, t('请连接家庭网络并解锁主档案。', 'Connect to your home network and unlock the master profile.'))
        return
    try:
        if switch == 'discovery':
            if before.zeroconf is None or before != RemoteStatus.inspect(host.info, host.rpc):
                return
            requested = not before.zeroconf
            put('zeroconf', requested)
            if RemoteStatus.inspect(host.info, host.rpc).zeroconf is requested and current():
                toast(dialog, title, t('已关闭自动发现', 'Discovery off') if before.zeroconf
                      else t('已开启自动发现', 'Discovery on'))
                return
            raise ValueError('REMOTE_SETUP_FAILED')
        if before.http is not False or before.auth is None or not before.port:
            return
        from .private_input import prompt
        pin = prompt(dialog, t('设置遥控密码（4–6 位数字）', 'Set a remote PIN (4–6 digits)'))
        if not pin:
            return
        if not isinstance(pin, str) or not pin.isascii() or not pin.isdigit() or not 4 <= len(pin) <= 6:
            dialog.ok(title, t('请输入 4–6 位数字。', 'Enter 4–6 digits.'))
            return
        if not current() or RemoteStatus.inspect(host.info, host.rpc) != before:
            return
        if before.auth is False:
            put('webserverauthentication', True)
        status = RemoteStatus.inspect(host.info, host.rpc)
        if status.http is not False or status.auth is not True or status.port != before.port:
            raise ValueError('REMOTE_SETUP_FAILED')
        put('webserverpassword', pin)
        put('webserverusername', 'kodi')
        status = RemoteStatus.inspect(host.info, host.rpc)
        if status.http is not False or status.auth is not True or status.port != before.port:
            raise ValueError('REMOTE_SETUP_FAILED')
        put('webserver', True)
        after = RemoteStatus.inspect(host.info, host.rpc)
        if after.http is True and after.auth is not True and current():
            put('webserver', False)
        if after.http is not True or after.auth is not True or after.port != before.port or not current():
            raise ValueError('REMOTE_SETUP_FAILED')
        if after.zeroconf is False:
            try:
                put('zeroconf', True)
            except (ValueError, OSError, RuntimeError):
                pass  # The phone can always connect using the numeric address.
        if current():
            address = '[{}]'.format(after.ip) if ':' in after.ip else after.ip
            dialog.ok(title, f'{address}:{after.port}\n' + t('用户名 kodi，密码为刚才设置的数字。',
                                                              'Use kodi and the PIN you just set.'))
    except (AttributeError, ValueError, OSError, RuntimeError):
        if host.current():
            dialog.ok(title, t('请在 Kodi 服务设置中检查远程控制。', 'Check remote control in Kodi service settings.'))


def show(dialog, host):
    t = host.text
    last = 'http'
    while host.current():
        state = RemoteStatus.inspect(host.info, host.rpc)
        if not host.current():
            return
        title = 'Yatse / iOS  ·  ' + (state.ip or t('未获取 IP', 'IP unavailable'))
        rows = []
        if state.http is False and state.auth is not None and state.port:
            rows.append(('http', t('配对手机', 'Pair phone')))
        rows.append(('details', t('连接步骤与设置状态', 'Connection guide and settings')))
        rows.append(('settings', t('打开 Kodi 服务设置', 'Open Kodi service settings')))
        if state.zeroconf is not None:
            rows.append(('discovery', t('关闭自动发现', 'Disable discovery') if state.zeroconf
                         else t('启用自动发现', 'Enable discovery')))
        rows.append(('paste', t('试用手机键盘', 'Try phone keyboard')))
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
            host.execute('ActivateWindow(ServiceSettings,control)')
            return 'NAVIGATED'
        elif action in ('http', 'discovery'):
            _enable(dialog, host, state, action)
        elif action == 'details':
            dialog.textviewer(title, _details(state, t))
        elif action == 'commands':
            dialog.textviewer(rows[pick][1], _commands(t))
