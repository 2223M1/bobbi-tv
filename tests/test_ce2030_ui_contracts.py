"""Focus graph and effective defaults; screenshots remain a separate device gate."""
from pathlib import Path
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def effective_defaults():
    # Kodi's include loader follows file declarations in order and inserts the
    # first definition of each default type. A loose Defaults.xml is not loaded.
    seen, defaults = set(), {}
    def load(name):
        if name in seen:
            return
        seen.add(name)
        root = ET.parse(SKIN / name).getroot()
        for node in root.findall('default'):
            defaults.setdefault(node.get('type'), (name, node))
        for node in root.findall('include[@file]'):
            load(node.get('file'))
    load('Includes.xml')
    return defaults


def test_white_focus_controls_use_actual_loaded_dark_text_defaults():
    defaults = effective_defaults()
    for kind in ('button', 'radiobutton', 'edit'):
        source, node = defaults[kind]
        assert source == 'Defaults.xml'
        assert node.findtext('focusedcolor') == 'on_focus'
    assert defaults['selectbutton'][1].findtext('texturefocus') == 'bobbi/row-focus.png'


def test_weather_spinner_keeps_overlay_label_and_white_arrows_on_dark_background():
    label = ET.parse(SKIN / 'MyWeather.xml').find(".//control[@id='301']")
    assert label.findtext('textcolor') == 'text'
    spinner = ET.parse(SKIN / 'MyWeather.xml').find(".//control[@type='spincontrolex'][@id='3']")
    assert spinner.findtext('texturefocus') == 'bobbi/row-focus.png'
    assert list(spinner).index(spinner.find('texturefocus')) < list(spinner).index(spinner.find('include'))


def test_legacy_button_focus_background_agrees_with_new_default_text():
    for name in ('Custom_1195_AM6BStreamingHub.xml', 'DialogPVRChannelManager.xml',
                 'Includes_Compatibility.xml', 'Includes_PVR.xml', 'Includes_Weather.xml',
                 'Includes_Controllers.xml', 'Includes_MusicInfo.xml', 'SmartPlaylistEditor.xml', 'SmartPlaylistRule.xml'):
        for node in ET.parse(SKIN / name).iter('control'):
            if node.get('type') not in ('button', 'edit', 'radiobutton'):
                continue
            focus = node.find('texturefocus')
            if focus is not None and focus.get('colordiffuse') == 'FF454545':
                assert node.findtext('focusedcolor') == 'text', (name, node.get('id'))
    for name, cid in [('Includes_Dialogs.xml','12'), ('DialogPVRGuideSearch.xml','9')]:
        node = ET.parse(SKIN / name).find(".//control[@type='edit'][@id='%s']" % cid)
        assert node.findtext('focusedcolor') == 'text'
    spinner = ET.parse(SKIN / 'DialogPVRChannelManager.xml').find(".//control[@type='spincontrolex'][@id='13']")
    assert spinner.findtext('texturefocus') == 'bobbi/row-focus.png'


def test_personal_page_direction_keys_reach_header_card_and_right_column():
    root = ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml')
    node = lambda cid: root.find(".//control[@id='%s']" % cid)
    top_up = [('Skin.HasSetting(BobbiNavTopBar)', '9701'), ('!Skin.HasSetting(BobbiNavTopBar)', 'noop')]
    side_left = [('!Skin.HasSetting(BobbiNavTopBar)', '9701'), ('Skin.HasSetting(BobbiNavTopBar)', 'noop')]
    assert [(n.get('condition'), n.text) for n in node(9100).findall('onup')] == top_up
    assert [(n.get('condition'), n.text) for n in node(9100).findall('onleft')] == side_left
    assert node(9100).findtext('ondown') == 'noop'
    assert node(9100).findtext('onright') == 'noop'  # An empty rail does not steal focus.
    row = ET.parse(SKIN / 'Includes_Dialogs.xml').find("include[@name='PersonalNavRow']/definition/control")
    # A numeric skin variable used as an action does not navigate in Kodi.
    # Right always uses the same destination as OK when the row has cards.
    populated = 'Integer.IsGreater(Container($PARAM[grid]).NumItems,0)'
    ready = populated + ' + Control.IsEnabled($PARAM[grid])'
    pending = ('[' + populated + ' + !Control.IsEnabled($PARAM[grid])] | '
               '[!' + populated + ' + Container($PARAM[grid]).IsUpdating]')
    empty = '!' + populated + ' + !Container($PARAM[grid]).IsUpdating'
    assert [(n.get('condition'), n.text) for n in row.findall('onright')] == [
        (ready, row.find(f"onclick[@condition='{ready}']").text),
        (pending, row.find(f"onclick[@condition='{pending}']").text), (empty, 'noop')]
    assert row.find('onright').text == 'SetFocus($PARAM[grid])'
    assert row.find(f"onright[@condition='{pending}']").text == 'SetProperty(Bobbi.PendingGrid,$PARAM[grid],Home)'
    assert row.find(f"onclick[@condition='{empty}']").text == '$PARAM[fallback_action]'
    for cid in ('9205', '9207'):
        assert node(cid).findtext('onleft') == '9100'
        assert [(n.get('condition'), n.text) for n in node(cid).findall('onup')] == top_up
    poster_panel = ET.parse(SKIN / 'Includes_Dialogs.xml').find(
        "include[@name='PersonalPosterPanel']/definition/control")
    assert poster_panel.findtext('onleft') == '9100'
    assert [(n.get('condition'), n.text) for n in poster_panel.findall('onup')] == top_up
    assert root.find(".//include[@content='TopBar']/param[@name='down']").get('value') == '9100'


def test_personal_sidebar_dpad_crosses_the_cloud_heading_in_both_directions():
    rail = ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml').find(".//control[@id='9100']")
    # Kodi's grouplist wires each child to its immediate neighbour, including
    # decorations. A neighbour with ID 0 ends navigation before the next row.
    items = []
    for child in rail:
        if child.tag == 'include' and child.get('content') == 'PersonalNavRow':
            items.append((int(child.find("param[@name='id']").get('value')), True))
        elif child.tag == 'control':
            items.append((int(child.get('id', '0')), False))
    ids = [cid for cid, _ in items]
    assert 0 not in ids and len(set(ids)) == len(ids)
    def next_focus(cid, step):
        for n in range(ids.index(cid) + step, len(ids) if step > 0 else -1, step):
            if items[n][1]:
                return ids[n]
    for before, after in ((9115, 9116), (9116, 9117)):
        assert next_focus(before, 1) == after and next_focus(after, -1) == before


def test_native_dialog_buttons_do_not_override_white_focus_with_white_text():
    cases = {'custom_1126_Confirm.xml': {'10','11'}, 'DialogSubtitles.xml': {'160'},
        'DialogVideoManager.xml': {'21','22','23','27','24','28','26','25'},
        'custom_SideMenuHelp.xml': {'100'},
        'Includes_Compatibility.xml': {'10825','10826','5','7'},
        'Includes_Controllers.xml': {'18','19','7'}}
    for name, ids in cases.items():
        for node in ET.parse(SKIN / name).iter('control'):
            if (node.get('type') == 'button' and node.get('id') in ids
                    and node.find('texturefocus') is None):
                assert node.findtext('focusedcolor') != 'white', (name, node.get('id'))
    for name, cid in [('EventLog.xml','4'), ('DialogPVRGroupManager.xml','34'),
                      ('Includes_PVR.xml','4')]:
        nodes = [n for n in ET.parse(SKIN/name).iter('control')
                 if n.get('id') == cid and n.get('type') == 'togglebutton']
        assert nodes
        for node in nodes:
            assert node.findtext('texturefocus') == 'bobbi/row-focus.png'
            assert node.findtext('alttexturefocus') == 'bobbi/row-focus.png'


def test_compatibility_does_not_keep_shadow_control_defaults():
    assert not ET.parse(SKIN / 'Includes_Compatibility.xml').findall('default')


def test_pvr_menu_is_reachable_with_or_without_motion():
    root = ET.parse(SKIN / 'Includes_Compatibility.xml')
    menu = ET.parse(SKIN / 'Includes_PVR.xml').find("include[@name='PVRSideBlade']/control")
    blade = root.find(f"include[@name='{menu.findtext('include')}']")
    offset = -int(menu.findtext('left'))
    slides = [a for a in blade.findall("animation[@effect='slide']")
              if a.text == 'Conditional' and a.get('end') == f'{offset},0']
    assert len(slides) == 2
    moving, instant = sorted(slides, key=lambda a: -int(a.get('time')))
    assert int(moving.get('time')) > 0 and instant.get('time') == '0'
    setting = 'Skin.HasSetting(BobbiReduceMotion)'
    assert 'ControlGroup(9000).HasFocus' in moving.get('condition')
    assert '!' + setting in moving.get('condition')
    assert instant.get('condition') == moving.get('condition').replace('!' + setting, setting)


def test_pvr_rows_fit_their_slot_and_keep_legible_ink_when_focus_leaves_the_list():
    root = ET.parse(SKIN / 'Includes_PVR.xml')
    active = 'Control.HasFocus(50)'
    for screen in ('Channels', 'Recordings', 'Search', 'Timers'):
        listing = ET.parse(SKIN / f'MyPVR{screen}.xml').find(".//control[@type='list'][@id='50']")
        row = listing.find('focusedlayout')
        face = row.find('include[@content]')
        dims = {p.get('name'): p.get('value') for p in face.findall('param')}
        assert dims == {'width': listing.findtext('width'), 'height': listing.find('itemlayout').get('height')}
        layers = root.findall(f"include[@name='{face.get('content')}']/definition/control")
        bright = [c for c in layers if c.find('texture').get('colordiffuse') == 'focus']
        assert len(bright) == 1 and bright[0].findtext('visible') == active
        for label in row.findall(".//control[@type='label']"):
            assert int(label.findtext('left')) + int(label.findtext('width')) <= int(dims['width'])
            for tag in ('textcolor', 'selectedcolor'):
                name = label.findtext(tag).removeprefix('$VAR[').removesuffix(']')
                ink = root.find(f"variable[@name='{name}']")
                assert ink.findtext(f"value[@condition='{active}']") in ('on_focus', 'B31D1D1F')
                assert ink.findall('value')[-1].text in ('text', 'text2', 'selected')
