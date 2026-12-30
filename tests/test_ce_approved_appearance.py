"""Semantic skin, layout, focus-graph, glass-tag, and localization contracts.

Replaces raw per-file XML/Python/locale SHA-256 locks with true semantic checks:
- XML parse + <include>/$VAR/$EXP/<font> reference integrity & 0 orphan XMLs
- Expanded focus-graph target resolution & empty-list guards (Control 50 / 9810)
- Critical visual layout, Control Center, DialogKeyboard, Home, & dialog contracts
- Glass 16x4 BOBILG LSB PNG CRC-8 + shared path resolution + $EXP[BobbiGlassEnabled] gating
- Dual-language $LOCALIZE[31xxx] coverage across zh_cn and en_gb
- Binary PNG artwork manifest (without locking XML whitespace, comments, or code)
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import wave
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('appearance_snapshot', ROOT / 'tools/appearance_snapshot.py')
snapshot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(snapshot)


def test_xml_parse_and_reference_integrity():
    assert snapshot.validate_xml_integrity(ROOT) == []


def test_focus_graph_targets_and_empty_list_guards():
    assert snapshot.validate_focus_graph(ROOT) == []


def test_critical_layout_and_typography_contracts():
    assert snapshot.validate_layout_and_typography_contracts(ROOT) == []
    assert snapshot.validate_font_hierarchy(ROOT) == []
    assert snapshot.validate_motion(ROOT) == []
    assert snapshot.validate_ui_sounds(ROOT) == []
    assert snapshot.validate_sound_choices(ROOT) == []


@pytest.fixture
def xml_tree(monkeypatch):
    """Change the XML tree under review without depending on indentation or attribute order."""
    original = snapshot._parse_xml
    documents = {}

    def read(path):
        if path.name not in documents:
            documents[path.name] = original(path)
        return documents[path.name]

    monkeypatch.setattr(snapshot, '_parse_xml', read)
    return lambda name, folder=snapshot.SKIN_REL / '1080p': read(ROOT / folder / name)


@pytest.mark.parametrize('filename,selector,key,value,role', [
    ('Includes.xml', "include[@name='PageOpen']/animation", 'time', '500', 'PageOpen'),
    ('Includes.xml', "include[@name='PageOpen']/animation[.='WindowClose']", 'time', '0', 'WindowClose'),
    ('Includes.xml', "include[@name='PageOpen']/animation[.='WindowClose']", 'condition', 'true', 'WindowClose'),
    ('DialogBusy.xml', 'animation', 'delay', '0', 'DialogBusy'),
    ('DialogBusy.xml', "animation[.='WindowClose']", 'delay', '350', 'DialogBusy'),
    ('Includes_Home.xml', "include[@name='HomeStageOffset']/definition/animation", 'time', '125', 'HomeStageOffset'),
    ('Includes_Home.xml', "include[@name='HomeStageOffset']//animation[@time='0']", 'end', '0,0', 'HomeStageOffset'),
    ('Home.xml', ".//control[@id='9000']/include[@content='HomeStageOffset']/param", None, '132', 'HomeStageOffset'),
    ('Includes_Home.xml', ".//control[@id='9680']/include[@content='HomeStageOffset']", 'condition', 'false', 'HomeStageOffset'),
    ('Includes.xml', "include[@name='ListMotion']/include", 'condition', 'true', 'ListMotion'),
    ('Includes.xml', "include[@name='MotionArtStill']/fadetime", None, '110', 'ArtFade'),
    ('Includes.xml', "include[@name='MotionBackdropBlend']/fadetime", None, '110', 'BackdropFade'),
    ('Includes.xml', "include[@name='MotionGlassBlend']/fadetime", None, '400', 'BackdropFade'),
    ('Includes.xml', "include[@name='BackdropFade']/include", 'condition', 'true', 'BackdropFade'),
    ('Includes.xml', "include[@name='MotionListTravel']/scrolltime", None, '500', 'ListMotion'),
    ('Includes_Home.xml', "include[@name='HomeSidebarInset']/animation", 'time', '111', 'HomeSidebarInset'),
    ('Includes_Home.xml', "include[@name='HomeSidebarInset']/animation[@time='0']", 'time', '150', 'reduced motion'),
    ('Includes_Views.xml', ".//control[@id='50']/animation[@effect='fade']", 'delay', '0', 'OnFocus'),
    ('Includes_Views.xml', ".//control[@id='50']/animation[@effect='zoom']", 'end', '100', 'compensation'),
    ('Includes_Home.xml', "include[@name='HomeRail']//control[@type='list']/include", None, 'Lift', 'HomeRail'),
])
def test_motion_catches_unpaired_slow_or_unreachable_transitions(xml_tree, filename, selector, key, value, role):
    node = xml_tree(filename).find(selector)
    if key is None:
        node.text = value
    else:
        node.set(key, value)
    assert any(role in error for error in snapshot.validate_motion())


@pytest.mark.parametrize('fade', ['150', '180'])
def test_synchronised_sidebar_trials_keep_a_single_page_transition(xml_tree, fade):
    includes = xml_tree('Includes.xml')
    hide = includes.find(".//control[@id='9700']/animation")
    hide.find("effect[@type='slide']").set('time', '180')
    hide.find("effect[@type='fade']").set('time', fade)
    for effect in hide.findall('effect'):
        effect.set('easing', 'in')
    xml_tree('Includes_Home.xml').find("include[@name='HomeSidebarInset']/animation").set('time', '180')
    includes.find("include[@name='PageOpen']/animation").set('time', '150')
    includes.find("include[@name='MotionListTravel']/scrolltime").text = '145'
    xml_tree('DialogBusy.xml').find('animation').set('time', '200')
    assert snapshot.validate_motion() == []
    hide.find("effect[@type='slide']").set('easing', 'out')
    assert any('reversed hide curve' in error for error in snapshot.validate_motion())
    hide.find("effect[@type='slide']").set('easing', 'in')
    ET.SubElement(xml_tree('Home.xml'), 'animation', type='WindowClose', time='160')
    assert any('Home.xml' in error for error in snapshot.validate_motion())


def test_window_fade_must_cover_the_entire_page_and_have_a_matching_exit(xml_tree):
    page = xml_tree('MyVideoNav.xml')
    include = page.find("include[.='PageOpen']")
    page.remove(include)
    page.find('controls/control').append(include)
    busy = xml_tree('DialogBusy.xml')
    busy.remove(busy.find("animation[.='WindowClose']"))
    errors = snapshot.validate_motion()
    assert any('MyVideoNav.xml' in error for error in errors)
    assert any('DialogBusy' in error and 'WindowClose' in error for error in errors)


@pytest.mark.parametrize('name,selector,attribute,value,role', [
    ('source_select.xml', ".//control[@id='1500']/hitrect", 'h', '54', '1500'),
    ('source_select.xml', ".//control[@id='1500']/hitrect", 'x', '0', '1500'),
    ('source_select.xml', ".//control[@id='1300']/itemlayout/control/texture", 'border', '33,0,33,0', 'itemlayout'),
    ('source_select_direct.xml', ".//control[@id='1400']/height", None, '66', '1400'),
    ('source_select_direct.xml', ".//control[@id='1300']/focusedlayout/control[@type='label']/top", None, '0', 'focusedlayout'),
    ('source_pack_select.xml', ".//control[@id='1000']/itemlayout", 'height', '54', 'itemlayout'),
    ('source_pack_select.xml', ".//control[@id='1000']/itemlayout/control/texture", 'border', '33,0,33,0', 'itemlayout'),
    ('source_pack_select.xml', ".//control[@id='1000']/focusedlayout/control[width='900']/height", None, '66', 'focusedlayout'),
    ('source_pack_select.xml', ".//control[@id='1000']/focusedlayout/control[@type='label']/top", None, '0', 'focusedlayout'),
])
def test_source_capsule_checks_follow_the_controls_in_all_pickers(xml_tree, name, selector, attribute, value, role):
    node = xml_tree(name, snapshot.PLUGIN_SKIN_DIRS[0]).find(selector)
    if attribute:
        node.set(attribute, value)
    else:
        node.text = value
    errors = snapshot.validate_layout_and_typography_contracts()
    assert any(name in error and role in error for error in errors)


def test_font_roles_follow_controls_and_numeric_sizes_even_when_font_names_disagree(xml_tree):
    fonts = xml_tree('Font.xml')
    title = fonts.find(".//font[name='Hero76']/size")
    title.text = '24'
    assert any('Home title' in error for error in snapshot.validate_font_hierarchy())
    title.text = '74'
    plot = xml_tree('DialogVideoInfo.xml').find(".//control[@id='4']/font")
    alias = ET.SubElement(fonts.find('fontset'), 'font')
    ET.SubElement(alias, 'name').text = plot.text = 'Alias72'
    ET.SubElement(alias, 'size').text = '26'
    assert snapshot.validate_font_hierarchy() == []
    xml_tree('Includes.xml').find("include[@name='SideNavSpaceRow']//control[@type='label']/font").text = 'Nav29'
    assert any('Sidebar' in error for error in snapshot.validate_font_hierarchy())


def test_detail_font_choices_cannot_overlap_or_share_the_smaller_face(xml_tree):
    titles = xml_tree('DialogVideoInfo.xml').findall(".//control[label='$VAR[TitlePrimary]']")
    normal, wide = titles
    normal.find('font').text = wide.findtext('font')
    assert any('Detail title' in issue for issue in snapshot.validate_font_hierarchy())
    normal.find('font').text = 'Hero76'
    assert not snapshot.validate_font_hierarchy()
    wide.find('visible').text = normal.findtext('visible')
    assert any('Detail title (wide)' in issue for issue in snapshot.validate_font_hierarchy())


def test_ui_sound_actions_require_decodable_non_silent_resources(tmp_path):
    addon = Path('addons/resource.uisounds.bobbi-modern')
    folder = shutil.copytree(ROOT / addon, tmp_path / addon) / 'resources'
    manifest = ET.parse(folder / 'sounds.xml')
    actions = manifest.find('actions')
    actions.remove(actions.find("action[name='previousmenu']"))
    actions.find("action[name='select']/file").text = '../outside.wav'
    manifest.write(folder / 'sounds.xml')
    (folder / 'navigate.wav').write_bytes(b'broken')
    with wave.open(str(folder / 'slider.wav'), 'wb') as output:
        output.setparams((1, 2, 44100, 0, 'NONE', ''))
        output.writeframes(b'\0' * 128)
    errors = snapshot.validate_ui_sounds(tmp_path)
    for missing in ('previousmenu', 'outside.wav', 'navigate.wav', 'slider.wav'):
        assert any(missing in error for error in errors)


def test_sound_choices_cannot_run_from_window_entry_focus_or_preset_arguments(xml_tree):
    ET.SubElement(xml_tree('Home.xml'), 'onload').text = 'RunScript(script.bobbi.setup, ui_sound_theme)'
    settings = xml_tree('Settings.xml')
    volume = settings.find(".//control[@id='9010']/content/item[label='$LOCALIZE[31926]']")
    ET.SubElement(volume, 'onfocus').text = volume.findtext('onclick')
    volume.find('onclick').text = 'RunScript(script.bobbi.setup,ui_sound_volume,100)'
    errors = snapshot.validate_sound_choices()
    assert len([error for error in errors if 'explicit Settings click' in error]) == 3
    assert any('reachable ui_sound_volume' in error for error in errors)


def test_sound_restore_and_accept_buttons_require_distinct_localized_copy(monkeypatch):
    original = Path.read_text

    def identical_translation(path, *args, **kwargs):
        if path.name == 'strings.po' and 'resource.language.zh_cn' in path.parts:
            return ''.join(f'msgctxt "#{i}"\nmsgid "choice {i}"\nmsgstr "同意"\n' for i in range(32117, 32126))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', identical_translation)
    assert any('zh_cn: provide distinct choices' in error for error in snapshot.validate_sound_choices())


def test_gain_bar_cannot_have_a_fixed_minimum_fill(xml_tree):
    panel = snapshot._parse_xml(ROOT / snapshot.PLUGIN_SKIN_DIRS[2] / 'ui-sound-volume.xml')
    progress = panel.find(".//control[@id='6103']")
    ET.SubElement(progress, 'lefttexture').text = progress.findtext('midtexture')
    assert any('zero fill at mute' in error for error in snapshot.validate_sound_choices())


def test_glass_bobilg_crc8_and_optin_gating():
    assert snapshot.validate_glass_tags_and_optin(ROOT) == []


def test_bilingual_localize_31xxx_coverage():
    assert snapshot.validate_bilingual_localization(ROOT) == []


def test_png_visual_artwork_manifest_matches_and_excludes_non_artwork():
    data = json.loads((ROOT / snapshot.SNAPSHOT).read_text(encoding='utf-8'))
    assert data['schema'] == 2
    expected = data['files']
    assert expected and all(name.endswith('.png') for name in expected)
    assert not any(name.endswith(('.xml', '.py', '.po', '.json', '.txt', '.xsp', '.conf')) for name in expected)
    different = snapshot.changes(expected, snapshot.capture(ROOT))
    assert not different, '\n'.join(f'{reason} {name}' for reason, name in different.items())


@pytest.mark.parametrize('rel_path, needle, mutated, check_fn, expected_substr', [
    ('addons/skin.bobbi.cinema/1080p/Includes_Views.xml',
     '<width>970</width>', '<width>971</width>',
     'validate_layout_and_typography_contracts', 'MenuRow'),
    ('addons/skin.bobbi.cinema/1080p/Includes_Views.xml',
     '<left>1064</left><top>5</top><width>632</width>', '<left>1100</left><top>5</top><width>632</width>',
     'validate_layout_and_typography_contracts', 'MenuRow'),
    ('addons/skin.bobbi.cinema/1080p/Includes_Views.xml',
     '<width>1194</width>', '<width>1195</width>',
     'validate_layout_and_typography_contracts', '1194'),
    ('addons/skin.bobbi.cinema/colors/defaults.xml',
     'FFCED1D8', 'FFCED1D9',
     'validate_layout_and_typography_contracts', 'FFCED1D8'),
    ('addons/plugin.video.bobbi/resources/skins/Default/1080i/source_select_direct.xml',
     '<width>764</width>', '<width>763</width>',
     'validate_layout_and_typography_contracts', '764'),
    ('addons/plugin.video.bobbi/resources/skins/Default/1080i/customdialog.xml',
     '<width>1000</width><height>520</height>', '<width>1001</width><height>520</height>',
     'validate_layout_and_typography_contracts', '1000x520'),
    ('addons/plugin.video.bobbi/resources/skins/Default/1080i/customdialog.xml',
     '<defaultcontrol always="true">32503</defaultcontrol>', '<defaultcontrol always="true">32502</defaultcontrol>',
     'validate_layout_and_typography_contracts', '32503'),
    ('addons/plugin.video.bobbi/resources/skins/Default/1080i/search_status.xml',
     'colordiffuse="FF50545C" border="46"', 'colordiffuse="FF50545D" border="46"',
     'validate_layout_and_typography_contracts', 'FF50545C'),
    ('addons/skin.bobbi.cinema/1080p/Variables.xml',
     '[Skin.HasSetting(BobbiLiquidGlassEnabled) | Skin.HasSetting(BobbiLiquidGlassAuto)]', 'true',
     'validate_glass_tags_and_optin', 'BobbiGlassEnabled'),
    ('addons/skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     'SendClick(10103,308)', 'SendClick(10103,315)',
     'validate_layout_and_typography_contracts', 'clear'),
    ('addons/skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     '<param name="id">301</param>', '<param name="id">315</param>',
     'validate_layout_and_typography_contracts', 'cancel'),
    ('addons/skin.bobbi.cinema/1080p/DialogKeyboard.xml',
     '<onleft>noop</onleft><onright>9000</onright>', '<onleft>9000</onleft><onright>9000</onright>',
     'validate_layout_and_typography_contracts', '9000'),
    ('addons/skin.bobbi.cinema/1080p/Includes_Dialogs.xml',
     'bobbi/glass/glass-modal.png', 'bobbi/glass/modal-glass.png',
     'validate_layout_and_typography_contracts', 'glass-modal.png'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '<include>HomeStage</include>', '<include>NonExistentIncludeXYZ</include>',
     'validate_xml_integrity', 'undefined include NonExistentIncludeXYZ'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '$VAR[HomeContentFocus]', '$VAR[UndefinedVarXYZ]',
     'validate_xml_integrity', 'undefined $VAR[UndefinedVarXYZ]'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '$EXP[BobbiHomeUpdating]', '$EXP[UndefinedExpXYZ]',
     'validate_xml_integrity', 'undefined $EXP[UndefinedExpXYZ]'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '<font>Hero60</font>', '<font>UndefinedFontXYZ</font>',
     'validate_xml_integrity', 'undefined <font>UndefinedFontXYZ</font>'),
    ('addons/skin.bobbi.cinema/1080p/MyVideoNav.xml',
     '<defaultcontrol always="true">500</defaultcontrol>', '<defaultcontrol always="true">50</defaultcontrol>',
     'validate_focus_graph', 'always="true"'),
    ('addons/skin.bobbi.cinema/1080p/MyVideoNav.xml',
     '<visible allowhiddenfocus="true">false</visible>', '<visible>false</visible>',
     'validate_focus_graph', '501'),
    ('addons/skin.bobbi.cinema/1080p/MyVideoNav.xml',
     '<control type="button" id="9080">', '<control type="button" id="9081">',
     'validate_focus_graph', '9080'),
    ('addons/skin.bobbi.cinema/1080p/DialogButtonMenu.xml',
     '<ondown>9011</ondown>', '<ondown>999999</ondown>',
     'validate_focus_graph', 'dead focus target'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '$LOCALIZE[31560]', '$ADDON[plugin.video.bobbi 91880]',
     'validate_bilingual_localization', 'Bobbi labels'),
    ('addons/skin.bobbi.cinema/1080p/Home.xml',
     '$LOCALIZE[31560]', '$LOCALIZE[31999]',
     'validate_bilingual_localization', '31999'),
])
def test_semantic_contracts_catch_real_visual_and_gating_regressions(
    monkeypatch, rel_path, needle, mutated, check_fn, expected_substr
):
    target = ROOT / rel_path
    orig_read_text = Path.read_text
    assert needle in orig_read_text(target, encoding='utf-8')

    def patched_read_text(self, *args, **kwargs):
        txt = orig_read_text(self, *args, **kwargs)
        return txt.replace(needle, mutated, 1) if self == target else txt

    monkeypatch.setattr(Path, 'read_text', patched_read_text)
    errors = getattr(snapshot, check_fn)(ROOT)
    assert errors and any(expected_substr in err for err in errors), errors


def test_bobilg_decoder_rejects_corrupted_crc():
    sample = (ROOT / 'addons/skin.bobbi.cinema/media/bobbi/glass/lg-sidebar.png').read_bytes()
    decoded = snapshot.decode_bobilg_png(sample, 'lg-sidebar.png')
    assert decoded[:6] == b'BOBILG'
    with pytest.raises(ValueError):
        snapshot.decode_bobilg_png(b'not-a-png', 'bad.png')


def test_xml_whitespace_and_comments_do_not_trigger_artwork_manifest_drift(tmp_path, capsys):
    for rel in snapshot.ASSET_PATHS:
        (tmp_path / rel).mkdir(parents=True)
    png = tmp_path / snapshot.ASSET_PATHS[0] / 'pill.png'
    png.write_bytes(b'\x89PNG\r\n\x1a\nfake')
    xml = tmp_path / 'addons/skin.bobbi.cinema/1080p/Home.xml'
    xml.parent.mkdir(parents=True)
    xml.write_text('<window><!-- comment --></window>', encoding='utf-8')
    target = tmp_path / 'appearance.json'
    args = ['--root', str(tmp_path), '--snapshot', str(target), '--assets-only']
    assert snapshot.main(args + ['--record']) == 0
    assert snapshot.main(args) == 0
    assert 'Semantic contracts passed' not in capsys.readouterr().out
    # Reformatting XML must NEVER break the PNG artwork manifest.
    xml.write_text('<window>\n  <!-- reformatted -->\n</window>\n', encoding='utf-8')
    assert snapshot.main(args) == 0
    # Changing an actual PNG IS caught immediately.
    png.write_bytes(b'\x89PNG\r\n\x1a\nchanged')
    assert snapshot.main(args) == 1
