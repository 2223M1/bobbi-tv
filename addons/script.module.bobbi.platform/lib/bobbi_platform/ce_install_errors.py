"""Convert installation failures to bounded localized messages and safe diagnostics."""
import errno
from pathlib import Path
import re
import ssl
from zipfile import BadZipFile

from . import kodi
from .bootstrap_i18n import ZH_CN_ADDON_ID, active_locale, normalize_locale, tr
from .ce_installer import MANAGED
from .updates import UpdateError
from .upstream_addons import HOST_COMPONENTS, UPSTREAM_COMPONENTS


def failure_message(error, stage=None, *, locale=None, host=None):
    """Explain existing failures without echoing URLs, paths or server bodies."""
    lang = normalize_locale(locale) if locale is not None else active_locale(host=host, rpc_fn=kodi.rpc)
    en = (lang == 'en_gb')
    code = str(error)
    if code == 'REMOVAL_MASTER_REQUIRED':
        return tr('removal_master', locale=lang)
    if code.startswith('REMOVAL_'):
        if code.startswith('REMOVAL_DEPENDANT:'):
            return ('Another Kodi add-on requires Bobbi. Remove that dependency first.' if en else
                    '其他 Kodi 插件仍依赖波比组件。请先处理这项依赖。')
        if code.startswith('REMOVAL_CUSTOM_FILES:'):
            return ('A program folder contains changed files. Back them up before trying again.' if en else
                    '插件文件已更改，请备份后重试。')
        return ('Could not verify the removal. Reopen Get Started to check the installed files.' if en else
                '卸载未完成，请重新打开“开始使用”。')
    if code.startswith('DEPENDENCY_DIRECTORY_CONFLICT:'):
        return ('Restart Kodi and check the add-on folder.' if en else '请重启 Kodi 并检查插件目录。')
    if code == 'DEPENDENCY_PREPARATION_CANCELLED':
        return 'Setup cancelled.' if en else '已取消安装。'
    if code.startswith(('DEPENDENCY_NEEDS_UPGRADE:', 'DEPENDENCY_UNAVAILABLE:', 'DEPENDENCY_ENABLE_FAILED:',
                        'Kodi dependency too old:', 'Kodi dependency missing or invalid:')):
        return ('Update the add-on in Kodi and try again.' if en else '请在 Kodi 中更新插件后重试。')
    if code.startswith('COMPONENT_ENABLE_FAILED:') or code == 'HOST_ACTIVATION_NOT_CONFIRMED':
        return ('Reopen Get Started to restore the add-ons.' if en else '请重新打开“开始使用”恢复影院。')
    if code.startswith(('ADDON_STATE_UNKNOWN:', 'COMPONENT_REGISTRATION_FAILED:')) or code == 'ADDON_REFRESH_NOT_CONFIRMED':
        return ('Restart Kodi to refresh the add-ons.' if en else '插件加载失败，请重启 Kodi。')
    if code == 'CRYPTO_DEPENDENCY_UNUSABLE':
        return ('Repair PyCryptodome in Kodi and try again.' if en else '请在 Kodi 中修复 PyCryptodome 后重试。')
    if code.startswith('PLAYER_API_UNAVAILABLE:'):
        return ('Check your CoreELEC and Kodi versions.' if en else '请检查 CoreELEC 和 Kodi 版本。')
    if code == 'CINEMA_SERVICE_NOT_READY':
        return ('Restart Kodi to start the cinema.' if en else '影院启动失败，请重启 Kodi。')
    if code == 'INSTALL_SKIN_NOT_CONFIRMED':
        return ('Could not switch skins. Restart Kodi and try again.' if en else '皮肤切换失败，请重启 Kodi 后重试。')
    if code == 'CINEMA_SERVICE_NOT_STOPPED':
        return ('The playback service is busy. Restart Kodi and try again.' if en else '播放服务仍在运行，请重启 Kodi 后重试。')
    if isinstance(error, BadZipFile):
        return (
            'Download the full installation ZIP again.'
            if en else
            '请重新下载完整安装包。'
        )
    if code == 'PLAYBACK_ACTIVE':
        return (
            'Please stop video playback before updating or switching the interface.'
            if en else
            '请先停止播放，再更新程序或切换界面。'
        )
    if code == 'INSTALLATION_SPACE_REQUIRED' or getattr(error, 'errno', None) == errno.ENOSPC:
        plan = getattr(error, 'space', None)
        if en:
            sizes = ('Need at least {:.1f} MB, {:.1f} MB free. '.format(
                plan['required_bytes']/1024**2, plan['free_bytes']/1024**2) if plan else '')
            return sizes + 'Free up space in Storage and cleanup.'
        sizes = ('需新增至少 {:.1f} MB，当前可用 {:.1f} MB。'.format(
            plan['required_bytes']/1024**2, plan['free_bytes']/1024**2) if plan else '')
        return sizes + '空间不足，请打开“存储空间与清理”。'
    if isinstance(error, PermissionError) or getattr(error, 'errno', None) in (errno.EACCES, errno.EPERM, errno.EROFS):
        return (
            'Check storage space and write permissions.'
            if en else
            '请检查存储空间和写入权限。'
        )
    if isinstance(getattr(error, 'reason', error), ssl.SSLError):
        return (
            'Check the device clock and network or use the offline ZIP.'
            if en else
            '无法建立安全连接，请检查设备时间和网络，或使用完整离线包。'
        )
    messages = {
        'STORAGE_PLAN_CHANGED': ('文件已变化，请重新清理。', 'Files changed. Try cleaning again.'),
        'Another update is active': ('正在更新，请等待完成。', 'Update in progress. Try again later.'),
        'ONLINE_CANCELLED': ('已取消更新。', 'Update cancelled.'),
        'ONLINE_TIMEOUT': ('连接超时，请重试。', 'Connection timed out. Try again.'),
        'ONLINE_SHORT_READ': ('下载中断，请重试。', 'Download interrupted. Try again.'),
        'ONLINE_RANGE_INVALID': ('无法续传，请重新检查更新。', 'Cannot resume. Check for updates again.'),
        'ONLINE_DOWNLOAD_BUSY': ('正在下载，请稍后再试。', 'Download in progress. Try again later.'),
        'ONLINE_CACHE_PATH_INVALID': ('请使用完整离线包安装。', 'Install from the full offline ZIP.'),
        'ONLINE_OFFER_INVALID': ('请稍后再检查更新。', 'Check for updates later.'),
        'ONLINE_RESPONSE_INVALID': ('下载服务繁忙，请稍后重试。', 'Download service busy. Retry later.'),
        'ONLINE_REDIRECT_REJECTED': ('请从项目下载页获取完整包。', 'Get the full ZIP from the project page.'),
        'GENERATION_NOT_NEWER': ('请选择更新的版本，或打开“选择恢复版本”。', 'Select a newer version or restore a saved version.'),
        'NO_PREVIOUS_PROGRAM_GENERATION': ('暂无上一版本备份。', 'No previous version saved.'),
        'CE_REGISTRY_FORMAT_REQUIRES_EXPLICIT_OFFLINE_RESTORE': ('旧版本不支持当前资料库，请选择兼容的版本。', 'Select a version compatible with this library.'),
        'RECOVERY_POINT_INVALID': ('恢复包有误，请重新下载完整包。', 'Invalid backup. Download the full ZIP.'),
        'RECOVERY_STORE_LIMIT': ('请尝试“恢复上一版本”。', 'Try restoring the previous version.'),
    }
    if code in messages:
        return messages[code][int(en)]
    if code in ('ONLINE_GENERATION_MISMATCH', 'ONLINE_TRACK_MISMATCH', 'ONLINE_LEGACY_UNVERIFIED', 'ONLINE_MIRROR_CONFLICT'):
        return 'Update pending. Check again later.' if en else '更新源正在同步，请稍后重试。'
    if code in ('ONLINE_CONTENT_INVALID', 'ONLINE_PACKAGE_INVALID', 'ONLINE_LENGTH_INVALID'):
        return 'Invalid package. Download the full ZIP.' if en else '安装包有误，请重新下载完整包。'
    if isinstance(error, UpdateError) and ('signature' in code or code.startswith('Offline ')):
        return (
            'Package signature verification failed; re-download the official full ZIP.'
            if en else
            '安装包校验失败，请从项目下载页重新下载完整包。'
        )
    if (isinstance(error, OSError) and stage in (None, 'online')) or code.startswith('ONLINE_'):
        return (
            'Check your network and try again or use the offline ZIP.'
            if en else
            '下载未完成，请检查网络后重试。'
        )
    return (
        'Installation incomplete; reopen "Bobbi TV · Start" to recover or retry.'
        if en else
        '安装未完成，请重新打开“波比 TV · 开始使用”恢复或重试。'
    )


def diagnosis(stage, error):
    """One line shared by the television and Kodi log. Never echo an exception."""
    where = {'init': '初始化', 'font': '界面字体', 'lang': '界面语言', 'recover': '恢复安装', 'menu': '读取状态',
             'storage': '存储预检', 'online': '在线更新', 'apply': '安装组件', 'rollback': '恢复程序',
             'settings': '进入设置', 'remove': '移除影院', 'validate': '校验安装包'}.get(stage, '安装')
    reason, _, detail = str(error).partition(':')
    known = {'REMOVAL_MASTER_REQUIRED', 'REMOVAL_CUSTOM_FILES', 'REMOVAL_DEPENDANT', 'REMOVAL_DIRECTORY_CHANGED',
             'REMOVAL_DEPENDENCY_UNKNOWN', 'REMOVAL_PROOF_REQUIRED', 'REMOVAL_SOUND_UNCONFIRMED',
             'REMOVAL_SUBTITLES_UNCONFIRMED',
             'DEPENDENCY_UNAVAILABLE', 'DEPENDENCY_ENABLE_FAILED', 'DEPENDENCY_GRAPH_INVALID',
             'DEPENDENCY_NEEDS_UPGRADE', 'DEPENDENCY_DIRECTORY_CONFLICT', 'DEPENDENCY_PREPARATION_CANCELLED',
             'COMPONENT_REGISTRATION_FAILED', 'COMPONENT_ENABLE_FAILED', 'HOST_ACTIVATION_NOT_CONFIRMED',
             'CRYPTO_DEPENDENCY_UNUSABLE', 'PLAYER_API_UNAVAILABLE',
             'ADDON_STATE_UNKNOWN', 'CINEMA_SERVICE_NOT_READY', 'CINEMA_SERVICE_NOT_STOPPED', 'INSTALL_SKIN_NOT_CONFIRMED',
             'CINEMA_DISABLE_NOT_CONFIRMED', 'CINEMA_STOP_NOT_ACCEPTED', 'ADDON_REFRESH_CANCELLED',
             'ADDON_REFRESH_NOT_CONFIRMED', 'INSTALLATION_PATHS_INVALID', 'INSTALLATION_JOURNAL_INVALID',
             'INSTALLATION_SPACE_REQUIRED', 'INSTALLATION_RECOVERY_REQUIRED', 'PLAYBACK_ACTIVE',
             'GENERATION_NOT_NEWER', 'PREVIOUS_PROGRAM_INCOMPLETE', 'PREVIOUS_PROGRAM_SPECIAL_FILE',
             'PREVIOUS_PROGRAM_RECEIPT_REQUIRED', 'CE_CATALOG_SCHEMA_UNREADABLE', 'CE_CATALOG_SCHEMA_UNINITIALIZED_OR_UNKNOWN',
             'CE_CATALOG_PROGRAM_SCHEMA_UNPROVEN', 'CE_CATALOG_OTHER_PROFILES_REQUIRE_EXPLICIT_REVIEW',
             'CE_CATALOG_SCHEMA_INCOMPATIBLE_REQUIRES_EXPLICIT_OFFLINE_RESTORE',
             'CE_REGISTRY_FORMAT_REQUIRES_EXPLICIT_OFFLINE_RESTORE', 'HOST_RESTORE_NOT_CONFIRMED'}
    allowed_addons = MANAGED | UPSTREAM_COMPONENTS | HOST_COMPONENTS | {ZH_CN_ADDON_ID}
    extra_version = ''
    if reason == 'DEPENDENCY_NEEDS_UPGRADE':
        code = reason
        comp_part, _, ver_part = detail.partition(':')
        detail = comp_part if comp_part in allowed_addons else ''
        if detail and re.fullmatch(r'[A-Za-z0-9.+_@~:-]+->[A-Za-z0-9.+_@~:-]+', ver_part):
            extra_version = ver_part
    elif reason in known:
        code = reason
        first_part = detail.partition(':')[0]
        detail = first_part if first_part in allowed_addons else ''
    elif reason in ('Kodi dependency too old', 'Kodi dependency missing or invalid'):
        code = 'DEPENDENCY_TOO_OLD' if reason == 'Kodi dependency too old' else 'DEPENDENCY_MISSING'
        candidate_comp = detail.strip().split(';', 1)[0].split()[0] if detail.strip() else ''
        if candidate_comp in allowed_addons:
            detail = candidate_comp
            reason = 'DEPENDENCY_UNAVAILABLE'
        else:
            detail = ''
    elif isinstance(error, BadZipFile):
        code = 'ZIP_INVALID'
    elif isinstance(error, OSError):
        code = 'IO_' + errno.errorcode.get(getattr(error, 'errno', None), 'UNAVAILABLE')
    elif isinstance(error, ImportError):
        code = 'MODULE_UNAVAILABLE'
    elif reason == 'Kodi RPC failed' and detail.strip() in {'Addons.GetAddons','Addons.GetAddonDetails',
            'Addons.SetAddonEnabled','Settings.GetSettingValue','Settings.SetSettingValue','JSONRPC.Introspect'}:
        code = 'KODI_RPC ' + detail.strip()
    elif type(error) in (KeyError, TypeError, AttributeError, IndexError, TimeoutError, ValueError):
        code = type(error).__name__
    else:
        code = 'PACKAGE_CHECK' if isinstance(error, UpdateError) else 'INSTALL_ERROR'
    component = detail if reason in known and detail in allowed_addons else ''
    tb = error.__traceback__
    frame = ''
    while tb:
        source = Path(tb.tb_frame.f_code.co_filename).stem
        if source in {'ce_installer','ce_install_ui','ce_entry','ce_install_language',
                      'ce_kodi_host','ce_install_errors','ce_recovery','ce_storage','kodi','updates',
                      'offline_updates','catalog_compatibility','online_updates','upstream_addons','bootstrap_i18n'}:
            frame = f'{source}:{tb.tb_lineno}'
        tb = tb.tb_next
    return ' · '.join(v for v in (where, code, component, extra_version, frame) if v)
