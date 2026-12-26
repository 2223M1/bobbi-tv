"""Offline geometry checks for optional native dialog text, independent of appearance hashes."""
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
DIALOGS = ET.parse(SKIN / 'Includes_Dialogs.xml')
FONTS = {font.findtext('name'): int(font.findtext('size'))
         for font in ET.parse(SKIN / 'Font.xml').iter('font')}


def check_lines(title, detail, y, center, fields):
    # With both values present the line boxes are separate and balanced.
    top, height = int(title.findtext('top')) + y, int(title.findtext('height'))
    bottom = int(detail.findtext('top')) + y
    assert top + height <= bottom
    assert top + bottom + int(detail.findtext('height')) == 2 * center
    assert FONTS[title.findtext('font')] > FONTS[detail.findtext('font')]
    # The single-line offset must depend on the missing sibling, not itself.
    for node, sibling in ((title, fields[1]), (detail, fields[0])):
        move = node.find(f"animation[@condition='String.IsEmpty({sibling})']")
        assert move is not None and move.get('effect') == 'slide' and move.get('time') == '0'
        dx, dy = map(int, move.get('end').split(','))
        assert dx == 0 and y + int(node.findtext('top')) + int(node.findtext('height')) / 2 + dy == center


@pytest.mark.parametrize('focused', [False, True])
def test_native_detailed_picker_keeps_title_and_year_separate_and_centers_lone_text(focused):
    row = DIALOGS.find("include[@name='SelectRowDetailed']/definition")
    group, = [g for g in row.findall("control[@type='group']") if g.find("control[@type='label']") is not None]
    lines = [n for n in group.findall("control[@type='label']")
             if n.findtext('visible').startswith('$PARAM[focused]') == focused]
    assert [n.findtext('label') for n in lines] == ['$INFO[ListItem.Label]', '$INFO[ListItem.Label2]']
    assert all(n.findtext('scroll') == str(focused).lower() for n in lines)
    check_lines(*lines, int(group.findtext('top')), 56, ('ListItem.Label', 'ListItem.Label2'))
    art = next(n for n in row.findall('control') if n.findtext('texture') == '$INFO[ListItem.Art(thumb)]')
    shift = group.find("animation[@effect='slide']")
    assert all(key in shift.get('condition') for key in ('ListItem.Art(thumb)', 'ListItem.Icon'))
    assert int(group.findtext('left')) + int(shift.get('end').split(',')[0]) >= (
        int(art.findtext('left')) + int(art.findtext('width')) + 12)


def test_toast_balances_both_lines_and_each_single_line_around_its_icon():
    toast = ET.parse(SKIN / 'DialogNotification.xml')
    icon = toast.find(".//control[@id='400']")
    center = int(icon.findtext('top')) + int(icon.findtext('height')) / 2
    lines = toast.findall(".//control[@type='fadelabel']")
    check_lines(*lines, 0, center, ('Control.GetLabel(401)', 'Control.GetLabel(402)'))


@pytest.mark.parametrize('has_value', [False, True])
def test_settings_title_uses_free_width_but_never_runs_into_value_or_chevron(has_value):
    states = DIALOGS.findall("include[@name='SettingsStadiumRow']/definition/control/control[@type='group']")
    assert len(states) == 2
    for state in states:
        arrow = next(n for n in state.findall('control') if 'chevron' in n.findtext('texture', ''))
        condition = ('!' if has_value else '') + 'String.IsEmpty(ListItem.Property(Bobbi.Value))'
        lines = [n for n in state.findall("control[@type='label']") if n.findtext('visible') in ('', condition)]
        assert [n.findtext('label') for n in lines] == ['$INFO[ListItem.Label]'] + (
            ['$INFO[ListItem.Property(Bobbi.Value)]'] if has_value else [])
        for node, neighbor in zip(lines, lines[1:] + [arrow]):
            gap = int(neighbor.findtext('left')) - int(node.findtext('left')) - int(node.findtext('width'))
            assert gap >= (16 if neighbor is not arrow else 10)
        assert int(lines[0].findtext('width')) >= (404 if has_value else 660)


def test_confirmation_never_inherits_an_affirmative_choice_from_the_previous_dialog():
    # Window and group remember distinct focus IDs in Kodi. Returning to
    # group 9000 alone can restore Yes after an unrelated OK-only prompt.
    dialog = ET.parse(SKIN / 'DialogConfirm.xml')
    group = dialog.find(".//control[@type='grouplist'][@id='9000']")
    for owner, expected in ((dialog,'9000'),(group,'10')):
        default = owner.find('defaultcontrol')
        assert default is not None and default.get('always')=='true' and default.text==expected
    ids = [child.findtext("param[@name='id']") for child in group.findall("include[@content='DialogButton']")]
    assert ids == ['10','11','12']
    assert group.findtext('onleft') == group.findtext('onright') == 'noop'
    # A hidden No (OK-only) falls back to the first visible control.
    for visible, wanted in (({'10','11','12'},'10'),({'10','11'},'10'),({'11'},'11')):
        preferred = group.findtext('defaultcontrol')
        selected = preferred if preferred in visible else next(i for i in ids if i in visible)
        assert selected == wanted
