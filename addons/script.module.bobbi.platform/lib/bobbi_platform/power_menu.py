"""Capability-gated power actions, UI language handoff, and read-only display adaptation help."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from pathlib import Path
import threading

from .paths import ProfileBinding

_ACTION_LOCK = threading.Lock()

POWER_CAPABILITIES = {
    'powerdown': ('System.CanPowerDown', 'Powerdown()'),
    'reboot': ('System.CanReboot', 'Reset()'),
    'quit': ('System.ShowExitButton', 'Quit()'),
}


def is_english_ui(get_info=None) -> bool:
    if get_info is None:
        try:
            import xbmc
            get_info = xbmc.getInfoLabel
        except ImportError:
            return False
    lang = (get_info('System.Language') or '').strip().lower()
    if not lang:
        return False
    return 'chinese' not in lang and '中文' not in lang and 'zh' not in lang


@contextmanager
def transfer_activity():
    """One OS-backed slot per active transfer, shared by Kodi interpreters."""
    from .paths import installation_root
    from .updates import _Lock, Busy, _safe_path
    with ExitStack() as stack:
        work = _safe_path(installation_root())
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Reuse the lowest idle slot. The OS releases it on process exit.
        for index in range(64):
            try:
                stack.enter_context(_Lock(work / f'.bobbi-transfer-{index}.lock'))
                break
            except Busy:
                continue
        yield


def _maintenance_busy():
    """Probe the same non-blocking locks used by installers and transfers."""
    from .paths import installation_root
    from .updates import _Lock, UpdateError
    try:
        work = installation_root()
        with ExitStack() as stack:
            for name in ('installation.lock', '.bobbi-component-download.lock', '.bobbi-online-download.lock'):
                path = work / name
                if path.exists():
                    stack.enter_context(_Lock(path))
            for index in range(64):
                path = work / f'.bobbi-transfer-{index}.lock'
                if not path.exists():
                    break
                stack.enter_context(_Lock(path))
    except (OSError, ValueError, UpdateError):
        return True
    return False


def _power_copy(action, *, playing, english):
    labels = {'powerdown': ('关机', 'Shut down'), 'reboot': ('重新启动', 'Restart'), 'quit': ('退出 Kodi', 'Quit Kodi')}
    label = labels[action][int(english)]
    if english:
        return label + '?', 'Stop playback and continue?' if playing else 'An update or download is in progress. Continue?'
    return label + '？', '正在播放，继续将停止播放。' if playing else '正在更新或下载，仍要继续吗？'


def execute_power_action(
    action: str,
    *,
    dialog,
    get_cond,
    is_playing,
    execute,
    is_current=lambda: True,
    maintenance_busy=lambda: False,
    english: bool = False,
) -> str:
    """Confirm interruptions only, then dispatch at most one supported power action."""
    if action not in POWER_CAPABILITIES:
        raise ValueError(f'INVALID_POWER_ACTION:{action}')
    if not _ACTION_LOCK.acquire(blocking=False):
        return 'BUSY'
    try:
        if not is_current():
            return 'ABORTED'
        cap_cond, builtin = POWER_CAPABILITIES[action]
        if not get_cond(cap_cond):
            if english:
                dialog.ok('Action Unavailable', 'Choose another power action.')
            else:
                dialog.ok('当前设备不支持', '请选择其他电源操作。')
            return 'UNSUPPORTED'
        playing = bool(is_playing())
        if playing or maintenance_busy():
            title, message = _power_copy(action, playing=playing, english=english)
            if not dialog.yesno(title, message):
                return 'CANCELLED'
        elif is_playing() or maintenance_busy():
            return 'ABORTED'
        if not is_current() or not get_cond(cap_cond):
            return 'ABORTED'
        try:
            if get_cond('Window.IsVisible(shutdownmenu)'):
                execute('Dialog.Close(shutdownmenu)')
            if get_cond('Window.IsVisible(1114)'):
                execute('Dialog.Close(1114)')
            execute(builtin)
        except OSError:
            return 'SUBMISSION_UNKNOWN'
        return 'EXECUTED'
    finally:
        _ACTION_LOCK.release()


def run_power_action(dialog, action: str) -> str:
    import xbmc

    binding = ProfileBinding()
    eng = is_english_ui(xbmc.getInfoLabel)
    return execute_power_action(
        action,
        dialog=dialog,
        get_cond=lambda expr: bool(xbmc.getCondVisibility(expr)),
        is_playing=lambda: bool(xbmc.Player().isPlaying()),
        execute=lambda cmd: xbmc.executebuiltin(cmd),
        is_current=binding.is_current,
        maintenance_busy=_maintenance_busy,
        english=eng,
    )


def open_interface_language() -> bool:
    import xbmc

    binding = ProfileBinding()
    if not binding.is_current():
        return False
    xbmc.executebuiltin('ActivateWindow(InterfaceSettings)')
    return True


def _read_sysfs_line(path: Path) -> str:
    try:
        if path.is_file():
            with path.open('r', encoding='utf-8', errors='replace') as stream:
                return stream.readline(256).strip()
    except OSError:
        pass
    return ''


def collect_display_summary(*, get_info=None, rpc_call=None, sysfs_root: Path = Path('/sys/class')) -> dict[str, str]:
    """Read-only snapshot of GUI plane, HDMI mode, Skin Zoom, and framebuffer axis (zero writes)."""
    if get_info is None:
        try:
            import xbmc
            get_info = xbmc.getInfoLabel
        except ImportError:
            get_info = lambda _k: ''
    gui_res = (get_info('System.ScreenResolution') or '').strip() or 'UNKNOWN'
    skin_zoom = 'UNKNOWN'
    screen_mode = 'UNKNOWN'
    if rpc_call is not None:
        try:
            zoom_val = rpc_call('Settings.GetSettingValue', {'setting': 'lookandfeel.skinzoom'})
            if isinstance(zoom_val, dict) and 'value' in zoom_val:
                skin_zoom = f"{zoom_val['value']}%"
        except (OSError, RuntimeError, ValueError):
            pass
        try:
            mode_val = rpc_call('Settings.GetSettingValue', {'setting': 'videoscreen.screenmode'})
            if isinstance(mode_val, dict) and mode_val.get('value'):
                screen_mode = str(mode_val['value'])
        except (OSError, RuntimeError, ValueError):
            pass
    hdmi_mode = _read_sysfs_line(sysfs_root / 'amhdmitx/amhdmitx0/disp_mode')
    if not hdmi_mode or hdmi_mode.startswith('VIC:'):
        hdmi_mode = _read_sysfs_line(sysfs_root / 'display/mode') or hdmi_mode or 'N/A'
    fb_axis = _read_sysfs_line(sysfs_root / 'graphics/fb0/window_axis') or 'N/A'
    return {
        'gui_resolution': gui_res,
        'hdmi_mode': hdmi_mode,
        'fb0_window_axis': fb_axis,
        'skin_zoom': skin_zoom,
        'screen_mode': screen_mode,
    }


def show_display_adaptation(dialog, *, get_info=None, rpc_call=None, execute=None, is_current=None) -> str:
    """Interactive read-only display diagnostic & native Kodi display deep links.

    Returns 'NAVIGATED' if a native Kodi window was opened, else 'CANCELLED'.
    Never writes HDMI registers, EDID, Skin Zoom, or calibration files.
    """
    if get_info is None or execute is None or rpc_call is None or is_current is None:
        import xbmc
        from .kodi import rpc as default_rpc

        binding = ProfileBinding()
        get_info = get_info or xbmc.getInfoLabel
        execute = execute or xbmc.executebuiltin
        rpc_call = rpc_call or default_rpc
        is_current = is_current or binding.is_current

    english = is_english_ui(get_info)
    while is_current():
        snap = collect_display_summary(get_info=get_info, rpc_call=rpc_call)
        label = lambda zh, en: en if english else zh
        status = f"{snap['gui_resolution']} · HDMI {snap['hdmi_mode']} · {snap['skin_zoom']}"
        rows = [status, label('画面被裁切', 'Cropped picture'), label('显示与分辨率', 'Display and resolution'),
                label('界面缩放', 'Interface zoom'), label('屏幕校准', 'Screen calibration')]
        heading = label('显示与音频', 'Display and audio')
        pick = dialog.select(heading, rows)
        if pick < 0 or not is_current():
            return 'CANCELLED'
        if pick == 0:
            dialog.ok(heading, status + '\\n' + label('显示模式 ', 'Display mode ') + snap['screen_mode'])
        elif pick == 1:
            dialog.ok(rows[1], label('请在电视上开启点对点显示（Just Scan）或关闭过扫描。仍有裁切时，选择“屏幕校准”。',
                                     'Turn on Just Scan or disable overscan on the TV. If the edges are still cropped, use Screen calibration.'))
        elif pick == 2:
            execute('ActivateWindow(SystemSettings)')
            return 'NAVIGATED'
        elif pick == 3:
            execute('ActivateWindow(InterfaceSettings)')
            return 'NAVIGATED'
        elif pick == 4:
            execute('ActivateWindow(ScreenCalibration)')
            return 'NAVIGATED'
    return 'CANCELLED'
