"""Check the stock Kodi player panel geometry, navigation and fallback controls."""
import pytest

from test_skin_player_controls import document, enabled


def number(node, key):
    return int(node.findtext(key))


def test_player_panels_leave_the_picture_and_transport_clear():
    osd = document('VideoOSD.xml')
    stage = osd.find("controls/control[@type='group']")
    transport = stage.find("control[@id='9652']")
    assert transport.find('visible') is None
    assert all(transport.find(f"control[@id='{key}']") is not None for key in (87, 600, 700, 710, 720))
    inc = document('Includes_OSD.xml')
    floating = inc.findtext("expression[@name='PlaybackPanelVisible']")
    settings = inc.findtext("expression[@name='PlaybackSettingsVisible']")
    assert '$EXP[PlaybackSettingsVisible]' in floating
    for window in ('1144', '1145', 'osdsubtitlesettings', 'osdaudiosettings', 'osdvideosettings', 'subtitlesearch'):
        assert f'Window.IsVisible({window})' in (floating + settings)
        assert window not in stage.findtext('visible').lower()
    clock = stage.find("control/control[label='$VAR[BobbiTimeAMPM]']/..")
    assert clock.findtext('visible') == '!$EXP[PlaybackPanelVisible]'
    for key in (700, 710):
        tool = transport.find(f"control[@id='{key}']")
        assert '!$EXP[PlaybackPanelVisible]' in tool.findtext("focusedlayout/include/param[@name='focused']")

    title = transport.find("include[@content='OSDTitle']")
    title_top = int(title.findtext("param[@name='top']"))
    hint = transport.find("control[label='$VAR[OSDToolHint]']")
    assert 80 + int(title.findtext("param[@name='metaWidth']")) < number(hint, 'left')
    panels = [
        inc.find("include[@name='StreamPicker']/definition/control[@id='2024']"),
        document('Includes_Dialogs.xml').find("include[@name='PlaybackSettingsBody']"),
        document('DialogSubtitles.xml').find("controls/control[@id='250']"),
    ]
    for panel in panels:
        assert number(panel, 'right') >= 48
        assert number(panel, 'right') + number(panel, 'width') <= 1920 // 2
        assert number(panel, 'top') >= 40
        assert number(panel, 'top') + number(panel, 'height') + 16 <= min(title_top, number(hint, 'top'))
        assert panel.find("include[@content='PanelOpen']") is not None
    for stem in ('Custom_1144_OSD_subtitles', 'Custom_1145_OSD_audio', 'DialogSubtitles'):
        root = document(stem + '.xml')
        assert not any('Scrim' in (n.get('content') or n.text or '') for n in root.iter('include'))
        assert root.find("controls/control[@type='image']") is None


def test_settings_and_subtitle_search_keep_the_native_caller_and_single_control_ids():
    settings = document('DialogSettings.xml')
    assert settings.find(".//include[@content='SheetShell']").get('condition') == '!Window.IsVisible(fullscreenvideo)'
    assert settings.find(".//include[.='PlaybackSettingsBody']").get('condition') == 'Window.IsVisible(fullscreenvideo)'
    assert '!Window.IsVisible(subtitlesearch)' in settings.findtext('controls/control/visible')
    assert '!$EXP[PlaybackSettingsVisible]' in document('Includes_OSD.xml').findtext(".//control[@id='2024']/visible")
    search = document('DialogSubtitles.xml')
    assert search.find('onload') is None and search.find('onunload') is None
    for key in (100, 110, 120, 121, 130, 140, 150, 160):
        assert len(search.findall(f".//control[@id='{key}']")) == 1
    services, results, manual = [search.find(f".//control[@id='{key}']") for key in (150, 120, 160)]
    assert number(services, 'left') + number(services, 'width') < number(results, 'left')
    for listing in (services, results):
        assert number(listing, 'top') + number(listing, 'height') < number(manual, 'top')
        for layout in (listing.find('itemlayout'), listing.find('focusedlayout')):
            assert number(listing, 'width') == int(layout.get('width'))
            assert number(listing, 'height') == 5 * int(layout.get('height'))
            for child in layout.findall('control'):
                assert number(child, 'top') + number(child, 'height') <= int(layout.get('height'))
                assert number(child, 'left') + number(child, 'width') <= int(layout.get('width'))
    assert results.findtext('onup') == '150'  # Manual → results (empty) → services.


@pytest.mark.parametrize('subtitle,addon', [(True, True), (True, False), (False, False)])
def test_failed_track_read_keeps_the_same_footer_and_only_safe_actions(subtitle, addon):
    osd = document('Includes_OSD.xml')
    pill = document('Includes.xml').find("include[@name='TextPill']")
    assert pill.findtext('definition/control/enable') == '$PARAM[enable]'
    picker = osd.find("include[@name='StockStreamPicker']/definition/control")
    assert picker.find('visible') is None
    footer = picker.find("control[@id='2038']")
    state = {'true': True, '$PARAM[issub]': subtitle, 'VideoPlayer.HasSubtitles': True,
             'System.HasAddon(script.bobbi.opensubtitles)': addon}
    layouts = []
    for ready in (True, False):
        state['$EXP[StockTracksReady]'] = ready
        actions, ids = [], []
        for button in footer.findall("include[@content='TextPill']"):
            fields = {p.get('name'): p.text for p in button.findall('param')}
            if enabled(fields.get('visible', 'true'), state):
                ids.append(fields['id'])
                if enabled(fields.get('enable', 'true'), state):
                    primary = enabled(fields.get('usePrimary', 'true'), state)
                    actions.append(fields['onclick' if primary else 'fallback'])
        layouts.append(ids)
        if ready:
            assert all('BobbiPick.' in action for action in actions)
        else:
            expected = ['RunScript(script.bobbi.opensubtitles)'] if subtitle and addon else []
            assert actions == [*expected, 'ActivateWindow($PARAM[settings])']
    assert layouts[0] == layouts[1]
    assert len(layouts[0]) == (5 if subtitle else 3)


def test_dialog_scrim_blends_material_changes_and_finishes_before_the_panel():
    includes = document('Includes.xml')
    layers = includes.findall("include[@name='DialogScrim']/control")
    assert len(layers) == 2
    for layer in layers:
        assert layer.find("include[.='DialogScrimTransition']") is not None
    panel = includes.find("include[@name='PanelOpen']/definition/animation[@type='WindowClose']")
    switch, close = includes.findall("include[@name='DialogScrimTransition']/animation")
    assert switch.text == 'VisibleChange' and switch.get('reversible') == 'true'
    assert close.text == 'WindowClose' and int(close.get('time')) <= int(panel.find('effect').get('time'))
    for effect in (switch, close):
        assert effect.get('condition') == '!Skin.HasSetting(BobbiReduceMotion)'
        assert effect.get('effect') == 'fade' and int(effect.get('time')) > 0
