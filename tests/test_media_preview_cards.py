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
        assert conditions[0] == '$EXP[LibraryShelfWall]'
        assert 'PreviewServerIndex' in conditions[1]
        assert conditions[2:4] == ['$EXP[PreviewServerIndex]', '$EXP[PreviewShow]'] and index == 4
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


def test_programme_page_returns_to_the_selected_episode_and_search_stays_scoped():
    panel = VIEWS.find("include[@name='DirectoryPanel']/control[@id='50']")
    directions = {n.get('condition'): n.text for n in panel.findall('onup')}
    assert directions['$EXP[PreviewSearch]'] == '9241'
    assert directions['$EXP[PreviewShowPlay]'] == '9242'
    query = VIEWS.find(".//control[@id='9241']")
    play = VIEWS.find(".//control[@id='9242']")
    for button in (query, play):
        assert button.findtext('onback') == button.findtext('ondown') == '50'
        assert button.find('texturefocus').get('border') == '38,0,38,0'
    assert 'Bobbi.SearchTerm' in query.findtext('label')
    for key in ('action=t4_search&edit=1', 'Bobbi.SearchSource', 'Bobbi.SearchRev', 'Bobbi.SearchSite'):
        assert key in query.findtext('onclick')
    assert 'Container(50).ListItem.Label' in play.findtext('label')
    assert play.findall('onclick') and [n.text for n in play.findall('onclick')] == ['SetFocus(50)', 'Action(Select)']
    assert 'IsPlayable' in VIEWS.findtext("expression[@name='PreviewShowPlay']")
    faces = [n for n in VIEWS.findall(".//control[@type='image']") if 'Control.HasFocus(9241)' in n.findtext('visible', '') and n.findtext('width') == '1080']
    assert len(faces) == 2
    classic, glass = faces
    assert '!$EXP[BobbiGlassCapture]' in classic.findtext('visible')
    assert classic.find('texture').get('colordiffuse') == 'classic_control'
    assert glass.findtext('visible').endswith(' + $EXP[BobbiGlassCapture]')
    assert glass.find('texture').get('diffuse') == 'bobbi/glass/lg-nav-pill.png'


def test_library_and_programme_transforms_reset_when_leaving_the_page():
    panel = VIEWS.find("include[@name='DirectoryPanel']/control[@id='50']")
    transforms = [(n.get('condition'), n.get('start'), n.get('end')) for n in panel.findall('animation')
                  if n.text == 'Conditional']
    source_grid = '$EXP[LibraryShelf] + !$EXP[LibraryShelfWall]'
    assert transforms == [('$EXP[PreviewShow]', '0,0', '0,290'),
                          (source_grid, '100', '80'), (source_grid, '0,0', '0,-102'),
                          ('$EXP[LibraryShelfWall]', '100,100', '80,110'),
                          ('$EXP[LibraryShelfWall]', '0,0', '0,-205')]
    assert all(n.get('time') == '0' and n.get('reversible') == 'false' for n in panel.findall('animation'))
    for kind in ('itemlayout', 'focusedlayout'):
        assert int(panel.findtext('width')) == 6 * int(panel.find(kind).get('width'))
        assert int(panel.findtext('height')) // int(panel.find(kind).get('height')) == 2
        assert int(panel.find(kind).get('height')) == 365
    links = VIEWS.find(".//control[@id='9250']")
    assert 'action=emby_' in VIEWS.findtext("expression[@name='ShelfServer']")
    assert 'LibraryShelfWall' not in VIEWS.findtext("expression[@name='ShelfServer']")
    assert '$LOCALIZE[31530]' in VIEWS.findtext("variable[@name='DirKicker']/value[@condition='$EXP[ShelfServer]']")
    # The ordinary wall shares its Back glyph, poster mask and title with the shelf.
    tile = VIEWS.find("include[@name='WallTile']")
    assert tile.find(".//include[@content='PosterArt']") is not None
    assert list(tile.iter('label')) == []
    assert VIEWS.find("include[@name='ShelfPoster']") is None
    for tag in ('itemlayout', 'focusedlayout'):
        layout = panel.find(tag)
        face = layout.find(".//include[@content='WallTile']")
        sx, sy = (float(s) / 100 for s in face.findtext("param[@name='scale']").split(','))
        assert round(224 * sx * .8) == 200 and round(336 * sy * 1.1) == 300
        assert abs(sx * .8 - sy * 1.1) < .00001
        assert int(layout.get('height')) * 1.1 - 336 * sy * 1.1 >= 100
        assert int(layout.get('width')) * .8 - 224 * sx * .8 >= 40
        assert face.findtext("param[@name='caption']") == 'Label28'
    assert links.findtext('left') == '80' and links.findtext('top') == '160'
    glyphs = VIEWS.findall(".//include[@content='ShelfGlyph']")
    assert len(glyphs) == 4
    assert VIEWS.find("include[@name='ShelfLink']/definition/control").get('type') == 'button'
    for i, glyph in enumerate(glyphs):
        assert glyph.findtext("param[@name='id']") == str(9251+i)
        assert glyph.findtext("param[@name='y']") == str(160 + i*75 + 22)
        assert (SKIN / 'media/bobbi/glass/icons' / (glyph.findtext("param[@name='icon']") + '.png')).is_file()
    assert VIEWS.find(".//texture[@colordiffuse='FF1A1A1A']").text == 'bobbi/white.png'
    assert links.findtext('onright') == links.findtext('onback') == '50'
    assert {n.text for n in links.findall(".//param[@name='id']")} == {'9251', '9252', '9253', '9254'}
    assert {n.text for n in panel.findall('onleft') if '$EXP[LibraryShelf] +' in n.get('condition', '') and not n.get('condition').startswith('!')} == {'9251', '9252'}
    home = ET.parse(SKIN / '1080p/Includes_Home.xml')
    for name in ('LibraryTileIcon', 'LibraryTileTitle', 'LibraryTileHint'):
        assert home.find(f"variable[@name='{name}']/value[@condition='ListItem.IsParentFolder']") is not None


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
    assert scale.get('end') == '$PARAM[scale]' and face.findtext('left') == '$PARAM[x]'
    rendered = width * float(template.findtext("param[@name='scale']")) / 100
    assert round(rendered) == 410 and round(int(template.findtext("param[@name='x']")) + (width-rendered)/2) == 16
    assert 450-rendered >= 40 and 344 - 234 * rendered / width >= 100
    assert template.findtext("param[@name='title_font']") == 'Label28'
    assert template.findtext("param[@name='info_font']") == 'Meta24'
    assert {l.findtext('font') for l in template.findall("./definition/control[@type='label']")} == {
        '$PARAM[title_font]', '$PARAM[info_font]'}
    assert template.find(".//include[.='MotionLabel']") is not None
    assert any('Bobbi.Library.Location' in n.text for n in VIEWS.find("variable[@name='PreviewInfo']") if n.text)


@pytest.mark.parametrize('label,expected',[
    ('第 2 集 · 远山','02'), ('第130话','130'), ('第 7 期','07'), ('E3','03'), ('S04E21: Finale','21'),
    ('EP09','09'), ('Episode 11','11'), ('001','001'), ('2026 特别篇',''), ('1080p',''), ('4K HDR',''),
    ('特别篇',''), ('花絮 02',''), ('',''),
])
def test_number_on_missing_art_comes_from_the_provider_label(label,expected):
    assert _episode_mark(label) == expected
