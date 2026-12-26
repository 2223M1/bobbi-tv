"""Cinema defaults affect the active skin only, never CE loader consent."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from bobbi_platform import glass_settings as gs

AUTO = 'BobbiLiquidGlassAuto'
OFF = 'BobbiLiquidGlassDisabled'
SKIN = 'skin.bobbi.cinema'


@pytest.fixture
def kodi(tmp_path, monkeypatch):
    profile = tmp_path / 'userdata'
    pref = profile / 'addon_data' / SKIN / 'settings.xml'
    pref.parent.mkdir(parents=True)
    state = SimpleNamespace(profile=profile, pref=pref, skin=SKIN, ce=False, flags=set(),
                            events=[], props={}, surface=10000)

    def translate(path):
        assert path.startswith('special://profile/')
        return str(state.profile / path.removeprefix('special://profile/'))

    def condition(query):
        if query.startswith('Window.IsActive('):
            return True
        if query == gs._SETTINGS_NAV:
            return False
        assert query.startswith('Skin.HasSetting(') and query.endswith(')')
        return query.removeprefix('Skin.HasSetting(')[:-1] in state.flags

    def execute(action, wait):
        assert wait and state.skin == SKIN
        state.events.append(action)
        method, key = action[:-1].split('(')
        {'Skin.SetBool': state.flags.add, 'Skin.Reset': state.flags.discard}[method](key)

    def read(key):
        if key == gs.PROP_REQUESTED:
            return 'true' if state.flags.intersection((AUTO, gs.SETTING)) else ''
        return state.props.get(key)
    window = SimpleNamespace(getProperty=read, setProperty=state.props.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=translate))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: state.skin, getCondVisibility=condition,
        getInfoLabel=lambda _: 'resource.language.en_gb', executebuiltin=execute))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda _: window, getCurrentWindowId=lambda: state.surface,
        getCurrentWindowDialogId=lambda: 0))
    monkeypatch.setattr(gs, 'coreelec', lambda: state.ce)
    monkeypatch.setattr(gs.HostOptics, 'storage', tmp_path)
    for name in ('enable', 'disable', 'available'):
        monkeypatch.setattr(gs.HostOptics, name, lambda *_: pytest.fail('unexpected host action'))
    return state


@pytest.mark.parametrize('ce', [False, True])
@pytest.mark.parametrize('snapshot', [None, ('bobbiliquidglassenabled', 'bobbiliquidglassauto'),
                                      (AUTO,), (OFF, AUTO, gs.SETTING)])
def test_fresh_profile_defaults_once_without_host_changes(kodi, monkeypatch, ce, snapshot):
    kodi.ce = ce
    if snapshot:
        kodi.pref.write_text('<settings>' + ''.join(
            f'<setting id="{key}" type="bool">false</setting>' for key in snapshot) + '</settings>')
    monkeypatch.setattr(gs.glass_host, 'renderer_process', lambda *_: (123, False, None))
    watch = gs.RendererWatch()
    assert gs.sync_runtime_property()['state'] == 'off'
    watch.tick()
    watch.tick()
    assert kodi.events == ['Skin.SetBool(BobbiLiquidGlassAuto)']
    assert kodi.props['Bobbi.Glass.DrawMode'] == 'classic'
    assert kodi.props['Bobbi.Glass.State'] == 'classic'
    assert kodi.props['Bobbi.Glass.StateLabel'] == 'Classic appearance'
    status = gs.sync_runtime_property()
    assert status['detail'] == ('HOST_UNQUALIFIED_OR_CONFLICT' if ce else 'NON_COREELEC')
    assert 'classic appearance' in status['label'].lower()
    assert not gs.boot.opted_in(kodi.profile)
    assert kodi.pref.exists() == bool(snapshot)


def test_auto_waits_for_skin_and_distinguishes_new_false_from_legacy_false(kodi):
    kodi.skin = 'skin.estuary'
    watch = gs.RendererWatch()
    watch.tick()
    assert not kodi.events
    # Kodi can materialize false when the new skin first references its flags.
    kodi.pref.write_text('<settings><setting id="BobbiLiquidGlassEnabled">false</setting></settings>')
    kodi.skin = SKIN
    watch.tick()
    assert kodi.flags == {AUTO}


def test_default_uses_only_mapped_renderer_with_advancing_frames(kodi, tmp_path, monkeypatch):
    kodi.ce = True
    runtime = tmp_path / 'run'
    runtime.mkdir()
    monkeypatch.setattr(gs.boot, 'RUNTIME', runtime)
    proc = tmp_path / 'proc'
    pid = os.getpid()
    current = proc / str(pid)
    current.mkdir(parents=True)
    monkeypatch.setattr(gs.HostOptics, 'proc_root', proc)
    renderer = runtime / gs.boot.PACKAGED_FILE.name
    renderer.write_bytes((Path(__file__).resolve().parents[1] / 'addons' / gs.boot.PACKAGED_FILE).read_bytes())
    (current / 'maps').write_text(f'001-002 r-xp 000 00:01 1 {renderer}\n')
    (current / 'stat').write_text(f'{pid} (kodi.bin) S ' + ' '.join(['0'] * 18 + ['10000', '0']))
    (proc / 'stat').write_text('btime 1700000000\n')
    watch = gs.RendererWatch()
    for swaps, expect in [(10, 'probe'), (10, 'probe'), (11, 'live')]:
        (runtime / 'stats.json').write_text(json.dumps(dict(
            enabled=1, total_swaps=swaps, tags_registered=2, blur_runs=4,
            glass_quads_last_frame=1, pid=pid, starttime_ticks=10000)))
        watch.tick()
        assert kodi.props['Bobbi.Glass.DrawMode'] == expect
    (runtime / 'mode').write_bytes(b'0\n')
    watch.tick()
    assert kodi.props['Bobbi.Glass.DrawMode'] == 'classic'
    assert kodi.flags == {AUTO}
    kodi.pref.write_text('<settings><setting id="BobbiLiquidGlassAuto">true</setting></settings>')
    assert not gs.boot.opted_in(kodi.profile)


@pytest.mark.parametrize('xml', [
    '<settings><setting id="bobbiliquidglassenabled">false</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassEnabled">true</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassDisabled">true</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">true</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">false</setting>'
    '<setting id="BobbiLiquidGlassDisabled">true</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">false</setting>'
    '<setting id="BobbiLiquidGlassEnabled">true</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">false</setting>'
    '<setting id="bobbiliquidglassauto">false</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">False</setting></settings>',
    '<settings><setting id="BobbiLiquidGlassAuto">false</setting>'
    '<setting id="BobbiLiquidGlassDisabled">0</setting></settings>',
    '<settings>', '<bad/>', pytest.param('x' * (256 * 1024 + 1), id='oversize'),
])
def test_persisted_or_unreadable_choice_is_never_reinitialized(kodi, xml):
    kodi.pref.write_text(xml)
    gs.RendererWatch().tick()
    assert not kodi.events


def test_default_never_crosses_profiles(kodi):
    watch = gs.RendererWatch()
    kodi.profile = kodi.profile.parent / 'other'
    watch.tick()
    assert not kodi.events


def test_first_use_preserves_accessibility_settings(kodi):
    kodi.pref.write_text('<settings><setting id="BobbiReduceMotion">true</setting></settings>')
    kodi.flags.add('BobbiReduceMotion')
    gs.RendererWatch().tick()
    assert kodi.flags == {'BobbiReduceMotion', AUTO}
    assert kodi.events == ['Skin.SetBool(BobbiLiquidGlassAuto)']


def test_explicit_off_survives_a_service_restart(kodi):
    watch = gs.RendererWatch()
    watch.tick()
    assert kodi.flags == {AUTO}
    gs.show(SimpleNamespace())
    assert kodi.flags == {OFF}
    watch.tick()
    gs.RendererWatch().tick()
    assert kodi.flags == {OFF}
    assert gs.sync_runtime_property()['state'] == 'off'
    gs.show(SimpleNamespace(yesno=lambda *_: True))
    assert kodi.flags == {AUTO}
    assert 'Skin.SetBool(BobbiLiquidGlassEnabled)' not in kodi.events


@pytest.mark.parametrize('choice,confirm,flags', [
    (-1, None, {AUTO}), (1, None, {OFF}), (0, False, {AUTO}), (0, True, {gs.SETTING}),
])
def test_auto_only_offers_ce_launcher_after_explicit_settings_action(kodi, monkeypatch, choice, confirm, flags):
    kodi.ce = True
    kodi.flags = {AUTO}
    prompts, installs = [], []
    monkeypatch.setattr(gs, '_is_master_profile', lambda: True)
    monkeypatch.setattr(gs.HostOptics, 'mapped', lambda _: False)
    monkeypatch.setattr(gs.HostOptics, 'available', lambda _: True)
    monkeypatch.setattr(gs.HostOptics, 'enable', lambda _: installs.append('arm'))
    monkeypatch.setattr(gs.glass_host, 'renderer_process', lambda *_: (123, False, None))
    dialog = SimpleNamespace(select=lambda *_: choice, yesno=lambda *args: prompts.append(args) or confirm)
    gs.show(dialog)
    assert kodi.flags == flags
    assert len(prompts) == int(confirm is not None)
    assert installs == (['arm'] if confirm else [])


@pytest.mark.parametrize('automatic', [True, False])
@pytest.mark.parametrize('reloaded,expected', [(True, '重启 Kodi'), (False, '盒子下次启动')])
def test_first_enable_reports_the_actual_activation_path(kodi, monkeypatch, automatic, reloaded, expected):
    kodi.ce = True
    kodi.flags = {AUTO} if automatic else {OFF}
    notices = []
    monkeypatch.setattr(gs, '_is_master_profile', lambda: True)
    monkeypatch.setattr(gs.HostOptics, 'mapped', lambda _: False)
    monkeypatch.setattr(gs.HostOptics, 'available', lambda _: True)
    monkeypatch.setattr(gs.HostOptics, 'enable', lambda _: dict(stage='confirmed', daemon_reloaded=reloaded))
    monkeypatch.setattr(gs.glass_host, 'is_cjk_locale', lambda: True)
    prompt = lambda *args: '用户区' in args[1] and '可撤销' in args[1]
    gs.show(SimpleNamespace(select=lambda *_: 0, yesno=prompt,
                            notification=lambda title, message: notices.append(message)))
    assert kodi.flags == {gs.SETTING}
    assert len(notices) == 1 and expected in notices[0]
    assert not any('Restart' in event or 'Reboot' in event for event in kodi.events)


def test_profile_change_during_launcher_qualification_keeps_automatic_preference(kodi, monkeypatch):
    kodi.ce = True
    kodi.flags = {AUTO}
    monkeypatch.setattr(gs, '_is_master_profile', lambda: True)
    monkeypatch.setattr(gs.HostOptics, 'mapped', lambda _: False)
    monkeypatch.setattr(gs.HostOptics, 'available', lambda _: True)

    def switch_profile(host):
        kodi.profile = kodi.profile.parent / 'other'
        return 'stock'

    monkeypatch.setattr(gs.HostOptics, 'mode', switch_profile)
    gs.show(SimpleNamespace(select=lambda *_: 0, yesno=lambda *_: True))
    assert kodi.flags == {AUTO} and not kodi.events


def test_skin_uses_automatic_preference_but_capture_still_needs_probe_or_live():
    folder = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    variables = ET.parse(folder / 'Variables.xml')
    assert variables.findtext("expression[@name='BobbiGlassEnabled']") == (
        '[Skin.HasSetting(BobbiLiquidGlassEnabled) | Skin.HasSetting(BobbiLiquidGlassAuto)]')
    capture = variables.findtext("expression[@name='BobbiGlassCapture']")
    assert capture == ('[$EXP[BobbiGlassEnabled] + [String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),live)'
                       ' | String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),probe)]]')
    toggle = ET.parse(folder / 'Includes_Dialogs.xml').find("include[@name='SkinToggle']/definition/control")
    assert '[$PARAM[glass] + $EXP[BobbiGlassEnabled]]' in toggle.findtext('selected')
    status = variables.find("variable[@name='BobbiGlassSettingsState']")
    assert status[0].get('condition') == '!$EXP[BobbiGlassEnabled]'
    assert status[0].text == '$LOCALIZE[31461]'
    assert status[-1].text == '$LOCALIZE[31650]'  # Classic until verified.
    live, = [v for v in status if v.text == '$LOCALIZE[31649]']
    assert all(token in live.get('condition') for token in ('Observer),service', 'DrawMode),live', 'State),live_active'))


def test_skin_only_posts_changes_and_cannot_self_certify_live_rendering():
    skin = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    timers = ET.parse(skin / 'Timers.xml')
    on = timers.find("timer[name='bobbi_glass_request']")
    off = timers.find("timer[name='bobbi_glass_release']")
    expr = ET.parse(skin / 'Variables.xml').findtext("expression[@name='BobbiGlassEnabled']")
    assert on.findtext('start') == expr + ' + !String.IsEqual(Window(Home).Property(Bobbi.Glass.Requested),true)'
    assert off.findtext('start') == '!' + expr + ' + !String.IsEmpty(Window(Home).Property(Bobbi.Glass.Requested))'
    assert on.findtext('onstart') == 'SetProperty(' + gs.PROP_REQUESTED + ',true,home)'
    assert off.findtext('onstart') == 'ClearProperty(' + gs.PROP_REQUESTED + ',home)'
    assert all(t.findtext('stop') == 'true' for t in (on, off))
