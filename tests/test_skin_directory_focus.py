"""Exercise the shipped skin conditions, including busy → result and retry → result."""
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest

SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
TIMER = ET.parse(SKIN / 'Timers.xml').find("./timer[name='bobbi_first_card']")


def test_library_active_tab_uses_one_pass_kodi_include_expansion():
    # Kodi does not expand a second $PARAM embedded in a default parameter value.
    dialogs = ET.parse(SKIN / 'Includes_Dialogs.xml')
    row = dialogs.find("include[@name='PersonalNavRow']")
    assert '$PARAM[tab]' in row.findtext('definition/control/usealttexture')
    for name in ('PersonalNavRow', 'PersonalPosterPanel'):
        default = dialogs.find(f"include[@name='{name}']/param[@name='active_cond']")
        assert '$PARAM[' not in (default.text or '')
        for node in ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml').findall(f".//include[@content='{name}']"):
            assert default.text or node.find("param[@name='active_cond']") is not None


def test_source_reentry_changes_only_the_explicit_folder_target():
    library = ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml')
    panel = library.find(".//control[@id='9207']")
    marker, emby, first, click = panel.findall('onclick')
    assert marker.text == 'SetProperty(Bobbi.SourceVisit,true,Home)'
    card = '!String.IsEmpty(Container(9207).ListItem.Property(Bobbi.Library.Open))'
    blank = 'String.IsEmpty(Window(Home).Property(Bobbi.CardHandled))'
    assert marker.get('condition') == card
    assert emby.get('condition') == card + ' + String.IsEqual(Container(9207).ListItem.Property(Bobbi.Library.Kind),media_server)'
    assert emby.text == 'SetProperty(Bobbi.EmbyVisit,true,Home)'
    assert first.get('condition') == card + ' + ' + blank
    assert click.get('condition') == card + ' + !' + blank
    assert first.text == 'ActivateWindow(Videos,"$INFO[Container(9207).ListItem.Property(Bobbi.Library.Open)]",return)'
    assert click.text == ('ActivateWindow(Videos,"$INFO[Container(9207).ListItem.Property(Bobbi.Library.Open)]'
                          '&visit=$INFO[Window(Home).Property(Bobbi.CardHandled)]",return)')
    for cid in ('9207', '9205'):
        panel = library.find(f".//control[@id='{cid}']")
        assert panel.findtext('enable') == f'Integer.IsGreater(Container({cid}).NumItems,0)'
        assert 'BobbiPersonalTab' in panel.find('animation').get('condition')


def test_native_video_root_is_only_left_once_after_an_explicit_cancelled_card():
    timer = ET.parse(SKIN / 'Timers.xml').find("./timer[name='bobbi_cancelled_source']")
    conditions = {
        'Window.IsActive(videos)': True, 'Window.Previous(11197)': True,
        'String.IsEqual(Window(Home).Property(Bobbi.SourceVisit),true)': True,
        'System.HasVisibleModalDialog': False, 'Container.IsUpdating': False,
        'Control.HasFocus(50)': True, 'Integer.IsGreater(Container(50).NumItems,0)': True,
        'String.IsEmpty(Container.FolderPath)': True,
        'String.IsEmpty(Container.Property(Bobbi.FirstCard))': True,
    }
    assert enabled(timer.findtext('start'), conditions)
    for key, value in conditions.items():
        assert not enabled(timer.findtext('start'), {**conditions, key: not value})
    clear = 'ClearProperty(Bobbi.SourceVisit,Home)'
    assert [a.text for a in timer.findall('onstart')] == [clear, 'Action(Back)']
    assert clear in [a.text for a in ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml').findall('onload')]
    assert clear in [a.text for a in ET.parse(SKIN / 'MyVideoNav.xml').findall('onunload')]


def test_busy_back_stays_in_dialog_while_emby_cancels_and_does_not_capture_other_windows():
    dialog = ET.parse(SKIN / 'DialogBusy.xml')
    assert dialog.findtext('defaultcontrol') == '6101'
    assert dialog.findtext('onunload') == 'ClearProperty(Bobbi.CancelRead,Home)'
    for current, other in [('6101','6102'), ('6102','6101')]:
        button = dialog.find(f"controls/control[@id='{current}']")
        signal, move = button.findall('onback')
        assert signal.text == 'SetProperty(Bobbi.CancelRead,true,Home)'
        # Only moving to another focusable control consumes ACTION_NAV_BACK.
        assert move.text == other and move.get('condition') == signal.get('condition')
        flags = {'Window.IsActive(videos)': True, 'Player.HasMedia': False,
                 'String.IsEqual(Window(Home).Property(Bobbi.EmbyVisit),true)': False,
                 'String.StartsWith(Container.FolderPath,plugin://plugin.video.bobbi.library/)': False,
                 'String.Contains(Container.FolderPath,action=emby_page)': False}
        expr = signal.get('condition')
        assert not enabled(expr, flags)
        flags['String.IsEqual(Window(Home).Property(Bobbi.EmbyVisit),true)'] = True
        assert enabled(expr, flags)
        assert not enabled(expr, {**flags, 'Window.IsActive(videos)': False})
        assert not enabled(expr, {**flags, 'Player.HasMedia': True})


@pytest.mark.parametrize('grid', [9201, 9205, 9207])
def test_pending_right_is_cancelled_on_blur_and_runs_only_when_layout_is_ready(grid):
    timer = ET.parse(SKIN / 'Timers.xml').find("./timer[name='bobbi_personal_grid']")
    clear = 'ClearProperty(Bobbi.PendingGrid,Home)'
    row = ET.parse(SKIN / 'Includes_Dialogs.xml').find("include[@name='PersonalNavRow']/definition/control")
    assert row.findtext('onunfocus') == clear
    assert ET.parse(SKIN / 'Custom_1197_BobbiPersonal.xml').findtext('onunload') == clear
    def simulate(pending, count, updating, ready):
        values = {'Window.IsActive(11197)': True,
                  'System.HasVisibleModalDialog': False, 'String.IsEmpty(Window(Home).Property(Bobbi.PendingGrid))': not pending}
        for i in (9201, 9205, 9207):
            values.update({
                f'String.IsEqual(Window(Home).Property(Bobbi.PendingGrid),{i})': pending == i,
                f'Container({i}).IsUpdating': updating,
                f'Control.IsEnabled({i})': ready,
                f'Integer.IsGreater(Container({i}).NumItems,0)': count > 0,
            })
        if not enabled(timer.findtext('start'), values):
            return []
        return [a.text for a in timer.findall('onstart') if enabled(a.get('condition', 'True'), values)]
    assert simulate(grid, 0, True, False) == []
    assert simulate(grid, 5, False, False) == []
    assert simulate(None, 5, False, True) == []
    assert simulate(grid, 0, False, False) == [clear]
    assert simulate(grid, 5, False, True) == [f'SetFocus({grid})', clear]


def enabled(expr, values):
    values = {**values, 'True': True, 'False': False}
    def group(match):
        return str(enabled(match[1], values))

    while '[' in expr:
        expr = re.sub(r'\[([^\[\]]+)\]', group, expr)
    return any(all(not values[token[1:]] if token.startswith('!') else values[token]
                   for token in clause.split(' + ')) for clause in expr.split(' | '))


def test_video_directory_default_always_has_one_eligible_child_including_parent_only_refresh():
    from itertools import product

    window = ET.parse(SKIN / 'MyVideoNav.xml')
    views = ET.parse(SKIN / 'Includes_Views.xml')
    assert window.findtext("defaultcontrol[@always='true']") == '500'
    assert window.findtext('views') == '50'
    group = window.find("controls/control[@type='group'][@id='500']")
    assert group.find("include[.='DirectoryPanel']") is not None
    panel = views.find("include[@name='DirectoryPanel']/control[@type='panel'][@id='50']")
    # Kodi filters views by visibility before it binds the directory.
    assert panel.find('visible') is None
    waiting = group.find("control[@type='button'][@id='501']")
    assert waiting.findtext("visible[@allowhiddenfocus='true']") == 'false'
    assert [n.text for n in waiting if n.tag.startswith('on')] == ['noop']
    empty = group.find("control[@type='button'][@id='9080']")
    message = group.find("include[@content='StateBlock']")
    assert message.findtext("param[@name='empty']") == empty.findtext('visible')
    empty_condition = views.findtext("expression[@name='DirectoryEmpty']")
    for updating, busy, locked, parent, count in product((False, True), (False, True),
                                                        (False, True), (False, True), (0, 1, 45)):
        flags = {
            'Window.IsActive(videos)': True,
            'Container.IsUpdating': updating,
            'Window.IsVisible(busydialog)': busy,
            'Window.IsVisible(busydialognocancel)': locked,
            'Integer.IsGreater(Container(50).NumItems,0)': count > 0,
            'Integer.IsEqual(Container(50).NumItems,0)': count == 0,
        }
        def eligible(expr):
            return enabled(expr.replace('$EXP[DirectoryEmpty]', f'[{empty_condition}]'), flags)
        # Kodi's raw item vector can still contain ".." when NumItems is 0.
        allowed = {
            50: bool(count or parent) and eligible(panel.findtext('enable')),
            501: eligible(waiting.findtext('enable')),
            9080: eligible(empty.findtext('visible')),
        }
        target = 50 if count else 501 if updating or busy or locked else 9080
        assert [cid for cid, can_focus in allowed.items() if can_focus] == [target]
        assert enabled(panel.findtext('enable'), {**flags, 'Window.IsActive(videos)': False})


def frame(*, plugin='bobbi.library', cards=True, count=2, parent=True, focus=50, query=False,
          state='', visible=True, active=True, modal=False, busy=False, updating=False, bound=True,
          ticket='new', handled='', onfocus=False, index=None):
    values = {
        'Window.IsActive(videos)': active, 'Container.IsUpdating': updating,
        'System.HasVisibleModalDialog': modal, 'Window.IsVisible(busydialog)': busy,
        'Window.IsVisible(busydialognocancel)': busy, 'String.IsEmpty(System.CurrentControlID)': not focus,
        'String.IsEmpty(Container.Property(Bobbi.FirstCard))': not ticket,
        'String.IsEqual(Container.Property(Bobbi.FirstCard),Window(Home).Property(Bobbi.CardHandled))': ticket == handled,
        'String.StartsWith(Container.FolderPath,plugin://plugin.video.bobbi/)': plugin == 'bobbi',
        'String.StartsWith(Container.FolderPath,plugin://plugin.video.bobbi.library/)': plugin == 'bobbi.library',
        'String.IsEqual(Container.Property(Bobbi.MediaCards),true)': cards,
        'String.IsEmpty(Container.Property(Bobbi.Search.State))': not state,
        'String.IsEmpty(Container.Property(Bobbi.SearchTerm))': not query,
        'Integer.IsGreater(Container(50).NumItems,0)': count > 0,
        'Container(50).ListItem.IsParentFolder': parent,
        'Integer.IsEqual(Container(50).CurrentItem,0)': parent if index is None else index==0,
        'Control.IsVisible(50)': visible, 'Control.IsEnabled(50)': bound, 'Control.IsVisible(9080)': visible,
        **{f'Control.HasFocus({i})': focus == i for i in (50, 501, 9080, 9241)},
    }
    if onfocus:
        xml = ET.parse(SKIN / 'Includes_Views.xml')
        panel = xml.find("include[@name='DirectoryPanel']/control[@id='50']")
        ready = xml.findtext("expression[@name='DirectoryFirstFocus']")
        # Kodi 21 snapshots all matching actions before running the first.
        actions = [n.text for n in panel.findall('onfocus')
                   if enabled(n.get('condition').replace('$EXP[DirectoryFirstFocus]', ready), values)]
        if actions:
            assert actions.pop(0) == 'SetProperty(Bobbi.CardHandled,$INFO[Container.Property(Bobbi.FirstCard)],home)'
            return ticket, actions
        return handled, []
    assert TIMER.findtext('stop') == 'true'
    if not enabled(TIMER.findtext('start'), values):
        return handled, []
    actions = [node.text for node in TIMER.findall('onstart') if enabled(node.get('condition', 'True'), values)]
    assert actions.pop(0) == 'SetProperty(Bobbi.CardHandled,$INFO[Container.Property(Bobbi.FirstCard)],home)'
    return ticket, actions


@pytest.mark.parametrize('pending', [
    dict(busy=True), dict(modal=True), dict(visible=False), dict(focus=None), dict(focus=501), dict(updating=True),
    dict(focus=9080, bound=False),
    dict(ticket=''), dict(active=False), dict(count=0), dict(cards=False), dict(plugin='bobbi.other'),
])
def test_only_the_current_ready_listing_can_skip_the_parent(pending):
    assert frame(**pending) == ('', [])
    handled, actions = frame()
    assert actions == ['SetFocus(50,1,absolute)']
    # Moving back to the parent on purpose must never bounce the user out.
    assert frame(handled=handled) == (handled, [])


@pytest.mark.parametrize('options,expected', [
    (dict(parent=False), []), (dict(focus=9701), []), (dict(focus=9241), []),
    (dict(focus=9241, query=True), ['SetFocus(50,1,absolute)']),
    (dict(focus=9241, query=True, parent=False), ['SetFocus(50)']),
    (dict(focus=9080), ['SetFocus(50,1,absolute)']),
    (dict(focus=9080, parent=False), ['SetFocus(50)']),
    # Return from a zero-result screen after the third poster has already
    # been restored. Kodi briefly reports the old parent flag on a frame.
    (dict(focus=9080, parent=False, index=3), ['SetFocus(50)']),
    (dict(focus=9080, parent=True, index=3), ['SetFocus(50)']),
    (dict(focus=50, parent=True, index=3), []),
])
def test_restored_row_toolbar_query_and_retry(options, expected):
    handled, actions = frame(**options)
    assert actions == expected
    assert frame(handled=handled) == ('new', [])


@pytest.mark.parametrize('state', ['online', 'empty', 'unindexed', 'error', 'unavailable'])
def test_retry_only_after_layout_even_with_an_old_parent_still_visible(state):
    opts = dict(plugin='bobbi', cards=False, state=state)
    assert frame(**opts, visible=False) == ('', [])
    assert frame(**opts, busy=True) == ('', [])
    for count in (0, 1):
        assert frame(**opts, count=count) == ('new', ['SetFocus(9080)'])
    assert frame(**opts, handled='new') == ('new', [])
    assert frame(plugin='bobbi', cards=False, handled='new', ticket='retry', focus=9080) == (
        'retry', ['SetFocus(50,1,absolute)'])


@pytest.mark.parametrize('focus', [50, 9080, 9241])
def test_single_result_skips_parent_once_after_navigation_or_retry(focus):
    # Kodi 21 CGUIBaseContainer::GetNumItems excludes the parent folder.
    opts = dict(parent=True, focus=focus, query=focus == 9241)
    assert frame(count=0, **opts) == ('', [])
    ticket, actions = frame(count=1, **opts)
    assert actions == ['SetFocus(50,1,absolute)']
    assert frame(count=1, handled=ticket, **opts) == (ticket, [])


@pytest.mark.parametrize('pending', [
    dict(busy=True), dict(modal=True), dict(visible=False), dict(focus=None), dict(updating=True),
    dict(ticket=''), dict(active=False), dict(count=0), dict(cards=False), dict(plugin='bobbi.other'),
    dict(focus=9701), dict(focus=9050), dict(focus=9080), dict(state='empty'),
])
def test_first_focus_cannot_override_toolbar_or_an_unsettled_directory(pending):
    assert frame(onfocus=True, **pending) == ('', [])


@pytest.mark.parametrize('plugin', ['bobbi', 'bobbi.library'])
@pytest.mark.parametrize('parent', [True, False])
@pytest.mark.parametrize('timer_first', [True, False])
def test_focus_and_timer_share_one_delivery_even_for_a_single_child(plugin, parent, timer_first):
    args = dict(plugin=plugin, parent=parent, count=1)
    handled, actions = frame(onfocus=not timer_first, **args)
    assert (handled, actions) == ('new', ['SetFocus(50,1,absolute)'] if parent else [])
    assert frame(onfocus=timer_first, handled=handled, plugin=plugin, parent=True) == (handled, [])
    assert frame(onfocus=True, handled=handled, plugin=plugin, parent=True) == (handled, [])


def test_source_picker_on_top_of_home_never_releases_recommendations():
    timer = ET.parse(SKIN / 'Timers.xml').find("./timer[name='bobbi_public_start']")
    # Stock 21.3 reports active Home underneath WindowXMLDialog and exposes
    # the picker's nonempty list as Container(9810), the same ID as Resume.
    state = {
        'Window.IsActive(home)': True, 'System.HasVisibleModalDialog': True,
        'String.IsEqual(Window(Home).Property(Bobbi.Home.Ready),local)': True,
        'Player.HasMedia': False, 'Skin.HasSetting(BobbiHideRail_continue_watching)': False,
        'String.IsEmpty(Skin.String(BobbiRailSlot1))': True,
        'Integer.IsGreater(Container(9810).NumItems,0)': True,
        'String.IsEqual(Container(9810).ListItem.Property(Bobbi.Resume.Action),add)': False,
        'Integer.IsGreaterOrEqual(Skin.TimerElapsedSecs(bobbi_public_start),3)': True,
        'System.IdleTime(2)': True,
        'Integer.IsGreaterOrEqual(Skin.TimerElapsedSecs(bobbi_public_start),6)': True,
    }
    release = timer.find('onstop').get('condition')
    assert enabled(timer.findtext('reset'),state)
    assert not enabled(timer.findtext('stop'),state) and not enabled(release,state)
    state['System.HasVisibleModalDialog'] = False
    assert enabled(timer.findtext('stop'),state) and enabled(release,state)
    state['Player.HasMedia'] = True
    assert enabled(timer.findtext('reset'),state) and not enabled(release,state)


def test_missing_focus_repair_requires_a_delivered_bobbi_directory_without_a_modal():
    timer = ET.parse(SKIN / 'Timers.xml').find("./timer[name='bobbi_directory_focus']")
    state = {
        'Window.IsActive(videos)': True, 'System.HasVisibleModalDialog': False,
        'Container.IsUpdating': False, 'Window.IsVisible(busydialog)': False,
        'Window.IsVisible(busydialognocancel)': False, 'String.IsEmpty(System.CurrentControlID)': True,
        'Control.IsVisible(9701)': True, 'String.IsEmpty(Container.Property(Bobbi.FirstCard))': False,
    }
    assert enabled(timer.findtext('start'),state)
    for key,value in state.items():
        assert not enabled(timer.findtext('start'), {**state,key:not value})
    for number in (50,9080,9701):
        controls = {'Control.IsVisible(9080)': number==9080, 'Control.IsVisible(50)': number==50,
                    'Integer.IsGreater(Container(50).NumItems,0)': number==50,
                    'String.IsEmpty(Container.Property(Bobbi.Search.State))': number!=9080}
        # The group picks an eligible child even before the panel processes
        # the new enable condition. Never ask a stale 50 to take focus.
        target = 9701 if number == 9701 else 500
        assert [a.text for a in timer.findall('onstart') if enabled(a.get('condition'), controls)] == [f'SetFocus({target})']


def test_first_card_checks_the_bound_list_after_focus_without_a_visual_fade():
    view = ET.parse(SKIN/'Includes_Views.xml')
    panel = view.find("include[@name='DirectoryPanel']/control[@id='50']")
    focus = [a for a in panel.findall('animation') if a.text=='Focus']
    assert len(focus)==1
    assert focus[0].get('effect')=='fade' and focus[0].get('reversible')=='false'
    assert focus[0].get('start')==focus[0].get('end')=='100'
    assert focus[0].get('time')=='0' and focus[0].get('delay')=='1'
    assert all('DirectoryFirstFocus' in c.get('condition','') for c in panel.findall('onfocus'))
