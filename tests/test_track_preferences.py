"""Foreground plugin settings and first-use policy, isolated from Kodi's locale."""
from pathlib import Path
from types import SimpleNamespace as NS
import sys
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform import kodi, track_preferences as prefs
from bobbi_platform.paths import ProfileBinding
from test_sound_theme import first, setup_ui, sounds


@pytest.fixture
def plugin(sounds, monkeypatch):
    p = sounds
    p.pref_file = ProfileBinding().root(prefs.PLUGIN) / 'settings.xml'
    p.values = {'auto_audio': 'false', 'auto_audio_language': 'None',
                'subtitle_automation': 'true', 'subtitle_language': 'None'}
    p.plugin_writes, p.track_choices, p.menus = [], [], []
    p.native_audio, p.accepted, p.opened = 'mediadefault', True, False
    p.before_native = p.during_menu = None
    p.approved = False
    original = kodi.rpc

    def rpc(method, params):
        if params.get('setting', '').startswith('locale.'):
            assert (method, params) == ('Settings.GetSettingValue', {'setting': 'locale.audiolanguage'})
            if p.before_native:
                p.before_native()
            return {'value': p.native_audio}
        return original(method, params)

    def save(key, value):
        assert key in prefs._KEYS
        assert not p.switched and not p.abort
        p.plugin_writes.append((key, value))
        if p.accepted:
            p.values[key] = value
            p.pref_file.parent.mkdir(parents=True, exist_ok=True)
            p.pref_file.write_text(f'<settings><setting id="{key}">{value}</setting></settings>')

    addon = NS(getSetting=p.values.__getitem__, setSetting=save,
               getLocalizedString=lambda code: 'Interface' if code == 91100 else '',
               openSettings=lambda: setattr(p, 'opened', True))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', NS(Addon=lambda name: addon if name == prefs.PLUGIN else NS()))
    monkeypatch.setattr(kodi, 'rpc', rpc)

    def guide(*choices):
        monkeypatch.setattr(sys, 'argv', ['default.py', 'language_guide'])
        p.track_choices = list(choices)
        def select(title, rows, preselect):
            p.menus.append((title, rows, preselect))
            if p.during_menu:
                p.during_menu()
            return p.track_choices.pop(0)
        p.dialog.select = select
        p.enter()
        assert not p.track_choices
    p.guide = guide
    return p


@pytest.mark.parametrize('locale', ['mediadefault', 'original', 'English', 'Japanese', '', None])
def test_setup_does_not_rewrite_original_audio_based_on_kodi_locale(plugin, locale):
    p = plugin
    p.native_audio = locale
    p.enter()
    # The plugin default lives in settings.xml. A saved preference wins over any Kodi locale.
    assert not p.plugin_writes and p.values['auto_audio'] == 'false'
    assert p.values['subtitle_automation'] == 'true' and p.values['auto_audio_language'] == 'None'
    assert p.writes == ['resource.uisounds.bobbi-modern'] and 'RestartApp' in p.builtins


@pytest.mark.parametrize('existing', ['false', 'unrelated', 'audio', 'language', 'subtitle', 'sub_language',
                                     'invalid', 'changed', 'profile', 'skin_declined', 'playing', 'modal'])
def test_first_visit_never_replaces_a_saved_choice_or_a_change_during_setup(plugin, existing):
    p = plugin
    if existing in ('false', 'unrelated'):
        p.pref_file.parent.mkdir(parents=True, exist_ok=True)
        key = 'auto_audio' if existing == 'false' else 'other'
        p.pref_file.write_text(f'<settings><setting id="{key}" default="true">false</setting></settings>')
    elif existing in ('changed', 'profile'):
        def interrupt():
            if existing == 'profile':
                p.switched = True
            else:
                p.values['auto_audio_language'] = 'Spanish'
        p.before_native = interrupt
    elif existing == 'skin_declined':
        p.decline = True
    elif existing in ('playing', 'modal'):
        p.during_wait = lambda: setattr(p, existing, True)
    else:
        p.values.update({'audio': {'auto_audio': 'true'}, 'language': {'auto_audio_language': 'English'},
                         'subtitle': {'subtitle_automation': 'false'}, 'sub_language': {'subtitle_language': 'Korean'},
                         'invalid': {'auto_audio': ''}}[existing])
    p.enter()
    assert not p.plugin_writes


def test_language_guide_is_a_localized_plugin_menu_and_preserves_specific_languages(plugin):
    p = plugin
    p.values.update(auto_audio_language='Japanese', subtitle_language='English')
    p.guide(0, 1, 2, 0, -1)
    assert p.plugin_writes == [('auto_audio', 'true'), ('subtitle_automation', 'false')]
    assert '日语 · 已关闭' in p.menus[0][1][0] and '日语 · 已开启' in p.menus[1][1][0]
    assert '英语 · 已关闭' in p.menus[2][1][1]
    assert not p.opened and not p.builtins and not p.writes and not p.dialogs


def test_cancelling_the_guide_changes_neither_plugin_nor_native_settings(plugin):
    p = plugin
    p.guide(-1)
    assert '原声' in p.menus[0][1][0] and '中文' in p.menus[0][1][1]
    assert not p.writes and not p.plugin_writes and not p.builtins


@pytest.mark.parametrize('case', ['profile', 'skin', 'abort', 'conflict', 'rejected'])
def test_language_guide_rechecks_after_remote_input_and_verifies_the_write(plugin, case):
    p = plugin
    def interrupt():
        if case == 'conflict':
            p.values['subtitle_language'] = 'Japanese'
        elif case == 'rejected':
            p.accepted = False
        elif case == 'skin':
            p.skin = 'skin.changed'
        else:
            setattr(p, 'switched' if case == 'profile' else 'abort', True)
    p.during_menu = interrupt
    p.guide(0)
    assert p.plugin_writes == ([('auto_audio', 'true')] if case == 'rejected' else [])
    assert bool(p.dialogs) == (case in ('conflict', 'rejected'))
    assert not p.builtins and not p.writes


def test_original_and_chinese_labels_keep_the_existing_saved_values_and_all_language_choices():
    path = Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi/resources/settings.xml'
    tree = ET.parse(path)
    for key in ('auto_audio', 'subtitle_automation'):
        assert tree.find(f".//setting[@id='{key}']").findtext('default') == 'true'
    for key, label in (('auto_audio_language', '92083'), ('subtitle_language', '92084')):
        setting = tree.find(f".//setting[@id='{key}']")
        assert setting.findtext('default') == 'None'
        options = setting.findall('constraints/options/option')
        assert options[0].text == 'None' and options[0].get('label') == label
        assert [(o.text, int(o.get('label'))) for o in options[1:]] == [
            (language, 91109 + index) for index, language in enumerate(prefs._LANGUAGES)]

@pytest.mark.parametrize('kind,option,value', [(0, 14, 'Japanese'), (1, 1, 'English')])
def test_during_playback_change_language_even_before_native_labels_load(plugin, monkeypatch, kind, option, value):
    p = plugin
    p.playing = True
    monkeypatch.setattr(sys.modules['xbmcaddon'].Addon(prefs.PLUGIN), 'getLocalizedString', lambda _: '')
    p.guide(2, kind, option, -1)
    assert p.plugin_writes == [(prefs._KEYS[kind + 2], value)]
    assert not p.opened and not p.writes and not p.dialogs
    assert len(p.menus[2][1]) == len(prefs._LANGUAGES) + 1 and p.menus[2][2] == 0
