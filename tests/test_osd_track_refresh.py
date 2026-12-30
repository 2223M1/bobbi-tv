"""Play stock Kodi callbacks and rapid remote presses through the resident OSD."""
import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from bobbi_core.ui_properties import OsdProperties as K
from bobbi_platform import kodi
from test_standard_osd import SKIN, pad, product
from test_startup_track_preferences import repeated_bt, tracks


def presses(pad, *actions):
    view = pad.props[K.STREAM_VIEW]
    for action in actions:
        pad.osd.notify('bobbi.osd', 'Other.BobbiPick.' + action + '.' + view)
    pad.osd.process()


@pytest.mark.parametrize('kind', ['subtitle', 'audio'])
@pytest.mark.parametrize('reverse', [True, False])
def test_page_turn_keeps_down_on_the_second_button_at_every_kodi_write(pad, monkeypatch, kind, reverse):
    # 44 streams, two rows on page eight. Kodi can paint a frame between
    # any pair of Home property writes, including at the next D-pad event.
    table = [dict(index=i, name='', language='ita', codec='') for i in range(44)]
    table[-1].update(language='chi', name='b' * 32 + ' (External)')
    pad.sub_rows = pad.audio_rows = table
    pad.sub = pad.audio = 2 if reverse else 43
    old = pad.panel(kind)
    window = pad.osd.window
    write, clear = window.setProperty, window.clearProperty
    frames = []

    def sample(key):
        view = window.getProperty(K.STREAM_VIEW)
        ready = view and window.getProperty(K.STREAM_PANEL) == window.getProperty(K.STREAM_PANEL_READ)
        second = ready and window.getProperty(K.STREAM_ROWS + '1')
        frames.append((key, view, bool(second), pad.osd.tracks.view))
        if len(frames) == 1:
            # A confirm already in flight cannot select the new page.
            pad.osd.notify('bobbi.osd', 'Other.BobbiPick.1.' + view)

    def set_property(key, value):
        write(key, value)
        sample(key)

    def clear_property(key):
        clear(key)
        sample(key)

    monkeypatch.setattr(window, 'setProperty', set_property)
    monkeypatch.setattr(window, 'clearProperty', clear_property)
    pad.pick('prev' if reverse else 'next')
    monkeypatch.setattr(window, 'setProperty', write)
    monkeypatch.setattr(window, 'clearProperty', clear)
    assert frames and all(second for _, _, second, _ in frames)
    assert all(token == old and not active for _, token, _, active in frames[:-1])
    assert frames[-1][:2] == (K.STREAM_VIEW, pad.props[K.STREAM_VIEW]) and pad.props[K.STREAM_VIEW] != old
    assert len(frames) < 24 and not pad.actions and not pad.notices
    pad.pick('1')
    target = 43 if reverse else 1
    assert pad.actions[0][1]['subtitle' if kind == 'subtitle' else 'stream'] == target


def test_a_retired_page_turn_never_arms_partially_replaced_buttons(pad, monkeypatch):
    old = pad.panel('subtitle')
    window = pad.osd.window
    write = window.setProperty
    def replace(key, value):
        write(key, value)
        if key == K.STREAM_ROWS + '1':
            pad.state.url = '/new.mkv'
    monkeypatch.setattr(window, 'setProperty', replace)
    pad.pick('next')
    pad.notify('Other.BobbiPick.1.' + old)
    assert not pad.actions and K.STREAM_VIEW not in pad.props
    assert pad.props[K.FAILED_STREAM_PANEL] == pad.props[K.STREAM_PANEL]


def test_online_fallback_never_activates_between_confirm_and_unload(pad, monkeypatch):
    token = pad.panel('subtitle')
    closing = []
    def close(command):
        closing.append((command, pad.props.get(K.STREAM_VIEW), pad.osd.tracks))
        pad.osd.notify('bobbi.osd', 'Other.BobbiPick.find.' + token)
    monkeypatch.setattr(pad.osd.kodi, 'executebuiltin', close)
    pad.pick('1')
    assert closing == [('Dialog.Close(1144,true)', token, None)]
    assert pad.actions == [('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))]
    pad.props.pop(K.STREAM_PANEL)
    pad.notify('Other.BobbiCloseTracks')
    assert K.STREAM_VIEW not in pad.props


def test_44_stream_table_uses_spoken_names_and_preserves_language_search(pad):
    from lib.services.osd_tracks import _row
    # The real eight-page table includes both ISO 639-2/B and 639-2/T.
    codes = ('ita ita eng eng bul cat cze dan ger gre spa spa spa est fin fre heb hrv hun ind ice jpn '
             'lit lav mac mon may nor dut pol por por por rum rus slo slv srp swe tha tur ukr vie chi').split()
    for i, code in enumerate(codes):
        raw = dict(index=i, language=code)
        zh, en = (_row(raw, None, english) for english in (False, True))
        assert zh.language != en.language and code in zh.search and code in en.search
        assert any('\u4e00' <= c <= '\u9fff' for c in zh.language)
        assert en.language.startswith(f'{i + 1}   ') and not en.language.endswith(' ' + code)
    italian = _row(dict(index=0, language='ita', name='Forced', isforced=True), 0, False)
    assert italian.language == '1   意大利语' and italian.detail == '强制'
    assert 'italian' in italian.search and 'forced' in italian.search
    vietnamese = _row(dict(index=42, language='vi_VN', name='SDH', isimpaired=True), 43, False)
    assert vietnamese.language == '43   越南语' and vietnamese.detail == 'SDH'
    assert 'vietnamese' in vietnamese.search
    assert _row(dict(index=1, language='ita'), 1, False, audio=True).language == '2   意大利语'


@pytest.mark.parametrize('source,expected', [
    ('listitem', '外挂字幕 · ASS'), ('candidate', '外挂字幕 · SRT'),
    ('ambiguous', '外挂字幕'), ('other', '外挂字幕'),
])
def test_kodi_external_cache_label_uses_only_a_matching_attachment_format(pad, monkeypatch, source, expected):
    from lib.services import osd_tracks
    monkeypatch.setattr(osd_tracks, 'is_english', lambda: False)
    monkeypatch.setattr(pad.osd.kodi, 'getLocalizedString', lambda code: '（外部）', raising=False)
    digest = 'e' * 32
    row = pad.actor.session.current
    if source in ('listitem', 'ambiguous'):
        row['data']['subtitles_path'] = ['/private/subtitles/' + digest + '.zh.ass']
    if source in ('candidate', 'ambiguous'):
        row['subtitle'] = dict(file='C:\\private\\' + digest + '.srt')
    if source == 'other':
        row['data']['subtitles_path'] = ['/private/' + 'f' * 32 + '.zh.ass']
    pad.sub_rows = [dict(index=43, language='chi', name=digest + ' （外部）')]
    pad.sub = 43
    pad.panel('subtitle')
    key = K.STREAM_ROWS + '0'
    assert pad.props[key + '.Language'] == '44   中文'
    assert pad.props[key + '.Detail'] == expected and pad.props[key + '.Current'] == 'true'
    assert pad.props[key] == '当前 · 44   中文 · ' + expected
    assert digest not in str(pad.props) and 'private' not in str(pad.props)
    assert digest not in pad.osd.tracks.visible[0].search
    pad.pick('0')
    assert pad.actions[0] == ('Player.SetSubtitle', dict(playerid=1, subtitle=43, enable=True))


@pytest.mark.parametrize('name,expected', [
    ('1' * 32, 'External'),
    ('d' * 32 + '.zh.vtt', 'External · VTT'),
    ('/storage/private/file.ass (External)', 'External · ASS'),
    ('C:\\private\\file.srt', 'External · SRT'),
    ('smb://private/subtitle.ssa', 'External · SSA'),
    ('Bilingual (External)', 'External · Bilingual'),
    ('/private/label', ''), ('private%2Flabel', ''),
])
def test_external_labels_never_publish_paths_or_cache_names(pad, name, expected):
    from lib.services.osd_tracks import _row
    result = _row(dict(index=1, language='eng', name=name), 0, True)
    assert result.detail == expected
    assert 'private' not in str(result) and '1' * 32 not in str(result) and 'd' * 32 not in str(result)


@pytest.mark.parametrize('kind', ['audio', 'subtitle'])
@pytest.mark.parametrize('count', [0, 1, 3, 6])
def test_native_arrows_and_ok_reach_the_footer_from_the_displayed_page(pad, kind, count):
    """Model GroupList::AddControl + Window::OnMove, including hidden neighbors."""
    xml = ET.parse(SKIN / 'Includes_OSD.xml')
    picker = xml.find("include[@name='StockStreamPicker']")
    group = picker.find(".//control[@id='2030']")
    assert group.get('type') == 'grouplist' and group.findtext('orientation') == 'vertical'
    # Only immediate children are wired by Kodi, with each end linked to 2038.
    button, = xml.find("include[@name='StockTrack']/definition")
    assert button.get('type') == 'button' and button.get('id') == '$PARAM[id]'
    for direction, action in [('onleft', 'prev'), ('onright', 'next')]:
        assert button.find(direction) is None  # Inherit page actions from 2030.
        assert 'StreamPaged' in group.find(direction).get('condition')
        assert 'BobbiPick.' + action + '.' in group.findtext(direction)
    ids = [node.findtext("param[@name='id']") for node in group.findall('include')]
    assert ids == [str(n) for n in range(2031, 2037)]
    chain = [group.findtext('onup'), *ids, group.findtext('ondown')]
    assert chain[0] == chain[-1] == '2038'
    footer = picker.find(".//control[@id='2038']")
    assert footer.findtext('onup') == '2030'
    settings = footer.find("include/param[@name='id'][.='20385']/..")
    assert settings.find("param[@name='visible']") is None
    assert settings.findtext("param[@name='fallback']") == 'ActivateWindow($PARAM[settings])'
    assert not any(c.find('onback') is not None for c in (group, button, footer))

    del pad.audio_rows[count:]
    del pad.sub_rows[count:]
    pad.panel(kind)
    visible = {ids[0], '2038'}
    for node in group.findall('include'):
        if pad.props[K.STREAM_ROWS + node.findtext("param[@name='slot']")]:
            visible.add(node.findtext("param[@name='id']"))
    assert len(visible) == max(1, count) + 1
    for direction in (-1, 1):
        focus = ids[0] if direction == 1 else ids[max(1, count) - 1]
        visited = []
        while focus != '2038':
            visited.append(focus)
            i = chain.index(focus) + direction
            while chain[i] not in visible:
                i += direction
            focus = chain[i]
        assert visited == ids[:max(1, count)][::direction]
    if count:
        presses(pad, str(count - 1))
        assert pad.actions[0][1]['stream' if kind == 'audio' else 'subtitle'] == count - 1
    else:
        assert button.findtext('onclick') == 'SetFocus(2038)'
        pad.pick('settings')
        expected = ('1145', 'Audio') if kind == 'audio' else ('1144', 'Subtitle')
        assert pad.actions == [f'Dialog.Close({expected[0]},true)', f'ActivateWindow(OSD{expected[1]}Settings)']


def test_native_transport_has_no_late_script_or_tap_replay_while_kodi_unloads(pad):
    osd = ET.parse(SKIN / 'VideoOSD.xml')
    assert osd.findtext('onload') == 'Control.SetFocus(600,2)'
    top = osd.findall(".//control[@type='list'][@id='700']/content/item")
    assert [item.findtext('onclick') for item in top] == ['ActivateWindow(1144)', 'ActivateWindow(1145)']
    bottom = osd.findall(".//control[@type='list'][@id='600']/content/item")
    assert [bottom[i].findtext('onclick') for i in (1, 2, 3, 5)] == [
        'Seek(-10)', 'PlayerControl(Play)', 'Seek(30)', 'PlayerControl(Stop)']
    scope = pad.open()
    # A stale notification must not repeat a native control even while
    # its original visit token is still present.
    for action in ('stop', 'stop', 'stop', 'toggle_pause', 'seek_back', 'step_forward', 'seek_forward'):
        pad.osd.notify('bobbi.osd', 'Other.BobbiTap.' + action + '.' + scope)
    pad.osd.process()
    assert pad.props[K.TAP_SCOPE] == scope and not pad.actions
    pad.osd.notify('bobbi.osd', 'Other.BobbiTap.chapter_next.' + scope)
    pad.notify('Player.OnStop', 'xbmc')
    pad.notify('Other.BobbiTap.chapter_next.' + scope)
    assert K.TAP_SCOPE not in pad.props and not pad.actions


def test_backstop_setting_stops_immediately_and_consumes_one_confirmation(pad, monkeypatch):
    pad.active.add('1126')
    visible = pad.osd.kodi.getCondVisibility
    monkeypatch.setattr(pad.osd.kodi, 'getCondVisibility',
                        lambda name: name == 'Skin.HasSetting(backstopplay)' or visible(name))
    key = 'Other.BobbiConfirm.' + pad.props[K.NEXT_SCOPE]
    for _ in range(4):
        pad.osd.notify('bobbi.osd', key)
    pad.osd.process()
    assert pad.actions == ['Dialog.Close(1126,true)', ('Player.Stop', dict(playerid=1))]
    assert pad.osd.worker is None


@pytest.mark.parametrize('kind,source', [('audio', 'direct'), ('subtitle', 'direct'),
                                         ('audio', 'osd'), ('subtitle', 'osd')])
def test_live_av_change_follows_remote_choice_and_invalidates_the_previous_page(pad, kind, source):
    if source == 'osd':
        pad.open()
    old = pad.panel(kind)
    proof = pad.osd.tracks.seen['proof']
    pad.audio = pad.sub = 13
    pad.reads.clear()
    for _ in range(30):
        pad.osd.notify('xbmc', 'Player.OnAVChange')
    pad.osd.notify('bobbi.osd', 'Other.BobbiPick.0.' + old)
    pad.osd.process()
    assert pad.reads.count('Player.GetItem') == 1 and not pad.actions
    assert pad.osd.tracks.seen['proof'] != proof
    if source == 'osd':
        assert not pad.props[K.AUDIO_BADGE]
    assert pad.props[K.STREAM_VIEW] != old and pad.props[K.STREAM_ROWS + '1.Current'] == 'true'
    assert pad.props[K.STREAM_ROWS + '1.Language'].startswith('14   ')
    assert not pad.props[K.STREAM_ROWS + '0.Current']
    pad.pick('0')
    assert pad.actions[0][1]['stream' if kind == 'audio' else 'subtitle'] == 12


def test_unchanged_signal_preserves_the_page_and_new_subtitles_reapply_the_filter(pad):
    pad.panel('subtitle')
    pad.pick('next')
    page = pad.props[K.STREAM_VIEW]
    pad.notify('Player.OnAVChange', 'xbmc')
    assert pad.props[K.STREAM_VIEW] == page and 'Track 6' in pad.props[K.STREAM_ROWS + '0']
    pad.dialog.input = lambda *_: '中文'
    pad.pick('filter')
    pad.drain()
    old = pad.props[K.STREAM_VIEW]
    pad.sub_rows.append(dict(index=48, language='zho', name='外部字幕', codec='ass'))
    pad.sub = 48
    pad.actor.player.onAVChange()  # Player callback can precede the Monitor event.
    pad.osd.process()
    assert pad.props[K.STREAM_FILTERED] == 'true' and pad.props[K.STREAM_VIEW] != old
    assert '外部字幕' in pad.props[K.STREAM_ROWS + '2'] and pad.props[K.STREAM_ROWS + '2.Current'] == 'true'
    pad.visible = False
    pad.notify('Player.OnAVChange', 'xbmc')
    assert not any(pad.props[K.STREAM_ROWS + str(i) + '.Current'] for i in range(6))
    pad.pick('toggle')
    assert pad.actions[0] == ('Player.SetSubtitle', dict(playerid=1, subtitle='on'))


@pytest.mark.parametrize('kind', ['audio', 'subtitle'])
def test_silent_yatse_change_is_sampled_only_on_the_visible_panel(pad, monkeypatch, kind):
    from lib.services import standard_osd
    clock, top, fields = [10.], [11144 if kind == 'subtitle' else 11145], []
    monkeypatch.setattr(standard_osd, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: top[0], raising=False)
    rpc = pad.osd.rpc
    def capture(method, params):
        if method == 'Player.GetProperties':
            fields.append(params['properties'])
        return rpc(method, params)
    pad.osd.rpc = capture
    old = pad.panel(kind)
    fields.clear()
    for _ in range(10):
        pad.osd.process()
    assert not fields and not pad.osd._pending()
    clock[0] += .5
    pad.osd.process()
    assert fields == ([['currentaudiostream']] if kind == 'audio' else [['currentsubtitle', 'subtitleenabled']])
    assert pad.props[K.STREAM_VIEW] == old
    pad.audio, pad.visible = 1, False
    clock[0] += .5
    pad.osd.process()
    assert pad.props[K.STREAM_VIEW] != old and not pad.props[K.STREAM_ROWS + '0.Current']
    if kind == 'audio':
        assert pad.props[K.STREAM_ROWS + '1.Current'] == 'true'
    before = list(pad.reads)
    top[0] = 10103
    clock[0] += 1
    pad.osd.process()
    pad.notify('Player.OnAVChange', 'xbmc')
    pad.props.pop(K.STREAM_PANEL)
    pad.notify('Other.BobbiCloseTracks')
    clock[0] += 1
    pad.osd.process()
    assert before == pad.reads and not pad.actions


def test_a_pick_racing_a_silent_phone_change_repaints_and_never_overrides_it(pad):
    old = pad.panel('subtitle')
    pad.sub = 2
    presses(pad, '1', '1', '1')
    assert pad.props[K.STREAM_VIEW] != old and pad.props[K.STREAM_ROWS + '2.Current'] == 'true'
    assert not pad.actions and not pad.actor.session.current.get('manual_subtitle')
    assert pad.notices == ['changed']
    pad.pick('1')
    assert pad.actions[0] == ('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))


def test_yatse_audio_badge_and_checkmark_come_from_one_read_without_a_notification(pad, monkeypatch):
    from lib.services import standard_osd
    clock = [10.]
    monkeypatch.setattr(standard_osd, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    pad.open()
    pad.panel('audio')
    assert pad.props[K.AUDIO_BADGE] == 'Atmos'
    pad.reads.clear()
    clock[0], pad.audio = 10.5, 1
    pad.osd.process()
    assert pad.props[K.AUDIO_BADGE] == 'DTS:X' and pad.props[K.STREAM_ROWS + '1.Current'] == 'true'
    assert pad.reads == ['Player.GetProperties', 'Player.GetProperties', 'Player.GetItem']


def test_av_change_covered_by_input_dialog_rereads_the_table_when_uncovered(pad, monkeypatch):
    from lib.services import standard_osd
    clock, top = [0.], [11144]
    monkeypatch.setattr(standard_osd, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: top[0], raising=False)
    old = pad.panel('subtitle')
    top[0] = 10103
    pad.sub_rows[0]['name'] = 'Updated'
    pad.reads.clear()
    pad.notify('Player.OnAVChange', 'xbmc')
    assert not pad.reads and pad.props[K.STREAM_VIEW] == old
    top[0], clock[0] = 11144, .5
    pad.osd.process()
    assert 'Updated' in pad.props[K.STREAM_ROWS + '0'] and pad.props[K.STREAM_VIEW] != old
    assert not pad.actions and not pad.notices


@pytest.mark.parametrize('change', ['file', 'profile', 'panel', 'same_file_reopened'])
def test_confirmation_cannot_close_a_replacement_or_replay_after_dispatch(pad, change):
    rpc = pad.osd.rpc
    def replace(method, params):
        result = rpc(method, params)
        if method == 'Player.SetAudioStream':
            if change == 'file':
                pad.state.url = '/new.mkv'
            if change == 'profile':
                pad.profile = False
            if change == 'panel':
                pad.props[K.STREAM_PANEL] = 'replacement'
            if change == 'same_file_reopened':
                pad.actor.player.onAVStarted()
        return result
    pad.osd.rpc = replace
    pad.panel('audio')
    presses(pad, '1', '1')
    assert pad.actions == [('Player.SetAudioStream', dict(playerid=1, stream=1))]
    assert not pad.notices


@pytest.mark.parametrize('reason', ['read', 'stopped', 'replaced'])
def test_a_failed_or_retired_page_has_no_live_old_buttons(pad, reason):
    old = pad.panel('audio')
    panel = pad.props[K.STREAM_PANEL]
    if reason == 'read':
        pad.audio_rows[3]['index'] = 2
        pad.notify('Player.OnAVChange', 'xbmc')
    else:
        pad.state.playing = reason != 'stopped'
        pad.notify('Player.OnStop' if reason == 'stopped' else 'Player.OnAVStart', 'xbmc')
    pad.notify('Other.BobbiPick.1.' + old)
    assert K.STREAM_VIEW not in pad.props and not any(k.startswith(K.STREAM_ROWS) for k in pad.props)
    if reason == 'stopped':
        assert pad.actions == ['Dialog.Close(1145,true)']
    else:
        assert pad.props[K.FAILED_STREAM_PANEL] == pad.props[K.STREAM_PANEL_READ] == panel
        assert not pad.actions


def test_an_expired_pick_immediately_exposes_the_footer_fallback_even_under_repeat(pad):
    pad.panel('subtitle')
    pad.actor.session.accounts.is_current = lambda _: False
    presses(pad, '1', '1', 'settings')
    assert not pad.actions and pad.notices == ['changed']
    assert K.STREAM_VIEW not in pad.props
    assert pad.props[K.FAILED_STREAM_PANEL] == pad.props[K.STREAM_PANEL_READ] == pad.props[K.STREAM_PANEL]


def test_rapid_next_next_ok_cannot_apply_the_previous_pages_index(pad):
    pad.panel('subtitle')
    presses(pad, 'next', 'next', '1')
    assert 'Track 13' in pad.props[K.STREAM_ROWS + '1'] and not pad.actions
    presses(pad, '1', '1', '1')
    assert pad.actions == [('Player.SetSubtitle', dict(playerid=1, subtitle=13, enable=True)),
                           'Dialog.Close(1144,true)']


@pytest.mark.parametrize('action', ['find', 'delay', 'settings', 'toggle', '1'])
def test_a_burst_of_confirmations_consumes_the_popover_once(pad, action):
    pad.panel('subtitle')
    presses(pad, *([action] * 10))
    assert pad.actions.count('Dialog.Close(1144,true)') == 1
    assert len(pad.actions) == 2 and not pad.notices and not pad.osd._pending()


@pytest.mark.parametrize('fault', ['dropped_reply', 'no_ack'])
def test_unconfirmed_setter_never_replays_or_announces_success(pad, fault):
    rpc = pad.osd.rpc
    def unconfirmed(method, params):
        result = rpc(method, params)
        if method == 'Player.SetAudioStream':
            if fault == 'dropped_reply':
                raise RuntimeError('lost response')
            return None
        return result
    pad.osd.rpc = unconfirmed
    old = pad.panel('audio')
    presses(pad, '1', '1', '1')
    pad.notify('Other.BobbiPick.1.' + old)
    assert pad.actions == [('Player.SetAudioStream', dict(playerid=1, stream=1))]
    assert pad.notices == ['pending']
    assert K.STREAM_VIEW not in pad.props and pad.props[K.FAILED_STREAM_PANEL] == pad.props[K.STREAM_PANEL]


@pytest.mark.parametrize('transport', [False, True])
def test_process_audio_without_videoosd_uses_the_bound_bt_file(repeated_bt, transport):
    p = repeated_bt
    p.osd.rpc = kodi.rpc
    p.row['data'].pop('_osd', None)
    if transport:
        p.row['torrent_selection'] = 'transport:' + 'b' * 64
    p.audio_rows = [dict(index=0, codec='flac', channels=2), dict(index=1, codec='ac3', channels=6)]
    p.active.add('playerprocessinfo')
    p.notify('Other.BobbiProcessInfo')
    assert p.props[K.SOURCE_AUDIO] == 'FLAC 2ch · AC-3 6ch' and not p.props.get(K.TAP_SCOPE)
    p.row['data']['file_id'] += 1
    p.notify('Player.OnAVChange', 'xbmc')
    assert K.SOURCE_AUDIO not in p.props and not p.notices and not p.actions


@pytest.mark.parametrize('transport', [False, True])
def test_queryless_local_bt_rpc_allows_the_exact_replay_only(repeated_bt, transport):
    p = repeated_bt
    p.osd.rpc = kodi.rpc
    if transport:
        p.row['torrent_selection'] = 'transport:' + 'b' * 64
    p.open()
    p.panel('subtitle')
    context = p.actor.dispatch(dict(operation='subtitle_context'))
    assert list(context) == ['proof'] and len(context['proof']) == 64 and p.bare not in json.dumps(context)
    p.pick('1')
    assert p.actions[0] == ('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))


@pytest.mark.parametrize('change', ['reservation', 'item', 'request', 'origin', 'metadata', 'query'])
def test_a_bare_rpc_key_cannot_keep_a_changed_bt_selection_alive(repeated_bt, change):
    p = repeated_bt
    p.osd.rpc = kodi.rpc
    p.panel('audio')
    proof = p.actor.dispatch(dict(operation='video_context'))['proof']
    if change == 'reservation':
        p.row['torrent_selection'] = 'transport:' + 'f' * 64
    if change == 'item':
        p.state.item.getPath = lambda: p.bare
    if change == 'request':
        p.state.item.setProperty('bobbi.standard.request', '')
    if change == 'origin':
        p.projected = p.projected.replace('18762', '18763')
    if change == 'metadata':
        p.row['data']['file_id'] = 8
    if change == 'query':
        p.state.url = p.bare
    p.pick('1')
    assert not p.actions
    if change == 'reservation':
        assert p.actor.dispatch(dict(operation='video_context'))['proof'] != proof
    else:
        with pytest.raises(ValueError):
            p.actor.dispatch(dict(operation='video_context'))
