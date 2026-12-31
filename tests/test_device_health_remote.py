"""The phone and health commands run against the shipped setup entry, with no live I/O."""
import re
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform import device_health, remote_setup
from bobbi_platform.device_tools import DeviceSession
from device_rig import device, ROOT, SKIN


def test_settings_fit_without_scrolling_and_paste_precedes_the_remaining_file_transfer():
    items = ET.parse(SKIN / '1080p/Settings.xml').findall(".//control[@id='9010']/content/item")
    clicks = [item.findtext('onclick') for item in items]
    for action in ('device_health', 'remote_setup', 'device_tools'):
        assert clicks.count(f'RunScript(script.bobbi.setup,{action})') == 1
    av = [n.findtext('onclick') for n in items if 'playback_av' in n.findtext('visible','')]
    assert av[1:3] == ['ActivateWindow(PlayerSettings,videoplayer.adjustrefreshrate)',
                       'ActivateWindow(SystemSettings,audio)']
    assert {'ActivateWindow(PlayerSettings)','ActivateWindow(SystemSettings)'} <= set(av)
    assert clicks[0] == 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)'
    assert clicks[1] == 'RunScript(script.bobbi.setup,remote_setup)'
    assert clicks[2] == 'RunPlugin(plugin://plugin.video.bobbi/?action=source_import_manage_phone)'
    categories = [item.findtext('visible') for item in items]
    assert max(categories.count(cat) for cat in categories) <= 9


def test_yatse_guide_has_the_exact_copyable_commands_used_in_the_tv_wizard():
    guide = (ROOT / 'docs/phone-remote-and-device-health.md').read_text(encoding='utf-8')
    for _, _, action in remote_setup.SHORTCUTS:
        assert '`' + action + '`' in guide


def test_phone_and_usb_modules_do_not_import_kodi_or_an_installation_stack_on_load():
    import subprocess
    import sys
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from bobbi_platform import device_tools, remote_setup, removable_media
assert not set(sys.modules).intersection(('xbmc', 'xbmcaddon', 'xbmcgui', 'xbmcvfs',
    'bobbi_platform.online_updates', 'bobbi_platform.ce_installer', 'bobbi_platform.ce_install_ui',
    'bobbi_platform.glass_settings', 'bobbi_platform.library_ui', 'ctypes'))
"""
    run = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(ROOT / 'addons/script.module.bobbi.platform/lib')],
                         capture_output=True, timeout=15, text=True)
    assert run.returncode == 0, run.stderr


def test_free_client_can_go_from_connection_guide_to_paste_without_any_service_change(device):
    device.dialog.choices = ['手机遥控', '连接步骤', '试用手机键盘']
    device.run('device_tools')
    assert device.commands == ['RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)']
    assert not device.writes and not any(event[0] == 'confirm' for event in device.dialog.events)
    assert len([event for event in device.dialog.events if event[0] == 'menu']) == 3


def test_device_health_has_no_storage_or_configuration_side_effects(device):
    device.run('device_health')
    assert not device.writes and not device.commands and not list(device.profile.iterdir())
    assert not device.settings_read
    assert set(device.reads) <= {
        'lookandfeel.skinzoom', 'videoscreen.screenmode', 'services.webserver', 'services.webserverauthentication',
        'services.webserverssl', 'services.webserverport', 'services.esenabled', 'services.esallinterfaces',
        'services.esport', 'services.zeroconf', 'audiooutput.passthrough', 'audiooutput.ac3passthrough',
        'audiooutput.truehdpassthrough', 'audiooutput.dtshdpassthrough'}
    (event, title, body), = device.dialog.events
    assert event == 'details' and '体检' in title
    for expected in ('21.3', 'HDMI', '1920x1080', '杜比视界', 'CEC', '音频直通 关', 'TrueHD 开', '未知', 'HDR 输出'):
        assert expected in body
    assert '192.168.0.55' not in body and '02:00' not in body


def test_health_reads_sysfs_and_cec_without_emitting_bus_commands(device, tmp_path):
    root = tmp_path / 'sys'
    for path, value in (
            ('class/amhdmitx/amhdmitx0/disp_mode', ''), ('class/display/mode', '2160p60hz\n'),
            ('class/amhdmitx/amhdmitx0/hdr_status', 'HDR10'), ('class/amhdmitx/amhdmitx0/dv_cap', 'DolbyVision\nraw'),
            ('class/amhdmitx/amhdmitx0/hpd_state', '1'), ('class/aocec/fun_cfg', '0x0')):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)
    (root / 'module/dovi').mkdir(parents=True)
    settings = device.profile / 'peripheral_data/cec_CEC_Adapter.xml'
    settings.parent.mkdir()
    raw = b'<settings><setting id="enabled" value="0"/><setting id="future" value="SECRET"/></settings>'
    settings.write_bytes(raw)
    host = DeviceSession()
    body = device_health.report(host.info, host.rpc, host.profile, english=True, sys_root=root)
    for expected in ('2160p60hz', 'Connected', 'HDR10', 'DolbyVision', 'Loaded', 'CEC  Off', '0x0'):
        assert expected in body
    assert 'SECRET' not in body and 'raw' not in body
    assert settings.read_bytes() == raw and (root / 'class/aocec/fun_cfg').read_text() == '0x0'
    assert not device.writes
    settings.write_text('<settings><setting id="enabled" value="1"/><setting id="enabled" value="0"/></settings>')
    assert 'CEC  Unknown' in device_health.report(host.info, host.rpc, host.profile,
                                                                english=True, sys_root=root)


def test_remote_guide_uses_custom_ports_current_ip_mac_and_real_builtins(device):
    device.dialog.choices = ['连接步骤', '快捷指令']
    device.run('remote_setup')
    details, commands = [event[2] for event in device.dialog.events if event[0] == 'details']
    for expected in ('192.168.0.55', '02:00:00:DE:AB:CD', '8888', '9778', '默认 9090', 'WOL',
                     '无需密码', 'Yatse', 'Official Kodi Remote'):
        assert expected in details
    for expected in ('bobbi_search_prompt', 'bobbi_paste_intake', 'script.bobbi.opensubtitles',
                     'PlayerProcessInfo', 'ShutdownMenu', 'remote,vs10', 'Unlocker'):
        assert expected in commands
    assert not device.commands and not device.writes and not list(device.master.iterdir())


@pytest.mark.parametrize('auth', [True, False])
@pytest.mark.parametrize('ip', ['192.168.0.55', '100.64.0.1', '100.127.255.254', 'fe80::1'])
def test_pairing_requires_hidden_pin_and_authenticated_http_before_discovery(device, auth, ip):
    device.labels['Network.IPAddress'] = ip
    device.settings['services.webserverauthentication'] = auth
    device.dialog.choices = ['配对手机']
    device.run('remote_setup')
    expected = [('services.webserverauthentication', True)] if not auth else []
    assert device.writes == expected + [
        ('services.webserverpassword', '<hidden>'), ('services.webserverusername', 'kodi'),
        ('services.webserver', True), ('services.zeroconf', True)]
    assert all(event[0] != 'confirm' for event in device.dialog.events)
    assert '123456' not in repr(device.dialog.events) + repr(device.writes)
    assert any(event[0] == 'ok' and ip in event[2] and '8888' in event[2] for event in device.dialog.events)
    assert not device.settings['services.esallinterfaces']


@pytest.mark.parametrize('pin', ['', '123', '1234567', '12a4', '１２３４'])
def test_invalid_pin_cannot_enable_remote_access(device, pin):
    device.dialog.labels = [pin]
    device.dialog.choices = ['配对手机']
    device.run('remote_setup')
    assert not device.writes


def test_discovery_is_a_single_click_with_readback(device):
    device.dialog.choices = ['启用自动发现', '关闭自动发现']
    device.run('remote_setup')
    assert device.writes == [('services.zeroconf', True), ('services.zeroconf', False)]
    assert [e[0] for e in device.dialog.events].count('toast') == 2
    assert not any(e[0] in ('ok', 'confirm') for e in device.dialog.events)


@pytest.mark.parametrize('change', ['decline', 'profile', 'auth', 'ip', 'port', 'lock', 'skin', 'abort', 'playing'])
def test_old_consent_never_applies_to_a_new_scope_or_setting(device, change):
    def confirm():
        if change == 'decline':
            return ''
        if change == 'profile':
            device.profile = device.other
        elif change == 'auth':
            device.settings['services.webserverauthentication'] = False
        elif change == 'ip':
            device.labels['Network.IPAddress'] = '192.168.0.56'
        elif change == 'port':
            device.settings['services.webserverport'] = 8080
        elif change == 'lock':
            device.locked = True
        elif change == 'skin':
            device.skin = 'skin.other'
        elif change == 'abort':
            device.aborted = True
        elif change == 'playing':
            device.playing = True
        return '123456'
    device.dialog.choices = ['配对手机']
    device.dialog.labels = [confirm]
    device.run('remote_setup')
    assert not device.writes and not device.commands


@pytest.mark.parametrize('ip', ['100.63.255.255', '100.128.0.0', '127.0.0.1', '0.0.0.0', '8.8.8.8', '224.0.0.1', '192.168.0.5[CR]', ''])
def test_cannot_enable_services_when_home_lan_is_unconfirmed(device, ip):
    device.labels['Network.IPAddress'] = ip
    device.dialog.choices = ['配对手机', '启用自动发现']
    device.run('remote_setup')
    assert not device.writes


@pytest.mark.parametrize('authentication', [False, None, 1, 'true'])
def test_absent_or_unprotected_http_can_only_open_native_settings(device, authentication):
    device.settings['services.webserverauthentication'] = authentication
    device.dialog.choices = ['打开 Kodi 服务设置']
    device.run('remote_setup')
    if authentication is not False:
        assert not any('配对手机' in row for row in device.dialog.events[0][2])
    assert not any(e[0] == 'confirm' for e in device.dialog.events)
    assert not device.writes
    assert device.commands == ['ActivateWindow(ServiceSettings,control)']


@pytest.mark.parametrize('field', ['rpc_accept', 'persist'])
def test_kodi_denial_or_failed_readback_cannot_claim_success(device, field):
    setattr(device, field, False)
    device.dialog.choices = ['配对手机']
    device.run('remote_setup')
    assert '请在 Kodi 服务设置' in str(device.dialog.events)
    assert not any(event[0] == 'toast' for event in device.dialog.events)


def test_guest_and_locked_master_cannot_change_device_settings_and_switch_back_is_revoked(device):
    host = DeviceSession()
    device.profile = device.other
    assert not host.current()
    device.dialog.choices = ['配对手机']
    device.run('remote_setup')
    device.profile = device.master
    assert not host.current()
    device.locked = True
    device.dialog.choices = ['启用自动发现']
    device.run('remote_setup')
    assert not device.writes


def test_language_switch_on_same_interpreter_has_no_chinese_fallback(device):
    device.labels['System.Language'] = 'English'
    device.dialog.choices = ['Connection guide', 'shortcuts']
    device.run('remote_setup')
    device.run('device_health')
    assert not re.search(r'[\u4e00-\u9fff]', repr(device.dialog.events))
    assert 'default 9090' in repr(device.dialog.events)
    device.labels['System.Language'] = '中文'
    device.run('device_health')
    assert '设备体检' in device.dialog.events[-1][1]


def test_first_run_keeps_cinema_first_and_never_reuses_a_previous_profiles_choice(device, monkeypatch):
    import importlib.util
    import sys
    from bobbi_platform import glass_settings
    spec = importlib.util.spec_from_file_location('_device_first_run', ROOT / 'addons/script.bobbi.setup/default.py')
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(glass_settings, 'refresh_owned', lambda: None)
    monkeypatch.setattr(setup, 'probe', lambda *args: {'standard_playback': True})
    monkeypatch.setattr(setup, 'helper_state', lambda path: 'not_paired')
    monkeypatch.setattr(sys, 'argv', ['default.py', 'first_run'])
    def switch_profile(*args):
        device.profile = device.other
        return {'standard_playback': True}
    monkeypatch.setattr(setup, 'probe', switch_profile)
    setup.main()
    assert not device.dialog.events
    assert not device.reads and not device.writes and not device.commands


def test_coreelec_hdmi_readout_never_confuses_the_capability_heading_with_a_mode(device, tmp_path):
    root = tmp_path / 'sys'
    hdmi = root / 'class/amhdmitx/amhdmitx0'
    hdmi.mkdir(parents=True)
    (hdmi / 'disp_mode').write_text('VIC:16\n')
    (root / 'class/display').mkdir()
    (root / 'class/display/mode').write_text('1080p60hz\n')
    (hdmi / 'hdmi_hdr_status').write_text('SDR')
    (hdmi / 'dv_cap').write_text('DolbyVision RX support list:\nVSVDB Version: V2\n'
                                  'Support mode:\n DV_RGB_444_8BIT\n LL_YCbCr_422_12BIT\nVSVDB: PRIVATE\n')
    host = DeviceSession()
    body = device_health.report(host.info, host.rpc, host.profile, english=True, sys_root=root)
    assert all(v in body for v in ('1080p60hz', 'SDR', 'DV RGB 444 8-bit', 'LL YCbCr 422 12-bit'))
    assert 'support list' not in body and 'PRIVATE' not in body
    (hdmi / 'dv_cap').write_text('DolbyVision RX support list:\n [B]invalid[/B]\n')
    assert 'Dolby Vision capability  Unknown' in device_health.report(
        host.info, host.rpc, host.profile, english=True, sys_root=root)


def test_invisible_audio_switches_use_only_saved_flags_and_label_them(device, tmp_path):
    settings = device.profile / 'guisettings.xml'
    settings.write_text('<settings><setting id="audiooutput.passthrough">true</setting>'
                        '<setting id="audiooutput.ac3passthrough">false</setting>'
                        '<setting id="audiooutput.truehdpassthrough">false</setting>'
                        '<setting id="audiooutput.dtshdpassthrough">true</setting>'
                        '<setting id="audiooutput.dtshdpassthrough">false</setting>'
                        '<setting id="services.webserverpassword">PRIVATE</setting></settings>')
    host = DeviceSession()
    body = device_health.report(host.info, host.rpc, host.profile, english=True, sys_root=tmp_path)
    assert all(v in body for v in ('Passthrough Off', 'TrueHD On', 'AC3 Off*', 'DTS-HD Unknown', '* Saved'))
    assert 'PRIVATE' not in body
    settings.write_text('<!DOCTYPE settings><settings><setting id="audiooutput.ac3passthrough">true</setting></settings>')
    assert 'AC3 Unknown' in device_health.report(host.info, host.rpc, host.profile, english=True, sys_root=tmp_path)


def test_failed_authentication_write_never_sets_password_or_enables_http(device):
    device.settings['services.webserverauthentication'] = False
    device.persist = False
    device.dialog.choices = ['配对手机']
    device.run('remote_setup')
    assert device.writes == [('services.webserverauthentication', True)]
    assert device.settings['services.webserver'] is False
    assert '123456' not in repr(device.dialog.events)
