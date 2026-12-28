"""Kodi 21 home navigation contracts inspired by native available-widget routing."""
from functools import lru_cache
from itertools import product
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
RAILS = (9810, 9830, 9840, 9850, 9860)
EXPANDED_RAILS = (9810, 9825, 9830, 9840, 9850, 9860, 9820, 9816, 9817)


@lru_cache(maxsize=None)
def document(name):
    return ET.parse(SKIN / name).getroot()


@lru_cache(maxsize=None)
def _expressions():
    return {
        node.get('name'): node.text
        for name in ('Includes_HomeRails.generated.xml', 'Includes_HomeHero.generated.xml')
        for node in document(name).findall('expression')
    }


def matches(expression, populated=(), focus=0, remembered=0, updating=(), hidden=(), slots=None, position=0, ranks=None, ready=True):
    """Evaluate only the skin's navigation predicates, not Kodi presentation state."""
    if expression is None:
        return True
    exprs = _expressions()
    slots = slots or {}
    if '.ListItem.' in expression:
        # This matrix supplies one ordinary item per populated row. Reuse
        # the card-aware interpreter for the initial preview conditions.
        from test_home_slot_rails_and_capsules import _eval_kodi_bool
        return _eval_kodi_bool(expression, exprs, dict(
            rank={k: str(v) for k, v in ranks.items()}, bools=dict.fromkeys(hidden, True),
            remembered=remembered, strings=slots, counts=dict.fromkeys(populated, 1),
            updating=dict.fromkeys(updating, True)))
    expression = expression.replace("String.IsEqual(Window(Home).Property(Bobbi.Home.Ready),true)", str(ready))
    while '$EXP[' in expression:
        expression = re.sub(
            r'\$EXP\[([^]]+)\]',
            lambda m: '[' + exprs[m[1]] + ']',
            expression)
    expression = re.sub(r'Skin\.HasSetting\((\w+)\)',
                        lambda m: str(m[1] in hidden), expression)
    expression = re.sub(r'String\.IsEqual\(Skin\.String\((\w+)\),([\w_]+)\)',
                        lambda m: str(slots.get(m[1], '') == m[2]), expression)
    expression = re.sub(r'String\.IsEmpty\(Skin\.String\((\w+)\)\)',
                        lambda m: str(not bool(slots.get(m[1], ''))), expression)
    expression = re.sub(r'Integer.IsGreater\(Container\((\d+)\).NumItems,0\)',
                        lambda m: str(int(m[1]) in populated), expression)
    expression = re.sub(r'Container\((\d+)\).IsUpdating',
                        lambda m: str(int(m[1]) in updating), expression)
    expression = re.sub(r'Control.HasFocus\((\d+)\)',
                        lambda m: str(int(m[1]) == focus), expression)
    expression = re.sub(r'String.IsEqual\(Window\(Home\).Property\(BobbiRail\),(\d+)\)',
                        lambda m: str(int(m[1]) == remembered), expression)
    expression = re.sub(r'Integer\.Is(Greater|Less)\(Control\.GetLabel\(9796\),(\d+)\)',
                        lambda m: str(position > int(m[2]) if m[1] == 'Greater' else position < int(m[2])), expression)
    expression = re.sub(r'Integer.IsEqual\(Control.GetLabel\((99\d+)\),(\d+)\)',
                        lambda m: str(ranks[m[1]] == int(m[2])), expression)
    # Every predicate above reduces to a boolean; reject unsupported syntax.
    assert re.fullmatch(r'(?:True|False|[\s+|!\[\]])+', expression), expression
    expression = expression.replace('+', ' and ').replace('|', ' or ')
    expression = expression.replace('!', ' not ').replace('[', '(').replace(']', ')')
    return eval(expression.strip(), {'__builtins__': {}}, {})


@lru_cache(maxsize=None)
def rail_ranks(populated, hidden):
    root = document('Includes_HomeRails.generated.xml')
    ranks = {}
    for rail in EXPANDED_RAILS:
        node = root.find(f"variable[@name='BobbiRailRank_{rail}']")
        ranks[str(rail + 100)] = int(next(x.text for x in node if matches(
            x.get('condition'), populated=populated, hidden=hidden)))
    return ranks


def destination(name, **state):
    state.setdefault('hidden', ('BobbiPinned1', 'BobbiPinned2'))
    state['ranks'] = rail_ranks(tuple(state.get('populated', ())), state['hidden'])
    if name in ('HomeRailUp', 'HomeRailDown'):
        state['position'] = destination('HomeFocusedPosition', **state)
    variable = document('Includes_HomeRails.generated.xml').find(f"variable[@name='{name}']")
    result = next(value.text for value in variable if matches(value.get('condition'), **state))
    label = re.fullmatch(r'\$INFO\[Control.GetLabel\((99\d+)\)\]', result)
    return state['ranks'][label[1]] if label else int(result)


@pytest.mark.parametrize('available', tuple(product((False, True), repeat=len(RAILS))))
def test_rail_navigation_skips_every_combination_of_empty_and_loading_rows(available):
    populated = tuple(rail for rail, ready in zip(RAILS, available) if ready)
    empty = set(RAILS) - set(populated)
    for focus in populated:
        index = RAILS.index(focus)
        previous = [rail for rail in populated if RAILS.index(rail) < index]
        following = [rail for rail in populated if RAILS.index(rail) > index]
        # Updating rows with existing items stay usable; rows with no items don't.
        for updating in ((), empty, RAILS):
            state = dict(populated=populated, focus=focus, updating=updating)
            assert destination('HomeRailUp', **state) == (previous[-1] if previous else 9681)
            assert destination('HomeRailDown', **state) == (following[0] if following else focus)


@pytest.mark.parametrize('available', tuple(product((False, True), repeat=len(RAILS))))
def test_topbar_restores_last_available_row_and_has_loading_empty_fallbacks(available):
    populated = tuple(rail for rail, ready in zip(RAILS, available) if ready)
    for remembered in (0, *RAILS):
        for updating in ((), RAILS):
            expected = (remembered if remembered in populated else populated[0]
                        if populated else 9701 if updating else 9870)
            assert destination('HomeContentFocus', populated=populated,
                               remembered=remembered, updating=updating) == expected


def test_dynamic_navigation_uses_explicit_builtins_and_preserves_item_offsets():
    root = document('Includes_Home.xml')
    for include in ('HomeRail', 'HomeRailWide'):
        control = root.find(f"include[@name='{include}']/.//control[@type='list']")
        assert control.findtext('onup') == 'SetFocus($VAR[HomeRailUp])'
        assert control.findtext('ondown') == 'SetFocus($VAR[HomeRailDown])'
        assert control.findtext('enable') == 'Integer.IsGreater(Container($PARAM[id]).NumItems,0)'
        assert control.findtext('preloaditems') == '$PARAM[preloaditems]'
        assert control.find('content').get('limit') == '$PARAM[limit]'
        template = root.find(f"include[@name='{include}']")
        assert template.findtext("param[@name='preloaditems']") == '2'
        assert template.findtext("param[@name='limit']") == '20'
    nav = document('Home.xml').find(".//include[@content='TopBar']/param[@name='down']")
    assert nav.get('value') == 'SetFocus($VAR[HomeContentFocus])'


def test_home_empty_state_is_not_loading_and_offers_a_real_destination():
    root = document('Home.xml')
    state = next(group for group in root.iter('control')
                 if group.find("control[@id='9870']") is not None)
    visible = state.findtext('visible')
    assert matches(visible)
    assert not matches(visible, ready=False)
    assert not matches(visible, updating=(9810,))
    assert not matches(visible, populated=(9840,))
    button = state.find("control[@id='9870']")
    assert button.findtext('onclick') == 'RunScript(script.bobbi.setup,add_source)'
    assert state.findtext("control[@id='9872']/onclick") == 'ActivateWindow(1197)'
    assert button.findtext('onup') == '9701'
    assert button.findtext('onback') == 'SetFocus(9701)'


def test_wide_resume_rail_explains_initial_loading_without_hiding_cached_items():
    root = document('Includes_Home.xml').find("include[@name='HomeRailWide']")
    label = next(node for node in root.iter('control')
                 if node.findtext('label') == '$LOCALIZE[31575]')
    assert label.findtext('visible') == (
        '$PARAM[vis] + Container($PARAM[id]).IsUpdating + Integer.IsEqual(Container($PARAM[id]).NumItems,0)')


@pytest.mark.parametrize('name', ['HomeRail', 'HomeRailWide'])
def test_account_filtered_rail_keeps_provider_alive_during_first_visibility_tick(name):
    root = document('Includes_Home.xml').find(f"include[@name='{name}']/definition/control")
    # Kodi DirectoryProvider DONE first Fetch can be empty: node.visible is
    # evaluated on its next Update. A hidden parent never processes children,
    # so hiding the owner on NumItems==0 permanently prevents that next tick.
    assert root.findtext('visible', 'true') == 'true'
    title = next(node for node in root.findall('control')
                 if node.findtext('label') == '$PARAM[title]')
    assert title.findtext('visible') == (
        '$PARAM[vis] + [Integer.IsGreater(Container($PARAM[id]).NumItems,0) | Container($PARAM[id]).IsUpdating]')
    control = root.find("control[@type='list']")
    assert control.findtext('enable') == 'Integer.IsGreater(Container($PARAM[id]).NumItems,0)'


def test_home_rails_share_one_viewport_without_empty_group_scroll_slots():
    root = document('Home.xml')
    viewport = root.find(".//control[@id='9000']")
    assert viewport.get('type') == 'group'
    assert viewport.findtext('top') == '580'
    assert viewport.findtext('height') == '420'
    assert viewport.find('visible') is None  # Directory providers must still tick.
    selector = root.find(".//control[@id='9791']")
    assert selector is not None and selector.findtext('label') == '$VAR[HomeContentFocus]'
    for name in ('HomeRail', 'HomeRailWide'):
        rail = document('Includes_Home.xml').find(f"include[@name='{name}']/definition/control")
        hidden = rail.find('animation')
        assert hidden is not None and hidden.text == 'Conditional'
        assert hidden.attrib == dict(effect='slide', start='0,0', end='0,2160', time='0',
            condition='!String.IsEqual(Control.GetLabel(9791),$PARAM[id])')
    loading = root.find(".//control[label='$LOCALIZE[31560]']")
    assert loading.findtext('visible') == '$EXP[BobbiHomeUpdating] + !$EXP[BobbiHomeHasItems]'


def test_cold_home_has_a_visible_default_before_async_rails_arrive():
    node = document('Home.xml').find('defaultcontrol')
    assert node.text == '9701'  # Always-present Home spaces list (with fixed Home first), not an empty group.
    assert node.get('always') == 'false'  # Returning retains the existing card.


def test_personal_preview_is_data_only_not_an_offscreen_remote_focus_target():
    root = document('Custom_1197_BobbiPersonal.xml')
    preview = root.find(".//control[@id='9130']")
    assert preview.findtext('enable') == 'false'
    assert preview.find('hitrect').attrib == {'x': '0', 'y': '0', 'w': '0', 'h': '0'}
    assert preview.find('content').get('limit') == '1'
    assert 'resume_preview=true' in preview.findtext('content')
    rail = root.find(".//control[@id='9100']")
    assert rail.findtext('ondown') == 'noop'
    assert rail.findtext('enable') != 'false'


@pytest.mark.parametrize('name', ('StagePlot', 'StageTitlePrimary'))
def test_stage_falls_back_when_the_remembered_row_becomes_empty(name):
    variable = document('Includes_HomeRails.generated.xml').find(f"variable[@name='{name}']")
    assert variable is not None
    # Active stage fields delegate fallback to HomeContentFocus via label 9791
    # (one direct branch per possible rail).
    assert len(variable) == len(EXPANDED_RAILS)
    for rail, value in zip(EXPANDED_RAILS, variable):
        assert value.get('condition') == f'String.IsEqual(Control.GetLabel(9791),{rail})'
        assert str(rail) in (value.text or '')
    # Unused legacy Stage* and per-rail secondary title variables are pruned.
    rails_doc = document('Includes_HomeRails.generated.xml')
    for dead in ('StageArt', 'StageMeta', 'StageProgress', 'StageTitleSecondary',
                 'StageSeasonLabel', 'StageEpisodeLabel', 'StageEpisodeTitle',
                 'TitleSecondary_9810', 'SeasonLabel_9810', 'EpisodeLabel_9810',
                 'EpisodeTitle_9810', 'EpisodeTitleSep_9810'):
        assert rails_doc.find(f"variable[@name='{dead}']") is None


def test_home_does_not_add_refresh_polling_new_addons_or_duplicate_content_requests():
    root = document('Home.xml')
    assert root.findtext(".//control[@id='9000']/include") == 'HomeRails'
    rails = [node for node in document('Includes_HomeRails.generated.xml').iter('include')
             if node.get('content') in {'HomeRail', 'HomeRailWide'}]
    assert len(rails) == 9
    assert [node.find("param[@name='id']").get('value') for node in rails] == [
        '9810', '9825', '9830', '9840', '9850', '9860', '9820', '9816', '9817']
    assert root.find('defaultcontrol').get('always') == 'false'
    assert not any('Refresh' in (node.text or '') or 'AlarmClock' in (node.text or '')
                   for node in root.iter())


@pytest.mark.parametrize('available', tuple(product((False, True), repeat=len(EXPANDED_RAILS))))
def test_six_rail_navigation_also_covers_personal_library_and_real_recovery_cards(available):
    populated = tuple(rail for rail, ready in zip(EXPANDED_RAILS, available) if ready)
    for focus in populated:
        index = populated.index(focus)
        assert destination('HomeRailUp', populated=populated, focus=focus) == (populated[index-1] if index else 9681)
        assert destination('HomeRailDown', populated=populated, focus=focus) == (populated[index+1] if index+1<len(populated) else focus)
    expected = populated[0] if populated else 9870
    assert destination('HomeContentFocus', populated=populated) == expected


@pytest.mark.parametrize('name', ['HomeRail', 'HomeRailWide'])
def test_home_item_controls_follow_rail_visibility_or_home_control_center(name):
    root = document('Includes_Home.xml').find(f"include[@name='{name}']/definition/control")
    provider = root.find("control[@type='list']")
    assert root.find('visible') is None
    assert provider.find('visible') is None
    # In the modal's item layout Kodi no longer resolves Home's control
    # labels. The owning Home group still places inactive rails offscreen.
    offset = root.find("animation[@end='0,2160']")
    assert offset.get('condition') == '!String.IsEqual(Control.GetLabel(9791),$PARAM[id])'
    expected = '$PARAM[vis] | $EXP[HomeBehindModal]'
    for layout in ('itemlayout', 'focusedlayout'):
        assert provider.find(f'{layout}/control').findtext('visible') == expected


def test_home_control_center_keeps_only_home_behind_the_panel():
    includes = document('Includes.xml')
    assert includes.findtext("expression[@name='HomeBehindModal']") == (
        'Window.IsVisible(home) + System.HasVisibleModalDialog')
    row = includes.find("include[@name='SideNavSpaceRow']/definition/control")
    assert row.findtext('visible') == 'ControlGroup(9700).HasFocus() | $EXP[HomeBehindModal]'
    # Painting rows in the backdrop must not send any command on open.
    assert not row.findall('.//onload')
