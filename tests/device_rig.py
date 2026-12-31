"""A stock Kodi 21.3 script host. All profile paths are in pytest's private directory."""
import importlib.util
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

from fake_kodi_host import FakeKodiHost


ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema'


class Screen:
    def __init__(self):
        self.choices = []
        self.labels = []
        self.events = []
        self.confirm = lambda: True

    def select(self, heading, labels, **kwargs):
        self.events.append(('menu', heading, labels, kwargs))
        choice = self.choices.pop(0) if self.choices else -1
        if callable(choice):
            choice = choice()
        if isinstance(choice, str):
            return next(i for i, label in enumerate(labels) if choice in label)
        return choice

    def notification(self, heading, message):
        self.events.append(('toast', heading, message))

    def input(self, heading, defaultt='', option=None):
        if option is not None:
            assert option == 77
            self.events.append(('hidden', heading))
            response = self.labels.pop(0) if self.labels else '123456'
            return response() if callable(response) else response
        self.events.append(('input', heading, defaultt))
        return self.labels.pop(0) if self.labels else defaultt

    def ok(self, heading, message):
        self.events.append(('ok', heading, message))

    def textviewer(self, heading, message):
        self.events.append(('details', heading, message))

    def yesno(self, heading, message, cancel, action):
        assert cancel in ('取消', 'Cancel') and action and action not in ('是', 'Yes', 'OK')
        self.events.append(('confirm', heading, message, cancel, action))
        return self.confirm()


@pytest.fixture
def device(tmp_path, monkeypatch):
    from bobbi_platform import glass_settings, profile_preferences

    master = tmp_path / 'master'
    master.mkdir()
    state = FakeKodiHost(
        profile=master, master=master, other=tmp_path / 'guest', dialog=Screen(),
        skin='skin.bobbi.cinema', aborted=False, playing=False, locked=False, unlocked=False,
        labels={'System.Language': '简体中文', 'System.BuildVersionShort': '21.3', 'Network.IPAddress': '192.168.0.55',
                'Network.MacAddress': '02-00-00-de-ab-cd', 'System.ScreenResolution': '1920x1080'},
        settings={'services.webserver': False, 'services.webserverauthentication': True,
                  'services.webserverport': 8888, 'services.esenabled': True,
                  'services.esallinterfaces': False, 'services.esport': 9778, 'services.zeroconf': False,
                  'audiooutput.passthrough': False, 'audiooutput.truehdpassthrough': True},
        reads=[], writes=[], commands=[], rpc_accept=True, persist=True,
        settings_read=[], settings_written=[], flags={}, slots={},
        playback=dict.fromkeys(profile_preferences._PLAYBACK, 'false'), after_write=lambda: None,
    )
    state.other.mkdir()
    state.backup = master / profile_preferences._NAME
    state.keymap = master / 'keymaps/bobbi_remote.xml'

    def execute(cmd, wait=False):
        state.commands.append(cmd)
        match = re.fullmatch(r'Skin\.(SetBool|SetString|Reset)\((\w+)(?:,(\w+))?\)', cmd)
        if match:
            action, key, value = match.groups()
            if action == 'SetBool':
                state.flags[key] = True
            elif action == 'SetString':
                state.slots[key] = value
            else:
                state.flags.pop(key, None)
                state.slots.pop(key, None)

    def rpc(raw):
        request = json.loads(raw)
        method = request['method']
        args = request['params']
        key = args['setting']
        if method == 'Settings.GetSettingValue':
            assert not any(item in key for item in ('password', 'username'))
            state.reads.append(key)
            if key not in state.settings:
                return '{"error":{"code":-32602}}'
            return json.dumps({'result': {'value': state.settings[key]}})
        assert method == 'Settings.SetSettingValue'
        assert key in ('services.webserver', 'services.zeroconf', 'services.webserverauthentication',
                       'services.webserverpassword', 'services.webserverusername')
        if key == 'services.webserver':
            assert state.settings['services.webserverauthentication'] is True and args['value'] is True
        if key == 'services.webserverpassword':
            assert re.fullmatch('[0-9]{4,6}', args['value'])
        if key == 'services.webserverusername':
            assert args['value'] == 'kodi'
        value = '<hidden>' if key.endswith('password') else args['value']
        state.writes.append((key, value))
        if state.rpc_accept and state.persist:
            state.settings[key] = value
        return json.dumps({'result': state.rpc_accept})

    def visible(key):
        if key.startswith('Skin.HasSetting('):
            return state.flags.get(key[16:-1], False)
        return {'Player.HasVideo': state.playing, 'System.HasLocks': state.locked, 'System.IsMaster': state.unlocked,
                'System.HasAddon(resource.language.zh_cn)': True}.get(key, False)

    def info(key):
        if key.startswith('Skin.String('):
            return state.slots.get(key[12:-1], '')
        return state.labels.get(key, '')

    class Addon:
        def __init__(self, addon_id):
            self.id = addon_id

        def getSetting(self, key):
            assert self.id == 'plugin.video.bobbi'
            state.settings_read.append(key)
            return state.playback[key]

        def setSetting(self, key, value):
            assert self.id == 'plugin.video.bobbi'
            state.playback[key] = value
            state.settings_written.append((key, value))
            state.after_write()

        def getAddonInfo(self, key):
            assert self.id == 'skin.bobbi.cinema' and key == 'path'
            return str(SKIN)

    monkeypatch.setattr(glass_settings, 'runtime_summary_line', lambda: 'Glass')
    monkeypatch.setattr(glass_settings, 'refresh_owned', lambda: pytest.fail('Unexpected setup side effect'))
    state.install(monkeypatch, vfs={}, addon=Addon, gui=dict(Dialog=lambda: state.dialog, ALPHANUM_HIDE_INPUT=77),
                  kodi=dict(getInfoLabel=info, getCondVisibility=visible, executebuiltin=execute,
                            executeJSONRPC=rpc, getSkinDir=lambda: state.skin))
    spec = importlib.util.spec_from_file_location('_script_device_test', ROOT / 'addons/script.bobbi.setup/default.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'load_config', lambda _: pytest.fail('Device actions must bypass general config'))

    def run(action, *arguments):
        monkeypatch.setattr(sys, 'argv', ['default.py', action, *arguments])
        module.main()

    state.run = run
    return state
