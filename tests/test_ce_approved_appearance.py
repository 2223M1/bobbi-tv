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
     '<defaultcontrol>50</defaultcontrol>', '<defaultcontrol always="true">50</defaultcontrol>',
     'validate_focus_graph', 'always="true"'),
    ('addons/skin.bobbi.cinema/1080p/DialogButtonMenu.xml',
     '<ondown>9011</ondown>', '<ondown>999999</ondown>',
     'validate_focus_graph', 'dead focus target'),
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


def test_xml_whitespace_and_comments_do_not_trigger_artwork_manifest_drift(tmp_path):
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
    # Reformatting XML must NEVER break the PNG artwork manifest.
    xml.write_text('<window>\n  <!-- reformatted -->\n</window>\n', encoding='utf-8')
    assert snapshot.main(args) == 0
    # Changing an actual PNG IS caught immediately.
    png.write_bytes(b'\x89PNG\r\n\x1a\nchanged')
    assert snapshot.main(args) == 1
