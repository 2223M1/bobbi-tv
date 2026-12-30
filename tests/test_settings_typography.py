"""Offline bounds checks for the native settings windows at skin resolution."""
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


@pytest.mark.parametrize('name', ['Settings.xml', 'SkinSettings.xml'])
def test_settings_heading_fits_between_top_navigation_and_first_row(name):
    includes = ET.parse(SKIN / 'Includes.xml')
    capsule = includes.find("include[@name='TopNav']/definition/control/include[@content='GlassCapsule']")
    bottom = sum(int(capsule.findtext(f"param[@name='{key}']")) for key in ('y', 'h'))
    root = ET.parse(SKIN / name)
    top_mode = 'Control.IsEnabled(9731)'
    headings = root.findall("controls/control[@type='label']")
    title = next(node for node in headings if node.findtext('visible') == top_mode)
    sidebar = next(node for node in headings if node.findtext('visible') == '!' + top_mode)
    assert title.findtext('label') == sidebar.findtext('label')
    first_row = root.find("controls/control[@id='9000']")
    assert bottom + 8 <= int(title.findtext('top'))
    assert int(title.findtext('top')) + int(title.findtext('height')) + 8 <= int(first_row.findtext('top'))


def test_login_help_uses_the_setting_text_column_even_with_legacy_defaults():
    root = ET.parse(SKIN / 'SettingsProfile.xml')
    defaults = ET.parse(SKIN / 'Defaults.xml').find("default[@type='textbox']")
    rows = root.find(".//control[@id='9001']")
    inset = int(rows.findtext("control[@id='4']/textoffsetx"))
    left = int(rows.findtext('left')) + inset
    right = int(rows.findtext('left')) + int(rows.findtext('width')) - inset
    group = root.find(".//control[@id='9010']/control[@type='group']")
    hints = group.findall("control[@type='textbox']")
    assert len(hints) == 2
    for hint in hints:
        x = int(hint.findtext('left', defaults.findtext('left')))
        y = int(hint.findtext('top', defaults.findtext('top')))
        assert left <= int(group.findtext('left')) + x
        assert int(group.findtext('left')) + x + int(hint.findtext('width')) <= right
        assert 0 <= y <= int(group.findtext('height')) - int(hint.findtext('height'))


@pytest.mark.parametrize('name, body, lines', [
    ('DialogSettings.xml', 'SettingsSheetBody', 2),
    ('DialogSettings.xml', 'PlaybackSettingsBody', 2),
    ('DialogAddonSettings.xml', None, 3),
])
def test_dialog_help_stays_clear_of_list_and_actions(name, body, lines):
    root = ET.parse(SKIN / name)
    rows, help_box, actions = [root.find(f".//control[@id='{key}']") for key in ('5', '6', '9000')]
    size = ET.parse(SKIN / 'Font.xml').findtext(f".//font[name='{help_box.findtext('font')}']/size")
    # BobbiTV's Regular face requires approximately 1.4 em per line.
    assert int(help_box.findtext('height')) >= lines * 1.4 * int(size)
    if body:
        assert root.find(f".//include[.='{body}']") is not None
        frame = ET.parse(SKIN / 'Includes_Dialogs.xml').find(f"include[@name='{body}']")
        height = int(frame.findtext('height'))
        rows_end = height - int(rows.findtext('bottom'))
        assert rows_end - int(rows.findtext('top')) >= 5 * 66 + 4 * int(rows.findtext('itemgap'))
    else:
        rows_end = int(rows.findtext('top')) + int(rows.findtext('height'))

    def top(control):
        value = control.findtext('top')
        return height - int(value[:-1]) if value.endswith('r') else int(value)

    assert rows_end + 8 <= top(help_box)
    assert top(help_box) + int(help_box.findtext('height')) + 8 <= top(actions)
    if body:
        assert top(actions) + int(actions.findtext('height')) <= height
