"""Functional material hierarchy and remote navigation on a stock Kodi host."""
from pathlib import Path
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def test_missing_renderer_uses_the_same_textures_as_glass_off():
    # The automatic preference must never recolor a failed or unavailable surface.
    textures = {
        'Includes.xml': ['sidebar-classic.png', 'back-pill-164x60.png', 'back-pill-180x60.png', 'glass-pill-56.png'],
        'Includes_Home.xml': ['hero-circle-66.png', 'dots-pill-bg.png'],
        'DialogVideoInfo.xml': ['glass-pill-66.png'],
    }
    for filename, assets in textures.items():
        tree = ET.parse(SKIN / filename)
        for asset in assets:
            faces = [n for n in tree.iter() if n.text == 'bobbi/glass/' + asset]
            assert faces and all('colordiffuse' not in face.attrib for face in faces), asset

    includes = ET.parse(SKIN / 'Includes.xml')
    assert includes.find("include[@name='CCIdleFace']//texture").attrib == {}
    osd = ET.parse(SKIN / 'Includes_OSD.xml')
    assert osd.find(".//texture[.='bobbi/glass/capsule-66.png']").get('colordiffuse') == '1CFFFFFF'


def test_original_colors_and_content_are_preserved():
    variables = ET.parse(SKIN / 'Variables.xml')
    assert variables.find("expression[@name='BobbiGlassBuiltin']") is None
    for name in ('ControlSurface', 'SearchFieldSurface', 'SearchFilterSurface'):
        surface = variables.find(f"variable[@name='Bobbi{name}']")
        assert surface[0].text == 'classic_control'
        assert surface[0].get('condition') == '!String.IsEqual(Window(Home).Property(Bobbi.Glass.DrawMode),live)'
    home = ET.parse(SKIN / 'Includes_Home.xml')
    for name in ('WideArt', 'ATVPoster'):
        art = home.find("include[@name='%s']" % name)
        assert art is not None and 'BobbiGlass' not in ET.tostring(art, encoding='unicode')
    for name in ('HomeRail', 'HomeRailWide'):
        heading = home.find("include[@name='%s']//control[@type='label']" % name)
        assert heading.findtext('include') == 'HomeSidebarInset'


def test_first_run_actions_stay_visible_with_sidebar_and_optional_reset():
    home = ET.parse(SKIN / 'Home.xml')
    group = next(g for g in home.iter('control') if g.find("control[@id='9870']") is not None)
    for node in group.findall('control'):
        assert int(node.findtext('left')) > 375
    for hidden in [False, True]:
        visible = []
        for ident in ('9870', '9871', '9872'):
            if ident == '9871' and not hidden:
                continue
            node = group.find("control[@id='%s']" % ident)
            pos = int(node.findtext('left'))
            for anim in node.findall('animation'):
                if anim.get('condition') == ('' if hidden else '!') + '$EXP[BobbiHomeAnyRailHidden]':
                    pos += int(anim.get('end').split(',')[0])
            visible.append((pos, pos + int(node.findtext('width'))))
        assert visible[0][0] > 375 and visible[-1][1] + visible[0][0] == 1920
        assert all(b[0] - a[1] >= 16 for a, b in zip(visible, visible[1:]))


def test_sidebar_add_source_is_not_hidden_by_history_or_sign_in_cards():
    nav = ET.parse(SKIN / 'Includes.xml').find("include[@name='SideNav']")
    button = nav.find(".//control[@id='9732']")
    group = next(g for g in nav.iter('control') if button in g)
    assert group.findtext('visible') == '$PARAM[home_nav] + Integer.IsLess(Container(9701).NumItems,9)'
    assert button.findtext('onclick') == 'RunScript(script.bobbi.setup,add_source)'
    assert button.findtext('onup') == '9701' and button.findtext('ondown') == '9730'
    assert 238 + 8 * 78 <= int(group.findtext('top')) <= 940 - int(group.findtext('height'))
    for ident, direction, other in [('9701', 'ondown', '9730'), ('9730', 'onup', '9701')]:
        items = nav.find(".//control[@id='%s']" % ident).findall(direction)
        assert [(x.get('condition'), x.text) for x in items] == [
            ('!Control.IsVisible(9732)', other), ('Control.IsVisible(9732)', '9732')]
