"""Minimal generated/projected ZH/EN strings and official zh_cn pack verifier for start bootstrap.

Runs inside script.bobbi.start/bootstrap BEFORE script.module.bobbi.platform is
installed or registered in Kodi. Never imports bobbi_core or assumes xbmcaddon
can resolve script.module.bobbi.platform.
"""
import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import xml.etree.ElementTree as ET
import zipfile

ZH_CN_ADDON_ID = 'resource.language.zh_cn'
ZH_CN_VERSION = '11.0.105'
ZH_CN_FILENAME = 'resource.language.zh_cn-11.0.105.zip'
ZH_CN_BYTES = 169288
ZH_CN_SHA256 = '3afd256581ffb40c6439c8f55f00db747459d97b0e664f97b84aab6a81821a9a'
ZH_CN_RELATIVE_DIR = Path('resources/language_packs')

# Authoritative minimal installer/recovery/storage/language strings (IDs 32900+).
# Resolved dynamically at call time from Kodi's active locale; never cached at import.
STRINGS = {
    'recover_retry': (32900, '重试恢复', 'Retry recovery'),
    'recover_prev': (32901, '恢复上一版本', 'Restore previous version'),
    'recover_exit': (32902, '稍后再试', 'Try later'),
    'recover_title': (32903, '安装未完成', 'Installation incomplete'),
    'source_title': (32904, '安装来源', 'Installation source'),
    'source_browse': (32905, '选择完整安装包', 'Choose full installation ZIP'),
    'source_embedded': (32906, '使用内附版本', 'Use embedded package'),
    'source_browse_heading': (32907, '选择波比 TV 完整安装包', 'Select Bobbi TV full installation ZIP'),
    'online_title': (32908, '软件更新', 'Software update'),
    'online_checking': (32909, '正在检查更新', 'Checking for updates'),
    'reopen_cinema': (32910, '更新完成，请重新进入影院', 'Updated. Reopen Bobbi Cinema.'),
    'online_stable_behind': (32911, '暂无更新的正式版', 'No newer stable version'),
    'online_up_to_date_body': (32912, '暂无新版本', 'No updates available'),
    'online_confirm_title': (32922, '安装 {tag}？', 'Install {tag}?'),
    'online_confirm_body': (32923, '下载并安装约 {mb} MB 的更新？', 'Download and install this {mb} MB update?'),
    'online_downloading': (32924, '正在下载更新', 'Downloading update'),
    'menu_title': (32925, '波比 TV', 'Bobbi TV'),
    'menu_settings': (32926, '影院设置', 'Cinema settings'),
    'menu_install_local': (32927, '安装本地包', 'Install from ZIP'),
    'menu_rollback': (32928, '恢复上一版本', 'Restore previous version'),
    'menu_return_kodi': (32929, '返回 Kodi 界面', 'Return to Kodi interface'),
    'menu_online': (32930, '检查更新', 'Check for updates'),
    'menu_storage': (32931, '存储空间与清理', 'Storage and cleanup'),
    'menu_recovery': (32932, '选择恢复版本', 'Select recovery version'),
    'track_title': (32934, '更新通道', 'Update channel'),
    'track_opt_stable': (32935, '正式版', 'Stable'),
    'track_opt_preview': (32936, '预览版（测试）', 'Preview (testing)'),
    'restored_title': (32939, '版本已恢复', 'Version restored'),
    'restored_body': (32940, '请重新启动 Kodi', 'Restart Kodi to finish'),
    'reopen_restored': (32941, '请重新进入影院', 'Reopen Bobbi Cinema'),
    'installed_online_body': (32942, '更新完成', 'Update complete'),
    'installed_offline_body': (32943, '安装完成', 'Installation complete'),
    'install_confirm_title': (32945, '安装波比 TV', 'Install Bobbi TV'),
    'rollback_confirm_title': (32947, '恢复上一版本？', 'Restore previous version?'),
    'rollback_confirm_body': (32948, '仅恢复程序。完成后请重新启动 Kodi。', 'Restore program files only. Restart Kodi afterwards.'),
    'report_old_backup_title': (32949, '无法恢复旧版', 'Cannot restore previous version'),
    'report_failed_title': (32950, '操作未完成', 'Operation incomplete'),
    'report_old_backup_body': (32951, '备份不完整，请使用完整安装包。', 'The backup is incomplete. Use the full installation ZIP.'),
    'report_diag_prefix': (32952, '\n参考码 ', '\nReference code '),
    'lang_prompt_title': (32957, '界面语言', 'Interface language'),
    'lang_opt_zh': (32958, '简体中文', '简体中文 (Simplified Chinese)'),
    'lang_opt_keep_en': (32959, '英语', 'English'),
    'lang_pack_unavailable_title': (32960, '中文语言包', 'Chinese language pack'),
    'lang_pack_unavailable_body': (32961, '下载失败，请在设置中重试', 'Unavailable. Retry in Settings.'),
    'recovery_empty_title': (32962, '暂无恢复版本', 'No saved recovery versions'),
    'recovery_empty_body': (32963, '可尝试恢复上一版本', 'Try restoring the previous version'),
    'recovery_select_title': (32964, '选择恢复版本', 'Select recovery version'),
    'recovery_row': (32965, '版本 {seq} · {mib:.1f} MB', 'Version {seq} · {mib:.1f} MB'),
    'recovery_confirm_title': (32968, '恢复到版本 {seq}？', 'Restore version {seq}?'),
    'storage_title': (32973, '存储空间与清理', 'Storage and cleanup'),
    'storage_empty': (32974, '暂无可清理的文件', 'Nothing to clean up'),
    'storage_confirm_body': (
        32979, '可用空间 {free:.1f} MB。清理 {size:.1f} MB 的缓存和临时文件？',
        '{free:.1f} MB free. Clear {size:.1f} MB of cached and temporary files?',
    ),
    'storage_done_title': (32980, '清理完成', 'Cleanup complete'),
    'storage_done_body': (32981, '已释放 {removed:.1f} MB', 'Freed {removed:.1f} MB'),
    'installed_entry_pending': (32982, '安装完成，请重启 Kodi', 'Restart Kodi to finish setup'),
    'install_verify': (32983, '正在检查安装包', 'Checking package'),
    'install_files': (32984, '正在安装波比 TV', 'Installing Bobbi TV'),
    'install_catalog': (32985, '正在安装离线资料库', 'Installing offline library'),
    'install_skin': (32986, '正在安装皮肤和字体', 'Installing skin and fonts'),
    'install_dependencies': (32987, '正在准备插件', 'Preparing add-ons'),
    'install_switch': (32988, '正在启用影院', 'Activating cinema'),
    'install_recovery': (32989, '正在备份', 'Backing up'),
    'install_entry': (32990, '正在更新启动器', 'Updating launcher'),
    'menu_enable': (32991, '在当前档案启用影院', 'Enable cinema for this profile'),
    'profile_enabled': (32992, '已启用影院', 'Cinema enabled'),
    'menu_remove': (32993, '卸载波比 TV', 'Uninstall Bobbi TV'),
    'removal_master': (32994, '请切换到主档案并解锁后卸载。', 'Switch to the master profile and unlock it to uninstall.'),
    'removal_confirm': (
        32995, '为所有档案卸载波比 TV？\n账号、资料库和观看记录会保留。',
        'Uninstall Bobbi TV for all profiles?\nAccounts, libraries and watch history will be kept.',
    ),
    'removal_done': (32996, '已卸载波比 TV', 'Bobbi TV uninstalled'),
    'menu_enter': (32997, '进入波比影院', 'Enter Bobbi Cinema'),
    'removal_verify': (32998, '正在检查插件', 'Checking add-ons'),
    'removal_programs': (32999, '正在卸载波比 TV', 'Uninstalling Bobbi TV'),
    'menu_repair': (33000, '重新安装影院', 'Reinstall cinema'),
    'cancel': (33002, '取消', 'Cancel'),
    'remove': (33005, '卸载', 'Uninstall'),
    'restore': (33006, '恢复', 'Restore'),
    'update': (33008, '更新', 'Update'),
    'cleanup': (33009, '清理', 'Clean Up'),
}


def normalize_locale(locale):
    """Map Kodi addon locale IDs or ISO tags to 'zh_cn' or 'en_gb'."""
    if not isinstance(locale, str) or not locale.strip():
        return None
    low = locale.strip().lower().replace('-', '_')
    if low in ('zh_cn', 'zh_hans', 'zh_tw', 'zh_hk', 'zh', 'chinese', 'chinese (simple)'):
        return 'zh_cn'
    if low.startswith('resource.language.zh_'):
        return 'zh_cn'
    if low in ('default',):
        return None
    return 'en_gb'


def is_cjk_locale(locale=None, *, host=None, rpc_fn=None):
    if locale is None:
        locale = active_locale(host=host, rpc_fn=rpc_fn)
    if not isinstance(locale, str) or not locale.strip():
        return False
    low = locale.strip().lower().replace('-', '_')
    return any(tag in low for tag in ('zh_cn', 'zh_tw', 'zh_hk', 'zh_hans', 'zh_hant', 'ja_jp', 'ko_kr')) or low in ('zh', 'ja', 'ko')


def active_locale(host=None, rpc_fn=None):
    """Read Kodi's live UI locale dynamically without caching across switches."""
    if getattr(host, 'install_locale', None) == 'zh_cn':
        return 'zh_cn'  # Only this launcher's prompts, before first registration.
    raw = None
    if host is not None and callable(getattr(host, 'locale', None)):
        try:
            raw = host.locale()
        except Exception:
            raw = None
    if raw is None and callable(rpc_fn):
        try:
            import sys
            xbmc_mod = sys.modules.get('xbmc')
            if xbmc_mod is not None and hasattr(xbmc_mod, 'executeJSONRPC'):
                res = rpc_fn('Settings.GetSettingValue', {'setting': 'locale.language'})
                if isinstance(res, dict):
                    raw = res.get('value')
        except Exception:
            raw = None
    normalized = normalize_locale(raw)
    return normalized or 'zh_cn'


def tr(key, locale=None, *, host=None, rpc_fn=None, **kwargs):
    """Return localized string for key in active/specified locale ('zh_cn' default, 'en_gb' fallback)."""
    entry = STRINGS[key]
    lang = normalize_locale(locale) if locale is not None else active_locale(host=host, rpc_fn=rpc_fn)
    text = entry[1] if (lang or 'zh_cn') == 'zh_cn' else entry[2]
    return text.format(**kwargs) if kwargs else text


def notify(dialog, host, title, body, **values):
    """A skin reload can close the dialog while the transaction finishes."""
    try:
        locale = active_locale(host=host)
        dialog.notification(tr(title, locale), tr(body, locale, **values), sound=False)
    except (AttributeError, RuntimeError, TypeError):
        pass


def button_labels(host, action):
    """Kodi takes the cancel label first, regardless of skin layout."""
    locale = active_locale(host=host)
    return tr('cancel', locale), tr(action, locale)


def parse_po(raw_text):
    """Parse Kodi Gettext PO #32xxx entries without external libraries."""
    entries = {}
    current_id = None
    msgid_lines = []
    msgstr_lines = []
    mode = None

    def flush():
        nonlocal current_id, msgid_lines, msgstr_lines, mode
        if current_id is not None:
            msgid = ''.join(msgid_lines)
            msgstr = ''.join(msgstr_lines)
            if current_id in entries:
                raise ValueError(f'Duplicate PO id #{current_id}')
            entries[current_id] = (msgid, msgstr)
        current_id = None
        msgid_lines = []
        msgstr_lines = []
        mode = None

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith('msgctxt '):
            flush()
            m = re.match(r'^msgctxt\s+"#(\d+)"$', line)
            if m:
                current_id = int(m.group(1))
            continue
        if line.startswith('#'):
            continue
        if line.startswith('msgid '):
            mode = 'id'
            msgid_lines = [_unescape_po(line[6:].strip())]
        elif line.startswith('msgstr '):
            mode = 'str'
            msgstr_lines = [_unescape_po(line[7:].strip())]
        elif line.startswith('"') and mode in ('id', 'str'):
            (msgid_lines if mode == 'id' else msgstr_lines).append(_unescape_po(line))
    flush()
    return entries


def _unescape_po(token):
    if len(token) < 2 or not (token.startswith('"') and token.endswith('"')):
        raise ValueError('Invalid PO quoted string')
    body = token[1:-1]
    return (
        body.replace(r'\n', '\n')
        .replace(r'\t', '\t')
        .replace(r'\"', '"')
        .replace(r'\\', '\\')
    )


def render_minimal_po(lang='en_gb'):
    """Project STRINGS to standard Kodi strings.po format for verification/build."""
    lines = [
        '# Bobbi TV bootstrap minimal strings',
        'msgid ""',
        'msgstr ""',
        '"Content-Type: text/plain; charset=UTF-8\\n"',
        f'"Language: {lang}\\n"',
        '',
    ]
    for _key, (num_id, zh_val, en_val) in sorted(STRINGS.items(), key=lambda kv: kv[1][0]):
        esc_en = en_val.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
        esc_zh = zh_val.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
        lines.append(f'msgctxt "#{num_id}"')
        lines.append(f'msgid "{esc_en}"')
        lines.append(f'msgstr "{esc_zh if lang == "zh_cn" else ""}"')
        lines.append('')
    return '\n'.join(lines)


def verify_zh_cn_archive(raw_bytes, provenance=None, *, host_resource_version='1.0.0'):
    """Verify official Kodi Omega resource.language.zh_cn archive bytes and inner manifest."""
    from .updates import UpdateError, archive_rows
    from .upstream_addons import compare_versions, kodi_version

    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) != ZH_CN_BYTES:
        raise UpdateError('LANGUAGE_PACK_SIZE_INVALID')
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if digest != ZH_CN_SHA256:
        raise UpdateError('LANGUAGE_PACK_HASH_INVALID')
    if provenance is not None:
        if (not isinstance(provenance, dict)
                or provenance.get('addon_id') != ZH_CN_ADDON_ID
                or provenance.get('version') != ZH_CN_VERSION
                or provenance.get('file') != ZH_CN_FILENAME
                or provenance.get('bytes') != ZH_CN_BYTES
                or provenance.get('sha256') != ZH_CN_SHA256):
            raise UpdateError('LANGUAGE_PACK_PROVENANCE_INVALID')
    try:
        zf = zipfile.ZipFile(BytesIO(raw_bytes))
    except zipfile.BadZipFile as error:
        raise UpdateError('LANGUAGE_PACK_ARCHIVE_INVALID') from error
    with zf:
        rows = archive_rows(zf, {'id': ZH_CN_ADDON_ID})
        names = {row.filename for row in rows if not row.is_dir()}
        required_members = {
            'resource.language.zh_cn/addon.xml',
            'resource.language.zh_cn/resources/langinfo.xml',
            'resource.language.zh_cn/resources/strings.po',
        }
        if not required_members <= names:
            raise UpdateError('LANGUAGE_PACK_MEMBERS_INVALID')
        xml_raw = zf.read('resource.language.zh_cn/addon.xml')
        if b'<!DOCTYPE' in xml_raw.upper() or b'<!ENTITY' in xml_raw.upper():
            raise UpdateError('LANGUAGE_PACK_XML_REJECTED')
        try:
            root = ET.fromstring(xml_raw)
        except ET.ParseError as error:
            raise UpdateError('LANGUAGE_PACK_XML_INVALID') from error
        if root.tag != 'addon' or root.get('id') != ZH_CN_ADDON_ID or root.get('version') != ZH_CN_VERSION:
            raise UpdateError('LANGUAGE_PACK_IDENTITY_INVALID')
        kodi_version(root.get('version'))
        ext = root.find('./extension[@point="kodi.resource.language"]')
        if ext is None or ext.get('locale', '').lower() != 'zh_cn':
            raise UpdateError('LANGUAGE_PACK_LOCALE_INVALID')
        for dep in root.findall('./requires/import'):
            if dep.get('optional') == 'true':
                continue
            dep_id = dep.get('addon')
            dep_ver = dep.get('version', '0.0.0')
            kodi_version(dep_ver)
            if dep_id != 'kodi.resource':
                raise UpdateError('LANGUAGE_PACK_DEPENDENCY_UNSUPPORTED:' + str(dep_id))
            if host_resource_version is not None and compare_versions(host_resource_version, dep_ver) < 0:
                raise UpdateError('LANGUAGE_PACK_HOST_INCOMPATIBLE')
        for row in rows:
            parts = PurePosixPath(row.filename).parts
            if not parts or parts[0] != ZH_CN_ADDON_ID:
                raise UpdateError('LANGUAGE_PACK_ARCHIVE_INVALID')
    return {
        'addon_id': ZH_CN_ADDON_ID,
        'version': ZH_CN_VERSION,
        'bytes': ZH_CN_BYTES,
        'sha256': ZH_CN_SHA256,
    }
