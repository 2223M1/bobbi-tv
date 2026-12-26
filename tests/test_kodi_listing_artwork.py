"""Kodi presents these assets in its own browser, even without the cinema skin."""
from pathlib import Path
import struct
from xml.etree import ElementTree as ET


def test_each_visible_addon_supplies_its_own_bounded_operator_icon_and_local_art():
    root = Path(__file__).resolve().parents[1] / 'addons'
    icons = set()
    visible = 0
    for addon in root.glob('*/addon.xml'):
        tree = ET.parse(addon)
        for art in tree.findall("./extension[@point='xbmc.addon.metadata']/assets/*"):
            path = (addon.parent / art.text).resolve()
            assert path.is_relative_to(addon.parent) and path.is_file(), (addon.parent.name, art.text)
        if any(x.get('point') in {'xbmc.python.pluginsource', 'xbmc.python.script', 'xbmc.gui.skin'}
               for x in tree.findall('extension')):
            visible += 1
            name = tree.findtext("./extension[@point='xbmc.addon.metadata']/assets/icon")
            raw = (addon.parent / name).read_bytes()
            assert raw[:8] == b'\x89PNG\r\n\x1a\n' and struct.unpack('>II', raw[16:24]) == (256, 256)
            assert len(raw) < 96 * 1024
            icons.add(raw)
    assert visible >= 7 and len(icons) == 1
