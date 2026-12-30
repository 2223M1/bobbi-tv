"""Stock player controls and Kodi focus behavior.

These are structural regression checks, not a substitute for device focus,
decoder, PVR-backend or remote-client acceptance tests.
"""
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from test_skin_player_controls import enabled


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def document(name):
    return ET.parse(SKIN / name).getroot()


def control(root, cid):
    return root.find(f".//control[@id='{cid}']")


@pytest.mark.parametrize('name', ['MusicOSD.xml', 'VideoOSD.xml'])
def test_seek_sliders_bind_native_progress_and_capability(name):
    slider = control(document(name), 87)
    assert slider.get('type') == 'slider'
    if name == 'MusicOSD.xml':
        assert slider.findtext('info') == 'Player.Progress'
    else:
        # Seek owns the native progress binding. A second binding overwrites
        # the dragging value before the user lets go.
        assert slider.find('info') is None
        root = document(name)
        marker = control(root, 6687)
        assert 'String.IsEqual(Control.GetLabel(87),100%)' in marker.findtext('visible')
        assert 'Integer.IsLess(Player.Progress,100)' in marker.findtext('visible')
        assert marker.findtext('label') == '$LOCALIZE[31941]'
        # The hint must survive release in both modes. Reduced motion
        # preserves reading time without any opacity transition.
        fade, still = marker.findall('animation')
        assert fade.text == still.text == 'Hidden'
        assert fade.get('condition') == '!' + still.get('condition')
        assert still.get('condition') == 'Skin.HasSetting(BobbiReduceMotion)'
        assert fade.get('delay') == still.get('delay') == '1200'
        assert int(fade.get('time')) > 0 and still.get('time') == '0'
        assert still.get('start') == still.get('end') == '100'
        for label in root.findall(".//control[@type='label']"):
            if label is not marker and label.findtext('top') == marker.findtext('top'):
                assert '!Control.IsVisible(6687)' in label.findtext('visible')
    assert slider.findtext('action') == 'seek'
    assert slider.findtext('enable') == 'Player.SeekEnabled'
    assert not any(slider.findall(tag) for tag in ('onleft', 'onright', 'onclick'))


def test_video_progress_is_drawn_once_and_the_slider_only_handles_input():
    root = document('VideoOSD.xml')
    slider = control(root, 87)
    assert slider.findtext('orientation') == 'horizontal'
    assert [slider.findtext('textureslider' + kind) for kind in ('bar', 'nib', 'nibfocus')] == ['', '', '']
    [progress] = root.findall(".//include[@content='OSDProgress']")
    assert progress.findtext("param[@name='top']") == '842'
    focus = root.find(".//control[visible='Control.HasFocus(87)']")
    assert focus.findtext('texture') == 'bobbi/glass/osd-scrubber-focus.png'
    for tag in ('left', 'top', 'width', 'height'):
        assert focus.findtext(tag) == slider.findtext(tag)


@pytest.mark.parametrize('bound', [False, True])
def test_numeric_seek_is_a_single_explicit_tool_for_seekable_video(bound):
    tools = control(document('VideoOSD.xml'), 720)
    [item] = [node for node in tools.findall('content/item') if node.findtext('label') == '$LOCALIZE[31729]']
    assert item.findtext('visible') == 'Player.SeekEnabled'
    actions = [a.text for a in item.findall('onclick') if enabled(a.get('condition'), {'$EXP[BoundOSD]': bound})]
    assert actions == (['NotifyAll(bobbi.osd,BobbiTap.seek.$INFO[Window(Home).Property(Bobbi.OSD.TapScope)])']
                       if bound else ['RunScript(plugin.video.bobbi,bobbi_osd=seek)'])


@pytest.mark.parametrize('locale', ['en_gb', 'zh_cn'])
def test_seek_hint_names_the_time_tool_and_reserves_seconds_for_shortcuts(locale):
    source = SKIN.parent / 'language' / ('resource.language.' + locale) / 'strings.po'
    catalog = source.read_text(encoding='utf-8')

    def label(code):
        entry = catalog.split(f'msgctxt "#{code}"\n')[1].splitlines()
        return entry[locale == 'zh_cn'].split('"')[1]

    assert label(31729) and label(31729) in label(31734)
    assert '1%' in label(31734) and '10' not in label(31734)
    assert '10' in label(31809) and '30' in label(31810)


@pytest.mark.parametrize('cid', [600, 720])
def test_video_seek_navigation_has_a_nonseekable_fallback(cid):
    upwards = control(document('VideoOSD.xml'), cid).findall('onup')
    assert [(n.get('condition'), n.text) for n in upwards] == [
        ('Player.SeekEnabled', '87'), ('!Player.SeekEnabled', '700')]


@pytest.mark.parametrize('cid', [700, 710])
def test_video_osd_top_tools_move_down_spatially_to_scrubber_or_bottom_bar(cid):
    ctrl = control(document('VideoOSD.xml'), cid)
    assert [n.text for n in ctrl.findall('onup')] == ['noop']
    downwards = ctrl.findall('ondown')
    assert [(n.get('condition'), n.text) for n in downwards] == [
        ('Player.SeekEnabled', '87'), ('!Player.SeekEnabled', '720')]


@pytest.mark.parametrize('seek', [False, True])
@pytest.mark.parametrize('pause,forward,rewind', [
    (True, False, False), (False, False, False), (False, True, False), (False, False, True)])
def test_fixed_transport_slots_honor_live_capabilities_and_never_double_dispatch(seek, pause, forward, rewind):
    root = document('VideoOSD.xml')
    assert root.findtext('defaultcontrol') == '600'
    assert root.findtext('onload') == 'Control.SetFocus(600,2)'
    items = control(root, 600).findall('content/item')
    assert len(items) == 6 and all(i.find('visible') is None for i in items)
    values = {'Player.SeekEnabled': seek, 'Player.PauseEnabled': pause,
              'Player.Forwarding': forward, 'Player.Rewinding': rewind, 'Player.HasVideo': True}
    for slot, action, available, unavailable in (
            (1, 'Seek(-10)', seek, '$VAR[BobbiSeekUnavailable]'),
            (2, 'PlayerControl(Play)', pause or forward or rewind, '$VAR[BobbiPauseUnavailable]'),
            (3, 'Seek(30)', seek, '$VAR[BobbiSeekUnavailable]'),
            (5, 'PlayerControl(Stop)', True, None)):
        [click] = items[slot].findall('onclick')
        assert click.text == action
        assert enabled(click.get('condition'), values) == available
        assert items[slot].findtext("property[@name='unavailable']") == unavailable
    values['Player.HasVideo'] = False
    assert not enabled(items[5].find('onclick').get('condition'), values)


@pytest.mark.parametrize('state', ['no_owner', 'opening', 'bound'])
def test_previous_and_next_delegate_to_the_scoped_owner_or_fall_back_to_stock(state):
    items = control(document('VideoOSD.xml'), 600).findall('content/item')
    values = {'String.IsEmpty(Window(Home).Property(Bobbi.OSD.TapScope))': state != 'bound',
              'String.IsEmpty(Window(Home).Property(Bobbi.OSD.TransportScope))': state == 'no_owner'}
    for index, name in [(0, 'chapter_previous'), (4, 'chapter_next')]:
        actions = [n.text for n in items[index].findall('onclick') if enabled(n.get('condition'), values)]
        action = name.replace('chapter_', 'transport_')
        assert actions == ([f'NotifyAll(bobbi.osd,BobbiTap.{action}.$INFO[Window(Home).Property(Bobbi.OSD.TransportScope)])']
                           if state != 'no_owner' else [f'RunScript(plugin.video.bobbi,bobbi_osd={name})'])


@pytest.mark.parametrize('name,condition', [
    ('BobbiSeekUnavailable', 'Player.SeekEnabled'),
    ('BobbiPauseUnavailable', 'Player.PauseEnabled | Player.Forwarding | Player.Rewinding'),
])
def test_transport_capability_variables_default_to_unavailable(name, condition):
    variable = document('Variables.xml').find(f"variable[@name='{name}']")
    assert [(v.get('condition'), v.text) for v in variable] == [
        (condition, 'false'), (None, 'true')]


@pytest.mark.parametrize('name', ['RoundItem', 'ChipItem'])
def test_unavailable_items_dim_all_visuals_without_changing_slots(name):
    definition = document('Includes.xml').find(f"include[@name='{name}']/definition")
    assert len(definition) == 1
    group = definition.find("control[@type='group']")
    animation = group.find('animation')
    assert animation.get('condition') == 'String.IsEqual(ListItem.Property(unavailable),true)'
    assert animation.get('effect') == 'fade'
    assert animation.get('end') == '35'
    assert animation.get('time') == '0'
    assert group.find('visible') is None


def test_pause_action_matches_icon_but_only_unavailability_needs_an_extra_hint():
    root = document('VideoOSD.xml')
    pause = control(root, 600).findall('content/item')[2]
    assert pause.findtext('label') == '$VAR[PlayPauseHint]'
    assert pause.findtext('icon') == '$VAR[PlayPauseIcon]'
    assert pause.findtext("property[@name='hint']") == '$VAR[BobbiPauseHint]'
    variables = document('Variables.xml')
    action = variables.find("variable[@name='PlayPauseHint']")
    icon = variables.find("variable[@name='PlayPauseIcon']")
    assert [x.get('condition') for x in action] == [x.get('condition') for x in icon] == [
        'Player.Paused | Player.Forwarding | Player.Rewinding', None]
    assert [x.text for x in action] == ['$LOCALIZE[31705]', '$LOCALIZE[31808]']
    reason, = variables.find("variable[@name='BobbiPauseHint']")
    available = variables.find("variable[@name='BobbiPauseUnavailable']/value").get('condition')
    assert reason.get('condition') == f'![{available}]' and reason.text == '$LOCALIZE[31812]'
    assert variables.findtext("variable[@name='PlayStateRing']/value[@condition='Player.Paused']") == (
        'bobbi/glass/pause-ring-28.png')
    assert root.find(".//label[.='$VAR[BobbiPlaybackPreparing]']") is not None
    status = document('Variables.xml').find("variable[@name='BobbiPlaybackPreparing']")
    assert [v.text for v in status] == ['$INFO[Window(Home).Property(Bobbi.OSD.EpisodeStatus)]', '$LOCALIZE[31989]']


def test_unavailable_speed_and_bookmark_tools_are_not_offered():
    root = document('custom_OptionsDialog.xml')
    speed = next(i for i in root.iter('item') if i.findtext('onclick') == 'ActivateWindow(1115)')
    bookmarks = next(i for i in root.iter('item') if i.findtext('onclick') == 'RunScript(plugin.video.bobbi,bobbi_osd=chapters)')
    assert speed.findtext('visible') == 'Player.TempoEnabled | Player.SeekEnabled'
    assert bookmarks.findtext('visible') == 'Player.SeekEnabled'
    assert control(document('custom_PlaySpeed.xml'), 9200).findtext('enable') == speed.findtext('visible')


@pytest.mark.parametrize('name', ['Custom_1144_OSD_subtitles.xml', 'Custom_1145_OSD_audio.xml'])
def test_stream_picker_has_a_real_loading_and_empty_focus_target(name):
    assert document(name).findtext('defaultcontrol') == '2024'
    picker = document('Includes_OSD.xml').find("include[@name='StreamPicker']")
    group = control(picker, 2024)
    assert group.get('type') == 'group'
    assert group.findtext('defaultcontrol') == '2030'
    assert group.find('defaultcontrol').get('always') == 'true'
    stock = document('Includes_OSD.xml').find("include[@name='StockStreamPicker']")
    first = stock.find(".//include[@content='StockTrack']")
    assert first.findtext("param[@name='first']") == 'true'
    assert first.findtext("param[@name='id']") == '2031'
    assert first.findtext("param[@name='caption']") == '$VAR[BobbiFirstTrack]'
    assert stock.find(".//control[@id='2037']") is None
    identity = document('Includes_OSD.xml').find("expression[@name='StockTracksReady']")
    assert 'Bobbi.OSD.StreamView' in identity.text and 'Bobbi.OSD.StreamPanelRead' in identity.text
    row = document('Includes_OSD.xml').find("include[@name='StockTrack']")
    assert '$EXP[StockTracksReady]' in row.findtext('.//visible')
    assert row.findtext('.//visible').startswith('$PARAM[first] | ')
    fallback, choose = row.findall('.//onclick')
    assert fallback.text == 'SetFocus(2038)' and '!$EXP[StockFirstTrackReady]' in fallback.get('condition')
    assert 'Bobbi.OSD.StreamView' in choose.text and choose.get('condition') == '$EXP[StockFirstTrackReady]'
    assert not any('RunScript' in a.text for a in document(name).findall('onload'))


def test_stream_picker_footer_cannot_overlap_long_lists_or_jump_while_loading():
    picker = document('Includes_OSD.xml').find("include[@name='StockStreamPicker']")
    tracks, footer = control(picker, 2030), control(picker, 2038)
    assert int(tracks.findtext('top')) + int(tracks.findtext('height')) <= int(footer.findtext('top'))
    assert footer.find('animation') is None
    assert footer.findtext('onup') == '2030'
    assert tracks.findtext('onup') == tracks.findtext('ondown') == '2038'
    assert not any('PlayerControl(Play)' in (n.text or '') for n in picker.iter('onclick'))


def test_music_seek_and_transport_have_bidirectional_existing_targets():
    root = document('MusicOSD.xml')
    slider, row = control(root, 87), control(root, 100)
    assert slider.findtext('ondown') == slider.findtext('onup') == '100'
    assert row.find('onup').get('condition') == 'Player.SeekEnabled'
    assert row.findtext('onup') == '87'
    assert [(n.get('condition'), n.text) for n in root.findall('onload')] == [
        ('Player.PauseEnabled', 'SetFocus(602)'), ('!Player.PauseEnabled', 'SetFocus(603)')]
    assert 'Dialog.Close(all)' not in ET.tostring(root, encoding='unicode')


@pytest.mark.parametrize('media,active,show', [
    (False, 'home', False), (True, 'home', True),
    (True, 'fullscreenvideo', False), (True, 'visualisation', False)])
def test_player_controls_close_only_themselves_and_never_toggle_out_of_playback(media, active, show):
    root = document('PlayerControls.xml')
    assert [n.tag for n in root] == ['onload', 'onload', 'controls']
    assert len(root.find('controls')) == 0
    values = {'Player.HasMedia': media, 'Window.IsActive(fullscreenvideo)': active == 'fullscreenvideo',
              'Window.IsActive(visualisation)': active == 'visualisation'}
    actions = [n.text for n in root.findall('onload') if not n.get('condition') or enabled(n.get('condition'), values)]
    assert actions == ['Dialog.Close(playercontrols,true)'] + (['Action(FullScreen)'] if show else [])


def test_music_and_compatibility_controls_keep_shuffle_repeat_and_recording():
    for name in ('MusicOSD.xml', 'Includes_Compatibility.xml'):
        commands = {node.text for node in document(name).iter('onclick')}
        assert {'PlayerControl(Random)', 'PlayerControl(Repeat)', 'PVR.ToggleRecordPlayingChannel'} <= commands


@pytest.mark.parametrize('services,results,first,right', [
    (0, 0, '160', None), (1, 0, '150', '160'), (1, 1, '150', '120'), (2, 10, '150', '120')])
def test_download_dialog_focus_before_and_after_kodi_binds_subtitles(services, results, first, right):
    root = document('DialogSubtitles.xml')
    group = control(root, root.findtext("defaultcontrol[@always='true']"))
    assert group.get('type') == 'group' and group.get('id') == '250'
    default = group.findtext("defaultcontrol[@always='true']")
    assert default == '150'
    assert not any('SetFocus' in n.text for n in root.findall('onload'))
    # Kodi binds 150 before window init. It binds and focuses 120 in the
    # same Process() call, before a frame can update a skin-visible flag.
    for cid in (150, 120):
        target = control(group, cid)
        assert target.get('type') == 'list' and target.find('content') is None
        assert target.find('enable') is None and target.find('visible') is None
    pager = control(group, 121)
    assert pager.findtext('visible') == 'Control.IsVisible(120) + Integer.IsGreater(Container(120).NumItems,0)'
    assert pager.findtext('showonepage') == 'false'
    manual = control(group, 160)
    assert manual.get('type') == 'button' and manual.find('enable') is None and manual.find('visible') is None
    # Group fallback uses document order. Even a stale page count must not
    # make the pager a target while both lists are empty.
    focusable = {'160'}
    if services:
        focusable.add('150')
    order = [default] + [node.get('id') for node in group.findall('control')]
    assert next(cid for cid in order if cid in focusable) == first
    if results:
        focusable.add('120')
    rows = control(group, 120)
    page_size = int(rows.findtext('height')) // int(rows.find('itemlayout').get('height'))
    if results > page_size:
        focusable.add('121')

    def move(origin, direction):
        # Window::OnMove follows the same direction past unfocusable nodes.
        visited = set()
        target = origin
        while target not in visited:
            visited.add(target)
            target = control(group, target).findtext(direction)
            if target in focusable:
                return target

    if services:
        assert move(first, 'onright') == right
        assert move(right, 'onleft') == first
    if results:
        assert move('120', 'ondown') == '160'
        assert move('120', 'onright') == ('121' if results > page_size else '160')
        assert move('160', 'onup') == '120'


def test_chapter_markers_use_a_real_native_count_and_bookmarks_have_one_up_action():
    progress = document('Includes_OSD.xml').find("include[@name='OSDProgress']")
    assert progress.find(".//control[@type='ranges']").findtext('visible') == 'Integer.IsGreater(Player.ChapterCount,0)'
    bookmark_list = control(document('VideoOSDBookmarks.xml'), 11)
    assert [n.text for n in bookmark_list.findall('onup')] == ['Close']
    assert bookmark_list.findtext('ondown') == '2'


@pytest.mark.parametrize('name', ['DialogSeekBar.xml', 'VideoFullScreen.xml', 'DialogFullScreenInfo.xml'])
def test_player_animations_respect_reduced_motion(name):
    for node in document(name).iter('animation'):
        assert 'Skin.HasSetting(BobbiReduceMotion)' in node.get('condition', '')


def test_fullscreen_buffering_has_an_indeterminate_label():
    spinner = next(group for group in document('VideoFullScreen.xml').findall('controls/control')
                   if group.findtext('visible') == 'Player.Caching')
    label = spinner.findtext("control[@type='label']/label")
    assert label.startswith('$VAR['), 'Buffering can be active without a usable percentage'
    variable = document('Variables.xml').find(f"variable[@name='{label[5:-1]}']")
    assert [(value.get('condition'), value.text) for value in variable.findall('value')] == [
        ('Integer.IsGreater(Player.CacheLevel,0)', '$LOCALIZE[439] $INFO[Player.CacheLevel,,%]'),
        (None, '$LOCALIZE[15107]'),
    ]


def test_fullscreen_cache_survives_kodi_blue_bar_hide_message():
    # Kodi 21.3 sends HIDDEN to control 0 on fullscreen view-mode transitions.
    # Groups forward the message to matching descendants; anonymous controls use 0.
    root = document('VideoFullScreen.xml')
    [cache] = [group for group in root.findall('./controls/control')
               if group.findtext('visible') == 'Player.Caching']
    assert root.find("./controls/control[@id='0']/control[@id='10']") is not None
    ids = [int(node.get('id', '0')) for node in cache.iter('control')]
    assert 0 not in ids, 'Kodi would hide part of the buffering capsule'
    all_ids = [int(node.get('id', '0')) for node in root.iter('control')]
    assert all(all_ids.count(cid) == 1 for cid in ids)


def test_info_action_has_a_native_window_and_yields_to_seek_or_track_selection():
    # Fullscreen info owns the second Info/Back. A label on the underlying
    # video window cannot consume Back, and is hidden by the debug overlay.
    path = SKIN / 'DialogFullScreenInfo.xml'
    assert path.is_file(), 'Kodi needs a native Info dialog to receive Back'
    info = ET.parse(path).getroot()
    [group] = info.findall('controls/control')
    assert group.findtext('visible').split(' + ') == [
        f'!Window.IsActive({name})' for name in ('videoosd', 'seekbar', '1144', '1145')]
    assert [i.get('content') for i in group.findall('include')] == ['OSDScrim', 'OSDTitle', 'OSDProgress']
    assert all('Player.ShowInfo' not in (v.text or '') for v in document('VideoFullScreen.xml').iter('visible'))


def test_native_info_releases_input_on_back_without_waiting_for_an_animation():
    # Kodi drops even unrelated player actions while a modal is closing.
    animations = document('DialogFullScreenInfo.xml').findall('animation')
    events = [(a.get('type') or a.text or '').strip().casefold() for a in animations]
    assert 'windowclose' not in events
    [opening] = [a for a, event in zip(animations, events) if event == 'windowopen']
    assert [e.get('type') for e in opening.findall('effect')] == ['fade', 'slide']


def test_dialog_seekbar_only_shows_in_fullscreen_playback_or_visualisation():
    # Paused background playback on Home/menus must never paint DialogSeekBar over the GUI.
    visible = (document('DialogSeekBar.xml').findtext('visible') or '').strip()
    assert visible.startswith('[Window.IsActive(fullscreenvideo) | Window.IsActive(visualisation)] + ')
    # The remote can open process info directly, without a VideoOSD underneath.
    assert '!Window.IsVisible(playerprocessinfo)' in visible.split(' + ')


def test_caption_visibility_never_moves_the_scrubber_or_panels():
    root = document('VideoOSD.xml')
    scrim = document('Includes_OSD.xml').find("include[@name='OSDScrim']/definition")
    assert len(scrim.findall('control')) == 1 and scrim.find('control/visible') is None
    for panel in ('VideoOSD', 'custom_PlaySpeed', 'VideoOSDBookmarks', 'DialogSlider', 'DialogSeekBar'):
        assert not document(panel + '.xml').findall(".//animation[@condition='VideoPlayer.SubtitlesEnabled']")
    seek = control(root, 87)
    assert (seek.findtext('top'), seek.findtext('height')) == ('836', '26')
    assert (seek.findtext('onup'), seek.findtext('ondown')) == ('700', '600')
    chips = control(root, 720)
    for tag in ('itemlayout', 'focusedlayout'):
        layout = chips.find(tag)
        assert int(chips.findtext('width')) == 5 * int(layout.get('width'))
        assert int(layout.findtext("include/param[@name='w']")) + 12 == int(layout.get('width'))
    assert control(root, 600).findtext('onright') == '720' and chips.findtext('onleft') == '600'
    items = chips.findall('content/item')
    assert {item.findtext('visible') for item in items[:2]} == {'$EXP[ShowIntroSkip]', '!$EXP[ShowIntroSkip]'}
    labels = [item.findtext('label') for item in items]
    assert {f'$LOCALIZE[{n}]' for n in (31993, 31743, 31744, 31729, 31745, 31746, 31747)} <= set(labels)
    # One of the first two tools is always hidden, even with every other action enabled.
    assert labels.index('$LOCALIZE[31729]') - 1 < 5
    position = root.find(".//control[label='$INFO[Container(720).CurrentItem] / $INFO[Container(720).NumItems]']")
    assert set(position.findtext('visible').split(' + ')) == {
        'Control.HasFocus(720)', 'Integer.IsGreater(Container(720).NumItems,5)',
        '!Control.IsVisible(6687)', '!String.IsEqual(Window(Home).Property(Bobbi.OSD.Preparing),true)',
    }


def test_signal_panel_distinguishes_active_player_paths_from_saved_settings():
    variables = document('Variables.xml')
    audio = variables.find("variable[@name='BobbiActiveAudioPath']")
    video = variables.find("variable[@name='BobbiActiveVideoPath']")
    assert audio[0].get('condition') == 'Player.Passthrough'
    assert video[0].get('condition') == 'Player.Process(videohwdecoder)'
    process = document('DialogPlayerProcessInfo.xml')
    for group, key in ((audio,'audiodecoder'), (video,'videodecoder')):
        literal = '$INFO[Player.Process(' + key + ')]'
        assert group[-1].text == literal and group[-1].get('condition') is None
        assert process.find(".//param[.='$VAR[" + group.get('name') + "]']") is not None
        for entry in group:
            assert 'audiooutput.' not in entry.get('condition','')


def test_paused_timeline_uses_one_clock_pair_and_never_reports_the_demuxers_next_chapter():
    seek = document('DialogSeekBar.xml')
    assert [line.text for line in seek.iter('label')] == ['$VAR[SeekStateLabel]', '$VAR[SeekDetail]']
    variables = document('Variables.xml')
    details = variables.find("variable[@name='SeekDetail']")
    assert details.findtext('value') == '$INFO[Player.SeekTime]$INFO[Player.Duration, / ]'
    assert 'Player.Seeking' in details[0].get('condition')
    for line in list(details)[1:]:
        assert 'Integer.IsGreater(Player.Duration(secs),0)' in line.get('condition')
        assert '$INFO[Player.Duration]' in line.text and 'Player.Time]' not in line.text
    assert not any('Player.Chapter' in (line.text or '') for line in details)
    progress = document('Includes_OSD.xml').find("include[@name='OSDProgress']")
    assert [line.text for line in progress.iter('label')] == ['$INFO[Player.Time]', '$INFO[Player.TimeRemaining,-]']
    ring = next(node for node in progress.iter('control') if node.findtext('texture') == '$VAR[PlayStateRing]')
    assert ring.findtext('visible') == 'Window.IsActive(videoosd)'
