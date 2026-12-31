"""One local restore point per Kodi profile. No generic settings or XML export."""
import hashlib
import json

from .home_layout_presets import _apply, _effective
from .home_preferences import _kodi_skin_accessors
from .home_rails_meta import HOME_RAIL_KEYS, HOME_SPACE_KEYS, HOME_OPTIONAL_SPACE_KEYS
from .profile_files import ProfileFile


# Deliberately opt-in. Even a future addition to the UI is not implicitly safe
# to export. No source IDs, pinned URLs, credentials, permissions or host state.
_PLAYBACK = ('cinema_continuity_enabled', 'silent_resume', 'skip_intro_enabled', 'subtitle_automation',
             'auto_play', 'autoscrape_next_episode')
_SKIN = ('BobbiNavTopBar', 'BobbiReduceMotion', 'OSDAutoClose', 'BobbiConfirmStop', 'BobbiCompactHome')
_NAME = 'addon_data/script.module.bobbi.platform/profile-preferences.json'


def _boolean_map(value, keys):
    return (type(value) is dict and set(value) == set(keys)
            and all(type(item) is bool for item in value.values()))


def _members(value, keys, *, all_keys=False):
    return (type(value) is list and all(isinstance(key, str) and key in keys for key in value)
            and len(value) == len(set(value)) and (not all_keys or len(keys) == len(value)))


def _validate(prefs):
    if (type(prefs) is not dict or set(prefs) != {'playback', 'home'}
            or not _boolean_map(prefs['playback'], _PLAYBACK)):
        raise ValueError('PROFILE_SETTINGS_INVALID')
    home = prefs['home']
    fixed = [key for key in HOME_SPACE_KEYS if key not in HOME_OPTIONAL_SPACE_KEYS]
    if home is not None and (
            type(home) is not dict or set(home) != {'flags', 'rails', 'hidden', 'spaces', 'visible'}
            or not _boolean_map(home['flags'], _SKIN)
            or not _members(home['rails'], HOME_RAIL_KEYS, all_keys=True)
            or not _members(home['hidden'], HOME_RAIL_KEYS)
            or not _members(home['spaces'], HOME_SPACE_KEYS, all_keys=True)
            or home['spaces'][:len(fixed)] != fixed
            or not _members(home['visible'], HOME_SPACE_KEYS)
            or not set(fixed).issubset(home['visible'])):
        raise ValueError('PROFILE_LAYOUT_INVALID')
    return prefs


def _encode(prefs):
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    digest = hashlib.sha256(canonical(_validate(prefs))).hexdigest()
    return canonical({'schema': 'bobbi-preferences-v1', 'preferences': prefs, 'sha256': digest}) + b'\n'


def _decode(raw):
    if not raw:
        raise ValueError('NO_PROFILE_BACKUP')
    try:
        prefs = json.loads(raw.decode('ascii'))['preferences']
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError('PROFILE_BACKUP_INVALID') from None
    # A checksum detects accidental damage. Check the closed schema and an exact
    # canonical representation too, including duplicate keys and trailing data.
    if raw != _encode(prefs):
        raise ValueError('PROFILE_BACKUP_INVALID')
    return prefs


def _layout(home):
    return home['rails'], set(home['hidden']), home['spaces'], set(home['visible'])


class Preferences:
    def __init__(self, addon, skin):
        self.addon = addon
        self.skin = skin

    def _read(self, key):
        if key in _SKIN:
            return self.skin[0](key)
        value = self.addon.getSetting(key)
        return {'true': True, 'false': False}.get(value.lower() if isinstance(value, str) else '')

    def _write(self, key, value):
        if key in _SKIN:
            self.skin[2](key, value)
        else:
            self.addon.setSetting(key, 'true' if value else 'false')

    def snapshot(self, with_home):
        home = None
        if with_home:
            if self.skin is None:
                raise ValueError('BOBBI_SKIN_REQUIRED')
            rails, hidden, spaces, visible = _effective(self.skin)
            home = dict(flags={key: self._read(key) for key in _SKIN}, rails=rails,
                        hidden=sorted(hidden), spaces=spaces, visible=sorted(visible))
        return _validate(dict(playback={key: self._read(key) for key in _PLAYBACK}, home=home))

    def restore(self, expected, target, current):
        """Verify the confirmed snapshot and every write. Undo only edits we still own."""
        _validate(target)
        with_home = target['home'] is not None
        if not current() or expected != self.snapshot(with_home) or not current():
            return False
        edits = []
        applied = False
        complete = False
        try:
            groups = [(expected['playback'], target['playback'])]
            if with_home:
                groups.append((expected['home']['flags'], target['home']['flags']))
            for before, wanted in groups:
                for key, value in wanted.items():
                    if value == before[key]:
                        continue
                    if not current() or self._read(key) != before[key] or not current():
                        return False
                    edits.append((key, before[key], value))
                    self._write(key, value)
                    if not current() or self._read(key) is not value:
                        return False
            if with_home and _layout(expected['home']) != _layout(target['home']):
                applied = _apply(_layout(expected['home']), _layout(target['home']), self.skin, current)
                if not applied:
                    return False
            complete = current() and self.snapshot(with_home) == target and current()
            return complete
        finally:
            if not complete:
                if applied and current():
                    try:
                        _apply(_layout(target['home']), _layout(expected['home']), self.skin, current)
                    except (OSError, RuntimeError, ValueError):
                        pass  # Still try to restore the independent switches.
                for key, old, ours in reversed(edits):
                    try:
                        if current() and self._read(key) is ours and current():
                            self._write(key, old)
                    except (ValueError, OSError, RuntimeError):
                        continue


def show(dialog, host, *, restore):
    import xbmcaddon
    t = host.text
    title = t('恢复当前档案偏好', 'Restore profile preferences') if restore else t(
        '备份当前档案偏好', 'Back up profile preferences')
    try:
        target = ProfileFile(host.profile, _NAME)
        if target.path.parent != host.binding.root() or not host.writable():
            raise ValueError('PROFILE_CHANGED')
        existing = target.read()
        if restore and existing is None:
            dialog.ok(title, t('这个档案还没有备份。', 'There is no backup for this profile yet.'))
            return
        saved = _decode(existing) if restore else None
        skin = _kodi_skin_accessors() if host.skin == 'skin.bobbi.cinema' else None
        with_home = saved['home'] is not None if restore else skin is not None
        if with_home and not skin:
            dialog.ok(title, t('请切换到波比影院皮肤后恢复主页布局。', 'Switch to the Bobbi skin to restore the home layout.'))
            return
        prefs = Preferences(xbmcaddon.Addon('plugin.video.bobbi'), skin)
        before = prefs.snapshot(with_home)
        detail = t('常用播放偏好', 'Quick playback preferences')
        if with_home:
            detail += t('、内置栏目、导航和界面偏好', ', built-in rows, navigation and interface preferences')
        notice = (t('会替换这些当前偏好。', 'Replace these current preferences.') if restore else
                  t('仅保存到本机，覆盖上次备份。', 'Replace the previous local backup.'))
        explanation = detail + '\n' + notice + t('不含账号、来源、观看记录或遥控权限。',
                                              ' Accounts, sources, history and remote permissions are excluded.')
        action = t('恢复', 'Restore') if restore else t('备份', 'Back Up')
        if not host.writable() or not dialog.yesno(title, explanation, t('取消', 'Cancel'), action):
            return
        if not host.writable():
            return
        if restore:
            if target.read() != existing or not prefs.restore(before, saved, host.writable):
                raise ValueError('PROFILE_RESTORE_UNCONFIRMED')
        else:
            if before != prefs.snapshot(with_home):
                raise ValueError('PROFILE_SETTINGS_CHANGED')
            target.replace(existing, _encode(before), host.writable)
        if host.current():
            dialog.ok(title, t('已恢复并核对。', 'Restored and verified.') if restore else
                      t('已在本档案保存。可在这里选择“恢复当前档案偏好”。',
                        'Saved locally in this profile. Use Restore profile preferences here to restore.'))
    except (ValueError, OSError, RuntimeError):
        if host.current():
            dialog.ok(title, t('未能确认完成。请检查备份、档案权限及当前偏好，再重试。',
                               'Could not confirm completion. Check the backup, profile permissions and preferences.'))
