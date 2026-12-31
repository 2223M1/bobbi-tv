"""Plain-language first-run status; never equate installed with working."""

ENGINE_ERRORS = {
    'LOCAL_HTTP_UNAVAILABLE': '请打开波比助手并选择“启动”。',
    'LOCAL_HTTP_TIMEOUT': '助手连接超时，请重试。',
    'LOCAL_REQUEST_FAILED': '请打开波比助手并选择“启动”。',
    'ENGINE_AUTH_REJECTED': '配对已过期，请重新配对。',
    'UNPROTECTED_OR_UNKNOWN_ENGINE': '端口被占用，请检查助手设置。',
    'ENGINE_SETTINGS_NOT_ISOLATED': '请重新启动助手。',
    'ENGINE_VERSION_MISMATCH': '请安装与影院版本匹配的助手。',
    'METADATA_DEADLINE': '读取超时，请重试或换源。',
    'NO_PLAYABLE_VIDEO_FILE': '找不到视频，请换源。',
    'INVALID_PAIRING': '请选择波比助手导出的配对文件。',
    'MAGNET_HASH_MISMATCH': '片源已更改，请重新选择。',
    'SELECTED_BTIH_REQUIRED': '种子信息不全，请重新选源。',
}

_ENGINE_ERROR_SPECS = {
    'LOCAL_HTTP_UNAVAILABLE': (32017, '请打开波比助手并选择“启动”。',
                               'Open Bobbi Helper and select Start.'),
    'LOCAL_HTTP_TIMEOUT': (32018, '助手连接超时，请重试。',
                           'Helper timed out. Try again.'),
    'LOCAL_REQUEST_FAILED': (32017, '请打开波比助手并选择“启动”。',
                             'Open Bobbi Helper and select Start.'),
    'ENGINE_AUTH_REJECTED': (32019, '配对已过期，请重新配对。',
                             'Pairing expired. Pair again.'),
    'UNPROTECTED_OR_UNKNOWN_ENGINE': (32020, '端口被占用，请检查助手设置。',
                                      'Port in use. Check Helper settings.'),
    'ENGINE_SETTINGS_NOT_ISOLATED': (32021, '请重新启动助手。',
                                     'Restart Helper.'),
    'ENGINE_VERSION_MISMATCH': (32022, '请安装与影院版本匹配的助手。',
                                'Install the matching version of Helper.'),
    'METADATA_DEADLINE': (32023, '读取超时，请重试或换源。',
                          'Timed out. Retry or change sources.'),
    'NO_PLAYABLE_VIDEO_FILE': (32024, '找不到视频，请换源。',
                               'No video found. Try another source.'),
    'INVALID_PAIRING': (32025, '请选择波比助手导出的配对文件。',
                        'Choose the pairing file from Bobbi Helper.'),
    'MAGNET_HASH_MISMATCH': (32026, '片源已更改，请重新选择。',
                             'Source changed. Select it again.'),
    'SELECTED_BTIH_REQUIRED': (32027, '种子信息不全，请重新选源。',
                               'Incomplete torrent details. Choose another source.'),
}


def _tr(msg_id, zh_text, en_text):
    from .i18n import tr
    return tr(msg_id, zh_text, en_text)


def engine_message(code):
    spec = _ENGINE_ERROR_SPECS.get(code)
    if spec is not None:
        return _tr(*spec)
    return _tr(
        32028,
        '连接失败，请检查助手后重试。',
        'Connection failed. Check Helper and try again.',
    )


def steps(capabilities, library_root='', helper_state='not_paired', library_count=0):
    """Stable step IDs permit a simple remote-control menu and resumable UI."""
    kodi_ok = capabilities.get('standard_playback') is True
    helper_specs = {
        'ready': (32030, '已连接', 'Connected'),
        'paired': (32031, '已配对', 'Paired'),
        'not_paired': (32032, '未连接', 'Not connected'),
        'invalid': (32033, '需要重新配对', 'Re-pair'),
        'offline': (32034, '启动助手', 'Start Helper'),
        'adapter_ready': (32030, '已连接', 'Connected'),
        'adapter_offline': (32035, '连接失败，请重试', 'Connection failed. Try again.'),
        'adapter_invalid': (32036, '检查设置', 'Check settings'),
        'adapter_unavailable': (32037, '组件暂不可用', 'Unavailable'),
        'adapter_configured': (32038, '已配置', 'Configured'),
    }
    helper_label = _tr(*helper_specs.get(helper_state, (32039, '需要检查', 'Needs check')))
    library_label = (
        _tr(32039, '需要检查', 'Needs check')
        if library_count is None
        else (_tr(32040, '已保存 %d 个来源', '%d sources') % library_count)
        if library_count
        else _tr(32041, '已添加目录', 'Folder added')
        if library_root
        else _tr(32042, '可跳过', 'Skippable')
    )
    check_state = _tr(32043, '通过', 'OK') if kodi_ok else _tr(32044, '需要处理', 'Action needed')
    return [
        ('check', _tr(32045, '1. 检查播放器 · %s', '1. Player · %s') % check_state),
        ('helper', _tr(32046, '2. BT 播放（可选）· %s', '2. BT (Optional) · %s') % helper_label),
        ('library', _tr(32047, '3. 资料库 · %s', '3. Library · %s') % library_label),
        ('language', _tr(32048, '4. 原声与中文字幕', '4. Audio & Subtitles')),
        ('test', _tr(32049, '5. 选择视频试播', '5. Test Playback')),
        ('cloud', _tr(32050, '网盘账号与 CD2', 'Cloud Accounts & CD2')),
        ('catalog', _tr(32051, '海报与搜索设置', 'Posters & Search')),
        ('cinema', _tr(32052, '进入波比影院', 'Enter Bobbi Cinema')),
        ('updates', _tr(32053, '更新与恢复', 'Updates & Recovery')),
        ('diagnostics', _tr(32054, '检查与诊断', 'Check & Diagnostics')),
        ('status', _tr(32055, '关于波比 TV', 'About Bobbi TV')),
    ]


def summary(capabilities):
    if capabilities.get('standard_playback') is not True:
        return _tr(
            32056,
            '播放器连接失败，请重启 Kodi。',
            'Player unavailable. Restart Kodi.',
        )
    return _tr(
        32057,
        '播放器已连接，可以试播。',
        'Player connected. Choose a video to test playback.',
    )
