"""A second Kodi profile shares programs but starts with disabled add-ons."""
import json
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import ce_install_ui as ui, runtime
from bobbi_platform.ce_installer import Installer, MANAGED


@pytest.fixture
def profile(tmp_path, monkeypatch):
    p = SimpleNamespace(active='B', aborted=False, playing=False, agree=True, choice=0, after_prompt=None,
                        on_enable=None, on_call=None, calls=0, enabled=set(), events=[], commands=[],
                        errors=[], menus=[], dialogs=[], broken=None, missing=None, ignored=None)
    p.versions = dict.fromkeys(MANAGED, '1.2.3')
    actor = Installer(tmp_path / 'addons', tmp_path / 'master' / 'start', None)
    p.actor = actor
    p.state = dict(tx='a' * 32, schema=1, phase='complete', sequence=5, high_watermark=5,
                   versions=p.versions, items=[dict(id=n, had_old=False) for n in sorted(MANAGED)])
    actor._write(p.state)
    p.before = actor.state.read_bytes()
    def translate(path):
        return str(tmp_path / p.active / path.rsplit('/', 1)[-1])

    def rpc(method, params):
        if method == 'Settings.GetSettingValue':
            return {'value': {'lookandfeel.skin': 'skin.estuary', 'lookandfeel.font': 'Default'}[params['setting']]}
        name = params['addonid']
        assert name in MANAGED
        if method == 'Addons.GetAddonDetails':
            if name == p.missing:
                return {'addon': None}
            return {'addon': dict(enabled=name in p.enabled,
                                  version='0' if name == p.broken else p.versions[name])}
        assert method == 'Addons.SetAddonEnabled' and params['enabled'] is True
        p.events.append((p.active, name))
        if name != p.ignored:
            p.enabled.add(name)
        if p.on_enable:
            p.on_enable()
        return 'OK'

    def call(operation, data, **kwargs):
        assert operation == 'playback' and data == {'operation': 'snapshot'}
        assert MANAGED == p.enabled
        p.calls += 1
        if p.on_call:
            p.on_call()
        return dict(adapter='standard')

    def select(title, actions, **kwargs):
        p.menus.append(actions)
        return p.choice

    def yesno(title, body, cancel, action):
        assert (cancel, action) in (('取消', '启用'), ('Cancel', 'Enable'))
        p.dialogs.append((title, body))
        with ui._Lock(actor.work / 'installation.lock'):
            if p.after_prompt:
                p.after_prompt()
        return p.agree

    def install(addons, work, host):
        actor.host = host
        return actor

    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=translate))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: SimpleNamespace(
        select=select, yesno=yesno, ok=lambda *args: p.errors.append(args))))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Player=lambda: SimpleNamespace(isPlaying=lambda: p.playing),
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: p.aborted, waitForAbort=lambda _: p.aborted),
        executebuiltin=p.commands.append))
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    monkeypatch.setattr(ui, 'Installer', install)
    monkeypatch.setattr(ui, 'ensure_host_language', lambda *a, **kw: None)
    monkeypatch.setattr(ui, 'readable_text', lambda *a, **kw: True)
    monkeypatch.setattr('bobbi_platform.ce_kodi_host.check_host_crypto', lambda: None)
    monkeypatch.setattr(ui.KodiHost, 'locale', lambda self: 'resource.language.zh_cn')
    monkeypatch.setattr(runtime, 'call', call)
    from bobbi_platform import capabilities
    monkeypatch.setattr(capabilities, 'probe', lambda *args: dict(standard_playback=True))
    return p


@pytest.mark.parametrize('phase', ['complete', 'restored'])
def test_new_profile_activates_registered_program_without_reinstall_or_watermark_change(profile, phase):
    p = profile
    if phase == 'restored':
        p.state.update(phase=phase, attempted_sequence=7, high_watermark=7)
        p.actor._write(p.state)
    before = p.actor.state.read_bytes()
    p.enabled.add('script.module.bobbi.core')
    ui.main()
    assert not p.errors and len(p.dialogs) == 1 and '当前档案' in p.menus[0][0]
    assert p.enabled == MANAGED and p.calls == 1
    assert all(root == 'B' and name != 'script.module.bobbi.core' for root, name in p.events)
    assert p.commands == ['RunScript(script.bobbi.setup,first_run)']
    assert p.actor.state.read_bytes() == before
    ui.main()
    assert len(p.dialogs) == 1 and p.menus[-1][0] == '影院设置'
    assert p.commands[-1] == 'RunScript(script.bobbi.setup)'


@pytest.mark.parametrize('action', ['no', 'back', 'play', 'switch', 'abort', 'replace', 'version', 'missing'])
def test_new_profile_cancel_or_stale_selection_never_enables_any_component(profile, action):
    p = profile
    def change():
        if action == 'play':
            p.playing = True
        if action == 'switch':
            p.active = 'A'
        if action == 'abort':
            p.aborted = True
        if action == 'replace':
            p.actor._write(dict(p.state, tx='b' * 32))
        if action in ('version', 'missing'):
            setattr(p, 'broken' if action == 'version' else action, 'script.module.bobbi.core')
    p.after_prompt = change
    p.agree = action != 'no'
    p.choice = -1 if action == 'back' else 0
    ui.main()
    assert not p.events and not p.commands and not p.calls
    if action in ('back', 'no'):
        assert not p.errors and p.actor.state.read_bytes() == p.before
    else:
        assert p.errors
    if action == 'replace':
        assert json.loads(p.actor.state.read_bytes())['tx'] == 'b' * 32


@pytest.mark.parametrize('point', ['mutation', 'snapshot', 'refusal'])
def test_activation_stops_at_profile_change_or_missing_kodi_ack(profile, point):
    p = profile
    if point == 'mutation':
        p.on_enable = lambda: setattr(p, 'active', 'A')
    elif point == 'snapshot':
        p.on_call = lambda: setattr(p, 'active', 'A')
    else:
        p.ignored = 'script.bobbi.setup'
    ui.main()
    assert p.errors and not p.commands and p.actor.state.read_bytes() == p.before
    if point == 'mutation':
        assert len(p.events) == 1 and p.events[0][0] == 'B'
    if point == 'refusal':
        assert not p.calls
