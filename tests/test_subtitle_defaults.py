"""Actual settings menu, owner receipt, skin visits and Kodi's two independent defaults."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from bobbi_platform import kodi, subtitle_defaults as defaults
from bobbi_platform.subtitle_defaults import CINEMA, SERVICE
from test_track_preferences import first, plugin, setup_ui, sounds

MOVIE, TV = 'subtitles.movie', 'subtitles.tv'
CUSTOM = 'service.subtitles.custom'
ORIGINAL = {MOVIE: CUSTOM, TV: ''}


def test_profile_without_subtitle_consent_reads_no_kodi_or_installation_data(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.platform/lib'
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from bobbi_platform.subtitle_defaults import observe
root = Path(sys.argv[2])
def unexpected():
    raise AssertionError('Unexpected Kodi query')
observe(root, unexpected, 'skin.estuary')
assert not list(root.iterdir())
assert not any('bobbi_platform.' + name in sys.modules for name in (
    'ce_installer', 'ce_kodi_host', 'offline_updates', 'updates', 'ce_storage'))
"""
    subprocess.run([sys.executable, '-B', '-I', '-S', '-c', script, str(source), str(tmp_path)],
                   check=True, timeout=15)


@pytest.fixture
def services(plugin, monkeypatch):
    p = plugin
    p.settings.update(ORIGINAL)
    p.skin, p.approved, p.enabled = CINEMA, True, True
    p.values['subtitle_automation'] = 'false'
    p.file = p.root / defaults.RECEIPT
    p.watch_defaults = lambda: defaults.observe(p.root, lambda: True, p.skin)
    p.choose = lambda: p.guide(3)
    original = kodi.rpc
    def rpc(method, params):
        if method == 'Addons.GetAddonDetails' and params['addonid'] == SERVICE:
            return {'addon': {'enabled': p.enabled, 'version': '0.1.9'}}
        key = params.get('setting')
        if key not in ORIGINAL:
            return original(method, params)
        if method == 'Settings.GetSettingValue':
            return {'value': p.settings[key]}
        assert method == 'Settings.SetSettingValue' and not p.switched and not p.abort
        assert key not in json.loads(p.file.read_bytes())['confirmed']
        p.writes.append((key, params['value']))
        if p.fault == 'reject' and key == TV:
            return False
        p.settings[key] = params['value']
        if p.fault == 'lost':
            raise RuntimeError('unconfirmed')
        if p.fault == 'profile':
            p.switched = True
        return True
    monkeypatch.setattr(kodi, 'rpc', rpc)
    return p


@pytest.mark.parametrize('end', ['opt_out', 'skin', 'disabled'])
def test_menu_binds_only_after_confirmation_and_never_rebinds_after_release(services, end):
    p = services
    p.watch_defaults()
    p.approved = False
    p.choose()
    assert '默认字幕服务' in p.menus[-1][1][3]
    assert not p.writes and not p.file.exists()
    p.approved = True
    p.choose()
    assert not p.dialogs and p.writes == [(MOVIE, SERVICE), (TV, SERVICE)]
    assert json.loads(p.file.read_bytes())['confirmed'] == ORIGINAL
    p.watch_defaults()
    if end == 'opt_out':
        p.choose()
        assert '恢复' in p.asks[-1][1]
    if end == 'skin':
        p.skin = 'skin.estuary'
        p.modal = True
        p.watch_defaults()
        assert len(p.writes) == 2
        p.modal = False
    if end == 'disabled':
        p.enabled = False
    p.watch_defaults()
    assert not p.file.exists() and p.writes[2:] == list(ORIGINAL.items())
    p.skin, p.enabled = CINEMA, True
    p.watch_defaults()
    assert len(p.writes) == 4 and not p.plugin_writes and p.values['subtitle_automation'] == 'false'


@pytest.mark.parametrize('before', ['preexisting', 'changed', 'reselected', 'both'])
def test_preexisting_or_later_user_choices_are_never_owned(services, before):
    p = services
    if before in ('preexisting', 'both'):
        p.settings[MOVIE] = SERVICE
    if before == 'both':
        p.settings[TV] = SERVICE
    p.choose()
    if before == 'both':
        assert not p.asks and not p.writes and not p.file.exists()
        return
    if before in ('changed', 'reselected'):
        p.settings[MOVIE] = 'service.subtitles.user'
        if before == 'reselected':
            p.watch_defaults()
            p.settings[MOVIE] = SERVICE
    p.writes.clear()
    p.skin = 'skin.estuary'
    p.watch_defaults()
    assert p.writes == [(TV, '')] and not p.file.exists()
    assert p.settings[MOVIE] == ('service.subtitles.user' if before == 'changed' else SERVICE)


@pytest.mark.parametrize('change', ['profile', 'changed', 'skin', 'abort', 'playing', 'disabled', 'install'])
def test_prompt_does_not_grant_authority_after_a_change(services, change):
    p = services
    def interrupt():
        if change == 'changed':
            p.settings[MOVIE] = ''
        elif change == 'skin':
            p.skin = 'skin.estuary'
        elif change == 'disabled':
            p.enabled = False
        elif change == 'install':
            p.journal.write_text(json.dumps(dict(p.state, sequence=8)))
        else:
            setattr(p, 'switched' if change == 'profile' else change, True)
    p.interrupt = interrupt
    p.choose()
    assert not p.writes and not p.file.exists()


@pytest.mark.parametrize('failure', ['lost', 'profile', 'reject', 'foreign'])
def test_only_successful_read_back_in_the_same_profile_can_restore(services, failure):
    p = services
    p.fault = failure
    p.choose()
    if failure == 'reject':
        assert p.writes == [(MOVIE, SERVICE), (TV, SERVICE), (MOVIE, CUSTOM)]
        assert not p.file.exists()
    if failure == 'foreign':
        row = json.loads(p.file.read_bytes())
        p.file.write_text(json.dumps(dict(row, profile='0' * 64)))
    p.switched = False
    p.skin = 'skin.estuary'
    p.writes.clear()
    defaults.SubtitleDefaults(p.host).remove()
    assert not p.writes

@pytest.mark.parametrize('before', ['', CUSTOM, SERVICE])
def test_only_first_install_fills_empty_providers_and_restores_only_its_own_values(services, before):
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.track_preferences import initialize_original
    p = services
    p.state['items'].append(dict(id=SERVICE, had_old=False))
    p.journal.write_text(json.dumps(p.state))
    p.settings[MOVIE] = before
    initialize_original(ProfileBinding(), p.host, p.state, lambda: True)
    expected = {TV: ''} if before else {MOVIE: '', TV: ''}
    assert not p.asks and not p.plugin_writes
    assert p.writes == [(k, SERVICE) for k in expected]
    assert json.loads(p.file.read_bytes())['confirmed'] == expected
    p.skin = 'skin.estuary'
    p.watch_defaults()
    assert p.settings[MOVIE] == before and p.settings[TV] == '' and not p.file.exists()


@pytest.mark.parametrize('reason', ['disabled', 'playing', 'modal', 'skin', 'install', 'profile'])
def test_first_install_still_checks_visit_and_installation(services, reason):
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.track_preferences import initialize_original
    p = services
    p.state['items'].append(dict(id=SERVICE, had_old=False))
    p.journal.write_text(json.dumps(dict(p.state, sequence=8) if reason == 'install' else p.state))
    profile = ProfileBinding()
    if reason == 'skin':
        p.skin = 'skin.estuary'
    elif reason == 'disabled':
        p.enabled = False
    elif reason != 'install':
        setattr(p, 'switched' if reason == 'profile' else reason, True)
    try:
        initialize_original(profile, p.host, p.state, lambda: True)
    except ValueError:
        pass
    assert not p.asks and not p.writes and not p.file.exists()


def test_confirmed_first_cinema_binds_empty_service_without_a_subtitle_dialog(services):
    p = services
    p.skin = 'skin.estuary'
    p.approved = False
    p.state['items'].append(dict(id=SERVICE, had_old=False))
    p.journal.write_text(json.dumps(p.state))
    p.enter()
    assert p.writes == [(TV, SERVICE), 'resource.uisounds.bobbi-modern']
    assert json.loads(p.file.read_bytes())['confirmed'] == {TV: ''}
    assert not any('字幕' in message[0] for message in p.asks)
