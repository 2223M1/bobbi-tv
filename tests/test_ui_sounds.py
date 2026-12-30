"""The GUI gain is Kodi-owned, independent of music, movies and the audio device."""
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform import ui_sounds as sounds


GAIN = 'audiooutput.guisoundvolume'
MODE = 'audiooutput.guisoundmode'
THEME = 'lookandfeel.soundskin'
ADDONS = Path(__file__).resolve().parents[1] / 'addons'


@pytest.fixture
def kodi(monkeypatch):
    state = SimpleNamespace(settings={GAIN: 43, MODE: 1, THEME: 'resource.uisounds.bobbi-modern'},
                            writes=[], displayed={}, dialog=Mock(), abort=False, switched=False,
                            accepted=True, apply=True, open_window=Mock())

    def rpc(method, params):
        key = params['setting']
        if method == 'Settings.GetSettingValue':
            return {'value': state.settings[key]} if key in state.settings else {}
        assert method == 'Settings.SetSettingValue'
        assert key == GAIN
        state.writes.append(params)
        if state.accepted and state.apply:
            state.settings[key] = params['value']
        return state.accepted

    def window(window_id):
        assert window_id == 10000
        return SimpleNamespace(setProperty=state.displayed.__setitem__,
                               clearProperty=lambda key: state.displayed.pop(key, None))

    monkeypatch.setattr(sounds, 'ProfileBinding', lambda: SimpleNamespace(is_current=lambda: not state.switched))
    monkeypatch.setattr(sounds, 'rpc', rpc)
    monkeypatch.setattr(sounds, '_text', lambda code, zh, en: zh)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: state.abort),
        getSkinDir=lambda: 'skin.estuary', executebuiltin=state.open_window))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=window))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace())
    return state


@pytest.mark.parametrize('current,lower,higher', [(0, 0, 5), (1, 0, 5), (43, 40, 45), (45, 40, 50),
                                                   (99, 95, 100), (100, 95, 100)])
def test_remote_moves_to_adjacent_tick_within_native_bounds(current, lower, higher):
    assert sounds._step(current, -1) == lower
    assert sounds._step(current, 1) == higher


@pytest.mark.parametrize('target', [0, 10, 43, 100, None])
def test_setup_on_other_skins_preserves_exact_initial_value(kodi, target):
    def select(title, labels, preselect):
        assert title == '界面音效音量'
        assert labels[preselect] == '43%' and labels[0] == '静音'
        if target is None:
            return -1
        return labels.index(f'{target}%' if target else '静音')

    kodi.dialog.select.side_effect = select
    sounds.show_volume(kodi.dialog)
    expected = target if target is not None else 43
    assert kodi.writes == ([] if expected == 43 else [{'setting': GAIN, 'value': target}])
    assert kodi.settings == {GAIN: expected, MODE: 1, THEME: 'resource.uisounds.bobbi-modern'}
    assert kodi.displayed == {'Bobbi.UISoundVolume': f'{expected}%' if expected else '静音'}
    kodi.dialog.ok.assert_not_called()
    kodi.dialog.yesno.assert_not_called()


@pytest.mark.parametrize('flag', ['abort', 'switched', 'skin', 'stale'])
def test_external_changes_or_quit_cancel_the_write(monkeypatch, kodi, flag):
    def choose(dialog, initial):
        if flag == 'stale':
            kodi.settings[GAIN] = 80
        elif flag == 'skin':
            monkeypatch.setattr(sys.modules['xbmc'], 'getSkinDir', lambda: 'skin.bobbi.cinema')
        else:
            setattr(kodi, flag, True)
        return 0

    monkeypatch.setattr(sounds, '_choose', choose)
    sounds.show_volume(kodi.dialog)
    assert kodi.writes == []
    if flag == 'stale':
        kodi.dialog.ok.assert_called_once()
        assert kodi.displayed == {'Bobbi.UISoundVolume': '80%'}
    else:
        kodi.dialog.ok.assert_not_called()
        assert not kodi.displayed


@pytest.mark.parametrize('bad', [True, '60', 101, -1, None])
def test_no_media_volume_fallback_when_native_gui_gain_is_unavailable(kodi, bad):
    sounds.sync_volume_label()
    if bad is None:
        del kodi.settings[GAIN]
    else:
        kodi.settings[GAIN] = bad
    sounds.show_volume(kodi.dialog)
    assert not kodi.writes and not kodi.displayed
    kodi.dialog.select.assert_not_called()
    kodi.dialog.ok.assert_called_once()


@pytest.mark.parametrize('flag', ['accepted', 'apply'])
def test_failed_save_or_readback_shows_real_setting(kodi, flag):
    setattr(kodi, flag, False)
    kodi.dialog.select.return_value = 0
    sounds.show_volume(kodi.dialog)
    kodi.dialog.ok.assert_called_once()
    assert kodi.displayed == {'Bobbi.UISoundVolume': '43%'}


@pytest.mark.parametrize('key,off', [(MODE, 0), (THEME, ''), (THEME, 'OFF')])
@pytest.mark.parametrize('proceed', [False, True])
def test_disabled_sound_only_offers_kodi_settings_and_does_not_change_policy(kodi, key, off, proceed):
    kodi.settings[key] = off
    kodi.dialog.select.return_value = 2
    kodi.dialog.yesno.return_value = proceed
    sounds.show_volume(kodi.dialog)
    assert kodi.writes == [{'setting': GAIN, 'value': 10}]
    assert kodi.settings[key] == off
    kodi.dialog.yesno.assert_called_once()
    if proceed:
        kodi.open_window.assert_called_once_with('ActivateWindow(SystemSettings,audio)')
    else:
        kodi.open_window.assert_not_called()


def test_settings_row_and_modal_are_localized_and_reachable_with_arrows():
    settings = ET.parse(ADDONS / 'skin.bobbi.cinema/1080p/Settings.xml')
    row, = (r for r in settings.findall(".//control[@id='9010']/content/item")
            if r.findtext('onclick') == 'RunScript(script.bobbi.setup,ui_sound_volume)')
    assert 'language_display' in row.findtext('visible')
    assert row.findtext('label') == '$LOCALIZE[31926]'
    assert 'Bobbi.UISoundVolume' in row.findtext("property[@name='Bobbi.Value']")
    setup = ADDONS / 'script.bobbi.setup/resources'
    panel = ET.parse(setup / 'skins/Default/1080i/ui-sound-volume.xml')
    assert panel.findtext('defaultcontrol') == '6101'
    assert panel.findtext(".//control[@id='6101']/ondown") == '6102'
    assert panel.findtext(".//control[@id='6102']/onup") == '6101'
    assert panel.find(".//control[@id='6103']").get('type') == 'progress'
    for lang in ('en_gb', 'zh_cn'):
        po = (setup / f'language/resource.language.{lang}/strings.po').read_text(encoding='utf8')
        for msg in range(32099, 32105):
            assert po.count(f'msgctxt "#{msg}"') == 1


@pytest.mark.parametrize('level,span', [(0, 0), (43, 347.44), (100, 808)])
def test_cinema_progress_reveals_the_full_track_without_a_minimum_width(kodi, monkeypatch, level, span):
    setup = ADDONS / 'script.bobbi.setup'
    panel = ET.parse(setup / 'resources/skins/Default/1080i/ui-sound-volume.xml')
    progress = panel.find(".//control[@id='6103']")
    assert progress.findtext('reveal') == 'true'
    assert not progress.findtext('lefttexture') and not progress.findtext('righttexture')
    assert progress.findtext('texturebg') == progress.findtext('midtexture')
    draw, labels = {}, {}

    class Panel:
        def __init__(self, *args):
            assert args == ('ui-sound-volume.xml', str(setup), 'Default', '1080i')

        def setProperty(self, name, value):
            labels[name] = value

        def getControl(self, control):
            if control == 6101:
                return SimpleNamespace(setLabel=lambda label: draw.update(label=label))
            assert control == 6103
            # Kodi 21 CGUIProgressControl::UpdateLayout clips this width in reveal mode.
            return SimpleNamespace(setPercent=lambda pct: draw.update(span=float(progress.findtext('width')) * pct / 100))

        def setFocusId(self, control):
            assert control == 6101

        def doModal(self):
            self.onInit()
            self.onAction(SimpleNamespace(getId=lambda: 92))

        def close(self):
            pass

    monkeypatch.setattr(sys.modules['xbmc'], 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(sys.modules['xbmcgui'], 'WindowXMLDialog', Panel, raising=False)
    monkeypatch.setattr(sys.modules['xbmcaddon'], 'Addon',
                        lambda _: SimpleNamespace(getAddonInfo=lambda _: str(setup)), raising=False)
    kodi.settings[GAIN] = level
    sounds.show_volume(kodi.dialog)
    assert set(labels) == {f'bobbi.label.{code}' for code in range(32099, 32103)}
    assert all(labels.values()) and labels['bobbi.label.32100'] == '静音'
    assert draw == dict(label=f'{level}%', span=pytest.approx(span))
    assert kodi.writes == []
