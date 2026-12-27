"""Real setup routing and activation with a disposable stock Kodi monitor."""
from types import SimpleNamespace as NS
import json
import sys

import pytest

from bobbi_platform import ce_install_ui as ui, glass_settings as glass
from test_onboarding import setup_ui


@pytest.fixture
def first(setup_ui, monkeypatch, tmp_path):
    p = setup_ui
    module = p.module
    p.work = tmp_path / 'profile/script.bobbi.start'
    p.work.mkdir(parents=True)
    p.state = dict(schema=1, tx='a' * 32, sequence=7, high_watermark=7, phase='complete', items=[])
    p.journal = p.work / 'installation.json'
    p.journal.write_text(json.dumps(p.state))
    p.skin, p.flags = 'skin.estuary', set()
    p.notices, p.changes, p.choice = [], [], 0
    p.clock, p.reload, p.available = 0., True, True
    p.decline, p.switched, p.persisted, p.abort = False, False, True, False
    p.during_enable = p.during_wait = None
    p.pref = tmp_path / '.kodi/userdata/addon_data/skin.bobbi.cinema/settings.xml'
    p.pref.parent.mkdir(parents=True)
    p.drop = tmp_path / glass.DROP
    p.drop.parent.mkdir(parents=True)

    def rpc(method, params):
        assert params['setting'] == 'lookandfeel.skin'
        if method == 'Settings.GetSettingValue':
            return {'value': p.skin}
        assert method == 'Settings.SetSettingValue' and params['value'] == glass.SKIN
        p.skin = params['value']
        return True

    def wait(delay):
        p.clock = round(p.clock + delay, 3)
        if p.clock >= .7 and p.decline:
            p.skin = 'skin.estuary'
        if p.during_wait:
            p.during_wait()
        return p.abort

    def execute(cmd, sync=False):
        p.builtins.append(cmd)
        if cmd == 'RestartApp':
            assert p.skin == glass.SKIN and p.clock >= .7 and not p.playing and not p.abort
            assert glass.boot.opted_in(tmp_path / '.kodi/userdata')
            return
        assert sync and p.skin == glass.SKIN
        action, key = cmd[:-1].split('(')
        {'Skin.SetBool': p.flags.add, 'Skin.Reset': p.flags.discard}[action](key)
        if p.persisted:
            p.pref.write_text('<settings>' + ''.join(
                f'<setting id="{flag}">true</setting>' for flag in sorted(p.flags)) + '</settings>')

    def enable(self):
        assert p.clock >= .7
        p.changes.append('enabled')
        p.drop.write_bytes(glass.UNIT)
        if p.during_enable:
            p.during_enable()
        return dict(stage='confirmed', daemon_reloaded=p.reload)

    def visible(expr):
        if expr == 'Window.IsVisible(yesnodialog)':
            return .2 <= p.clock < .7
        if expr.startswith('Skin.HasSetting('):
            return expr.split('(')[1][:-1] in p.flags
        return False

    p.dialog.notification = lambda *a: p.notices.append(a)
    x = module.xbmc
    monkeypatch.setattr(x, 'getCondVisibility', visible)
    monkeypatch.setattr(x, 'getInfoLabel', lambda key: '保持皮肤？' if key.startswith('Control.') else 'zh_cn', raising=False)
    monkeypatch.setattr(x, 'getLocalizedString', lambda code: '保持皮肤？', raising=False)
    monkeypatch.setattr(x, 'getSkinDir', lambda: p.skin)
    monkeypatch.setattr(x, 'executebuiltin', execute)
    monkeypatch.setattr(x, 'Monitor', lambda: NS(abortRequested=lambda: p.abort, waitForAbort=wait))
    monkeypatch.setattr(module.xbmcgui, 'Dialog', lambda: p.dialog, raising=False)
    translate = module.xbmcvfs.translatePath
    monkeypatch.setattr(module.xbmcvfs, 'translatePath',
                        lambda key: translate(key) + ('-other' if p.switched else ''))
    monkeypatch.setattr(sys, 'argv', ['default.py', 'first_run'])
    monkeypatch.setattr(module, 'probe', lambda *_: dict(standard_playback=True))
    monkeypatch.setattr(module, 'rpc', rpc)
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    monkeypatch.setattr('bobbi_platform.ce_kodi_host.time', NS(monotonic=lambda: p.clock))
    monkeypatch.setattr(glass, '_is_master_profile', lambda: True)
    monkeypatch.setattr(glass, 'coreelec', lambda: True)
    monkeypatch.setattr(glass, 'refresh_owned', lambda: None)
    monkeypatch.setattr(glass.HostOptics, 'storage', tmp_path)
    monkeypatch.setattr(glass.HostOptics, 'available', lambda self: p.available)
    monkeypatch.setattr(glass.HostOptics, 'running_packaged_renderer', lambda self: False)
    monkeypatch.setattr(glass.HostOptics, 'enable', enable)
    monkeypatch.setattr(glass.glass_host, 'daemon_reload', lambda *_: True)
    return p


def test_default_has_clear_consent_and_only_restarts_application_after_skin_persistence(first):
    p = first
    p.module.main()
    title, labels = p.selections[0]
    assert '可撤销' in title and '用户区' in title
    assert '实时玻璃' in labels[0] and '重启 Kodi' in labels[0]
    assert '经典外观' in labels[3] and '无需重启' in labels[3]
    assert p.flags == {glass.SETTING}
    assert p.changes == ['enabled'] and p.drop.read_bytes() == glass.UNIT
    assert p.builtins == ['Skin.SetBool(' + glass.SETTING + ')', 'RestartApp']


@pytest.mark.parametrize('action', ['abort', 'decline', 'playing', 'profile', 'skip', 'classic', 'generation',
                                    'off', 'unsupported', 'foreign', 'secondary', 'wrong_skin'])
def test_cancel_or_other_choice_cannot_arm_the_loader(first, action, monkeypatch):
    p = first
    if action == 'skip':
        p.choice = -1
    if action == 'classic':
        p.choice = 3
        p.flags.add(glass.AUTO)
    if action == 'decline':
        p.decline = True
    if action == 'unsupported':
        p.available = False
    if action == 'secondary':
        monkeypatch.setattr(glass, '_is_master_profile', lambda: False)
    if action == 'foreign':
        p.drop.write_text('custom')
    if action == 'off':
        monkeypatch.setattr(glass, '_fresh_profile', lambda: None)
    def change():
        if action == 'generation':
            p.journal.write_text(json.dumps(dict(p.state, tx='b' * 32)))
        if action in ('playing', 'abort'):
            setattr(p, action, True)
        if action == 'profile':
            p.switched = True
        if action == 'wrong_skin' and p.clock > .8:
            p.skin = 'skin.estuary'
    p.during_wait = change
    p.module.main()
    assert not p.changes and 'RestartApp' not in p.builtins
    assert p.flags == ({glass.DISABLED} if action == 'classic' else set())
    if action == 'foreign':
        assert p.drop.read_text() == 'custom'
    else:
        assert not p.drop.exists()
    if action in ('secondary', 'unsupported', 'foreign', 'off'):
        assert p.selections[0][1][0] == '进入波比影院'


@pytest.mark.parametrize('what', ['switched', 'playing', 'abort'])
def test_race_during_arming_removes_only_the_just_created_entry(first, what):
    first.during_enable = lambda: setattr(first, what, True)
    first.module.main()
    assert first.changes == ['enabled'] and not first.drop.exists()
    assert not first.flags and not first.builtins


@pytest.mark.parametrize('what', ['reload', 'persisted'])
def test_never_restart_into_an_unconfirmed_launch(first, what):
    setattr(first, what, False)
    first.module.main()
    assert first.changes == ['enabled'] and first.flags == {glass.SETTING}
    assert first.notices and 'RestartApp' not in first.builtins


def test_busy_startup_check_yields_to_the_attended_choice(first):
    lock = ui._Lock(first.work / 'installation.lock')
    lock.__enter__()
    released = []
    def release():
        if first.clock > 1.2 and not released:
            released.append(first.clock)
            lock.__exit__(None, None, None)
    first.during_wait = release
    try:
        first.module.main()
        assert released and first.builtins[-1] == 'RestartApp'
        assert first.drop.exists() and first.flags == {glass.SETTING}
    finally:
        if not released:
            lock.__exit__(None, None, None)


def test_native_repair_rearms_but_does_not_restart_a_loaded_renderer(first, monkeypatch):
    first.flags.add(glass.SETTING)
    first.pref.write_text('<settings><setting id="bobbiliquidglassenabled">true</setting></settings>')
    monkeypatch.setattr(glass.HostOptics, 'running_packaged_renderer', lambda _: True)
    first.module.main()
    assert first.changes == ['enabled'] and first.drop.read_bytes() == glass.UNIT
    assert 'RestartApp' not in first.builtins and not first.notices
