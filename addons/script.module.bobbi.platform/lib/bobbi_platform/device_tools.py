"""Optional setup routes. No account, storage or system work at module import."""
from .environment import DeviceSession


def _health(dialog, host):
    from .device_health import report
    from .diagnostics_ui import storage_text

    body = report(host.info, host.rpc, host.profile, english=host.english)
    body += '\n\n' + storage_text(host.profile)
    try:
        from .glass_settings import runtime_summary_line
        body += '\n' + runtime_summary_line()
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
        pass
    if host.current():
        dialog.textviewer(host.text('一键设备体检', 'Device health check'), body)


def _tools(dialog, host):
    from .environment import coreelec
    t = host.text
    rows = [('health', t('一键设备体检', 'Device health check')),
            ('phone', t('手机遥控 · Yatse / iOS', 'Phone remote · Yatse / iOS'))]
    if coreelec():
        rows.append(('usb', t('USB 和 SD 卡', 'USB and SD cards')))
    rows.extend((
        ('keys', t('遥控器按键预设', 'Remote key presets')),
        ('backup', t('备份当前档案偏好', 'Back up profile preferences')),
        ('restore', t('恢复当前档案偏好', 'Restore profile preferences')),
        ('display', t('显示适配与过扫描检查', 'Display fit and overscan')),
        ('diagnostics', t('运行诊断与搜索记录', 'Diagnostics and search logs')),
    ))
    pick = 0
    while host.current():
        pick = dialog.select(t('设备与档案', 'Device and profile'), [label for _, label in rows], preselect=pick)
        if not 0 <= pick < len(rows) or not host.current():
            return
        action = rows[pick][0]
        if action == 'health':
            _health(dialog, host)
        elif action == 'phone':
            from .remote_setup import show as phone
            if phone(dialog, host) == 'NAVIGATED':
                return 'NAVIGATED'
        elif action == 'display':
            from .power_menu import show_display_adaptation
            if show_display_adaptation(dialog, is_current=host.current) == 'NAVIGATED':
                return 'NAVIGATED'
        elif action == 'diagnostics':
            from .diagnostics_ui import show as diagnostics
            diagnostics(dialog)
        elif action == 'usb':
            from .library_ui import confirm_folder
            from .removable_media import show as usb
            usb(dialog, host, confirm_folder)
        elif not (host.writable() if action == 'restore' else host.unlocked()):
            dialog.ok(t('设备与档案', 'Device and profile'),
                      t('请先停止播放或解锁档案。', 'Stop playback or unlock the profile.'))
        elif action == 'keys':
            from .remote_presets import show as presets
            presets(dialog, host)
        elif action in ('backup', 'restore'):
            from .profile_preferences import show as preferences
            preferences(dialog, host, restore=action == 'restore')


def show(dialog, action):
    host = DeviceSession()
    if not host.current():
        return
    if action == 'device_health':
        return _health(dialog, host)
    if action == 'remote_setup':
        from .remote_setup import show as phone
        return phone(dialog, host)
    if action == 'device_tools':
        return _tools(dialog, host)
    raise ValueError('UNKNOWN_DEVICE_ACTION')
