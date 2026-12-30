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
    if code == 'REMOVAL_SOUND_UNCONFIRMED':
        return ('Could not confirm the sound theme. Check GUI sounds under System → Audio in Kodi, then retry.'
                if en else '未能确认音效包。请在 Kodi 的“系统 → 音频”中检查界面音效，然后重试卸载。')
    if code == 'REMOVAL_SUBTITLES_UNCONFIRMED':
        return ('Check the default movie and TV services in Kodi subtitle settings, then retry removal.'
                if en else '未能确认默认字幕服务。请在 Kodi 字幕设置中检查电影和剧集的默认服务，然后重试卸载。')
    if code.startswith('REMOVAL_'):
        if code.startswith('REMOVAL_DEPENDANT:'):
            return ('Another Kodi add-on requires Bobbi. Remove that dependency first.' if en else
                    '其他 Kodi 插件仍依赖波比组件。请先处理这项依赖。')
        if code.startswith('REMOVAL_CUSTOM_FILES:'):
            return ('A program folder contains changed files. Back them up before trying again.' if en else
                    '组件目录中有自定义或已修改的文件，已保留原文件。请备份后再处理。')
        return ('Could not verify the removal. Reopen Get Started to check the installed files.' if en else
                '未能确认卸载。请重新打开“开始使用”核对已安装的文件。')
    if code.startswith(('DEPENDENCY_NEEDS_UPGRADE:', 'DEPENDENCY_HANDOFF_OPENED:')):
        parts = code.split(':', 2)
        comp = parts[1] if len(parts) > 1 and parts[1] in UPSTREAM_COMPONENTS | HOST_COMPONENTS else ''
        ver_spec = parts[2] if len(parts) > 2 and re.fullmatch(r'[A-Za-z0-9.+_@~:-]+->[A-Za-z0-9.+_@~:-]+', parts[2]) else ''
        have_ver, _, need_ver = ver_spec.partition('->') if ver_spec else ('', '', '')
        if code.startswith('DEPENDENCY_HANDOFF_OPENED:'):
            detail_en = f' for {comp} ({have_ver} -> {need_ver})' if comp and have_ver and need_ver else (f' for {comp}' if comp else '')
            detail_zh = f' {comp}（已装 {have_ver}，需 {need_ver}）' if comp and have_ver and need_ver else (f' {comp}' if comp else '')
            return (
                f'Opened Kodi Dependencies (addons://dependencies/){detail_en}. Select it and click "Update", then reopen "Bobbi TV · Get Started" to continue.'
                if en else
                f'已打开 Kodi“依赖项”列表（addons://dependencies/）以更新{detail_zh}。请在列表中点选该组件并点击“更新”，完成后重新打开“波比 TV · 开始使用”继续。'
            )
        detail_en = f' ({comp}: installed {have_ver}, required {need_ver})' if comp and have_ver and need_ver else (f' ({comp})' if comp else '')
        detail_zh = f'（{comp} 当前 {have_ver}，需至少 {need_ver}）' if comp and have_ver and need_ver else (f'（{comp}）' if comp else '')
        return (
            f'Installed Kodi dependency{detail_en} is older than required (existing files are never overwritten). Open Kodi Dependencies (addons://dependencies/), select {comp or "the add-on"} -> Update, then reopen "Bobbi TV · Get Started".'
            if en else
            f'Kodi 已安装的依赖{detail_zh}版本低于所需下限（不会私自覆盖现有目录）。请在 Kodi“依赖项”列表（addons://dependencies/）中点选该组件并点击“更新”，完成后再打开“波比 TV · 开始使用”。'
        )
    if code.startswith('DEPENDENCY_DIRECTORY_CONFLICT:'):
        return (
            'An unregistered residual add-on folder conflicts with a required dependency (existing files were kept untouched). Check your Kodi addons folder or restart Kodi, then retry.'
            if en else
            '检测到未注册的同名插件残留目录（原目录保留未动，不会覆盖或删除）。请重启 Kodi 或在插件管理核对后再试。'
        )
    if code == 'DEPENDENCY_PREPARATION_CANCELLED':
        return (
            'Dependency preparation was cancelled or the active profile changed. Existing files and accounts remain untouched.'
            if en else
            '已取消依赖准备或当前配置已切换。原有组件、账号与数据保持不变。'
        )
    if code.startswith(('DEPENDENCY_UNAVAILABLE:', 'DEPENDENCY_ENABLE_FAILED:')):
        return (
            'Kodi could not install or enable a required dependency (existing Kodi components are never overwritten). Update or enable the add-on below in Kodi, then reopen Start.'
            if en else
            'Kodi 未能启用或满足所需依赖版本（不会私自覆盖 Kodi 组件）。请在 Kodi 插件管理中更新下方组件后，再打开“开始使用”。'
        )
    if code.startswith(('Kodi dependency too old:', 'Kodi dependency missing or invalid:')):
        return (
            'An upstream Kodi dependency is missing or older than required (existing Kodi components are never overwritten). Update it in Kodi Add-ons, then reopen Start.'
            if en else
            'Kodi 已安装的上游依赖版本过低或缺失（不会私自覆盖 Kodi 组件）。请在 Kodi 插件管理中更新对应依赖后，再打开“开始使用”。'
        )
    if code.startswith('COMPONENT_ENABLE_FAILED:') or code == 'HOST_ACTIVATION_NOT_CONFIRMED':
        return (
            'Cinema components are not enabled yet. Reopen Start to recover without deleting data.'
            if en else
            '影院组件尚未启用。请重新打开“开始使用”恢复，不用删除数据。'
        )
    if code.startswith(('ADDON_STATE_UNKNOWN:', 'COMPONENT_REGISTRATION_FAILED:')) or code == 'ADDON_REFRESH_NOT_CONFIRMED':
        return (
            'Kodi has not confirmed add-on registration. Restart Kodi and reopen Start to recover; personal data is kept.'
            if en else
            'Kodi 未确认组件已登记。请重启 Kodi，再打开“开始使用”恢复；不用删除个人数据。'
        )
    if code == 'CRYPTO_DEPENDENCY_UNUSABLE':
        return (
            'Kodi PyCryptodome is unavailable. Install/repair PyCryptodome from your Kodi repository and retry.'
            if en else
            'Kodi 的 PyCryptodome 模块不可用。请用本机 Kodi 仓库修复对应架构的依赖，再重试。'
        )
    if code.startswith('PLAYER_API_UNAVAILABLE:'):
        return (
            'Required Kodi playback RPC interfaces are unavailable; check your CoreELEC / Kodi version.'
            if en else
            '当前 Kodi 未提供所需播放接口，请核对 CoreELEC 和 Kodi 版本。'
        )
    if code == 'CINEMA_SERVICE_NOT_READY':
        return (
            'Cinema service is not ready yet. Restart Kodi and reopen Start; no re-login required.'
            if en else
            '影院服务未就绪。请重启 Kodi 后打开“开始使用”恢复，无需重新登录。'
        )
    if code == 'INSTALL_SKIN_NOT_CONFIRMED':
        return (
            'Temporary skin switch was not confirmed. Restart installation and choose "Yes" on Kodi\'s "Keep skin?" prompt.'
            if en else
            'Kodi 未保留临时界面。重新开始安装，在 Kodi 的“保持皮肤？”弹窗中选“是”。'
        )
    if code == 'CINEMA_SERVICE_NOT_STOPPED':
        return (
            'Previous playback service is still draining. Stop playback, restart Kodi, and reopen Start.'
            if en else
            '旧播放服务尚未退出，未取得替换许可。请停止播放，重启 Kodi 后从“开始使用”恢复。'
        )
    if isinstance(error, BadZipFile):
        return (
            'ZIP file is incomplete; re-download the full package starting with script.bobbi.start-.'
            if en else
            'ZIP 文件不完整，请重新下载文件名以 script.bobbi.start- 开头的完整安装包。'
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
            sizes = ('Need at least {:.1f} MiB, {:.1f} MiB free. '.format(
                plan['required_bytes']/1024**2, plan['free_bytes']/1024**2) if plan else '')
            return sizes + 'Insufficient storage; open "Storage and cleanup" to inspect reclaimable cache.'
        sizes = ('需新增至少 {:.1f} MiB，当前可用 {:.1f} MiB。'.format(
            plan['required_bytes']/1024**2, plan['free_bytes']/1024**2) if plan else '')
        return sizes + '空间不足，请到“存储空间与清理”查看可清理内容。'
    if isinstance(error, PermissionError) or getattr(error, 'errno', None) in (errno.EACCES, errno.EPERM, errno.EROFS):
        return (
            'Storage is not writable; check disk space and permissions without deleting accounts or backups.'
            if en else
            '无法写入存储设备，请检查空间和写入权限，勿删除账号或程序备份。'
        )
    if isinstance(getattr(error, 'reason', error), ssl.SSLError):
        return (
            'Secure TLS connection failed; check device clock and network, or use the full offline ZIP.'
            if en else
            '无法建立安全连接，请检查设备时间和网络，或使用完整离线包。'
        )
    messages_zh = {
        'STORAGE_PLAN_CHANGED': '可清理内容已变化，本次已停止。请重新预览后再清理。',
        'Another update is active': '另一个安装或下载操作正在进行，请等待完成后重试。',
        'ONLINE_CANCELLED': '已取消操作。程序、备份和账号保持不变。',
        'ONLINE_TIMEOUT': '下载或查询超时，请重试。可续传的进度已保留，也可使用完整离线包。',
        'ONLINE_SHORT_READ': '安装包未下载完整，请重试。可续传的进度已保留，现有程序未更改。',
        'ONLINE_LENGTH_INVALID': '安装包大小不符，未安装。请重新下载完整包。',
        'ONLINE_CONTENT_INVALID': '安装包内容不符，未安装。请重新下载完整包。',
        'ONLINE_GENERATION_MISMATCH': '安装包与线上版本不一致，未安装。请稍后重新检查更新。',
        'ONLINE_PACKAGE_INVALID': '安装包不完整，未安装。请重新下载完整包。',
        'ONLINE_RANGE_INVALID': '无法续传这个安装包，请重新检查更新。现有程序未更改。',
        'ONLINE_DOWNLOAD_BUSY': '另一个更新窗口正在下载，请等待完成或关闭它。',
        'ONLINE_CACHE_PATH_INVALID': '下载缓存目录不可用，请改用完整离线包安装。',
        'ONLINE_OFFER_INVALID': '暂时查不到更新，请稍后重试，或从国内下载页获取完整包。',
        'ONLINE_TRACK_MISMATCH': '发行轨道与安装包不匹配，未安装。请等待正确的同轨道版本。',
        'ONLINE_LEGACY_UNVERIFIED': '旧更新入口的稳定版身份尚未核实，未安装。请等待轨道入口同步或使用已核实的离线包。',
        'ONLINE_MIRROR_CONFLICT': '镜像同版本内容冲突，未安装。请等待发布者核对后再试。',
        'ONLINE_RESPONSE_INVALID': '下载服务暂不可用，请重试或使用完整离线包。',
        'ONLINE_REDIRECT_REJECTED': '此下载地址不受支持，请从项目下载页获取完整包。',
        'GENERATION_NOT_NEWER': '所选安装包版本较旧或相同，请通过版本恢复入口使用旧版。',
        'NO_PREVIOUS_PROGRAM_GENERATION': '本机没有上一版本备份，账号与观看记录保留。',
        'CE_REGISTRY_FORMAT_REQUIRES_EXPLICIT_OFFLINE_RESTORE': '目标版本无法确认能读取当前片库来源。已保留程序和资料；如需回退，请显式选择与旧版本配套的数据备份。',
        'RECOVERY_POINT_INVALID': '恢复包不完整或已变化，未恢复。请改用上一版本备份或重新下载完整包。',
        'RECOVERY_STORE_LIMIT': '恢复目录需要检查，请保留文件并联系维护者。仍可尝试“恢复上一版本”。',
    }
    messages_en = {
        'STORAGE_PLAN_CHANGED': 'Reclaimable files changed during confirmation; preview again before cleaning.',
        'Another update is active': 'Another installation or download is currently active; please wait and retry.',
        'ONLINE_CANCELLED': 'Operation cancelled. Programs, backups and accounts remain unchanged.',
        'ONLINE_TIMEOUT': 'Network request timed out; retry to resume or use the full offline package.',
        'ONLINE_SHORT_READ': 'Download incomplete; retry to resume. Installed programs were not changed.',
        'ONLINE_LENGTH_INVALID': 'Package size mismatch; nothing was installed. Re-download the full package.',
        'ONLINE_CONTENT_INVALID': 'Package digest mismatch; nothing was installed. Re-download the full package.',
        'ONLINE_GENERATION_MISMATCH': 'Package generation differs from the published feed; re-check for updates.',
        'ONLINE_PACKAGE_INVALID': 'Package archive is invalid; nothing was installed.',
        'ONLINE_RANGE_INVALID': 'Resume range was rejected; re-check for updates. Installed programs are unchanged.',
        'ONLINE_DOWNLOAD_BUSY': 'Another update window is downloading; wait for it to finish.',
        'ONLINE_CACHE_PATH_INVALID': 'Download cache directory is unusable; install from a full offline package.',
        'ONLINE_OFFER_INVALID': 'Update metadata is currently unavailable; retry later or use a full offline ZIP.',
        'ONLINE_TRACK_MISMATCH': 'Update track does not match the package; wait for a matching release.',
        'ONLINE_LEGACY_UNVERIFIED': 'Legacy feed offer could not be verified against the stable track.',
        'ONLINE_MIRROR_CONFLICT': 'Update mirrors reported conflicting metadata for the same sequence.',
        'ONLINE_RESPONSE_INVALID': 'Download service returned an invalid response; retry or use offline ZIP.',
        'ONLINE_REDIRECT_REJECTED': 'Unsupported download redirect rejected.',
        'GENERATION_NOT_NEWER': 'Selected package is older or already installed; use recovery to roll back.',
        'NO_PREVIOUS_PROGRAM_GENERATION': 'No previous version backup is stored on this device; accounts are kept.',
        'CE_REGISTRY_FORMAT_REQUIRES_EXPLICIT_OFFLINE_RESTORE': 'Target version cannot read the current source registry format; data and programs were kept.',
        'RECOVERY_POINT_INVALID': 'Recovery package is incomplete or modified; use one-step rollback or re-download.',
        'RECOVERY_STORE_LIMIT': 'Recovery directory exceeded inspection bounds; files were preserved.',
    }
    table = messages_en if en else messages_zh
    if code in table:
        return table[code]
    if isinstance(error, UpdateError) and ('signature' in code or code.startswith('Offline ')):
        return (
            'Package signature verification failed; re-download the official full ZIP.'
            if en else
            '安装包校验失败，请从项目下载页重新下载完整包。'
        )
    if (isinstance(error, OSError) and stage in (None, 'online')) or code.startswith('ONLINE_'):
        return (
            'Download incomplete; check network and retry (resumable progress was kept), or use the offline ZIP.'
            if en else
            '下载未完成，请检查网络后重试，或使用完整离线包。可续传的进度已保留。'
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
             'DEPENDENCY_NEEDS_UPGRADE', 'DEPENDENCY_HANDOFF_OPENED', 'DEPENDENCY_DIRECTORY_CONFLICT', 'DEPENDENCY_PREPARATION_CANCELLED',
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
    if reason in ('DEPENDENCY_NEEDS_UPGRADE', 'DEPENDENCY_HANDOFF_OPENED'):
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
