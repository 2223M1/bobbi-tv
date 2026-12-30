"""Exercise the real setup, profile receipt and stock dialog lifecycle off-device."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform import ce_install_ui, ce_kodi_host, kodi, sound_theme, ui_sounds
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.sound_theme import BOBBI, CINEMA, GAIN, KODI, MODE, THEME, SoundTheme
from bobbi_platform.updates import _Lock
from test_ce_general_installer import environment, package, signing
from test_first_cinema import first, setup_ui


STOCK = 'skin.estuary'
NATIVE_DEFAULTS = {THEME: 'resource.uisounds.kodi', MODE: 1, GAIN: 100}


@pytest.fixture
def sounds(first, monkeypatch):
    p = first
    p.state.update(items=[dict(id=name, had_old=False) for name in (CINEMA, BOBBI, 'plugin.video.bobbi')])
    p.journal.write_text(json.dumps(p.state))
    p.settings = dict(NATIVE_DEFAULTS)
    p.approved, p.resource, p.modal = True, True, False
    p.asks, p.writes, p.probes = [], [], []
    p.fault = p.interrupt = None
    skin_rpc = p.module.rpc
    visible = p.module.xbmc.getCondVisibility

    def rpc(method, params):
        if method == 'Addons.GetAddonDetails':
            assert params['addonid'] in (KODI, BOBBI, CINEMA)
            return dict(addon=dict(version='1.0.0', enabled=p.resource))
        key = params['setting']
        if key == 'lookandfeel.skin':
            return skin_rpc(method, params)
        assert key in (THEME, MODE, GAIN)
        if method == 'Settings.GetSettingValue':
            p.probes.append(key)
            if p.writes and key == THEME and p.fault == 'readback':
                raise RuntimeError('lost reply')
            return {'value': p.settings[key]} if key in p.settings else {}
        assert method == 'Settings.SetSettingValue' and key == THEME
        assert p.receipt()['status'] == 'pending'
        p.writes.append(params['value'])
        if p.fault != 'ignored':
            p.settings[key] = params['value']
        if p.fault == 'switched':
            p.switched = True
        if p.fault == 'lost':
            raise RuntimeError('lost reply')
        return p.fault != 'rejected'

    def yesno(*args):
        assert p.skin == CINEMA and not p.playing and not p.abort and not p.switched
        assert not p.modal and not visible('Window.IsVisible(yesnodialog)')
        p.asks.append(args)
        if p.interrupt:
            p.interrupt()
        return p.approved

    p.dialog.yesno = yesno
    monkeypatch.setattr(kodi, 'rpc', rpc)
    monkeypatch.setattr(sound_theme, 'time', NS(monotonic=lambda: p.clock))
    monkeypatch.setattr(p.module.xbmc, 'getCondVisibility',
                        lambda key: p.modal if key == 'System.HasVisibleModalDialog' else visible(key))
    p.host = ce_kodi_host.KodiHost()
    p.root = ProfileBinding().root()
    p.receipt_path = p.root / sound_theme.RECEIPT
    p.receipt = lambda: json.loads(p.receipt_path.read_bytes())
    p.enter = p.module.main
    p.show = lambda: ui_sounds.show_theme(p.dialog)
    p.watch = lambda entered=False, initial=False: sound_theme.visit(
        p.root, lambda: True, entered=entered, initial=initial)
    return p


@pytest.mark.parametrize('live', [True, False, None])
@pytest.mark.parametrize('consent', [True, False])
def test_attended_kept_new_install_can_offer_bobbi_once(sounds, live, consent):
    p = sounds
    if live is None:
        p.available = False
    elif not live:
        p.choice = 3
    p.approved = consent
    p.enter()
    assert p.clock >= 1 and len(p.asks) == 1 and not p.dialogs
    assert p.asks[0][2:] == ('保留 Kodi', '使用波比')
    assert p.writes == ([BOBBI] if consent else [])
    assert p.settings == {**NATIVE_DEFAULTS, THEME: BOBBI if consent else KODI}
    assert ('RestartApp' in p.builtins) == (live is True)
    assert p.receipt()['status'] == ('active' if consent else 'declined')
    if consent:
        assert {key: p.receipt()[key] for key in ('before', 'target', 'accepted', 'readback')} == {
            'before': KODI, 'target': BOBBI, 'accepted': True, 'readback': BOBBI}
    # A repeated RunScript(first_run) cannot reopen the theme question.
    p.skin = STOCK
    p.enter()
    assert len(p.asks) == 1


@pytest.mark.parametrize('fault', ['decline', 'profile', 'playing', 'abort', 'modal', 'generation',
                                  'repair', 'reinstall', 'missing_resource', 'unknown_gain'])
def test_unsettled_skin_or_installation_never_asks_or_writes(sounds, fault):
    p = sounds
    if fault in ('repair', 'reinstall'):
        if fault == 'reinstall':
            p.state['previous_tx'] = 'b' * 32
        else:
            p.state['items'][2]['had_old'] = True
        p.journal.write_text(json.dumps(p.state))
    elif fault == 'missing_resource':
        p.resource = False
    elif fault == 'unknown_gain':
        del p.settings[GAIN]
    else:
        def interrupt():
            if fault == 'generation':
                p.journal.write_text(json.dumps(dict(p.state, tx='b' * 32)))
            else:
                setattr(p, 'switched' if fault == 'profile' else fault, True)
        p.during_wait = interrupt
    p.enter()
    assert not p.asks and not p.writes and not p.receipt_path.exists()


@pytest.fixture
def upgraded(sounds, monkeypatch):
    p = sounds
    p.available = False
    p.state['items'][0]['had_old'] = True  # The existing skin predates the sound pack.
    p.journal.write_text(json.dumps(p.state))
    original = p.dialog.yesno

    def yesno(*args):
        if args[0] == '切换到波比影院？':
            return True
        return original(*args)

    p.dialog.yesno = yesno
    monkeypatch.setattr('bobbi_platform.track_preferences.initialize_original',
                        lambda *_: pytest.fail('An upgrade cannot initialize first-install track preferences'))
    monkeypatch.setattr(p.module, 'helper_state', lambda *_: 'ready')
    monkeypatch.setitem(sys.modules, 'bobbi_platform.library_ui', NS(
        registry=lambda *args: NS(sources=lambda: [], close=lambda: None)))
    monkeypatch.setattr(p.dialog, 'select', lambda title, rows: rows.index('进入波比影院'))
    monkeypatch.setattr(sys, 'argv', ['default.py'])
    return p


@pytest.mark.parametrize('route', ['setup', 'first_run', 'launcher'])
@pytest.mark.parametrize('consent', [False, True])
def test_upgrade_offers_once_on_explicit_entry_and_keeps_the_manual_return_path(upgraded, monkeypatch, route, consent):
    p = upgraded
    if route == 'first_run':
        monkeypatch.setattr(sys, 'argv', ['default.py', 'first_run'])
    elif route == 'launcher':
        p.enter = lambda: ce_install_ui.main(action='skin')
        monkeypatch.setattr(ce_kodi_host.KodiHost, 'locale', lambda self: 'resource.language.zh_cn')
    p.approved = consent
    p.settings.update({GAIN: 43, MODE: 2})
    assert p.watch(True) is None
    p.enter()
    assert len(p.asks) == 1 and p.clock >= 1 and not p.dialogs
    assert p.asks[0][2:] == ('保留 Kodi', '使用波比')
    assert p.settings == {THEME: BOBBI if consent else KODI, MODE: 2, GAIN: 43}
    assert p.writes == ([BOBBI] if consent else []) and not p.builtins
    assert p.receipt()['status'] == ('active' if consent else 'declined')
    p.skin = STOCK
    p.enter()
    assert len(p.asks) == 1 and not p.dialogs
    p.approved = True
    p.show()
    assert p.receipt()['status'] == ('off' if consent else 'active')
    assert p.writes == ([BOBBI, KODI] if consent else [BOBBI])


def test_launcher_menu_can_ask_in_english_without_full_setup_modules(upgraded, monkeypatch):
    p = upgraded
    monkeypatch.setitem(sys.modules, 'bobbi_platform.ui_sounds', None)
    monkeypatch.setitem(sys.modules, 'bobbi_platform.cinema_start', None)
    monkeypatch.setattr(ce_install_ui, 'ensure_host_language', lambda *a, **kw: None)
    monkeypatch.setattr(ce_install_ui, 'readable_text', lambda *a, **kw: True)
    monkeypatch.setattr(ce_install_ui, 'recover_interactive', lambda *a, **kw: True)
    monkeypatch.setattr(ce_kodi_host.KodiHost, 'locale', lambda self: 'resource.language.en_gb')
    monkeypatch.setattr(ce_kodi_host.KodiHost, 'details', lambda self, name: dict(enabled=True))
    monkeypatch.setattr(p.dialog, 'select', lambda title, rows: rows.index('Switch to Bobbi TV'))
    p.approved = False
    ce_install_ui.main()
    assert p.asks[0][2:] == ('Keep Kodi', 'Use Bobbi')
    assert p.receipt()['status'] == 'declined' and not p.writes and not p.dialogs


@pytest.mark.parametrize('launcher', [True, False])
def test_missing_sound_module_during_upgrade_cannot_prevent_entry(upgraded, monkeypatch, launcher):
    p = upgraded
    monkeypatch.setitem(sys.modules, 'bobbi_platform.sound_theme', None)
    if launcher:
        ce_install_ui.main(action='skin')
    else:
        p.enter()
    assert p.skin == CINEMA and not p.asks and not p.writes and not p.dialogs


@pytest.mark.parametrize('args', [[], ['wizard']])
@pytest.mark.parametrize('consent', [False, True])
def test_in_place_upgrade_can_offer_once_in_setup_without_switching_skin(upgraded, monkeypatch, args, consent):
    p = upgraded
    p.skin, p.approved = CINEMA, consent
    monkeypatch.setattr(sys, 'argv', ['default.py', *args])
    monkeypatch.setattr(p.module, 'rpc', lambda *_: pytest.fail('No skin switch requested'))
    monkeypatch.setattr(p.dialog, 'select', lambda title, rows: p.selections.append(title) or -1)
    p.enter()
    p.enter()
    assert p.selections == ['影院设置', '影院设置'] and not p.dialogs
    assert len(p.asks) == 1 and p.receipt()['status'] == ('active' if consent else 'declined')
    assert p.writes == ([BOBBI] if consent else []) and p.clock == 0 and not p.builtins


@pytest.mark.parametrize('reason', ['new_install', 'playing', 'modal', 'muted', 'other', 'status_refresh'])
def test_in_place_upgrade_only_prompts_at_an_eligible_setup_visit(upgraded, monkeypatch, reason):
    p = upgraded
    p.skin = CINEMA
    monkeypatch.setattr(p.dialog, 'select', lambda *_: -1)
    if reason == 'new_install':
        p.state['items'][0]['had_old'] = False
        p.journal.write_text(json.dumps(p.state))
    elif reason == 'muted':
        p.settings[GAIN] = 0
    elif reason == 'other':
        p.settings[THEME] = 'resource.uisounds.other'
    elif reason == 'status_refresh':
        monkeypatch.setattr(sys, 'argv', ['default.py', 'liquid_glass_status'])
        monkeypatch.setattr('bobbi_platform.glass_settings.sync_runtime_property', lambda: None)
        monkeypatch.setattr(ui_sounds, 'sync_volume_label', lambda: None)
        monkeypatch.setattr('bobbi_platform.ce_update_notice.sync_update_properties', lambda: None)
    else:
        setattr(p, reason, True)
    p.enter()
    assert not p.asks and not p.writes and not p.dialogs and not p.receipt_path.exists()


@pytest.mark.parametrize('status', ['active', 'released', 'declined', 'off', 'pending', 'uncertain'])
def test_no_upgrade_reprompts_or_retires_an_existing_receipt(upgraded, status):
    p = upgraded
    owner = SoundTheme(p.host)
    extra = {}
    if status in ('active', 'released'):
        before, target = (KODI, BOBBI) if status == 'active' else (BOBBI, KODI)
        extra = dict(before=before, target=target, accepted=True, readback=target)
    raw = owner._record(status, **extra)
    owner.file.replace(None, raw, owner.valid)
    p.enter()
    assert not p.asks and not p.writes and not p.dialogs and not p.probes
    assert owner.file.read() == raw


@pytest.mark.parametrize('case', ['decline', 'profile', 'playing', 'abort', 'modal', 'generation', 'receipt',
                                  'custom', 'muted', 'disabled', 'missing', 'corrupt'])
def test_upgrade_does_not_interrupt_or_override_existing_choices(upgraded, case):
    p = upgraded
    if case == 'custom':
        p.settings[THEME] = 'resource.uisounds.other'
    elif case == 'muted':
        p.settings[GAIN] = 0
    elif case == 'disabled':
        p.settings[MODE] = 0
    elif case == 'missing':
        p.resource = False
    elif case == 'corrupt':
        p.root.mkdir(exist_ok=True, parents=True)
        p.receipt_path.write_text('{')
    else:
        def interrupt():
            if case == 'generation':
                p.journal.write_text(json.dumps(dict(p.state, tx='b' * 32)))
            elif case == 'receipt':
                p.root.mkdir(exist_ok=True, parents=True)
                p.receipt_path.write_text('other')
            else:
                setattr(p, 'switched' if case == 'profile' else case, True)
        p.during_wait = interrupt
    before = dict(p.settings)
    p.enter()
    assert not p.asks and not p.writes and not p.dialogs and p.settings == before
    if case in ('corrupt', 'receipt'):
        assert p.receipt_path.read_text() == ('{' if case == 'corrupt' else 'other')
    else:
        assert not p.receipt_path.exists()


@pytest.mark.parametrize('key,value', [(THEME, 'resource.uisounds.custom'), (THEME, BOBBI), (THEME, ''),
                                        (THEME, 'OFF'), (THEME, None), (MODE, 0), (MODE, True), (MODE, 9),
                                        (GAIN, False), (GAIN, 0), (GAIN, '100'), (GAIN, 101)])
def test_a_different_or_disabled_native_choice_is_not_claimed(sounds, key, value):
    p = sounds
    p.settings[key] = value
    before = dict(p.settings)
    p.enter()
    assert not p.asks and not p.dialogs
    p.show()
    assert p.dialogs and not p.asks and not p.writes and not p.receipt_path.exists()
    if key == THEME and value == BOBBI:
        assert '已选用波比' in p.dialogs[0][1]
    assert p.settings == before
    p.skin = STOCK
    SoundTheme(p.host).remove()
    assert p.settings == before


@pytest.mark.parametrize('upgrade', [False, True])
@pytest.mark.parametrize('cause', ['profile', 'skin', 'playback', 'abort', 'modal', 'installation',
                                   'disabled', 'zero', 'theme', 'resources', 'concurrent'])
def test_foreground_choice_rechecks_the_exact_preview_and_owner(sounds, cause, upgrade):
    p = sounds
    if upgrade:
        p.state['items'][0]['had_old'] = True
        p.journal.write_text(json.dumps(p.state))
    def change():
        if cause == 'installation':
            p.journal.write_text(json.dumps(dict(p.state, tx='c' * 32)))
        elif cause == 'theme':
            p.settings[THEME] = 'resource.uisounds.custom'
        elif cause in ('disabled', 'zero'):
            p.settings[MODE if cause == 'disabled' else GAIN] = 0
        elif cause == 'concurrent':
            p.root.mkdir(exist_ok=True, parents=True)
            p.receipt_path.write_text('other')
        elif cause == 'resources':
            p.resource = False
        elif cause == 'skin':
            p.skin = STOCK
        else:
            setattr(p, {'profile': 'switched', 'playback': 'playing'}.get(cause, cause), True)
    p.interrupt = change
    p.enter()
    assert len(p.asks) == 1 and not p.writes
    if cause == 'concurrent':
        assert p.receipt_path.read_text() == 'other'
    else:
        assert not p.receipt_path.exists()
    if cause in ('profile', 'skin', 'playback', 'abort', 'modal'):
        assert not p.dialogs


@pytest.mark.parametrize('fault', ['readback', 'ignored', 'rejected', 'lost', 'switched'])
def test_unknown_setter_result_never_grants_restore_or_replay(sounds, fault):
    p = sounds
    p.fault = fault
    p.enter()
    assert p.writes == [BOBBI]
    assert p.receipt()['status'] == ('pending' if fault == 'switched' else 'uncertain')
    assert bool(p.dialogs) == (fault != 'switched')
    if fault == 'ignored':
        assert p.receipt()['readback'] == KODI
    if fault == 'rejected':
        assert p.receipt()['accepted'] is False and p.receipt()['readback'] == BOBBI
    p.switched = False
    p.fault = None
    p.skin = STOCK
    assert p.watch() is None
    SoundTheme(p.host).remove()
    assert p.writes == [BOBBI]


def test_manual_from_settings_is_reversible_and_cancel_is_inert(sounds, monkeypatch):
    p = sounds
    p.skin = CINEMA
    p.settings.update({GAIN: 43, MODE: 2})
    monkeypatch.setattr('sys.argv', ['default.py', 'ui_sound_theme'])
    p.approved = False
    p.enter()
    assert not p.writes and not p.receipt_path.exists()
    p.approved = True
    p.enter()
    p.approved = False
    p.enter()
    assert p.writes == [BOBBI] and p.receipt()['status'] == 'active'
    p.approved = True
    p.enter()
    assert p.asks[-1][2:] == ('保留波比', '恢复 Kodi')
    assert p.settings == {THEME: KODI, MODE: 2, GAIN: 43}
    assert p.receipt()['status'] == 'off' and p.watch(True) is None


@pytest.mark.parametrize('manual', [False, True])
def test_signed_upgrade_pins_only_the_theme_still_owned_at_handoff(sounds, environment, signing, monkeypatch, manual):
    p, e = sounds, environment
    p.enter()
    e.installer.apply(package(e.root / 'old.zip', signing, 1))
    monkeypatch.setattr(sound_theme, 'installation_root', lambda: e.work)
    e.host.skin = lambda: p.skin
    e.host.xbmc = p.host.xbmc
    e.host.monitor = p.host.monitor
    e.host.prepare_install_skin = lambda: setattr(p, 'skin', STOCK)
    if manual:
        p.settings[THEME] = 'resource.uisounds.custom'
    e.installer.apply(package(e.root / 'new.zip', signing, 2, '2.0.0'))
    state = e.installer._read()
    assert state['previous_skin'] == CINEMA and p.skin == STOCK
    if manual:
        assert 'sound_choice' not in state
    else:
        assert state['sound_choice'] == dict(tx=state['tx'], id=p.receipt()['id'])
    for skin in (STOCK, CINEMA):
        p.skin = skin
        tick = p.watch(initial=True)
        p.clock += 13
        assert not tick or not tick()
    assert p.writes == ([BOBBI] if manual else [BOBBI, KODI, BOBBI])
    assert p.settings[THEME] == ('resource.uisounds.custom' if manual else BOBBI)


@pytest.mark.parametrize('case', ['restart', 'later_exit', 'new_installation', 'manual', 'manual_bobbi', 'muted',
                                  'disabled', 'custom_skin', 'other_profile', 'no_pin'])
def test_upgrade_release_survives_only_its_own_restart(sounds, case):
    p = sounds
    p.enter()
    original = p.receipt()
    state = dict(p.state, previous_skin=CINEMA, previous_tx=p.state['tx'], tx='b' * 32,
                 sequence=8, high_watermark=8)
    if case != 'no_pin':
        with _Lock(p.work / 'installation.lock'):
            sound_theme.pin_upgrade_choice(p.host, state)
            assert state['sound_choice'] == dict(tx=state['tx'], id=original['id'])
    p.journal.write_text(json.dumps(state))
    p.skin = 'skin.user.other' if case == 'custom_skin' else STOCK
    release = p.watch(initial=case != 'later_exit')
    p.clock += 13
    assert not release() and p.writes == [BOBBI, KODI]
    assert p.receipt()['status'] == 'released'
    p.skin = CINEMA
    restart = p.watch(initial=True)
    assert restart() and p.writes == [BOBBI, KODI]
    if case == 'new_installation':
        p.journal.write_text(json.dumps(dict(state, tx='c' * 32)))
    elif case == 'manual':
        p.settings[THEME] = 'resource.uisounds.custom'
    elif case == 'manual_bobbi':
        p.settings[THEME] = BOBBI
    elif case == 'disabled':
        p.settings[MODE] = 0
    elif case == 'muted':
        p.settings[GAIN] = 0
    elif case == 'other_profile':
        p.switched = True
    before = dict(p.settings)
    p.clock += 13
    assert not restart()
    if case == 'restart':
        assert p.writes == [BOBBI, KODI, BOBBI] and p.receipt()['status'] == 'active'
        assert p.receipt()['id'] != original['id']
        again = p.watch(initial=True)
        p.clock += 13
        assert not again() and p.writes == [BOBBI, KODI, BOBBI]
    else:
        assert p.writes == [BOBBI, KODI] and p.settings == before
        if case in ('manual', 'manual_bobbi', 'muted', 'disabled'):
            assert p.receipt()['status'] == 'off'
    assert len(p.asks) == 1 and not p.dialogs


def test_native_keep_prompt_revert_restart_and_later_confirmed_return(sounds):
    p = sounds
    p.enter()
    p.skin, p.clock = STOCK, .3
    tick = p.watch()
    assert tick()
    p.clock = .73
    assert tick() and p.writes == [BOBBI]
    p.skin, p.clock = CINEMA, 1.2
    assert not tick() and p.writes == [BOBBI]
    # Active restart preserves a confirmed theme. No prompt or new setter.
    tick = p.watch()
    p.clock += 13
    assert not tick() and p.writes == [BOBBI]
    p.skin, p.clock = STOCK, .3
    tick = p.watch()
    assert tick()
    p.clock = 1.1
    assert not tick() and p.writes == [BOBBI, KODI]
    assert p.receipt()['status'] == 'released'
    p.skin = CINEMA
    tick = p.watch(True)
    p.clock += 4
    assert tick() and p.settings[THEME] == KODI
    p.clock += 9
    assert not tick() and p.writes == [BOBBI, KODI, BOBBI]
    assert len(p.asks) == 1 and not p.dialogs


@pytest.mark.parametrize('case', ['playing', 'before_dispatch', 'manual', 'missing_skin'])
def test_return_keeps_the_same_receipt_until_idle_and_rechecks_before_writing(sounds, monkeypatch, case):
    p = sounds
    p.enter()
    p.skin = STOCK
    SoundTheme(p.host).reconcile(STOCK)
    released = p.receipt()
    p.skin = CINEMA
    tick = p.watch(True)
    p.clock += 13
    if case == 'missing_skin':
        original = kodi.rpc
        monkeypatch.setattr(kodi, 'rpc', lambda method, params:
                            {} if params.get('setting') == 'lookandfeel.skin' else original(method, params))
        # Runtime retires this optional observer on a controlled host error.
        with pytest.raises(ce_kodi_host.UpdateError, match='INSTALL_SKIN_NOT_CONFIRMED'):
            tick()
        assert p.receipt() == released and p.writes == [BOBBI, KODI]
        return
    with monkeypatch.context() as patch:
        if case == 'before_dispatch':
            patch.setattr(p.module.xbmc, 'Player', lambda: NS(isPlaying=lambda: p.receipt()['status'] == 'pending'))
        else:
            p.playing = True
        assert tick() and p.receipt() == released and p.writes == [BOBBI, KODI]
    if case == 'manual':
        p.settings[THEME] = 'resource.uisounds.custom'
    p.playing = False
    p.clock += 2
    assert not tick()
    assert p.writes == [BOBBI, KODI] + ([] if case == 'manual' else [BOBBI])
    assert p.settings[THEME] == ('resource.uisounds.custom' if case == 'manual' else BOBBI)
    assert len(p.asks) == 1 and not p.dialogs


@pytest.mark.parametrize('field,value', [(THEME, 'resource.uisounds.other'), (THEME, ''),
                                         (MODE, 0), (GAIN, 0), (THEME, BOBBI)])
def test_return_does_not_overwrite_a_new_choice_or_claim_a_manual_bobbi(sounds, field, value):
    p = sounds
    p.enter()
    p.skin = STOCK
    SoundTheme(p.host).reconcile(STOCK)
    p.settings[field] = value
    p.skin = CINEMA
    tick = p.watch(True)
    p.clock += 13
    assert not tick() and p.settings[field] == value and p.writes == [BOBBI, KODI]
    assert p.receipt()['status'] == 'off'
    p.skin = STOCK
    SoundTheme(p.host).remove()
    assert p.writes == [BOBBI, KODI]


def test_transient_upgrade_handoff_and_external_ownership_revocation(sounds):
    p = sounds
    p.enter()
    p.skin = STOCK
    tick = p.watch()
    with _Lock(p.work / 'installation.lock'):
        p.clock += 13
        assert tick() and p.writes == [BOBBI]
        p.skin = CINEMA
    p.clock += 2
    assert not tick() and p.writes == [BOBBI]
    p.settings[THEME] = 'resource.uisounds.other'
    SoundTheme(p.host).reconcile(CINEMA)
    p.settings[THEME] = BOBBI
    p.skin = STOCK
    SoundTheme(p.host).remove()
    assert p.writes == [BOBBI] and not p.receipt_path.exists()


@pytest.mark.parametrize('replacement', [KODI, 'resource.uisounds.custom', ''])
def test_observing_a_manual_change_in_settings_permanently_ends_the_old_claim(sounds, replacement):
    p = sounds
    p.enter()
    p.settings[THEME] = replacement
    p.approved = False
    p.show()
    # A later manual choice of Bobbi is not a continuation of the old write.
    p.settings[THEME] = BOBBI
    p.skin = STOCK
    SoundTheme(p.host).remove()
    assert p.writes == [BOBBI] and p.settings[THEME] == BOBBI


@pytest.mark.parametrize('consent', [True, False])
def test_a_manual_replacement_during_restore_confirmation_also_revokes_the_original_change(sounds, consent):
    p = sounds
    p.enter()
    p.approved = consent
    p.interrupt = lambda: p.settings.update({THEME: 'resource.uisounds.other'})
    p.show()
    assert p.receipt()['status'] == 'off'
    assert bool(p.dialogs) == consent
    p.settings[THEME] = BOBBI
    p.skin = STOCK
    SoundTheme(p.host).remove()
    assert p.writes == [BOBBI] and p.settings[THEME] == BOBBI


@pytest.mark.parametrize('result', ['keep', 'revert', 'profile'])
def test_a_long_native_modal_defers_release_until_the_actual_outcome(sounds, result):
    p = sounds
    p.enter()
    p.skin, p.modal = STOCK, True
    tick = p.watch()
    for delay in (1, 45, 120):
        p.clock += delay
        assert tick() and p.writes == [BOBBI]
    p.modal = False
    if result == 'revert':
        p.skin = CINEMA
    elif result == 'profile':
        p.switched = True
    p.clock += 2
    assert not tick() and p.writes == ([BOBBI, KODI] if result == 'keep' else [BOBBI])
    assert len(p.asks) == 1 and not p.dialogs


@pytest.mark.parametrize('failure', ['missing', 'translation', 'dialog', 'profile', 'playback', 'abort'])
def test_sound_failure_cannot_take_away_separate_optics_consent(sounds, monkeypatch, failure):
    p = sounds
    if failure == 'missing':
        monkeypatch.setitem(sys.modules, 'bobbi_platform.ui_sounds', None)
    else:
        def broken(*args, **kwargs):
            if failure in ('profile', 'playback', 'abort'):
                setattr(p, {'profile': 'switched', 'playback': 'playing'}.get(failure, failure), True)
            raise LookupError('missing optional sound resource')
        monkeypatch.setattr(ui_sounds, '_text' if failure == 'translation' else 'show_theme', broken)
    p.enter()
    retained = failure in ('missing', 'translation', 'dialog')
    assert p.changes == (['enabled'] if retained else [])
    assert ('RestartApp' in p.builtins) == retained and not p.writes


@pytest.mark.parametrize('case', ['switched', 'changed_owner', 'foreign', 'bad_readback', 'non_boolean', 'invalid'])
def test_copied_corrupt_or_unverified_receipts_have_no_authority(sounds, case):
    p = sounds
    p.enter()
    p.skin = STOCK
    owner = SoundTheme(p.host)
    if case == 'switched':
        p.switched = True
        assert not owner.valid()
        p.switched = False
        assert not owner.valid()
        with pytest.raises(ValueError):
            owner.remove()
    else:
        data = p.receipt()
        if case == 'changed_owner':
            data['profile'] = 'f' * 64
        if case == 'foreign':
            data['before'] = 'resource.uisounds.other'
        if case == 'bad_readback':
            data['readback'] = KODI
        if case == 'non_boolean':
            data['accepted'] = 1
        p.receipt_path.write_text('{' if case == 'invalid' else json.dumps(data))
        owner.remove()
    assert p.writes == [BOBBI] and p.receipt_path.exists()


def test_resource_and_settings_entry_use_the_packaged_actions_and_localized_copy():
    root = Path(__file__).resolve().parents[1] / 'addons'
    settings = ET.parse(root / CINEMA / '1080p/Settings.xml')
    row, = (r for r in settings.findall(".//control[@id='9010']/content/item")
            if r.findtext('onclick') == 'RunScript(script.bobbi.setup,ui_sound_theme)')
    assert 'language_display' in row.findtext('visible')
    assert row.findtext('label') == '$ADDON[script.bobbi.setup 32117]'
    for lang in ('en_gb', 'zh_cn'):
        po = (root / f'script.bobbi.setup/resources/language/resource.language.{lang}/strings.po').read_text('utf8')
        for code in (*range(32117, 32126), 32128):
            assert po.count(f'msgctxt "#{code}"') == 1
    pack = root / BOBBI / 'resources'
    bindings = ET.parse(pack / 'sounds.xml')
    actions = {a.findtext('name'): a.findtext('file') for a in bindings.findall('./actions/action')}
    for key, name in (('left right up down', 'navigate.wav'), ('select', 'select.wav'),
                      ('parentdir previousmenu', 'back.wav'), ('volumeup volumedown', 'slider.wav')):
        assert all(actions[k] == name for k in key.split())
        assert (pack / name).read_bytes()[:4] == b'RIFF'


def test_a_profile_without_a_choice_does_not_import_the_installer_or_access_kodi(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.platform/lib'
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from bobbi_platform.sound_theme import visit
root = Path(sys.argv[2])
def unexpected():
    raise AssertionError('Did not expect a Kodi query')
assert visit(root, unexpected, entered=True) is None
assert not list(root.iterdir())
assert not any('bobbi_platform.' + name in sys.modules for name in (
    'ce_installer', 'ce_kodi_host', 'offline_updates', 'updates', 'ce_storage'))
"""
    subprocess.run([sys.executable, '-B', '-I', '-S', '-c', script, str(source), str(tmp_path)],
                   check=True, timeout=15)
