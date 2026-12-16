"""Functional material hierarchy and remote navigation on a stock Kodi host."""
from pathlib import Path
import xml.etree.ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def test_stock_glass_uses_surfaces_without_claiming_native_capture():
    variables = ET.parse(SKIN / 'Variables.xml')
    builtin = variables.find("expression[@name='BobbiGlassBuiltin']")
    assert builtin.text == '$EXP[BobbiGlassEnabled] + !$EXP[BobbiGlassCapture]'
    for name in ('BobbiGlassFloating', 'BobbiGlassControls', 'BobbiGlassSidebar'):
        values = variables.find("variable[@name='%s']" % name)
        assert values[0].get('condition') == '$EXP[BobbiGlassBuiltin]'
        assert 128 <= int(values[0].text[:2], 16) <= 210
        assert values[-1].text == 'FFFFFFFF'  # original texture for live capture or explicit off
    assert variables.find("variable[@name='BobbiSheetScrim']/value").text == '59000000'
    assert variables.find("variable[@name='BobbiMattePanelColor']/value").text.startswith('D5')


def test_static_glass_floats_on_navigation_and_controls_only():
    includes = ET.parse(SKIN / 'Includes.xml')
    home = ET.parse(SKIN / 'Includes_Home.xml')
    assert any(t.text.endswith('/sidebar-classic.png') and t.get('colordiffuse') == '$VAR[BobbiGlassSidebar]'
               for t in includes.iter('texture') if t.text)
    assert includes.find("include[@name='CCIdleFace']//texture").get('colordiffuse') == '$VAR[BobbiGlassControls]'
    for name in ('HeroRoundAction', 'HomePageTrack'):
        assert any(t.get('colordiffuse') == '$VAR[BobbiGlassFloating]' for t in
                   home.find("include[@name='%s']" % name).iter('texture'))
    for name in ('WideArt', 'ATVPoster'):
        art = home.find("include[@name='%s']" % name)
        assert art is not None and 'BobbiGlass' not in ET.tostring(art, encoding='unicode')
    for name in ('HomeRail', 'HomeRailWide'):
        heading = home.find("include[@name='%s']//control[@type='label']" % name)
        assert heading.findtext('include') == 'HomeSidebarInset'
