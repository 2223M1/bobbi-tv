from pathlib import Path
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def test_actual_source_tile_uses_location_after_kodi_clears_label2():
    home = ET.parse(SKIN / 'Includes_Home.xml').getroot()
    hint = home.find("variable[@name='LibraryTileHint']")
    values = hint.findall('value')
    hints = {v.get('condition'): v.text for v in values}
    assert hints['$EXP[BobbiIsManage]'] == '$LOCALIZE[31702]'
    location = next(v for v in values if v.text == '$VAR[BobbiLibraryLocation]')
    caption = next(v for v in values if v.text == '$INFO[ListItem.Property(Bobbi.Library.Caption)]')
    assert 'ListItem.Property(Bobbi.Library.Location)' in location.get('condition')
    assert 'ListItem.Label2' in location.get('condition')
    assert values.index(caption) < values.index(location)
    tile = home.find("include[@name='LibraryTile']")
    labels = [c for c in tile.iter('control') if c.findtext('label') == '$VAR[LibraryTileHint]']
    assert len(labels) == 1 and labels[0].find('visible') is None and labels[0].findtext('scroll') == 'false'
    variables = ET.parse(SKIN / 'Variables.xml').getroot()
    location = variables.find("variable[@name='BobbiLibraryLocation']")
    assert [v.text for v in location.findall('value')] == [
        '$INFO[ListItem.Property(Bobbi.Library.Location)]', '$INFO[ListItem.Label2]']


def test_cast_role_remains_generic_not_library_specific():
    root = ET.parse(SKIN / 'Includes_Views.xml').getroot()
    labels = [n.text for n in root.find("include[@name='CastTile']").iter('label')]
    assert '$INFO[ListItem.Label2]' in labels
    assert '$VAR[BobbiLibraryLocation]' not in labels


def test_progress_caption_uses_the_file_action_when_kodi_clears_label2():
    variables = ET.parse(SKIN / 'Variables.xml')
    caption = variables.find("variable[@name='BobbiProgressAction']")
    assert caption is not None
    actions = caption.findall('value')
    assert actions[0].text == '$INFO[ListItem.Property(Bobbi.Catalog.ActionLabel)]'
    assert 'start_only' in actions[1].get('condition')
    assert actions[-1].text == '$LOCALIZE[31705]' and not actions[-1].get('condition')
    for name, filename in [('WallSubline', 'Includes_Views.xml'), ('HomeWideSubline', 'Includes_Home.xml'),
                           ('LibraryTileHint', 'Includes_Home.xml')]:
        labels = ET.parse(SKIN / filename).find(f"variable[@name='{name}']")
        progress, = [v for v in labels.findall('value') if 'PercentPlayed' in v.get('condition', '')]
        assert progress.text == '$VAR[BobbiProgressAction]'
