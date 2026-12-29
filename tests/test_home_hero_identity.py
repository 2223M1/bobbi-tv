"""All fields displayed together belong to the selected home rail."""
import importlib.util
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('hero_generator', ROOT/'tools/generate_home_rails.py')
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)
FIELDS = ('HeroArt', 'HeroMetaLine', 'HeroBadgeLabel', 'HeroPlayLabel',
          'HeroCaption', 'HeroCaptionHint', 'HeroLogo')


@pytest.mark.parametrize('slots', [True, False])
@pytest.mark.parametrize('name', FIELDS)
def test_every_hero_field_requires_the_current_rail(slots, name):
    document = generator.load_spec(ROOT/generator.SPEC)
    if not slots:
        document['schema'] = 1
        document.pop('slot_preferences')
        document.pop('spaces')
        document['rails'] = [{key: value for key, value in row.items()
                              if key not in ('label_id', 'title_en')}
                             for row in document['rails'] if row['route'] != 'pinned']
    tree = ET.fromstring(generator.render_hero(document))
    variable = tree.find(f"variable[@name='{name}']")
    assert variable is not None
    for value in variable:
        condition = value.get('condition', '')
        selected = re.search(r'String.IsEqual\(Control.GetLabel\(9791\),(\d+)\)', condition)
        assert selected is not None
        rail = selected[1]
        referenced = set(re.findall(r'Container\((\d+)\)', value.text or ''))
        assert referenced <= {rail}
        assert set(re.findall(r'Container\((\d+)\)', condition)) <= {rail}
        assert 'BobbiSlot' not in condition


def test_missing_badge_stays_empty_instead_of_borrowing_another_rails_badge():
    document = generator.load_spec(ROOT/generator.SPEC)
    tree = ET.fromstring(generator.render_hero(document))
    variable = tree.find("variable[@name='HeroBadgeLabel']")
    for value in variable:
        condition = value.get('condition', '')
        assert '.Rating)' in condition or '.PercentPlayed,0)' in condition or '.Property(PercentPlayed),0)' in condition
    # A missing rating or progress has no unconditional fallback.
    assert all(value.get('condition') for value in variable)


def test_home_hero_selector_work_grows_with_rail_count():
    document = generator.load_spec(ROOT/generator.SPEC)
    tree = ET.fromstring(generator.render_hero(document))
    rails = len(document['rails'])
    budgets = {'HeroArt': 11, 'HeroMetaLine': 5, 'HeroBadgeLabel': 5, 'HeroPlayLabel': 4}
    for name, per_rail in budgets.items():
        assert len(tree.find(f"variable[@name='{name}']")) <= rails * per_rail
    # The preview remains independently available after the unused label is gone.
    next_rail = tree.find("variable[@name='HomeNextRail']")
    assert next_rail is not None
    # Include the position selector and charge expanded conditions, not macro names.
    module_spec = importlib.util.spec_from_file_location('hero_checker', ROOT/'tools/appearance_snapshot.py')
    checker = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(checker)
    sizes = checker.home_condition_sizes(ET.fromstring(generator.outputs(ROOT)[0]), tree)
    assert sizes['HomeNextRail'] + sizes['HomeDisplayPosition'] < 42_000
    assert sum(sizes.values()) < 135_000
    home = ET.parse(ROOT/generator.SKIN/'Home.xml')
    assert home.find(".//control[@id='9790']") is None
    assert home.findtext(".//control[@id='9792']/label") == '$VAR[HomeNextRail]'


def test_empty_home_and_failed_history_use_an_action_without_playback_controls():
    doc = generator.load_spec(ROOT/generator.SPEC)
    xml = ET.fromstring(generator.render_hero(doc))
    for name, expected in [('HeroPlayLabel', ('31563', '31978')), ('HeroCaptionHint', ('31996', '31579'))]:
        choices = xml.find(f"variable[@name='{name}']")
        for state, text in zip(('add', 'retry'), expected):
            first = next(v for v in choices if 'Container(9810)' in v.get('condition')
                         and f'Property(Bobbi.Resume.Action),{state})' in v.get('condition'))
            assert first.text == f'$LOCALIZE[{text}]'
            assert not any(v.get('condition').endswith('NumItems,0)') and '9810' in v.get('condition')
                           for v in list(choices)[:list(choices).index(first)])
    home = ET.parse(ROOT/'addons/skin.bobbi.cinema/1080p/Includes_Home.xml')
    group = home.find(".//control[@id='9680']")
    assert group.find(".//control[@id='9681']") is not None
    secondary = group.find("control[visible='!$EXP[BobbiHeroStatus]']")
    assert secondary is not None and secondary.find(".//control[@id='9684']") is not None


def test_selected_profile_art_precedes_the_offline_welcome_plate():
    xml = ET.fromstring(generator.render_hero(generator.load_spec(ROOT / generator.SPEC)))
    values = list(xml.find("variable[@name='HeroArt']"))
    plate, = (v for v in values if v.text == 'bobbi/glass/settings-bg.png')
    assert (ROOT / generator.SKIN.parent / 'media' / plate.text).is_file()
    assert 'String.IsEqual(Container(9810).ListItem.Property(Bobbi.Resume.Action),add)' in plate.get('condition')
    assert any('Container(9810).ListItem.Art(fanart)' in v.text for v in values[:values.index(plate)])
    assert all('Container(9810)' in v.get('condition') for v in values if 'settings-bg' in v.text)


def test_home_backdrop_holds_only_during_repeated_moves_on_the_same_public_rail():
    spec = generator.load_spec(ROOT / generator.SPEC)
    xml = ET.fromstring(generator.render_hero(spec))
    art = xml.find("variable[@name='HomeStageArt']")
    assert art[-1].text == '$VAR[HeroArt]' and not art[-1].get('condition')
    markers = xml.find("include[@name='HomeArtMoves']")
    public = [r['control_id'] for r in spec['rails'] if r['route'] in ('catalog', 'anime_catalog')]
    assert len(art) - 1 == len(markers) == len(public)
    assert len({m.get('id') for m in markers}) == len(public)
    for rail, marker, hold in zip(public, markers, art):
        name = f'HomeArtActive_{rail}'
        active = xml.findtext(f"expression[@name='{name}']")
        assert all(gate in active for gate in (
            f'Control.HasFocus({rail})', generator._current(rail), 'Window.IsActive(home)',
            '!System.HasVisibleModalDialog', '!Player.HasMedia', '!Skin.HasSetting(BobbiReduceMotion)',
            f'!Container({rail}).IsUpdating', f'!String.IsEmpty(Container({rail}).ListItem.Art(fanart))'))
        assert marker.findtext('enable') == f'$EXP[{name}]'
        assert marker.findtext('visible') == (
            f'$EXP[{name}] + [Container({rail}).OnNext | Container({rail}).OnPrevious]')
        fade = marker.find('animation')
        assert fade.text == 'Hidden' and fade.get('delay') == '125' and fade.get('reversible') == 'false'
        ident = marker.get('id')
        assert hold.text == '$INFO[Control.GetLabel(9797)]'
        assert hold.get('condition') == (
            f'$EXP[{name}] + Control.IsEnabled({ident}) + Control.IsVisible({ident}) + '
            '!String.IsEmpty(Control.GetLabel(9797))')

    home = ET.parse(ROOT / generator.SKIN / 'Includes_Home.xml')
    stage = list(home.find("include[@name='HomeStage']/control"))
    image = next(c for c in stage if c.get('id') == '9797')
    moves = next(c for c in stage if c.tag == 'include' and c.text == 'HomeArtMoves')
    assert image.findtext('texture') == '$VAR[HomeStageArt]' and stage.index(image) < stage.index(moves)


def test_store_art_falls_back_to_the_current_item_outside_public_browsing():
    views = ET.parse(ROOT / generator.SKIN / 'Includes_Views.xml')
    active = views.findtext("expression[@name='StoreArtActive']")
    assert all(term in active for term in (
        '$EXP[BobbiShowStorePills]', 'Control.HasFocus(50)', '!Container.IsUpdating',
        '!System.HasVisibleModalDialog', '!Player.HasMedia', '!Skin.HasSetting(BobbiReduceMotion)',
        '!ListItem.IsParentFolder', '!String.IsEmpty(ListItem.Art(fanart))'))
    held, fallback = views.find("variable[@name='StoreArt']")
    assert '$EXP[StoreArtActive]' in held.get('condition')
    assert fallback.text == '$VAR[FanartImage]' and not fallback.get('condition')
    marker = views.find("include[@name='DirectoryHeader']//control[@id='9798']")
    assert marker.findtext('enable') == '$EXP[StoreArtActive]'
    assert marker.find('animation').get('delay') == '125'


def test_home_ok_opens_only_a_settled_empty_source_action_or_enters_the_current_row():
    tree = ET.fromstring(generator.render_nav(generator.load_spec(ROOT / generator.SPEC)))
    item = tree.find("include[@name='HomeSpaceItems']/content/item")
    actions = {node.text: node.get('condition') for node in item.findall('onclick')}
    source = actions['RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_add_source)']
    assert source.startswith('Window.IsActive(home) + [')
    assert 'String.IsEqual(Control.GetLabel(9791),9810)' in source
    assert '!Container(9810).IsUpdating' in source and 'Property(Bobbi.Resume.Action),add)' in source
    assert actions['ActivateWindow(Home)'] == '!Window.IsActive(home)'
    assert actions['SetFocus($VAR[HomeContentFocus])'].startswith(source.replace(' + [', ' + ![', 1))
    assert not any('PlayMedia(' in name or 'Action(Select)' in name for name in actions)


def test_app_artwork_uses_the_settings_plate_and_one_new_vector_mark():
    skin = ROOT / generator.SKIN.parent
    plugin = ROOT / 'addons/plugin.video.bobbi'
    settings = skin / 'media/bobbi/glass/settings-bg.png'
    assert (plugin/'resources/settings-bg.png').read_bytes() == settings.read_bytes()
    for addon in (skin, plugin):
        assert (addon / ET.parse(addon/'addon.xml').findtext('.//assets/fanart')).read_bytes() == settings.read_bytes()
    assert not list((ROOT/'addons').glob('*/resources/bobbi-app.png'))
    assert not list((ROOT/'addons').rglob('welcome-coast.jpg'))
