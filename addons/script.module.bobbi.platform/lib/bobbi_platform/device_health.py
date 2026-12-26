"""One bounded, read-only snapshot. No discovery, probes over LAN or player changes."""
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from pathlib import Path
import re
from typing import Optional
from xml.etree import ElementTree

from .power_menu import collect_display_summary, _read_sysfs_line


def _read(rpc, setting, expected=bool):
    try:
        result = rpc('Settings.GetSettingValue', {'setting': setting})
        value = result.get('value') if isinstance(result, dict) else None
        if type(value) is expected:
            return value
    except (ValueError, TypeError, OSError, RuntimeError):
        pass
    return None


def _label(info, key):
    try:
        value = info(key)
        if isinstance(value, str) and 0 < len(value) <= 96 and value.isprintable():
            return value.strip()
    except (ValueError, TypeError, OSError, RuntimeError):
        pass
    return ''


@dataclass(frozen=True)
class RemoteStatus:
    ip: str
    mac: str
    http: Optional[bool]
    auth: Optional[bool]
    ssl: Optional[bool]
    port: Optional[int]
    local_control: Optional[bool]
    network_control: Optional[bool]
    event_port: Optional[int]
    zeroconf: Optional[bool]

    @classmethod
    def inspect(cls, info, rpc):
        try:
            ip = ip_address(_label(info, 'Network.IPAddress'))
            address = '' if ip.is_loopback or ip.is_unspecified or ip.is_multicast or '%' in str(ip) else str(ip)
        except ValueError:
            address = ''
        mac = _label(info, 'Network.MacAddress').replace('-', ':').upper()
        if not re.fullmatch('(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', mac) or mac in (
                '00:00:00:00:00:00', 'FF:FF:FF:FF:FF:FF'):
            mac = ''

        def port(name):
            value = _read(rpc, 'services.' + name, int)
            return value if value is not None and 0 < value <= 65535 else None

        # Query only public switches and ports. Never fetch a password/username
        # or request Settings.GetSettings, which can contain credentials.
        return cls(address, mac, _read(rpc, 'services.webserver'),
                   _read(rpc, 'services.webserverauthentication'), _read(rpc, 'services.webserverssl'),
                   port('webserverport'), _read(rpc, 'services.esenabled'),
                   _read(rpc, 'services.esallinterfaces'), port('esport'), _read(rpc, 'services.zeroconf'))

    @property
    def private_lan(self):
        if not self.ip:
            return False
        address = ip_address(self.ip)
        return any(address in ip_network(net)
                   for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7'))

    @property
    def application_control(self):
        if False in (self.local_control, self.network_control):
            return False
        if self.local_control and self.network_control:
            return True
        return None


def _settings(path, limit):
    """Read bounded local Kodi settings only on demand. Never retain or log raw XML."""
    try:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return ()
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) <= limit and b'<!' not in raw and b'\0' not in raw:
            return ElementTree.fromstring(raw).findall('.//setting')
    except (ElementTree.ParseError, ValueError, OSError, LookupError):
        pass
    return ()


def _cec_enabled(profile):
    # Never infer bus activity from a setting or open the CEC device.
    path = profile / 'peripheral_data' / 'cec_CEC_Adapter.xml'
    values = [n.get('value') for n in _settings(path, 32768) if n.get('id') == 'enabled']
    if len(values) == 1:
        return {'0': False, '1': True, 'true': True, 'false': False}.get(values[0])
    return None


def _audio_settings(profile, rpc, flag, title):
    names = {title: 'passthrough', 'AC3': 'ac3passthrough',
             'TrueHD': 'truehdpassthrough', 'DTS-HD': 'dtshdpassthrough'}
    live = {label: _read(rpc, 'audiooutput.' + key) for label, key in names.items()}
    missing = {'audiooutput.' + names[label]: label for label, value in live.items() if value is None}
    saved = {}
    if missing:
        # Kodi can hide pass-through options for the current output device.
        for node in _settings(profile / 'guisettings.xml', 2 * 1024 * 1024):
            label = missing.get(node.get('id'))
            if label:
                saved[label] = None if label in saved else {'true': True, 'false': False}.get(node.text)
    fallback = {key for key, value in saved.items() if value is not None}
    return ' · '.join(f'{key} {flag(saved[key])}*' if key in fallback else f'{key} {flag(value)}'
                      for key, value in live.items()), bool(fallback)


def _dv_modes(path):
    try:
        with path.open('r', encoding='ascii', errors='replace') as stream:
            lines = stream.read(4096).splitlines()
    except OSError:
        return ''
    if not lines:
        return ''
    heading = lines[0].strip()
    if not heading.endswith(':'):
        return heading
    modes = []
    for line in lines:
        match = re.fullmatch(r'(DV|LL)_(RGB|YCbCr)_(444|422|420)_(8|10|12)BIT', line.strip(), re.I)
        if match:
            mode, space, chroma, depth = match.groups()
            channels = 'RGB' if space.upper() == 'RGB' else 'YCbCr'
            modes.append(f'{mode.upper()} {channels} {chroma} {depth}-bit')
    return ' / '.join(dict.fromkeys(modes))


def report(info, rpc, profile, *, english, sys_root=Path('/sys')):
    """Only show bounded host values. Unknown is distinct from off or unsupported."""
    def t(zh, en):
        return en if english else zh

    def flag(value):
        if value is None:
            return unknown
        return t('开', 'On') if value else t('关', 'Off')

    def field(value):
        if (value in ('N/A', 'UNKNOWN') or not value or len(value) > 96 or not value.isprintable()
                or any(c in value for c in '[]$')):
            return unknown
        return value

    unknown = t('未报告', 'Unknown')
    display = collect_display_summary(get_info=lambda k: _label(info, k), rpc_call=rpc,
                                      sysfs_root=sys_root / 'class')
    hdmi = sys_root / 'class/amhdmitx/amhdmitx0'
    connected = {'0': t('未连接', 'Disconnected'), '1': t('已连接', 'Connected')}.get(
        _read_sysfs_line(hdmi / 'hpd_state'), unknown)
    mask = _read_sysfs_line(sys_root / 'class/aocec/fun_cfg')
    mask = hex(int(mask, 16)) if re.fullmatch(r'(?:0[xX])?[0-9a-fA-F]{1,8}', mask) else unknown
    try:
        dovi = t('已加载', 'Loaded') if (sys_root / 'module/dovi').is_dir() else unknown
    except OSError:
        dovi = unknown
    audio, saved_audio = _audio_settings(profile, rpc, flag, t('音频直通', 'Passthrough'))
    version = field(_label(info, 'System.BuildVersionShort'))
    gui = field(display['gui_resolution'])
    zoom = field(display['skin_zoom'])
    mode = field(display['hdmi_mode'])
    hdr = field(_read_sysfs_line(hdmi / 'hdmi_hdr_status') or _read_sysfs_line(hdmi / 'hdr_status'))
    dv = field(_dv_modes(hdmi / 'dv_cap'))
    cec = flag(_cec_enabled(profile))
    remote = RemoteStatus.inspect(info, rpc)
    lines = [
        f'Kodi {version}  ·  GUI {gui}  ·  ' + t(f'缩放 {zoom}', f'Zoom {zoom}'),
        f'HDMI {mode} ({connected})',
        t(f'盒端 HDR 状态  {hdr}', f'Host HDR status  {hdr}'),
        t(f'杜比视界声明  {dv}  ·  dovi 模块  {dovi}', f'Dolby Vision capability  {dv}  ·  dovi module  {dovi}'),
        audio,
        t(f'CEC 适配器设置  {cec}  ·  盒端掩码  {mask}', f'CEC adapter setting  {cec}  ·  Host mask  {mask}'),
        t('手机遥控设置', 'Remote settings') + '  ·  HTTP ' + flag(remote.http)
        + t('  ·  认证 ', '  ·  Auth ') + flag(remote.auth)
        + t('  ·  其他设备控制 ', '  ·  LAN control ') + flag(remote.application_control),
    ]
    if saved_audio:
        lines.append(t('* 档案上次保存的设置。Kodi 当前没有报告该开关。',
                       '* Saved profile setting. Kodi did not expose this switch.'))
    if remote.http and remote.auth is not True:
        lines.append(t('请到 Kodi 服务设置核对 HTTP 认证，避免开放匿名访问。',
                       'Review HTTP authentication in Kodi service settings to prevent anonymous access.'))
    if remote.application_control:
        lines.append(t('局域网应用控制无需密码。请仅在可信网络使用。',
                       'LAN application control has no password. Use only on a trusted network.'))
    lines.extend(('', t('仅读取本机。电视或功放实际收到的信号、DV FEL 处理及音频直通效果需用影片验证。',
                         'Local readings only. Verify TV or receiver input, DV FEL processing and audio passthrough with test media.')))
    return '\n'.join(lines)
