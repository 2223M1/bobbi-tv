"""Directory-level layout decisions and visual states for Kodi's single persisted view."""
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from bobbi_platform.t4_ui import _episode_mark


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema'
VIEWS = ET.parse(SKIN / '1080p/Includes_Views.xml').getroot()


def test_media_layout_is_stable_across_focus_and_keeps_existing_view():
    nav = ET.parse(SKIN / '1080p/MyVideoNav.xml')
    assert nav.findtext('views') == '50'
    panel = VIEWS.find("include[@name='DirectoryPanel']/control[@id='50']")
    for tag in ('itemlayout', 'focusedlayout'):
        layouts = panel.findall(tag)
        conditions = [l.get('condition') for l in layouts]
        index = conditions.index('$EXP[PreviewDirectory]')
        assert index < conditions.index('$EXP[BobbiInLibrary]')
        assert conditions[-1] is None
        assert 'PreviewServerIndex' in conditions[0]
        grid = layouts[index]
        assert grid.find("include[@content='MediaPreviewTile']") is not None
        assert int(panel.findtext('width')) == 4 * int(grid.get('width'))
        assert int(panel.findtext('height')) // int(grid.get('height')) == 2
    for name in ('PreviewDirectory', 'PreviewLibrary', 'PreviewServerIndex', 'PreviewPeople'):
        condition = VIEWS.findtext(f"expression[@name='{name}']")
        assert 'ListItem.' not in condition and 'Control.HasFocus' not in condition
    library = VIEWS.findtext("expression[@name='PreviewLibrary']")
    for keyword in ('Bobbi.MediaCards', 'action=browse', 'action=emby_page', 'action=catalog_search', 'pick='):
        assert keyword in library
    people = VIEWS.findtext("expression[@name='PreviewPeople']")
    assert 'Container.Content(directors)' in people and 'action=bobbi_relationships' in people


def test_artwork_preserves_portrait_and_masks_both_full_size_layers():
    template = VIEWS.find("include[@name='MediaPreviewTile']")
    art = [n for n in template.iter('texture') if n.text == '$VAR[PreviewArtwork]']
    assert len(art) == 3
    assert all(n.get('diffuse') == 'bobbi/glass/mask-416x234.png' and n.get('background') == 'true' for n in art)
    assert sorted(n.text for n in template.iter('aspectratio')) == ['keep','scale','scale']
    assert all(n.get('scalediffuse') == 'false' for n in template.iter('aspectratio'))
    for texture in template.iter('texture'):
        if texture.text.startswith('bobbi/'):
            assert (SKIN / 'media' / texture.text).is_file()
    assert template.find(".//include[@content='ArtBadges']") is not None
    assert template.find(".//include[@content='Lift']/param[@name='zoom']").text == '105'
    scale = template.find(".//animation[@effect='zoom']")
    assert scale.get('start') == scale.get('end') and scale.get('time') == '0'
    face = template.find('./definition/control')
    width = int(face.findtext('width'))
    rendered = width * float(scale.get('end')) / 100
    assert round(rendered) == 410 and round(int(face.findtext('left')) + (width-rendered)/2) == 16
    assert round(450-rendered) == 40 and 344 - 234 * rendered / width >= 100
    assert all(l.findtext('font') in {'Label28', 'Meta24'} for l in template.findall("./definition/control[@type='label']"))
    assert template.find(".//include[.='MotionLabel']") is not None
    assert any('Bobbi.Library.Location' in n.text for n in VIEWS.find("variable[@name='PreviewInfo']") if n.text)


@pytest.mark.parametrize('label,expected',[
    ('第 2 集 · 远山','02'), ('第130话','130'), ('第 7 期','07'), ('E3','03'), ('S04E21: Finale','21'),
    ('EP09','09'), ('Episode 11','11'), ('001','001'), ('2026 特别篇',''), ('1080p',''), ('4K HDR',''),
    ('特别篇',''), ('花絮 02',''), ('',''),
])
def test_number_on_missing_art_comes_from_the_provider_label(label,expected):
    assert _episode_mark(label) == expected
