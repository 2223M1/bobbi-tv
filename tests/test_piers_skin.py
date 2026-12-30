"""Exercise the installed skin dictionaries and the generated Home focus graph."""
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema'
sys.path.insert(0, str(ROOT / 'tools'))
import generate_home_rails as rails


def test_bundled_skin_labels_match_both_addon_translations():
    from sync_skin_labels import updates
    assert not list(updates()), "Run python tools/sync_skin_labels.py"


def test_skin_strings_are_in_kodi_skin_range_in_both_locales():
    ids = None
    for locale in ('zh_cn', 'en_gb'):
        path = SKIN / 'language' / ('resource.language.' + locale) / 'strings.po'
        keys = re.findall(r'^msgctxt "#(\d+)"', path.read_text('utf-8'), re.M)
        assert len(keys) == len(set(keys))
        current = set(map(int, keys))
        # 14076 is the existing translation for a Kodi system label.
        assert all(31000 <= key <= 31999 for key in current - {14076})
        if ids is not None:
            assert current == ids
        ids = current
    for path in SKIN.rglob('*.xml'):
        # First-use labels must be in the skin even before Kodi indexes add-ons.
        for key in re.findall(r'\$LOCALIZE\[(3[12]\d{3})\b', path.read_text('utf-8')):
            assert int(key) in ids, (path, key)
    spec = json.loads((ROOT / 'ui/rails/home_rails.json').read_text('utf-8'))
    for row in spec['rails'] + spec['spaces']:
        assert row['label_id'] in ids
    assert ET.parse(SKIN / 'addon.xml').find("requires/import[@addon='xbmc.gui']").get('version') == '5.17.0'


@pytest.mark.parametrize('group', ['rails', 'spaces'])
def test_generator_rejects_plugin_string_range(group):
    spec = json.loads((ROOT / 'ui/rails/home_rails.json').read_text('utf-8'))
    spec[group][0]['label_id'] = 32000
    with pytest.raises(ValueError, match='label_id'):
        rails.validate(spec)


def test_metadata_windows_keep_the_helper_contract_with_a_real_loading_and_empty_state():
    xml = SKIN / '1080p'
    for filename in ('custom_1111_TMDbHelper.xml', 'Custom_1190_TMDB_Info.xml'):
        root = ET.parse(xml / filename)
        assert root.findtext("defaultcontrol") == '9998'
        assert [item.text for item in root.findall("controls/include")] == [
            'BobbiBrowseCanvas', 'BobbiMetadataBridge']
    view = ET.parse(xml / 'Includes.xml').find("include[@name='BobbiMetadataBridge']")
    hidden = view.find("control[@id='9999']")
    assert int(hidden.findtext('left')) + int(hidden.findtext('width')) < 0
    assert hidden.findtext("content[@target='videos']") == '$INFO[Window(Home).Property(TMDbHelper.Path.Current)]'
    status = view.find("include[@content='StateBlock']")
    assert view.findtext("control[@id='9998']/onclick") == 'Action(Back)'
    assert status.findtext("param[@name='loading']") == 'Container(9999).IsUpdating'
    assert '!Container(9999).IsUpdating' in status.findtext("param[@name='empty']")


def test_poster_fallback_and_focused_captions_do_not_repeat_the_title():
    xml = SKIN / '1080p'
    includes = ET.parse(xml / 'Includes.xml')
    poster = includes.find("include[@name='PosterArt']")
    assert poster.findtext(".//control[@type='textbox']/label") == '$VAR[PosterPlaceholderTitle]'
    assert includes.findtext("variable[@name='PosterPlaceholderTitle']/value[@condition='ListItem.IsParentFolder']") == '$LOCALIZE[31484]'
    assert includes.findtext("variable[@name='PosterPlaceholderIcon']/value[@condition='ListItem.IsParentFolder']").endswith('/chevron-left.png')
    assert '$EXP[BobbiPosterPlaceholder]' in [v.text for v in poster.iter('visible')]
    home = ET.parse(xml / 'Includes_Home.xml').find("include[@name='ATVPoster']")
    assert [v.text for v in home.iter('visible')].count('$EXP[BobbiPosterPlaceholder]') == 2
    wall = ET.parse(xml / 'Includes_Views.xml').find("include[@name='WallCaption']")
    position = ET.parse(xml / 'Includes_Views.xml').find("variable[@name='DirectoryPosition']")
    assert position.findall('value')[-1].text == '$INFO[Container.NumItems] $LOCALIZE[31025]'
    search = ET.parse(xml / 'Custom_1196_BobbiSearch.xml')
    # A relative right edge is resolved against the window inside Kodi list
    # layouts, moving the label into a neighbour. Check each concrete width.
    textbox = poster.find(".//control[@type='textbox']")
    assert textbox.findtext('width') == '$PARAM[captionwidth]'
    assert textbox.find('right') is None
    for view in (search, ET.parse(xml / 'Includes_Views.xml')):
        cells = view.findall(".//include[@content='PosterArt']")
        assert cells
        for cell in cells:
            caption = cell.findtext("param[@name='captionwidth']", poster.findtext("param[@name='captionwidth']"))
            assert 2 * int(textbox.findtext('left')) + int(caption) == int(cell.findtext("param[@name='w']"))
    for root, label in ((wall, '$VAR[WallTitle]'), (search, '$VAR[TitlePrimary]')):
        captions = [c for c in root.iter('control') if c.findtext('label') == label]
        assert any('!$EXP[BobbiPosterPlaceholder]' in c.findtext('visible', '') for c in captions)


def test_settings_change_does_not_reload_and_revert_or_steal_focus():
    xml = SKIN / '1080p'
    includes = ET.parse(xml / 'Includes.xml')
    assert includes.find("include[@name='TopNav']//control[@id='9731']") is not None
    assert includes.find("include[@name='SideNav']//control[@id='9731']") is None
    toggle = ET.parse(xml / 'Includes_Dialogs.xml').find("include[@name='SkinToggle']")
    assert 'Skin.ToggleSetting($PARAM[setting])' in [n.text for n in toggle.iter('onclick')]
    assert not any('ReloadSkin' in n.text for n in toggle.iter('onclick'))
    for filename in ('Settings.xml', 'SkinSettings.xml'):
        settings = ET.parse(xml / filename)
        actions = [n.text for n in settings.iter('onclick')]
        assert 'Skin.ToggleSetting(BobbiNavTopBar)' in actions
        assert not any('ReloadSkin' in action for action in actions)
        group = settings.find(".//control[@id='9000']")
        assert group.findtext("onup[@condition='Control.IsEnabled(9731)']") == '9701'
        assert group.findtext("onleft[@condition='!Control.IsEnabled(9731)']") == '9701'
    assert 'Skin.ToggleSetting(BobbiReduceMotion)' in [
        n.text for n in ET.parse(xml / 'Settings.xml').iter('onclick')]


def test_home_actions_use_same_selected_item_and_reachable_exit():
    home = rails.expanded_home(ROOT, (ROOT / rails.OUTPUT).read_bytes())
    group = home.find(".//control[@id='9680']")
    assert group.findtext('visible') == '$EXP[BobbiHomeHasItems]'
    focus = 'SetFocus($VAR[HomeContentFocus])'
    for i, action in enumerate(('Select', 'ContextMenu', 'Info', 'Right'), 9681):
        button = group.find(f".//control[@id='{i}']")
        assert button.findtext('onleft') == ('9701' if i == 9681 else str(i - 1))
        assert button.findtext('onright') == ('noop' if i == 9684 else str(i + 1))
        assert button.findtext('onup') == button.findtext('onback') == '9701'
        assert button.findtext('ondown') == focus
        assert [x.text for x in button.findall('onclick')] == [
            focus, f'Action({action})'] + (['SetFocus(9681)'] if i == 9684 else [])
    for ident, word in [(9682, 31733), (9683, 31033), (9684, 31739)]:
        button = group.find(f".//control[@id='{ident}']")
        assert button.findtext('label') == f'$LOCALIZE[{word}]'
        hint = group.find(f".//control[label='$INFO[Control.GetLabel({ident})]']")
        assert hint.get('type') == 'label'
        assert hint.findtext('visible') == f'Control.HasFocus({ident})'
        assert int(hint.findtext('top')) > 640
        assert int(hint.findtext('top')) + int(hint.findtext('height')) <= 710
        assert button.find('texturefocus').get('colordiffuse') == 'focus'
    motion = [node for node in home.iter('animation') if 'HomeStageOpen' in node.get('condition', '')]
    slides = [node for node in motion if node.get('effect') == 'slide']
    assert len(slides) == 10
    assert {(node.get('end'), node.get('time')) for node in slides} == {
        (f'0,{y}', time) for y in (80, 52, 132, 166, 137) for time in ('180', '0')}
    assert all(('!Skin.HasSetting(BobbiReduceMotion)' in node.get('condition')) ==
               (node.get('time') == '180') for node in motion)
    assert all(node.get('time') == '0' for node in motion if node.get('effect') != 'slide')
