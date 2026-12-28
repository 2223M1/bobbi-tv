"""native native player contracts without importing newer skin services.

These are structural regression checks, not a substitute for device focus,
decoder, PVR-backend or remote-client acceptance tests.
"""
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


SKIN = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'


def document(name):
    return ET.parse(SKIN / name).getroot()


def control(root, cid):
    return root.find(f".//control[@id='{cid}']")


@pytest.mark.parametrize('name', ['MusicOSD.xml'])
def test_seek_sliders_bind_native_progress_and_capability(name):
    slider = control(document(name), 87)
    assert slider.findtext('info') == 'Player.Progress'
    assert slider.findtext('action') == 'seek'
    assert slider.findtext('enable') == 'Player.SeekEnabled'
    # Kodi owns stepping and pending-seek state, as it does in LiquidTiles.
    assert slider.find('onleft') is None
    assert slider.find('onright') is None


def test_video_seek_captures_scope_before_numeric_dialog_instead_of_global_slider():
    target = control(document('VideoOSD.xml'), 87)
    assert target.get('type') == 'button'
    assert target.findtext('onclick') == 'RunScript(plugin.video.bobbi,bobbi_osd=seek)'
    assert target.findtext('enable') == 'Player.SeekEnabled'
    assert target.find('action') is None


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


@pytest.mark.parametrize('action,condition,variable', [
    ('RunScript(plugin.video.bobbi,bobbi_osd=seek_back)', 'Player.SeekEnabled', 'BobbiSeekUnavailable'),
    ('RunScript(plugin.video.bobbi,bobbi_osd=seek_forward)', 'Player.SeekEnabled', 'BobbiSeekUnavailable'),
    ('RunScript(plugin.video.bobbi,bobbi_osd=toggle_pause)', 'Player.PauseEnabled | Player.Forwarding | Player.Rewinding',
     'BobbiPauseUnavailable'),
])
def test_fixed_transport_slots_honor_capability_without_moving_default_focus(action, condition, variable):
    transport = control(document('VideoOSD.xml'), 600)
    items = transport.findall('content/item')
    assert len(items) == 6
    assert any(node.text.endswith('bobbi_osd=toggle_pause)') for node in items[2].findall('onclick'))
    item = next(i for i in items if any(n.text == action for n in i.findall('onclick')))
    clicks = item.findall('onclick')
    assert len(clicks) == 2
    assert all(node.get('condition').startswith('[' + condition + '] + ') for node in clicks)
    assert {node.get('condition').split('] + ', 1)[1] for node in clicks} == {
        prefix + 'String.IsEmpty(Window(Home).Property(Bobbi.OSD.TapScope))' for prefix in ('!', '')}
    assert any(n.text.startswith('NotifyAll(bobbi.osd,BobbiTap.') for n in clicks)
    assert item.findtext("property[@name='unavailable']") == f'$VAR[{variable}]'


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
    assert root.find(".//label[.='$LOCALIZE[31989]']") is not None  # Preparing a different version.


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


def test_compact_player_controls_have_no_dead_numeric_navigation_or_conflicting_enables():
    root = document('PlayerControls.xml')
    ids = {n.get('id') for n in root.iter('control') if n.get('id')}
    for node in root.iter('control'):
        assert len(node.findall('enable')) <= 1, node.get('id')
        for event in ('onleft', 'onright', 'onup', 'ondown'):
            for target in node.findall(event):
                if target.text and target.text.isdigit():
                    assert target.text in ids, (node.get('id'), event, target.text)
    assert control(root, 601).findtext('enable') == 'Player.SeekEnabled'
    assert control(root, 604).findtext('enable') == 'Player.SeekEnabled'
    assert control(root, 703).findtext('enable') == 'Player.PauseEnabled'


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


def test_caption_visibility_never_moves_the_scrubber_or_panels():
    root = document('VideoOSD.xml')
    scrim = document('Includes_OSD.xml').find("include[@name='OSDScrim']/definition")
    assert len(scrim.findall('control')) == 1 and scrim.find('control/visible') is None
    for panel in ('VideoOSD', 'custom_PlaySpeed', 'VideoOSDBookmarks', 'DialogSlider', 'DialogSeekBar'):
        assert not document(panel + '.xml').findall(".//animation[@condition='VideoPlayer.SubtitlesEnabled']")
    seek = control(root, 87)
    assert (seek.findtext('top'), seek.findtext('height')) == ('836', '26')
    assert seek.findtext('onleft') == 'Action(StepBack)'
    assert seek.findtext('onright') == 'Action(StepForward)'
    chips = control(root, 720)
    assert int(chips.findtext('width')) == 5 * int(chips.find('itemlayout').get('width'))
    items = chips.findall('content/item')
    assert len(items) == 6 and {item.findtext('visible') for item in items[:2]} == {
        '$EXP[ShowIntroSkip]', '!$EXP[ShowIntroSkip]'}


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
