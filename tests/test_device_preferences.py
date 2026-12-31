"""Exercise the actual settings menu, profile files and rollback with disposable data."""
import json
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform import profile_files, profile_preferences, remote_presets
from bobbi_platform.home_rails_meta import HOME_RAIL_KEYS
from device_rig import device, SKIN


def menu(device, *actions):
    device.dialog.choices = list(actions)
    device.run('device_tools')


def test_backup_has_only_explicit_prefs_and_validated_layout_then_restore_on_device(device):
    device.flags.update(BobbiNavTopBar=True, BobbiReduceMotion=True, BobbiCompactHome=True,
                        BobbiHideRail_popular_movies=True, BobbiPinned1=True, BobbiShowSpace_media_servers=True)
    device.slots.update(BobbiRailSlot1='personal_library', BobbiSpaceSlot1='anime',
                        BobbiPinned1Title='CONFIDENTIAL', BobbiPinned1Query='plugin://PRIVATE')
    device.playback.update(silent_resume='true', auto_play='true', password='SECRET', token='SECRET')
    menu(device, '备份当前档案')
    raw = device.backup.read_bytes()
    data = json.loads(raw)
    assert set(data) == {'schema', 'preferences', 'sha256'}
    assert not any(key in raw for key in (b'SECRET', b'CONFIDENTIAL', b'PRIVATE', b'Pinned', b'http', b'token'))
    assert not set(device.settings_read).intersection(('password', 'token'))
    assert not device.settings_written and not device.commands and not device.writes
    assert not list(device.backup.parent.glob('*.tmp'))
    assert data['preferences']['home']['rails'][0] == 'personal_library'
    assert set(data['preferences']['home']['rails']) == set(HOME_RAIL_KEYS)
    assert data['preferences']['playback']['silent_resume'] is True
    device.flags.clear()
    device.slots.clear()
    device.playback.update(silent_resume='false', auto_play='false', token='NEW')
    menu(device, '恢复当前档案')
    assert device.dialog.events[-2][2] == '已恢复'
    assert [e[3:] for e in device.dialog.events if e[0] == 'confirm'] == [('取消', '恢复')]
    assert device.flags['BobbiNavTopBar'] and device.flags['BobbiCompactHome']
    assert device.flags['BobbiHideRail_popular_movies'] and device.flags['BobbiShowSpace_media_servers']
    assert device.slots['BobbiRailSlot1'] == 'personal_library' and device.slots['BobbiSpaceSlot1'] == 'anime'
    assert device.playback['silent_resume'] == device.playback['auto_play'] == 'true'
    assert device.playback['token'] == 'NEW' and device.backup.read_bytes() == raw
    assert 'BobbiPinned1' not in device.flags and 'BobbiPinned1Query' not in device.slots
    assert not list(device.master.rglob('MyVideos*'))


def test_unrelated_skin_can_backup_playback_without_touching_skin_or_reading_account_values(device):
    device.skin = 'skin.estuary'
    device.flags['BobbiNavTopBar'] = True
    menu(device, '备份当前档案')
    assert json.loads(device.backup.read_bytes())['preferences']['home'] is None
    device.playback['silent_resume'] = 'true'
    menu(device, '恢复当前档案')
    assert device.playback['silent_resume'] == 'false'
    assert not device.commands


def test_existing_backup_with_layout_requires_bobbi_skin(device):
    menu(device, '备份当前档案')
    device.skin = 'skin.estuary'
    device.playback['silent_resume'] = 'true'
    menu(device, '恢复当前档案')
    assert device.playback['silent_resume'] == 'true'
    assert not device.commands and not device.settings_written


@pytest.mark.parametrize('choice', ['恢复当前档案'])
@pytest.mark.parametrize('change', ['decline', 'switch', 'locked', 'started', 'stale', 'replacement'])
def test_old_confirmations_never_overwrite_preferences_or_another_backup(device, choice, change):
    menu(device, '备份当前档案')
    backup = device.backup.read_bytes()
    device.playback['silent_resume'] = 'true'

    def confirm():
        if change == 'switch':
            device.profile = device.other
        elif change == 'locked':
            device.locked = True
        elif change == 'started':
            device.playing = True
        elif change == 'stale':
            device.playback['auto_play'] = 'true'
        elif change == 'replacement':
            device.backup.write_bytes(b'other')
        return change != 'decline'
    device.dialog.confirm = confirm
    menu(device, choice)
    assert device.backup.read_bytes() == (b'other' if change == 'replacement' else backup)
    assert not list(device.other.iterdir()) and not device.settings_written and not device.commands


def test_backup_is_local_to_the_active_profile(device):
    menu(device, '备份当前档案')
    original = device.backup.read_bytes()
    device.profile = device.other
    menu(device, '恢复当前档案')
    assert '还没有备份' in repr(device.dialog.events)
    assert not device.settings_written
    device.playback['silent_resume'] = 'true'
    menu(device, '备份当前档案')
    assert (device.other / profile_preferences._NAME).read_bytes() != original
    assert device.backup.read_bytes() == original


@pytest.mark.parametrize('case', ['oversized', 'truncated', 'setting', 'type', 'layout', 'pinned',
                                  'suffix', 'duplicate', 'checksum', 'nested'])
def test_malformed_or_forged_backup_is_rejected_before_confirmation(device, case):
    import hashlib
    menu(device, '备份当前档案')
    raw = device.backup.read_bytes()
    doc = json.loads(raw)
    prefs = doc['preferences']
    if case == 'oversized':
        raw = b'a' * 32769
    elif case == 'truncated':
        raw = raw[:-6]
    elif case == 'suffix':
        raw += b' '
    elif case == 'duplicate':
        raw = raw.replace(b'"home":', b'"home":null,"home":')
    elif case == 'checksum':
        raw = raw.replace(b'false', b'true', 1)
    elif case == 'nested':
        raw = b'[' * 2000 + b']' * 2000
    else:
        if case == 'setting':
            prefs['playback']['api_key'] = 'HIDDEN'
        if case == 'type':
            prefs['playback']['auto_play'] = 1
        if case == 'layout':
            prefs['home']['rails'][0] = 'bad),RunScript(test)'
        if case == 'pinned':
            prefs['home']['flags']['BobbiPinned1'] = True

        def canonical(obj):
            return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()
        doc['sha256'] = hashlib.sha256(canonical(prefs)).hexdigest()
        raw = canonical(doc) + b'\n'
    device.backup.write_bytes(raw)
    device.dialog.events.clear()
    menu(device, '恢复当前档案')
    assert not device.settings_written and not device.commands
    assert not any(event[0] == 'confirm' for event in device.dialog.events)
    assert '请检查备份' in repr(device.dialog.events) and 'HIDDEN' not in repr(device.dialog.events)


def test_late_failure_rolls_back_only_our_writes_and_the_restore_point_is_kept(device):
    menu(device, '备份当前档案')
    raw = device.backup.read_bytes()
    device.playback.update(silent_resume='true', auto_play='true', subtitle_automation='true')
    initial = device.playback.copy()

    def fail():
        if len(device.settings_written) == 2:
            raise OSError('PRIVATE')
    device.after_write = fail
    menu(device, '恢复当前档案')
    assert device.playback == initial and len(device.settings_written) == 4
    assert device.backup.read_bytes() == raw and 'PRIVATE' not in repr(device.dialog.events)
    device.after_write = lambda: None
    menu(device, '恢复当前档案')
    assert all(value == 'false' for value in device.playback.values())


def test_profile_switch_after_one_write_stops_further_writes_even_rollback(device):
    menu(device, '备份当前档案')
    device.playback.update(silent_resume='true', auto_play='true')
    device.after_write = lambda: setattr(device, 'profile', device.other)
    menu(device, '恢复当前档案')
    assert len(device.settings_written) == 1
    assert not list(device.other.iterdir()) and not device.commands


def test_permission_failure_leaves_old_restore_point_and_no_temp_file(device, monkeypatch):
    menu(device, '备份当前档案')
    raw = device.backup.read_bytes()
    device.playback['auto_play'] = 'true'

    def deny(*args):
        raise PermissionError('private')
    monkeypatch.setattr(profile_files.os, 'replace', deny)
    menu(device, '备份当前档案')
    assert device.backup.read_bytes() == raw
    assert list(device.backup.parent.iterdir()) == [device.backup]
    assert '请检查备份' in repr(device.dialog.events)


@pytest.mark.parametrize('preset,action', [('Ugoos', 'contextmenu'), ('CMCC', 'ActivateWindow(OSDAudioSettings)'),
                                           ('Zidoo', 'ActivateWindow(OSDSubtitleSettings)')])
def test_packaged_keyboard_maps_have_real_stock_actions_and_restore_previous_files(device, preset, action):
    device.keymap.parent.mkdir()
    user = device.keymap.parent / 'user.xml'
    user.write_text('KEEP')
    menu(device, '按键预设', preset)
    root = ET.parse(device.keymap).getroot()
    actions = [node.text for node in root.findall('.//keyboard/*')]
    assert action in actions
    assert not any(x in repr(actions) for x in ('1144', '1145', '1116', '1126', 'globalsearch', 'hwdb', 'remote.conf'))
    assert any(e[0] == 'toast' for e in device.dialog.events)
    assert device.commands == ['Action(ReloadKeymaps)']
    menu(device, '按键预设', '还原原有按键')
    assert not device.keymap.exists() and user.read_text() == 'KEEP'
    menus = [e for e in device.dialog.events if e[:2] == ('menu', '遥控器按键预设')]
    assert menus[0][2][0] == '原有按键 · 当前'
    assert preset in menus[1][2][menus[1][3]['preselect']] and ' · 当前' in repr(menus[1])
    assert not any(e[0] == 'confirm' for e in device.dialog.events)
    assert device.commands == ['Action(ReloadKeymaps)'] * 2


@pytest.mark.parametrize('change', ['foreign', 'replace', 'switch', 'lock', 'play', 'decline'])
def test_never_clobber_edited_or_unowned_maps_or_leak_confirmation(device, change):
    if change == 'foreign':
        device.keymap.parent.mkdir()
        device.keymap.write_bytes(b'CUSTOM')

    def confirm():
        if change == 'replace':
            device.keymap.parent.mkdir()
            device.keymap.write_bytes(b'CUSTOM')
        elif change == 'switch':
            device.profile = device.other
        elif change == 'lock':
            device.locked = True
        elif change == 'play':
            device.playing = True
        return change != 'decline'
    if change == 'foreign':
        menu(device, '按键预设')
    else:
        menu(device, '按键预设', lambda: 2 if confirm() else -1)
    if change == 'play':
        assert device.keymap.exists() and device.commands == ['Action(ReloadKeymaps)']
        return
    if change in ('foreign', 'replace'):
        assert device.keymap.read_bytes() == b'CUSTOM'
    else:
        assert not device.keymap.exists()
    assert not list(device.other.iterdir()) and not device.commands


@pytest.mark.parametrize('target', ['backup', 'keymap'])
def test_redirected_files_and_linked_files_are_left_untouched(device, target):
    import os
    protected = device.other / 'private'
    protected.write_bytes(b'UNCHANGED')
    path = getattr(device, target)
    path.parent.mkdir(parents=True)
    os.link(protected, path)
    menu(device, '备份当前档案' if target == 'backup' else '按键预设')
    assert protected.read_bytes() == path.read_bytes() == b'UNCHANGED'
    assert not device.commands
    path.unlink()
    try:
        path.symlink_to(protected)
    except OSError:
        return  # Windows may deny symlink creation even for temporary fixtures.
    menu(device, '备份当前档案' if target == 'backup' else '按键预设')
    assert path.is_symlink() and protected.read_bytes() == b'UNCHANGED'
    assert not device.commands


def test_bad_package_actions_never_reach_kodi(device, tmp_path):
    folder = tmp_path / 'ur02'
    folder.mkdir()
    (folder / 'gen.xml').write_text(
        '<keymap><global><keyboard><key id="61584">RunScript(bad)</key>'
        '<key id="61587" mod="malicious">Back</key><key id="61514">Back</key></keyboard></global></keymap>')
    (folder / 'keyboard.xml').write_bytes((SKIN / 'extras/ur02/keyboard.xml').read_bytes())
    data = remote_presets._compile(folder, ('gen.xml', 'keyboard.xml'))
    assert b'bad' not in data and b'malicious' not in data and b'61514' in data


def test_undo_survives_missing_or_updated_assets_and_preserves_user_edits(device, tmp_path):
    from bobbi_platform.device_tools import DeviceSession
    menu(device, '按键预设', 'CMCC')
    installed = device.keymap.read_bytes()
    edited = installed.replace(b'contextmenu', b'info')
    assert edited != installed
    device.keymap.write_bytes(edited)
    remote_presets.choose(device.dialog, DeviceSession(), tmp_path / 'missing')
    assert device.keymap.read_bytes() == edited
    device.keymap.write_bytes(installed)
    device.dialog.choices = ['还原原有按键']
    remote_presets.choose(device.dialog, DeviceSession(), None)
    assert not device.keymap.exists()
    assert device.commands == ['Action(ReloadKeymaps)'] * 2


def test_guest_keymap_does_not_change_master_profile(device):
    menu(device, '按键预设', 'Zidoo')
    master = device.keymap.read_bytes()
    device.profile = device.other
    menu(device, '按键预设', 'Ugoos')
    guest = device.profile / 'keymaps/bobbi_remote.xml'
    assert guest.read_bytes() != master
    menu(device, '按键预设', '还原原有按键')
    assert not guest.exists() and device.keymap.read_bytes() == master


def test_playing_can_back_up_and_apply_preset_with_custom_file_preserved(device):
    device.playing = True
    device.keymap.parent.mkdir()
    custom = b'<keymap><global/></keymap>'
    device.keymap.write_bytes(custom)
    menu(device, '备份当前档案', '按键预设', 'CMCC')
    assert device.backup.exists() and device.keymap.read_bytes() != custom
    assert device.keymap.with_suffix('.xml.bak').read_bytes() == custom
    assert device.commands == ['Action(ReloadKeymaps)']
    menu(device, '按键预设', '还原原有按键')
    assert device.keymap.read_bytes() == custom
    assert not any(e[0] == 'confirm' for e in device.dialog.events)


@pytest.mark.parametrize('edited', [True, False])
def test_uninstall_restores_only_unchanged_previous_keymap(device, edited):
    device.keymap.parent.mkdir()
    custom = b'<keymap><global/></keymap>'
    device.keymap.write_bytes(custom)
    menu(device, '按键预设', 'CMCC')
    backup = device.keymap.with_suffix('.xml.bak')
    if edited:
        backup.write_bytes(b'<keymap>unrelated</keymap>')
    assert remote_presets.remove_owned(device.master, lambda: True)
    if edited:
        assert not device.keymap.exists() and backup.read_bytes() == b'<keymap>unrelated</keymap>'
    else:
        assert device.keymap.read_bytes() == custom
