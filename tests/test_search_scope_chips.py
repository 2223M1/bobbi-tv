"""The search window distinguishes online lookup from user-chosen sources."""
from pathlib import Path
import re
from xml.etree import ElementTree as ET

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema'
WINDOW = SKIN / '1080p/Custom_1196_BobbiSearch.xml'


def test_empty_results_offer_the_right_recovery_without_a_new_history_entry():
    nav = ET.parse(SKIN / '1080p/MyVideoNav.xml')
    button = nav.find(".//control[@id='9080']")
    actions = {entry.get('condition'): entry.text for entry in button.findall('onclick')}
    views = ET.parse(SKIN / '1080p/Includes_Views.xml')
    for state, action in (
        ('unavailable', 'Container.Refresh'),
        ('online', 'section=multi&again=edit)'),
        ('error', 'section=personal&again=retry)'),
        ('empty', 'section=personal&again=edit)'),
        ('unindexed', 'Container.Update("plugin://plugin.video.bobbi/?action=personal_catalog&mode=index_sources")'),
    ):
        condition = f'String.IsEqual(Container.Property(Bobbi.Search.State),{state})'
        assert actions[condition].endswith(action)
        for slot in ('Title', 'Hint', 'Button'):
            var = views.find(f"variable[@name='ResultsEmpty{slot}']")
            assert any(value.get('condition') == condition for value in var)
    assert actions['String.IsEmpty(Container.Property(Bobbi.Search.State))'] == 'SetFocus(9701)'


def test_search_chips_request_only_the_chosen_scope():
    page = ET.parse(WINDOW)
    field = page.find(".//control[@id='9101']")
    chips = page.findall(".//control[@id='9200']/content/item")
    scopes = ['multi', 'anime_tv', 'tv', 'movie', 'anime_movie', 'personal', 'other']
    assert len(chips) == len(scopes)
    for control, scope in zip([field, *chips], ['multi', *scopes]):
        assert [node.text for node in control.findall('onclick')] == [
            f'RunPlugin("plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section={scope}")']
    assert [node.text for node in page.findall('onload')] == ['SetProperty(BobbiSection,search,Home)']


def test_all_seven_chips_fit_one_row_and_keep_remote_navigation():
    page = ET.parse(WINDOW)
    panel = page.find(".//control[@id='9200']")
    assert page.findtext('defaultcontrol') == '9101'
    assert page.findtext(".//control[@id='9101']/ondown") == '9200'
    assert panel.findtext('onup') == '9101'
    assert panel.findtext('ondown') == '9300'
    assert page.findtext(".//control[@id='9300']/onup") == '9200'
    assert panel.findtext('orientation') == 'horizontal'
    count = len(panel.findall('content/item'))
    for name in ('itemlayout', 'focusedlayout'):
        cell = panel.find(name)
        assert int(cell.get('width')) * count <= int(panel.findtext('width'))
        assert int(cell.get('height')) == int(panel.findtext('height'))
        for label in cell.findall('.//control[@type="label"]'):
            assert (label.findtext('width'), label.findtext('height')) == ('220', '64')


def test_scope_labels_and_online_hint_match_both_skin_languages():
    page = ET.parse(WINDOW)
    chips = page.findall(".//control[@id='9200']/content/item")
    labels = [item.findtext('label') for item in
              (page.find(".//control[@id='9101']"), chips[0], chips[-2], chips[-1])]
    for locale, expected in {
        'en_gb': ['Enter a title to search online for movies, TV shows and anime',
                  'Search Online', 'My Library', 'Other Sources'],
        'zh_cn': ['输入片名，在线搜索电影、剧集与动漫', '在线搜片', '我的片库', '其他来源'],
    }.items():
        po = (SKIN / f'language/resource.language.{locale}/strings.po').read_text(encoding='utf-8')
        for label, text in zip(labels, expected):
            code = re.fullmatch(r'\$LOCALIZE\[(31\d{3})\]', label).group(1)
            (source, translation), = re.findall(
                rf'msgctxt "#{code}"\nmsgid "([^"]+)"\nmsgstr "([^"]*)"', po)
            assert (translation or source) == text


def test_search_window_is_reachable_from_all_navigation_slots_and_control_center():
    from bobbi_platform.home_rails_meta import HOME_SPACE_SPECS

    page = ET.parse(WINDOW)
    assert page.getroot().get('id') == '1196'
    assert page.findtext('menucontrol') == '9701'
    assert page.find(".//include[@content='TopBar']/param[@name='down']").get('value') == '9101'
    assert not page.findall('.//onback')
    assert len(page.findall('.//content[@target]')) == 1
    assert page.find(".//control[@id='9300']/content").get('target') == 'videos'

    includes = ET.parse(SKIN / '1080p/Includes.xml')
    for nav in ('SideNav', 'TopNav'):
        menu = includes.find(f"include[@name='{nav}']//control[@id='9701']")
        assert 'HomeSpaceItems' in [node.text for node in menu.findall('include')]

    target = 'ActivateWindow(1196)'
    space, = (s for s in HOME_SPACE_SPECS if s[0] == 'search')
    assert space[-2:] == ('window', target)
    generated = ET.parse(SKIN / '1080p/Includes_HomeNav.generated.xml')
    items = generated.findall("include[@name='HomeSpaceItems']/content/item")
    search = [item for item in items if item.findtext("property[@name='space_key']") == 'search']
    slots = [f'$EXP[BobbiSpaceSlot_{n}_search]' for n in range(1, len(HOME_SPACE_SPECS))]
    assert [item.findtext('visible') for item in search] == slots + ['$EXP[BobbiSpaceFallback_search]']
    for item in search:
        assert item.findtext("property[@name='section']") == 'search'
        assert [n.text for n in item.findall('onclick')] == ['SetProperty(BobbiSection,search,Home)', target]

    center = ET.parse(SKIN / '1080p/DialogButtonMenu.xml')
    button = center.find(".//control[@id='9024']")
    assert [(n.get('condition'), n.text) for n in button.findall('onclick')] == [
        (None, 'Dialog.Close(shutdownmenu)'),
        ('Window.IsVisible(1114)', 'Dialog.Close(1114)'),
        (None, target),
    ]
