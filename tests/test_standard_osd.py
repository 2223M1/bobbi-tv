"""Stock 21 OSD through the real Kodi adapter and standard session, without a device."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from threading import Event, current_thread
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from bobbi_core.ui_properties import OsdProperties as K
from bobbi_platform import kodi, osd_media
from test_standard_product import product, selected, handoff

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'


def server_data(provider='emby'):
    account = dict(kind='emby_source', provider=provider, server_id='server', user_id='user',
                   source_id='c' * 32, generation='d' * 64)
    meta = dict(provider=provider, server_id='server', user_id='user', source_id='c' * 32,
                source_generation='d' * 64, item_id='item1', media_source_id='cutA',
                play_session_id='session-old', identity_mode='strong_etag', content_fingerprint='7' * 64)
    detail = dict(Id='item1', Name='A film', Type='Movie', RunTimeTicks=6000000000,
                  MediaSources=[
                      dict(Id='cutA', Name='Original', Protocol='File', RunTimeTicks=6000000000,
                           MediaStreams=[dict(Type='Audio', Codec='TrueHD', Profile='Atmos')],
                           Chapters=[dict(Name='Start', StartPositionTicks=0),
                                     dict(Name='Two', StartPositionTicks=2000000000)],
                           Markers=[dict(Type='Intro', StartPositionTicks=100000000, EndPositionTicks=300000000),
                                    dict(Type='Credits', StartPositionTicks=5500000000)]),
                      dict(Id='cutB', Name='Extended', Protocol='File', RunTimeTicks=7000000000)],
                  UserData=dict(PlaybackPositionTicks=888000000, Played=False))
    return account, meta, detail


@pytest.fixture
def pad(product, monkeypatch):
    from lib.services import standard_osd, osd_playback
    p, state = product.actor, product.state
    state.total, state.position = 600., 72.
    account, meta, detail = server_data()
    product.account.update(account)
    data = selected(product)
    data.update(_owned_source=meta, _osd=osd_media.server_projection(detail, 'cutA'),
                video_info=dict(title='Series', year=2024), title='Series', mode='movie',
                source_title='Series.2024', subtitles_path=['old.srt'])
    data.pop('tv_data', None)
    handoff(product, data)
    view = SimpleNamespace(actor=p, state=state, data=data, detail=detail, active=set(), reads=[], actions=[],
        notices=[], waits=[], profile=True, changed=False, pending=False, revoked=[], tempo='1.00', visible=True,
        sub=0, audio=0, choices=[], dialog=SimpleNamespace(), gui=current_thread(), seekable=True)
    p.host.check_profile = lambda: view.profile
    p.host.owner_work_pending = lambda: view.pending
    p.host._owner_wake = Event()
    p.host.wake_owner = p.host._owner_wake.set
    p.host.wait_for_work = lambda monitor, pending: monitor.waitForAbort(.1)
    p.host.source_streams = SimpleNamespace(revoke=view.revoked.append)
    p.host.root = Path('profile')
    p.host.dispatch = lambda *a: pytest.fail('Opening an OSD must never contact the server')
    tracks = [dict(index=i, language='eng', name='Track ' + str(i), codec='aac') for i in range(14)]
    view.audio_rows, view.sub_rows = deepcopy(tracks), deepcopy(tracks)
    view.audio_rows[0].update(name='Original · Dolby Atmos', codec='truehd')
    view.audio_rows[1].update(name='DTS:X', codec='dts')
    view.sub_rows[10].update(name='简体双语', language='zho')
    view.sub_rows[11].update(name='繁体', language='chi', isforced=True)
    view.sub_rows[12].update(name='other', language='eng', isimpaired=True)

    def rpc(method, params):
        if method.startswith('Player.Get'):
            view.reads.append(method)
        if method == 'Player.GetActivePlayers':
            return [dict(playerid=1, type='video')] if state.playing else []
        if method == 'Player.GetItem':
            return dict(item=dict(type='movie', file=state.url, title='Series', year=2024))
        if method == 'Player.GetProperties':
            return dict(audiostreams=view.audio_rows,
                        currentaudiostream=view.audio_rows[view.audio] if view.audio_rows else None,
                        subtitles=view.sub_rows, currentsubtitle={'index': view.sub}, subtitleenabled=view.visible,
                        totaltime=dict(hours=0, minutes=10, seconds=0, milliseconds=0))
        assert current_thread() is view.gui
        assert not method.startswith('Player.Bobi')
        assert params['playerid'] == 1
        if method == 'Player.SetAudioStream':
            view.audio = params['stream']
        if method == 'Player.SetTempo':
            view.tempo = f"{params['tempo']:.2f}"
        view.actions.append((method, params))
        return 'OK'

    def cond(name):
        if name.startswith('Window.IsActive('):
            return name[16:-1] in view.active
        if name == 'Player.SeekEnabled':
            return view.seekable
        if name.startswith('Player.Paused'):
            return state.paused
        if name.startswith('Player.TempoEnabled'):
            return not state.paused
        return False

    class Monitor:
        def bind_input(self, callback):
            self.on_input = callback

        def waitForAbort(self, seconds):
            view.waits.append(seconds)
            return False

    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    monkeypatch.setattr(xbmc, 'Monitor', Monitor, raising=False)
    monkeypatch.setattr(xbmc, 'getCondVisibility', cond)
    monkeypatch.setattr(xbmc, 'getInfoLabel', lambda key: view.tempo, raising=False)
    monkeypatch.setattr(xbmc, 'executebuiltin', view.actions.append, raising=False)
    monkeypatch.setattr(gui, 'Dialog', lambda: view.dialog, raising=False)
    monkeypatch.setattr(kodi, 'rpc', rpc)
    monkeypatch.setattr(osd_playback, '_notice', view.notices.append)
    view.skip_intro = True
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        get_setting=lambda key: key == 'skip_intro_enabled' and view.skip_intro))
    view.osd = standard_osd.attach(p, Monitor())
    assert view.osd is not None
    view.props = state.props

    def notify(message, sender='bobbi.osd'):
        view.osd.monitor.on_input(sender, message)
        view.osd.process()
    view.notify = notify

    def open_osd():
        view.active.add('videoosd')
        view.props.pop(K.TAP_SCOPE, None)
        view.props[K.TRANSPORT_SCOPE] = view.props[K.NEXT_SCOPE]
        notify('Other.BobbiRefresh')
        return view.props[K.TAP_SCOPE]
    view.open = open_osd

    def open_panel(kind):
        view.active.discard('1144')
        view.active.discard('1145')
        view.active.add('1144' if kind == 'subtitle' else '1145')
        token = view.props.pop(K.NEXT_STREAM_PANEL)
        view.props[K.STREAM_PANEL] = token
        notify('Other.BobbiTracks.' + kind + '.' + token)
        return view.props[K.STREAM_VIEW]
    view.panel = open_panel

    def drain():
        view.osd.worker.join(2)
        assert not view.osd.worker.is_alive()
        view.osd.process()
    view.drain = drain
    def tap(action):
        key = K.DECISION_SCOPE if action in ('stop_after', 'continue_next') else K.TAP_SCOPE
        notify('Other.BobbiTap.' + action + '.' + view.props[key])
    view.tap = tap
    view.pick = lambda action: notify('Other.BobbiPick.' + action + '.' + view.props[K.STREAM_VIEW])
    view.dialog.select = lambda *a: view.choices.pop(0)
    yield view
    view.osd.close()


def test_actual_owner_boot_has_zero_idle_reads_and_no_private_method_or_worker(pad):
    assert pad.props[K.RESIDENT] == 'true' and pad.props[K.MODE] == 'standard'
    before = deepcopy(pad.props)
    for _ in range(50):
        pad.osd.wait()
        pad.osd.process()
    assert pad.waits == [.1] * 50 and not pad.reads and not pad.actions
    assert before == pad.props and pad.osd.worker is None
    pad.open()
    assert pad.props[K.VERSIONS] == '2' and pad.props[K.AUDIO_BADGE] == 'Atmos'
    assert K.SOURCE_AUDIO not in pad.props and pad.props[K.CHAPTERS] and pad.props[K.MARKERS]
    assert not any('https://' in v or 'session-old' in v or 'cutA' in v for v in pad.props.values())
    assert not pad.actions and not pad.notices
    pad.notify('Other.BobbiHide')
    pad.osd.wait()
    assert pad.waits[-1] == .1 and K.AUDIO_BADGE not in pad.props
    pad.osd.close()
    assert K.RESIDENT not in pad.props and K.STOCK not in pad.props


@pytest.fixture
def cast(pad, tmp_path):
    service = SimpleNamespace(started=True, closed=False,
        server=SimpleNamespace(server_port=12345, token='f' * 64))
    queried = []
    cache = {f'/t/p/w185/{index}.jpg': tmp_path / f'cached{index}.jpg' for index in range(8)}

    def lookup(path):
        queried.append(path)
        return cache.get(path)

    service.cache = SimpleNamespace(cached_file=lookup, get=lambda *a: pytest.fail('No image requests'))
    pad.actor.host.images = service
    photos = []
    pad.state.item.tag.getActors = lambda: [SimpleNamespace(getThumbnail=lambda url=url: url) for url in photos]
    token = pad.open()
    assert not queried
    pad.active.add('1142')
    return SimpleNamespace(photos=photos, service=service, queried=queried, cache=cache,
        show=lambda: pad.notify('Other.BobbiCast.' + token),
        published=lambda: [v for k, v in sorted(pad.props.items()) if k.startswith(K.CAST_ART)])


def test_playing_cast_only_displays_existing_cached_public_art_without_urls_or_player_commands(pad, cast):
    local = f'http://127.0.0.1:12345/art/{cast.service.server.token}/w185/'
    public = 'https://image.tmdb.org/t/p/w185/'
    wrapped = 'image://https%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw185%2F3.jpg/'
    cast.photos.extend([None, '', '/private.jpg', 'file:///tmp/secret', 'https://example.org/art.jpg',
                        local.replace('12345', '12346') + '1.jpg', local.replace('f' * 64, 'e' * 64) + '1.jpg',
                        public + '../1.jpg', public + '1.jpg?token=secret', public + 'missing.jpg',
                        local + '2.jpg', public + '2.jpg', wrapped, public + '5.jpg',
                        local + '7.jpg', local + '6.jpg'])
    before = list(pad.reads)
    cast.show()
    assert cast.queried == [f'/t/p/w185/{name}.jpg' for name in ('missing', 2, 3, 5, 7)]
    assert cast.published() == [str(cast.cache[f'/t/p/w185/{i}.jpg']) for i in (2, 3, 5, 7)]
    assert pad.reads == before and not pad.actions and not pad.notices
    assert not any('://' in value or cast.service.server.token in value for value in pad.props.values())
    pad.notify('Player.OnStop', 'xbmc')
    assert not cast.published()


def test_long_cast_without_art_does_bounded_work_and_never_retries_at_idle(pad, cast):
    cast.photos.extend(f'https://image.tmdb.org/t/p/w185/missing{i}.jpg' for i in range(300))
    cast.show()
    for _ in range(30):
        pad.osd.process()
    assert len(cast.queried) == 16 and not cast.published() and not pad.actions and not pad.notices


@pytest.mark.parametrize('loss', ['file', 'profile', 'visit', 'panel', 'cache', 'service', 'unsupported'])
def test_missing_or_retired_cast_evidence_keeps_the_text_view_without_a_notice(pad, cast, loss):
    cast.photos.append('https://image.tmdb.org/t/p/w185/3.jpg')
    if loss == 'unsupported':
        del pad.state.item.tag.getActors
    elif loss == 'cache':
        cast.service.closed = True
    elif loss == 'visit':
        pad.open()
    else:
        def lookup(path):
            if loss == 'file':
                pad.state.url = '/another.mkv'
            elif loss == 'profile':
                pad.profile = False
            elif loss == 'panel':
                pad.active.discard('1142')
            elif loss == 'service':
                pad.actor.host.images = None
            return cast.cache[path]
        cast.service.cache.cached_file = lookup
    cast.show()
    assert not cast.published() and not pad.actions and not pad.notices


def test_speed_resume_cannot_pause_and_supported_tempo_cycle_is_unchanged(pad):
    pad.open()
    for action in ('resume', 'audio_delay', 'subtitle_delay', 'tempo', 'tempo', 'tempo'):
        pad.tap(action)
    pad.state.paused = True
    pad.tap('tempo')
    pad.tap('resume')
    assert pad.actions == [
        'Action(AudioDelay)', 'Action(SubtitleDelay)',
        *[('Player.SetTempo', dict(playerid=1, tempo=v)) for v in (1.25, 1.5, 1.)],
        ('Player.PlayPause', dict(playerid=1, play=True))]


@pytest.mark.parametrize('answer', ['0', '151', '599', '600', '999999', '', '-1', '1.2', '０'])
def test_time_tool_seeks_once_only_for_a_valid_absolute_second(pad, answer):
    pad.open()
    pad.dialog.numeric = lambda *_: answer
    pad.tap('seek')
    pad.drain()
    if answer in ('0', '151', '599'):
        minutes, seconds = divmod(int(answer), 60)
        target = dict(hours=0, minutes=minutes, seconds=seconds, milliseconds=0)
        assert pad.actions == [('Player.Seek', dict(playerid=1, value={'time': target}))]
    else:
        assert not pad.actions


def test_time_tool_rechecks_seek_capability_after_input(pad):
    pad.open()
    def numeric(*_):
        pad.seekable = False
        return '123'
    pad.dialog.numeric = numeric
    pad.tap('seek')
    pad.drain()
    assert not pad.actions
    pad.tap('seek')
    assert not pad.osd.worker


@pytest.mark.parametrize('change', ['account', 'file', 'tag', 'profile', 'replacement', 'retired',
                                    'same_file_reopened', 'old_visit', 'hidden'])
def test_old_transport_cannot_control_new_scope(pad, change):
    token = pad.open()
    if change == 'account':
        pad.actor.session.accounts.is_current = lambda _: False
    if change == 'file':
        pad.state.url = '/new.mkv'
    if change == 'tag':
        pad.state.item.setProperty('bobbi.standard.request', 'e' * 32)
    if change == 'profile':
        pad.profile = False
    if change == 'replacement':
        pad.props[K.STOCK] = 'another-owner'
    if change == 'retired':
        pad.notify('Player.OnStop', 'xbmc')
        pad.notify('Player.OnAVStart', 'xbmc')
    if change == 'same_file_reopened':
        pad.actor.player.onAVStarted()  # even if Monitor delivery is delayed
    if change == 'old_visit':
        assert pad.open() != token
    if change == 'hidden':
        pad.active.clear()
    for action in ('stop', 'seek_forward', 'toggle_pause', 'tempo', 'subtitle_delay', 'audio_delay', 'chapter_next'):
        pad.notify('Other.BobbiTap.' + action + '.' + token)
    assert not pad.actions
    if change == 'replacement':
        pad.osd.close()
        assert pad.props[K.STOCK] == 'another-owner'


def test_next_and_previous_seek_to_projected_cues(pad):
    pad.open()
    pad.tap('chapter_next')
    pad.tap('chapter_previous')
    assert [cmd[1]['value']['time'] for cmd in pad.actions] == [
        dict(hours=0, minutes=3, seconds=20, milliseconds=0),
        dict(hours=0, minutes=0, seconds=30, milliseconds=0)]
    pad.choices = [2]
    pad.tap('chapters')
    pad.drain()
    assert pad.actions[-1][1]['value']['time']['seconds'] == 30


@pytest.mark.parametrize('action', ['chapters', 'seek'])
@pytest.mark.parametrize('change', ['profile', 'file', 'retire', 'reopen', 'account', 'back'])
def test_blocking_modal_never_blocks_progress_or_rebases_late_choice(pad, action, change):
    pad.open()
    entered, release = Event(), Event()
    def blocking(*args):
        entered.set()
        assert release.wait(2)
        return '151' if action == 'seek' else 1
    pad.dialog.select = pad.dialog.numeric = blocking
    pad.tap(action)
    assert entered.wait(1)
    try:
        pad.state.position = 81.
        pad.actor.tick()
        assert pad.actor.session.current.clock.position == 81.
        if change == 'profile':
            pad.profile = False
        if change == 'file':
            pad.state.url = '/new.mkv'
        if change == 'retire':
            pad.notify('Player.OnStop', 'xbmc')
        if change == 'reopen':
            pad.open()
        if change == 'account':
            pad.actor.session.accounts.is_current = lambda _: False
        if change == 'back':
            pad.props.pop(K.TAP_SCOPE)
    finally:
        release.set()
    pad.drain()
    assert not pad.actions


def test_stream_popover_page_find_clear_and_choose_use_original_indices(pad):
    pad.open()
    old = pad.panel('subtitle')
    assert pad.props[K.STREAM_PAGED] == 'true'
    pad.pick('next')
    assert old != pad.props[K.STREAM_VIEW]
    assert 'Track 6' in pad.props[K.STREAM_ROWS + '0']
    pad.notify('Other.BobbiPick.2.' + old)
    assert not pad.actions
    pad.dialog.input = lambda *a: '中文'
    pad.pick('filter')
    pad.drain()
    assert '简体双语' in pad.props[K.STREAM_ROWS + '0']
    assert '繁体' in pad.props[K.STREAM_ROWS + '1']
    assert not pad.props[K.STREAM_ROWS + '2']
    pad.pick('clear')
    assert 'Track 0' in pad.props[K.STREAM_ROWS + '0']
    pad.pick('filter')
    pad.drain()
    pad.pick('1')
    assert pad.actions == [('Player.SetSubtitle', dict(playerid=1, subtitle=11, enable=True)), 'Dialog.Close(1144,true)']


def test_direct_audio_keymap_works_without_video_osd(pad):
    pad.panel('audio')
    pad.pick('1')
    assert pad.actions == [('Player.SetAudioStream', dict(playerid=1, stream=1)), 'Dialog.Close(1145,true)']


def test_track_columns_keep_raw_names_separate_from_language_and_do_not_guess_current(pad):
    from lib.services.osd_tracks import _row
    title = '中字 · 中文 · [B]双语[/B]  日本語  ' + '字幕' * 80
    track = dict(index=255, language='zh-Hans', name=title, codec='ass', isforced=True, isimpaired=True)
    row = _row(track, 255, True)
    assert row.current and row.language == '256   Chinese'
    assert row.detail.startswith('中字 · 中文 · ［B］双语［/B］ 日本語 字幕')
    assert row.detail.endswith(' · ASS · Forced · SDH') and len(row.detail) < 130
    assert row.caption == 'Current · ' + row.language + ' · ' + row.detail
    assert 'zh-hans' in row.search and '中文' in row.search
    unknown = _row(dict(index=0, language=None, name='  ', codec='https://private.invalid/tag'), False, False)
    assert not unknown.current and unknown.language == unknown.caption == '1   UND'
    assert unknown.detail == '' and 'private' not in unknown.search


def test_track_columns_refresh_together_on_each_page_filter_off_and_close(pad):
    prefix = K.STREAM_ROWS
    pad.sub = 13
    pad.panel('subtitle')
    assert pad.props[prefix + '1.Language'].startswith('14   ')
    assert pad.props[prefix + '1.Detail'] == 'Track 13 · AAC'
    assert pad.props[prefix + '1.Current'] == 'true'
    assert all(not pad.props[prefix + '2' + field] for field in ('', '.Language', '.Detail', '.Current'))
    pad.pick('prev')
    assert pad.props[prefix + '1.Detail'] == 'Track 7 · AAC'
    assert not any(pad.props[prefix + str(slot) + '.Current'] for slot in range(6))
    pad.dialog.input = lambda *a: 'unmatched'
    pad.pick('filter')
    pad.drain()
    assert pad.props[K.STREAM_VIEW] and pad.props[K.STREAM_STATUS]
    assert not any(value for key, value in pad.props.items() if key.startswith(prefix))
    pad.visible = False
    pad.panel('subtitle')
    assert pad.props[prefix + '0.Detail'] == 'Track 0 · AAC'
    assert not any(pad.props[prefix + str(slot) + '.Current'] for slot in range(6))
    pad.props.pop(K.STREAM_PANEL)
    pad.notify('Other.BobbiCloseTracks')
    assert not any(key.startswith(prefix) for key in pad.props)
    pad.panel('audio')
    assert 'Atmos' in pad.props[prefix + '0.Detail']
    pad.notify('Player.OnStop', 'xbmc')
    assert not any(key.startswith(prefix) for key in pad.props)
    assert not pad.actions


def test_track_columns_preserve_six_focus_targets_and_leave_the_footer_clear():
    skin = ET.parse(SKIN / 'Includes_OSD.xml')
    picker = skin.find("include[@name='StockStreamPicker']")
    group = picker.find(".//control[@id='2030']")
    rows = group.findall("include[@content='StockTrack']")
    assert [(item.findtext("param[@name='id']"), item.findtext("param[@name='slot']")) for item in rows] == [
        (str(2031 + i), str(i)) for i in range(6)]
    button, = skin.find("include[@name='StockTrack']/definition")
    assert button.get('type') == 'button' and button.get('id') == '$PARAM[id]'
    assert button.findtext('label') == '$PARAM[caption]'
    overlay = picker.find(".//include[@content='StockTrackLabels']/..")
    for field in ('left', 'top', 'width', 'height'):
        assert overlay.findtext(field) == group.findtext(field)
    outer = skin.find("include[@name='StockTrackLabels']/definition/control")
    assert outer.findtext('visible') == 'Control.IsVisible($PARAM[id])'
    assert outer.findtext('top') == '$PARAM[top]'
    assert int(button.findtext('width')) == int(outer.findtext('width')) == int(group.findtext('width'))
    height, gap = int(button.findtext('height')), int(group.findtext('itemgap'))
    assert int(outer.findtext('height')) == height and 6 * height + 5 * gap <= int(group.findtext('height'))
    assert [(item.findtext("param[@name='id']"), item.findtext("param[@name='slot']"),
             int(item.findtext("param[@name='top']"))) for item in overlay.findall("include")] == [
        (str(2031 + i), str(i), i * (height + gap)) for i in range(6)]
    normal, focused = outer.findall("include[@content='StreamRow']")
    assert normal.findtext("param[@name='visible']") == '!' + focused.findtext("param[@name='visible']")
    assert focused.findtext("param[@name='text']") == focused.findtext("param[@name='check']") == 'on_focus'
    assert focused.findtext("param[@name='caption']") == 'B31D1D1F'
    visual = skin.find("include[@name='StreamRow']/definition/control")
    assert visual.findtext("control[@type='label']/visible") == '!$EXP[StockFirstTrackReady]'
    columns = visual.find("control[@type='group']")
    assert columns.findtext('visible') == '$EXP[StockFirstTrackReady]'
    assert '.Current' in columns.findtext("control[@type='image']/visible")
    assert [label.findtext('label') for label in columns.findall("control[@type='label']")] == [
        '$INFO[Window(Home).Property(Bobbi.OSD.Row.$PARAM[slot].' + key + ')]' for key in ('Language', 'Detail')]
    end = 0
    for part in columns.findall('control'):
        left = int(part.findtext('left'))
        assert left > end
        end = left + int(part.findtext('width'))
        assert end < int(outer.findtext('width'))
        assert int(part.findtext('top', '0')) + int(part.findtext('height')) <= int(outer.findtext('height'))
        if part.get('type') == 'label':
            assert part.findtext("include[@condition='$PARAM[focused]']") == 'MotionLabel'


def test_signal_refresh_only_reports_the_active_track(pad):
    pad.open()
    pad.panel('audio')
    pad.pick('1')
    assert pad.props[K.AUDIO_BADGE] == 'DTS:X'
    pad.audio = 2
    pad.notify('Player.OnAVChange', 'xbmc')
    assert not pad.props[K.AUDIO_BADGE]
    assert K.SOURCE_AUDIO not in pad.props


@pytest.mark.parametrize('through_osd', [False, True])
def test_process_audio_owns_its_visit_and_refreshes_only_on_player_changes(pad, through_osd):
    if through_osd:
        pad.open()
        assert pad.props[K.AUDIO_BADGE] == 'Atmos'
    pad.audio = 2
    pad.active.add('playerprocessinfo')
    pad.notify('Other.BobbiProcessInfo')
    assert pad.props[K.SOURCE_AUDIO] == 'Atmos · DTS:X · TrueHD · DTS · AAC'
    assert not pad.props.get(K.PROCESS_AUDIO_BADGE)
    if through_osd:
        pad.active.remove('videoosd')
        pad.notify('Other.BobbiHide')
    assert pad.props[K.SOURCE_AUDIO] and not pad.osd.video
    before = list(pad.reads)
    for _ in range(20):
        pad.osd.process()
    assert before == pad.reads
    pad.audio = 1
    pad.notify('Player.OnAVChange', 'xbmc')
    assert pad.props[K.PROCESS_AUDIO_BADGE] == 'DTS:X'
    pad.audio_rows = [dict(index=0, codec='aac', channels=2, name='Atmos')]
    pad.audio = 0
    pad.notify('Player.OnAVChange', 'xbmc')
    assert pad.props[K.SOURCE_AUDIO] == 'AAC 2ch' and not pad.props.get(K.PROCESS_AUDIO_BADGE)
    pad.notify('Other.BobbiCloseInfo')
    assert not {K.PROCESS_AUDIO_BADGE, K.SOURCE_AUDIO}.intersection(pad.props)
    before = list(pad.reads)
    pad.notify('Player.OnAVChange', 'xbmc')
    assert before == pad.reads and not pad.actions and not pad.notices


@pytest.mark.parametrize('loss', ['path', 'profile', 'closed', 'rpc', 'invalid', 'stop'])
def test_process_audio_discards_a_retired_or_unreadable_table(pad, loss):
    pad.active.add('playerprocessinfo')
    pad.notify('Other.BobbiProcessInfo')
    assert pad.props[K.SOURCE_AUDIO] and pad.props[K.PROCESS_AUDIO_BADGE]
    rpc = pad.osd.rpc

    def changed(method, params):
        result = rpc(method, params)
        if method == 'Player.GetProperties':
            if loss == 'path':
                pad.state.url = '/other.mkv'
            elif loss == 'profile':
                pad.profile = False
            elif loss == 'closed':
                pad.active.clear()
            elif loss == 'rpc':
                raise RuntimeError()
            elif loss == 'invalid':
                result['audiostreams'] = [dict(index=0)] * 2
        return result

    pad.osd.rpc = changed
    pad.notify('Player.OnStop' if loss == 'stop' else 'Player.OnAVChange', 'xbmc')
    assert not {K.PROCESS_AUDIO_BADGE, K.SOURCE_AUDIO}.intersection(pad.props)
    assert not pad.notices and not pad.actions


def test_process_audio_on_an_external_file_cannot_reuse_the_previous_edition(pad):
    pad.active.add('playerprocessinfo')
    pad.audio_rows = [dict(index=0, codec='truehd', channels=8)]
    pad.notify('Other.BobbiProcessInfo')
    assert pad.props[K.SOURCE_AUDIO] == 'Atmos · TrueHD 8ch' and K.PROCESS_AUDIO_BADGE not in pad.props
    pad.actor.session.retire('EXTERNAL_PLAYBACK')
    pad.state.item.setProperty('bobbi.standard.request', '')
    pad.state.item.tag.ids.clear()
    pad.state.url = '/media/Atmos.DTS-X.mkv'
    pad.notify('Player.OnAVStart', 'xbmc')
    assert K.SOURCE_AUDIO not in pad.props
    pad.notify('Other.BobbiProcessInfo')
    assert pad.props[K.SOURCE_AUDIO] == 'TrueHD 8ch' and K.PROCESS_AUDIO_BADGE not in pad.props


@pytest.mark.parametrize('change', ['tracks', 'toggle', 'active', 'account', 'file', 'window', 'late_panel'])
def test_late_or_stale_track_never_applies_or_closes_another_dialog(pad, change):
    pad.open()
    old = pad.panel('subtitle')
    if change == 'tracks':
        pad.sub_rows[1]['language'] = 'kor'
    if change == 'toggle':
        pad.visible = not pad.visible
    if change == 'active':
        pad.sub = 4
    if change == 'account':
        pad.actor.session.accounts.is_current = lambda _: False
    if change == 'file':
        pad.state.url = '/new.mkv'
    if change == 'window':
        pad.active.discard('1144')
    if change == 'late_panel':
        pad.panel('audio')
    pad.notify('Other.BobbiPick.1.' + old)
    assert not pad.actions


def test_cancel_filter_keeps_tracks_and_stale_search_never_paints_over_audio(pad):
    pad.open()
    original = pad.panel('subtitle')
    pad.dialog.input = lambda *a: ''
    pad.pick('filter')
    pad.drain()
    assert pad.props[K.STREAM_VIEW] == original
    release = Event()
    pad.dialog.input = lambda *a: release.wait(2) and '中文'
    pad.pick('filter')
    token = pad.panel('audio')
    release.set()
    pad.drain()
    assert pad.props[K.STREAM_VIEW] == token
    assert 'Atmos' in pad.props[K.STREAM_ROWS + '0']


def test_remote_on_off_is_absolute_and_never_replayed(pad):
    pad.open()
    token = pad.panel('subtitle')
    for _ in range(2):
        pad.notify('Other.BobbiPick.toggle.' + token)
    assert pad.actions == [('Player.SetSubtitle', dict(playerid=1, subtitle='off')), 'Dialog.Close(1144,true)']


def test_modal_subtitle_search_ticket_is_ephemeral_and_url_free(pad):
    pad.open()
    pad.panel('subtitle')
    pad.pick('find')
    prefix = 'RunScript(script.bobbi.opensubtitles,bobbi_context='
    assert pad.actions[0] == 'Dialog.Close(1144,true)' and pad.actions[1].startswith(prefix)
    assert len(pad.actions[1][len(prefix):-1]) == 64 and 'https' not in pad.actions[1]


@pytest.mark.parametrize('tag,expected', [
    ('Dolby Atmos', 'Atmos'), ('truehd_atmos', 'Atmos'), ('eac3_atmos', 'Atmos'),
    ('DTS:X', 'DTS:X'), ('dtshd_ma_x', 'DTS:X'), ('dtsx', 'DTS:X'),
    ('TrueHD', ''), ('DTS-HD MA', ''), ('E-AC-3 7.1', ''), ('atmosphere', ''),
    ('DTS:X + Atmos', ''), ('https://example.invalid/Atmos', '')])
def test_object_audio_needs_actual_unambiguous_evidence(tag, expected):
    assert osd_media.audio_format(tag) == expected


def test_no_chapter_transplant_or_unsanitized_server_response(pad):
    d = pad.detail
    d['Chapters'] = [dict(StartPositionTicks=700000000, Name='other cut')]
    assert osd_media.server_projection(d, 'cutB')['chapters'] == []
    chapters = d['MediaSources'][0]['Chapters']
    chapters += [dict(StartPositionTicks=10000000, Name='https://host/token'),
                 dict(StartPositionTicks=True, Name='bad'), dict(StartPositionTicks=-1, Name='bad')]
    chapters += [dict(StartPositionTicks=50000000 + i*10000000, Name='测' * 200) for i in range(500)]
    hints = osd_media.server_projection(d, 'cutA')
    assert len(hints['chapters']) <= 80 and len(json.dumps(hints, ensure_ascii=False).encode()) < 4500
    assert 'bad' not in str(hints) and 'token' not in str(hints)
    assert osd_media.timeline(hints, 799) == ([], '', '')
    rows, chapters, markers = osd_media.timeline(hints, 600)
    for csv in (chapters, markers):
        ends = list(map(float, csv.split(',')))
        assert len(ends) % 2 == 0 and all(0 <= a < b <= 100 for a, b in zip(ends[::2], ends[1::2]))
    assert (30000, 'after_intro', '') in rows


def test_skin_hot_path_and_native_modal_controls_are_exclusive():
    root = ET.parse(SKIN / 'VideoOSD.xml')
    onloads = [item.text for item in root.findall('onload')]
    assert not any('SetProperty(Bobbi.OSD.TapScope' in s for s in onloads)
    reserve = 'SetProperty(Bobbi.OSD.TransportScope,$INFO[Window(Home).Property(Bobbi.OSD.NextScope)],Home)'
    assert onloads.index(reserve) < onloads.index('NotifyAll(bobbi.osd,BobbiRefresh)')
    assert root.findall('onload')[onloads.index(reserve)].get('condition') == '$EXP[StockOSD]'
    assert not any('RunScript' in s for s in onloads)
    assert [node.text for node in root.findall('onunload')] == [
        'ClearProperty(Bobbi.OSD.TapScope,Home)', 'ClearProperty(Bobbi.OSD.TransportScope,Home)',
        'NotifyAll(bobbi.osd,BobbiHide)']
    for name in ('custom_OptionsDialog', 'custom_PlaySpeed', 'VideoOSD'):
        panel = ET.parse(SKIN / (name + '.xml'))
        assert all('$EXP[StockOSD]' not in item.get('condition', '') for item in panel.iter('onclick'))
    for action in ('seek', 'chapters', 'find_subtitles'):
        assert any('BobbiTap.' + action + '.' in item.text for item in root.iter('onclick'))
    stock = ET.parse(SKIN / 'Includes_OSD.xml').find("include[@name='StockStreamPicker']")
    text = ET.tostring(stock, encoding='unicode')
    assert 'RunScript(script.bobbi.opensubtitles)' in text and 'ActivateWindow($PARAM[settings])' in text
    assert len(stock.findall(".//include[@content='StockTrack']")) == 6
    controls = stock.findall(".//include[@content='TextPill']")
    assert sum(int(x.findtext("param[@name='width']")) for x in controls) + 8 * (len(controls)-1) <= 652
    assert all('BobbiPick.' in x.findtext("param[@name='onclick']") for x in controls)


@pytest.fixture
def versions(pad, monkeypatch):
    from contextlib import nullcontext
    from bobbi_platform import emby_session, emby_version_resume

    pad.client = SimpleNamespace(_item=lambda _: pad.detail, _identity=lambda: None,
                                 session=SimpleNamespace(budget=lambda _: nullcontext()))
    pad.saved_user = dict(provider='emby', server_id='server', user_id='user')
    monkeypatch.setattr(emby_session, '_load_emby_client', lambda *a: (pad.client, pad.saved_user))
    monkeypatch.setattr(emby_version_resume, 'load', lambda *a, **kw: 38.0)
    pad.gateway_calls = []
    pad.opened = dict(url='http://127.0.0.1:12345/stream/' + 'f' * 32 + '/video.mkv',
                      mime='video/x-matroska', size=100000, identity_mode='strong_etag',
                      content_fingerprint='8' * 64, play_session_id='session-new')
    def gateway(action, body):
        assert action == 'source_stream_open'
        assert current_thread() is not pad.gui
        pad.gateway_calls.append(body)
        return pad.opened
    pad.actor.host.dispatch = gateway
    pad.choices = [0, 0]
    pad.open()
    return pad


@pytest.mark.parametrize('pick,offset', [(0, 38.), (1, 0), (2, 72.)])
def test_switch_opens_only_chosen_server_file_once_with_explicit_offset(versions, pick, offset):
    pad = versions
    pad.choices = [0, pick]
    pad.tap('versions')
    pad.drain()
    assert not pad.notices
    assert len(pad.gateway_calls) == 1
    request = pad.gateway_calls[0]
    assert request['selection']['media_source_id'] == 'cutB'
    assert request['selection']['kind'] == 'emby_file'
    assert len(pad.state.opened) == 2
    assert pad.state.opened[-1][0] == pad.opened['url']
    row = pad.actor.session.current
    assert row.state == 'submitted' and row.request_id == request['request_id']
    assert row.data['_owned_source']['play_session_id'] == 'session-new'
    assert row.data['_owned_source']['content_fingerprint'] == '8' * 64
    assert row.data['_resume_offset_seconds'] == offset
    assert row.data['_osd']['chapters'] == []
    assert 'subtitles_path' not in row.data
    assert not pad.revoked
    assert not pad.actions
    pad.tap('versions')
    assert len(pad.state.opened) == 2 and len(pad.gateway_calls) == 1


@pytest.mark.parametrize('mismatch', ['cancel', 'cancel_start', 'different_account', 'duplicate', 'replaced',
                                       'bad_gateway', 'late_profile', 'late_item', 'owner_busy'])
def test_switch_leaves_old_selection_and_progress_alone_on_cancel_failure_or_stale(versions, mismatch):
    pad = versions
    before = deepcopy(pad.state.saved)
    if mismatch == 'cancel':
        pad.choices = [-1]
    elif mismatch == 'cancel_start':
        pad.choices = [0, -1]
    elif mismatch == 'different_account':
        pad.saved_user['user_id'] = 'B'
    elif mismatch == 'duplicate':
        pad.detail['MediaSources'][1]['Id'] = 'cutA'
    elif mismatch == 'replaced':
        pad.detail['MediaSources'][0]['Id'] = 'gone'
    elif mismatch == 'bad_gateway':
        pad.opened['url'] = 'https://unverified.example/video.mkv'
    pad.tap('versions')
    pad.osd.worker.join(2)
    if mismatch == 'late_profile':
        pad.profile = False
    elif mismatch == 'late_item':
        pad.state.url = '/new.mkv'
    elif mismatch == 'owner_busy':
        pad.pending = True
    pad.drain()
    assert len(pad.state.opened) == 1 and pad.state.saved == before
    assert pad.actor.session.current.state == 'playing'
    assert pad.actor.session.current.request_id == pad.data['request_id']
    assert not pad.actions
    assert pad.revoked == [row['request_id'] for row in pad.gateway_calls]


def test_unknown_player_result_is_not_replayed_or_revoked(versions, monkeypatch):
    pad = versions
    def lost(_, url, item):
        pad.state.opened.append((url, item))
        raise TimeoutError('lost')
    monkeypatch.setattr(sys.modules['xbmc'].Player, 'play', lost)
    pad.tap('versions')
    pad.drain()
    assert len(pad.state.opened) == 2 and not pad.revoked
    assert pad.actor.session.current.state == 'submitted'
    assert 'OSD_VERSION_SUBMISSION_UNKNOWN' in pad.state.reports
    pad.tap('versions')
    assert len(pad.state.opened) == 2


@pytest.mark.parametrize('stage', ['prompt', 'reading', 'seek_dialog'])
def test_no_ready_stream_leaks_after_user_returns(versions, stage):
    pad = versions
    def choose(*args):
        if (stage == 'prompt' and len(pad.choices) == 2) or (stage == 'seek_dialog' and len(pad.choices) == 1):
            pad.props.pop(K.TAP_SCOPE)
        return pad.choices.pop(0)
    pad.dialog.select = choose
    if stage == 'reading':
        original = pad.actor.host.dispatch
        def close_during_read(*args):
            pad.props.pop(K.TAP_SCOPE)
            return original(*args)
        pad.actor.host.dispatch = close_during_read
    pad.tap('versions')
    pad.drain()
    assert len(pad.state.opened) == 1 and pad.actor.session.current.state == 'playing'
    assert pad.revoked == [row['request_id'] for row in pad.gateway_calls]


def test_inflight_worker_cannot_overwrite_a_renewed_profile_or_leave_a_stream_alive(versions):
    pad = versions
    pad.tap('versions')
    pad.osd.worker.join(2)
    pad.props[K.STOCK] = 'new-owner'
    pad.osd.close()
    assert pad.props[K.STOCK] == 'new-owner'
    assert pad.revoked == [pad.gateway_calls[0]['request_id']]
    assert len(pad.state.opened) == 1


def test_quick_close_and_reopen_recovers_without_a_script_or_previous_selection(pad):
    # Kodi closed the first popover after consuming the seed but before
    # the resident had an opportunity to post the next one.
    first = pad.props.pop(K.NEXT_STREAM_PANEL)
    pad.props[K.STREAM_PANEL] = 'opening'
    pad.active.add('1144')
    pad.notify('Other.BobbiTracks.audio.' + first)
    assert not pad.actions and K.STREAM_VIEW not in pad.props
    pad.notify('Other.BobbiTracks.subtitle.opening')
    assert pad.props[K.STREAM_PANEL] == pad.props[K.STREAM_PANEL_READ] != 'opening'
    assert pad.props[K.STREAM_VIEW] and pad.props[K.NEXT_STREAM_PANEL]
    pad.props.pop(K.STREAM_PANEL)
    pad.active.clear()
    pad.notify('Other.BobbiCloseTracks')
    assert not pad.osd._pending()
    assert K.STREAM_VIEW not in pad.props
    assert not pad.actions


def test_delayed_intro_command_rechecks_clock_and_ignores_skin_positions(pad):
    pad.open()
    assert pad.props[K.INTRO_START] == '10' and pad.props[K.INTRO_END] == '30'
    pad.props[K.INTRO_END] = '99999'
    for now in (0, 9.99, 30., 100.):
        pad.state.position = now
        pad.tap('skip_intro')
    assert not pad.actions
    pad.state.position = 10.25
    pad.tap('skip_intro')
    assert pad.actions == [('Player.Seek', dict(playerid=1, value={
        'time': dict(hours=0, minutes=0, seconds=30, milliseconds=0)}))]


def test_bookmarks_are_still_available_with_server_chapters(pad):
    pad.open()
    pad.dialog.select = lambda _, labels: len(labels) - 1
    pad.tap('chapters')
    pad.drain()
    assert pad.actions == ['ActivateWindow(videobookmarks)']


def test_actual_stock_fallback_confirmation_does_not_stop_a_replacement(pad, monkeypatch):
    from lib.services import osd_playback
    from bobbi_platform import playback_client
    binding = SimpleNamespace(is_current=lambda: pad.profile, require_current=lambda: None)
    def call(action, body):
        assert action == 'standard_playback'
        return pad.actor.dispatch(body)
    monkeypatch.setattr(playback_client, 'capture_transport', lambda: (binding, None, call))
    def change(*args):
        assert args[2:] in (('取消', '停止播放'), ('Cancel', 'Stop'))
        pad.actor.player.onAVStarted()
        return True
    pad.dialog.yesno = change
    visible = pad.osd.kodi.getCondVisibility
    monkeypatch.setattr(pad.osd.kodi, 'getCondVisibility',
                        lambda name: name == 'Skin.HasSetting(BobbiConfirmStop)' or visible(name))
    osd_playback.run('confirm_stop')
    assert pad.notices == ['rejected'] and pad.actions == ['Dialog.Close(1126,true)']
    pad.dialog.yesno = lambda *_: True
    osd_playback.run('confirm_stop')
    assert pad.actions[-1] == ('Player.Stop', {'playerid': 1})


def test_one_stale_or_overflowing_notification_cannot_create_background_work(pad):
    pad.open()
    for sender in ('xbmc', 'forged'):
        pad.notify('Other.BobbiTap.chapter_next.' + pad.props[K.TAP_SCOPE], sender)
    for _ in range(40):
        pad.osd.notify('bobbi.osd', 'Other.BobbiTap.chapter_next.' + '0' * 32)
    assert len(pad.osd.events) == 12
    pad.osd.process()
    assert not pad.osd.events and not pad.actions and not pad.osd.worker


def test_fel_mel_and_source_audio_are_independent_of_language_or_extension():
    root = ET.parse(SKIN / 'Variables.xml')
    layer = root.find("variable[@name='BobbiEnhancementLayer']")
    assert [n.text for n in layer] == ['FEL', 'MEL']
    for value, marker in zip(layer, ('Full', 'Minimum')):
        expr = value.get('condition')
        assert 'Player.Process(video.dovi.el.type)' in expr and marker in expr
        assert 'Filename' not in expr and 'profile' not in expr
    codec = root.find("variable[@name='AudioCodecLabel']")
    assert all('AudioLanguage' not in n.get('condition', '') for n in codec)
    process = (SKIN / 'DialogPlayerProcessInfo.xml').read_text('utf8')
    assert '$VAR[BobbiEnhancementLayer]' in process and '$VAR[BobbiSpatialAudio,' in process
    dialog = ET.fromstring(process)
    assert 'ClearProperty(Bobbi.OSD.SourceAudio,Home)' in [s.text for s in dialog.findall('onload')]
    rows = {node.findtext("param[@name='label']"): node
            for node in dialog.findall(".//include[@content='OSDTelemetryRow']")}
    source = rows['$LOCALIZE[31988]']
    assert source.findtext("param[@name='value']") == '$INFO[Window(Home).Property(Bobbi.OSD.SourceAudio)]'
    visible = source.findtext("param[@name='visible']")
    assert 'videoosd' not in visible.lower() and 'Player.HasVideo' in visible and K.SOURCE_AUDIO in visible
    current = rows['$LOCALIZE[31884]'].findtext("param[@name='value']")
    assert 'VideoPlayer.AudioChannels' in current and K.SOURCE_AUDIO not in current
    assert rows['$LOCALIZE[31945]'].findtext("param[@name='value']") == '$VAR[BobbiActiveAudioPath]'
    assert 'Player.Passthrough' in root.find("variable[@name='BobbiSampleLayout']/value").get('condition')
    assert root.find("variable[@name='BobbiSampleBits']/value").get('condition') == (
        'Integer.IsGreater(Player.Process(audiobitspersample),0)')
    spatial = root.find("variable[@name='BobbiSpatialAudio']")
    assert spatial.find("value[@condition='Window.IsVisible(playerprocessinfo)']").text == (
        '$INFO[Window(Home).Property(Bobbi.OSD.ProcessAudioBadge)]')
    # Amlogic exposes the display format even with no file loaded. Never
    # present it as the bit depth of the H.264 / HEVC source.
    assert process.index('Player.Process(amlogic.displaymode)') < process.index('Player.Process(amlogic.pixformat)')
    assert 'Skin.String(netspeed)' not in process and 'System.Memory(free)' in process
    assert '$VAR[BobbiVideoCodec]' in process
    codec = ET.parse(SKIN / 'Variables.xml').find("variable[@name='BobbiVideoCodec']")
    assert codec[0].get('condition') == 'Integer.IsGreater(Player.Process(video.bit.depth),0)'
    assert codec[-1].text == '$INFO[VideoPlayer.VideoCodec]'


@pytest.mark.parametrize('outcome', ['accept', 'cancel', 'switched', 'hidden', 'profile'])
def test_yatse_confirm_bridge_never_reuses_a_previous_vote(pad, outcome, monkeypatch):
    visible = pad.osd.kodi.getCondVisibility
    monkeypatch.setattr(pad.osd.kodi, 'getCondVisibility',
                        lambda name: name == 'Skin.HasSetting(BobbiConfirmStop)' or visible(name))
    pad.active.add('1126')
    seed = pad.props[K.NEXT_SCOPE]
    release = Event()
    pad.dialog.yesno = lambda *a: release.wait(2) and outcome != 'cancel'
    pad.notify('Other.BobbiConfirm.' + seed)
    if outcome == 'switched':
        pad.state.url = '/other.mkv'
    elif outcome == 'hidden':
        pad.active.discard('1126')
        pad.open()
    elif outcome == 'profile':
        pad.profile = False
    release.set()
    pad.drain()
    assert pad.actions[0] == 'Dialog.Close(1126,true)'
    if outcome == 'accept':
        assert pad.actions[1:] == [('Player.Stop', {'playerid': 1})]
    else:
        assert len(pad.actions) == 1


@pytest.mark.parametrize('kind,action,effect', [('audio', 'delay', 'Action(AudioDelay)'),
                                                ('subtitle', 'delay', 'Action(SubtitleDelay)'),
                                                ('audio', 'settings', 'ActivateWindow(OSDAudioSettings)'),
                                                ('subtitle', 'settings', 'ActivateWindow(OSDSubtitleSettings)')])
def test_native_sliders_and_settings_do_not_wait_for_modal_close_animation(pad, kind, action, effect):
    pad.open()
    pad.panel(kind)
    pad.pick(action)
    window = '1144' if kind == 'subtitle' else '1145'
    assert pad.actions == [f'Dialog.Close({window},true)', effect]


def test_switch_does_not_inherit_missing_server_baseline(versions):
    pad = versions
    pad.detail.pop('UserData')
    pad.actor.session.current.data['_owned_source'].update(initial_ticks='8900', initial_played='1')
    pad.tap('versions')
    pad.drain()
    meta = pad.actor.session.current.data['_owned_source']
    assert meta['media_source_id'] == 'cutB'
    assert 'initial_ticks' not in meta and 'initial_played' not in meta


def test_wait_uses_host_event_and_loses_no_tap_before_or_during_wait(pad):
    from bobbi_platform.host import Host
    from threading import Thread

    host = pad.actor.host
    host.wait_for_work = Host.wait_for_work.__get__(host)
    token = pad.open()
    entered, armed = Event(), Event()
    waits = []
    class Probe:
        def clear(self):
            armed.clear()
        def set(self):
            armed.set()
        def wait(self, timeout):
            waits.append(timeout)
            entered.set()
            assert armed.wait(2)

    host._owner_wake = Probe()
    host.wake_owner = Host.wake_owner.__get__(host)
    def send():
        pad.osd.notify('bobbi.osd', 'Other.BobbiTap.chapter_next.' + token)
    send()
    assert not pad.osd.wait() and not waits
    pad.osd.process()
    writer = Thread(target=lambda: entered.wait(2) and send())
    writer.start()
    try:
        assert not pad.osd.wait() and waits == [.099]
        pad.osd.process()
        target = dict(hours=0, minutes=3, seconds=20, milliseconds=0)
        assert pad.actions == [('Player.Seek', dict(playerid=1, value={'time': target}))] * 2
        assert pad.waits == [.001, .001]
    finally:
        entered.set()
        writer.join(2)


def test_external_video_allows_native_taps_but_cannot_borrow_a_servers_versions(pad):
    pad.actor.session.retire('EXTERNAL_PLAYBACK')
    pad.state.item.setProperty('bobbi.standard.request', '')
    pad.state.item.tag.ids.clear()
    pad.state.url = '/media/external.mkv'
    pad.open()
    assert K.VERSIONS not in pad.props and K.CHAPTERS not in pad.props
    pad.state.paused = True
    pad.tap('resume')
    pad.tap('versions')
    assert pad.actions == [('Player.PlayPause', dict(playerid=1, play=True))]
    assert pad.osd.worker is None


def test_skip_intro_preference_is_checked_before_display_and_again_at_tap(pad):
    pad.skip_intro = False
    pad.state.position = 11
    pad.open()
    assert K.INTRO_START not in pad.props
    pad.skip_intro = True
    pad.open()
    assert K.INTRO_START in pad.props
    pad.skip_intro = False
    pad.tap('skip_intro')
    assert not pad.actions


@pytest.mark.parametrize('event', ['Player.OnAVStart', 'Player.OnStop', 'reopen'])
def test_onload_and_refresh_can_be_separated_by_an_owner_turn(pad, monkeypatch, event):
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: 12901, raising=False)
    pad.active.add('videoosd')
    seed = pad.props[K.TRANSPORT_SCOPE] = pad.props[K.NEXT_SCOPE]
    if event == 'reopen':
        pad.notify('Other.BobbiRefresh')
        pad.props.pop(K.TAP_SCOPE)
        pad.osd.notify('bobbi.osd', 'Other.BobbiHide')
    else:
        pad.notify(event, 'xbmc')
    pad.notify('Other.BobbiRefresh')
    ticket = pad.props[K.TRANSPORT_SCOPE]
    assert ticket == pad.props[K.TAP_SCOPE] != seed
    pad.notify('Other.BobbiTap.transport_next.' + seed)
    assert not pad.actions
    pad.notify('Other.BobbiTap.transport_next.' + ticket)
    assert [action for action, _ in pad.actions] == ['Player.Seek']


def test_open_and_first_tap_delivered_with_av_start_are_not_lost(pad):
    # Kodi can deliver both announcements in one owner wait. The unconsumed
    # token belongs to the new popup. An older active visit must still retire.
    previous = pad.open()
    first = pad.props[K.NEXT_SCOPE]
    pad.osd.notify('xbmc', 'Player.OnAVStart')
    pad.props.pop(K.TAP_SCOPE, None)
    pad.osd.notify('bobbi.osd', 'Other.BobbiRefresh')
    pad.osd.notify('bobbi.osd', 'Other.BobbiTap.chapter_previous.' + previous)
    pad.osd.notify('bobbi.osd', 'Other.BobbiTap.chapter_next.' + first)
    pad.osd.process()
    target = dict(hours=0, minutes=3, seconds=20, milliseconds=0)
    assert pad.actions == [('Player.Seek', dict(playerid=1, value={'time': target}))]
    assert pad.props[K.NEXT_SCOPE] not in (previous, first)


@pytest.mark.parametrize('action', ['transport_previous', 'transport_next'])
@pytest.mark.parametrize('state', ['queue', 'nonseekable', 'covered', 'closing', 'movie_covered'])
def test_transport_retains_native_queue_and_respects_the_visible_window(pad, monkeypatch, action, state):
    cond = pad.osd.kodi.getCondVisibility
    monkeypatch.setattr(pad.osd.kodi, 'getCondVisibility', lambda key:
                        state != 'movie_covered' if key == 'Integer.IsGreater(Playlist.Length(video),1)' else cond(key))
    top = 11144 if state.endswith('covered') else 12901
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: top, raising=False)
    pad.seekable = state != 'nonseekable'
    pad.open()
    if state == 'closing':
        pad.active.clear()
    pad.tap(action)
    command = 'PlayerControl(Next)' if action.endswith('next') else 'PlayerControl(Previous)'
    assert pad.actions == ([command] if state in ('queue', 'nonseekable') else [])


@pytest.mark.parametrize('kind,number', [('audio', 1145), ('subtitle', 1144)])
@pytest.mark.parametrize('order', ['loaded', 'opening', 'after', 'monitor_first', 'monitor_then_open'])
def test_av_start_reads_the_top_track_dialog_once_without_replaying_input(pad, monkeypatch, kind, number, order):
    old_scope = pad.open()
    pad.active.add(str(number))
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: 10000 + number, raising=False)
    notify = pad.osd.notify
    if order == 'loaded':
        old_view = pad.panel(kind)
        notify('bobbi.osd', 'Other.BobbiPick.1.' + old_view)
    else:
        old_view = 'e' * 32
        panel = pad.props.pop(K.NEXT_STREAM_PANEL)
        pad.props[K.STREAM_PANEL] = panel
        message = 'Other.BobbiTracks.' + kind + '.' + panel
        if order in ('opening', 'monitor_first'):
            notify('bobbi.osd', message)
    pad.reads.clear()
    notify('bobbi.osd', 'Other.BobbiTap.chapter_next.' + old_scope)
    notify('xbmc', 'Player.OnAVStart')
    if order in ('after', 'monitor_then_open'):
        notify('bobbi.osd', message)
    if order.startswith('monitor_'):
        pad.actor.tick()
        pad.osd.process()
        assert K.STREAM_VIEW not in pad.props
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    pad.osd.process()
    assert pad.props[K.STREAM_PANEL_READ] == pad.props[K.STREAM_PANEL]
    assert pad.props[K.STREAM_VIEW] != old_view and pad.props[K.STREAM_ROWS + '1']
    assert pad.props.get(K.NEXT_STREAM_PANEL) and not pad.props.get(K.TAP_SCOPE)
    pad.notify('Other.BobbiPick.1.' + old_view)
    pad.notify('Other.BobbiTap.chapter_next.' + old_scope)
    assert pad.reads.count('Player.GetProperties') == 1
    assert not pad.actions and not pad.notices and not pad.osd._pending()
    pad.pick('1')
    assert pad.actions[0][0] == ('Player.SetAudioStream' if kind == 'audio' else 'Player.SetSubtitle')


@pytest.mark.parametrize('loss', ['covered', 'closing', 'different_file', 'revoked', 'stop'])
def test_av_start_never_restores_an_unavailable_track_dialog(pad, monkeypatch, loss):
    pad.panel('audio')
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId',
                        lambda: 10103 if loss == 'covered' else 11145, raising=False)
    if loss == 'closing':
        pad.active.clear()
    elif loss == 'different_file':
        pad.state.url += '.replacement'
    elif loss == 'revoked':
        pad.actor.session.accounts.is_current = lambda _: False
    pad.reads.clear()
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    pad.notify('Player.OnStop' if loss == 'stop' else 'Player.OnAVStart', 'xbmc')
    assert K.STREAM_VIEW not in pad.props and 'Player.GetProperties' not in pad.reads
    assert not pad.actions and not pad.notices


@pytest.mark.parametrize('loss', ['cover', 'unload', 'stop', 'owner'])
def test_delayed_player_callback_cannot_restore_a_retired_panel(pad, monkeypatch, loss):
    top = [11144]
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId', lambda: top[0], raising=False)
    old = pad.panel('subtitle')
    pad.reads.clear()
    pad.notify('Player.OnAVStart', 'xbmc')
    assert not pad.osd._pending() and not pad.reads and K.STREAM_VIEW not in pad.props
    if loss == 'cover':
        top[0] = 10103
    elif loss == 'unload':
        pad.notify('Other.BobbiCloseTracks')
    elif loss == 'stop':
        pad.notify('Player.OnStop', 'xbmc')
    else:
        pad.props[K.STOCK] = 'another-owner'
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    pad.osd.process()
    pad.notify('Other.BobbiPick.1.' + old)
    assert K.STREAM_VIEW not in pad.props and not pad.reads and not pad.actions


def test_no_sdr_or_layer_claim_when_signal_evidence_is_absent():
    variables = ET.parse(SKIN / 'Variables.xml')
    assert 'VideoPlayer.HdrType' in variables.findtext("expression[@name='BobbiHasHDRInfo']")
    source = variables.find("variable[@name='BobbiSourceHDR']/value")
    assert source.get('condition') == 'String.IsEmpty(Player.Process(video.source.hdr.type))'
    assert source.text == '$VAR[HDRLabel]'
    rules = variables.find("variable[@name='HDRLabel']")
    fallback = {row.get('condition'): row.text for row in rules if 'VideoPlayer.HdrType' in row.get('condition', '')}
    assert fallback['String.IsEqual(VideoPlayer.HdrType,hdr10)'] == 'HDR10'
    assert fallback['$EXP[ProcessNativeDV] | String.IsEqual(VideoPlayer.HdrType,dolbyvision)'] == '$LOCALIZE[31799]'
    for name in ('HDRLabel', 'BobbiEnhancementLayer'):
        values = variables.find(f"variable[@name='{name}']")
        assert all(value.get('condition') or not value.text for value in values)


@pytest.mark.parametrize('kind,top', [('audio', 11145), ('subtitle', 11144)])
def test_stock_track_panel_uses_topmost_id_and_a_single_bracketed_file_read(pad, monkeypatch, kind, top):
    current = [top]
    gui = sys.modules['xbmcgui']
    monkeypatch.setattr(gui, 'getCurrentWindowDialogId', lambda: current[0], raising=False)
    def skin_lock(_):
        pytest.fail('an independent track panel need not wait on a skin expression')
    monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility', skin_lock)
    pad.panel(kind)
    assert pad.reads == ['Player.GetActivePlayers', 'Player.GetItem', 'Player.GetProperties', 'Player.GetItem']
    assert pad.props[K.STREAM_ROWS + '0'].startswith(('当前', 'Current'))
    assert not pad.props[K.STREAM_ROWS + '1'].startswith(('当前', 'Current'))
    current[0] = 10103  # An unrelated input window covers the previous panel.
    pad.pick('1')
    assert not pad.actions


def test_file_changes_between_stock_player_and_table_cannot_offer_a_pick(pad):
    old = pad.osd.rpc
    reads = []
    def replace(method, params):
        value = old(method, params)
        if method == 'Player.GetItem':
            reads.append(method)
            if len(reads) > 1:
                value['item']['file'] = '/media/other.mkv'
        return value
    pad.osd.rpc = replace
    token = pad.props.pop(K.NEXT_STREAM_PANEL)
    pad.props[K.STREAM_PANEL] = token
    pad.active.add('1144')
    pad.notify('Other.BobbiTracks.subtitle.' + token)
    assert K.STREAM_VIEW not in pad.props
    assert pad.props[K.FAILED_STREAM_PANEL] == token and not pad.actions


def test_idle_video_adds_no_wait_subdivisions_or_kodi_reads(pad):
    pad.notify('Player.OnAVStart', 'xbmc')
    assert pad.actor.host._owner_wake.is_set()
    pad.actor.host._owner_wake.clear()
    for _ in range(20):
        assert not pad.osd.wait()
    assert pad.waits == [.1] * 20 and not pad.reads and not pad.actions
    assert not pad.actor.host._owner_wake.is_set()
    pad.notify('Player.OnStop', 'xbmc')
    assert pad.actor.host._owner_wake.is_set()
    assert not pad.osd.wait() and pad.waits[-1] == .1


def test_managed_osd_uses_existing_monitor_and_unregisters_before_its_visit_ends(pad, monkeypatch):
    from lib.services import standard_osd
    pad.osd.close()
    callbacks = []
    bound = SimpleNamespace(bind_input=callbacks.append)
    class NoExtraMonitors:
        def __init__(self):
            pytest.fail('A second native monitor would register redundant playback callbacks')
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', NoExtraMonitors)
    controls = standard_osd.attach(pad.actor, bound)
    assert controls.monitor is bound
    callbacks[0]('xbmc', 'Player.OnAVStart')
    assert controls.generation == 1
    controls.close()
    assert callbacks[1] is None and len(callbacks) == 2
    callbacks[0]('xbmc', 'Player.OnAVStart')
    assert controls.generation == 1


@pytest.mark.parametrize('name,codec,count,expected', [
    ('FLAC · Silence A - FLAC 5.1(side)', 'flac', 6, 'FLAC 5.1(side) · Silence A'),
    ('TrueHD · Silence B - TrueHD 5.1(side)', 'truehd', 6, 'TrueHD 5.1(side) · Silence B'),
    ('PCM · Silence C - 0 channels', 'pcm_s24le', 2, 'PCM · 2 ch · Silence C'),
    ('Silence A - AAC-LC stereo', 'aac', 2, 'AAC-LC stereo · Silence A'),
    ('Commentary - AAC 5.1', 'aac', 2, 'AAC · 2 ch · Commentary - AAC 5.1'),
    ('DTS:X', 'dts', 6, 'DTS · 6 ch · DTS:X'),
    ('TrueHD Atmos', 'truehd', 8, 'TrueHD · 8 ch · TrueHD Atmos'),
    ('FLAC', 'flac', 6, 'FLAC · 6 ch'),
    ('https://private.invalid/TITLE', 'aac', 0, 'AAC'),
])
def test_stock_audio_caption_compacts_only_matching_kodi_evidence(pad, name, codec, count, expected):
    from lib.services.osd_tracks import _row
    track = dict(index=2,language='chi',name=name,channels=count,codec=codec)
    old = deepcopy(track)
    row = _row(track,2,False,audio=True)
    assert row.index == 2 and row.caption == '当前 · 3   中文 · ' + expected
    assert row.language == '3   中文' and row.detail == expected and row.current
    assert codec in row.search and 'private.invalid' not in row.search and track == old
    if '://' not in name:
        assert name.casefold() in row.search
    if '0 channels' in name:
        assert '0 channels' in _row(track, 1, True).caption


@pytest.mark.parametrize('action,position,expected', [
    ('chapter_next',2.918,10), ('chapter_previous',9.983,0), ('chapter_previous',17.,10),
    ('chapter_next',9.983,None), ('chapter_next',15.,None),
])
def test_native_chapter_uses_current_video_clock_even_if_demuxer_is_ahead(pad,monkeypatch,action,position,expected):
    pad.actor.session.current.data.pop('_osd',None)
    pad.state.total, pad.state.position = 24.021, position
    pad.open()
    labels = {'Player.Chapters':'0.00000,41.63024','Player.ChapterCount':'02'}
    monkeypatch.setattr(pad.osd.kodi,'getInfoLabel',labels.__getitem__)
    pad.tap(action)
    assert pad.actions == ([] if expected is None else [
        ('Player.Seek', dict(playerid=1, value={'time': dict(hours=0,minutes=0,seconds=expected,milliseconds=0)}))])


def test_clock_mark_read_cannot_cross_a_late_video_change(pad,monkeypatch):
    pad.actor.session.current.data.pop('_osd',None)
    pad.open()
    def moved(key):
        pad.state.url='/another-item.mkv'
        return '02' if key=='Player.ChapterCount' else '0.00000,50.00000'
    monkeypatch.setattr(pad.osd.kodi,'getInfoLabel',moved)
    pad.tap('chapter_next')
    assert not pad.actions


@pytest.fixture
def paused_local(pad, monkeypatch):
    from bobbi_platform import local_sidecars
    from lib.services import standard_osd
    clock = [100.]
    monkeypatch.setattr(standard_osd, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    data = pad.actor.session.current.data
    data.pop('_osd', None)
    data['url'] = pad.state.url = '/storage/test.mkv'
    pad.state.total, pad.state.position, pad.state.paused = 24.021, 2.5, True
    pad.open()
    pad.labels = {'Player.Chapters': '0.00000,41.63024', 'Player.ChapterCount': '02',
                  'Player.Process(videodecoder)': 'am-h264'}
    monkeypatch.setattr(pad.osd.kodi, 'getInfoLabel', pad.labels.__getitem__)
    monkeypatch.setattr(local_sidecars, 'local_chapters', lambda *_: (10500,))
    def tick(dt):
        clock[0] += dt
        pad.osd.process()
    pad.tick = tick
    return pad


@pytest.mark.parametrize('forward', [True, False])
def test_paused_aml_flush_rechecks_two_frames_and_corrects_only_once(paused_local, forward):
    p = paused_local
    p.state.position = 2.5 if forward else 10.495
    p.tap('chapter_next' if forward else 'chapter_previous')
    ms = 10500 if forward else 0
    p.actor.player.onPlayBackSeek(ms, 0)
    p.state.position = 20.854 if forward else 10.438
    p.tick(.179)
    assert len(p.actions) == 1 and p.osd.chapter.sample < 0
    p.tick(.03)
    p.tick(.06)
    assert len(p.actions) == 1
    p.tick(.05)
    assert p.osd.chapter is None
    p.actor.player.onPlayBackSeek(ms, 0)
    p.tick(.18)
    p.tick(.16)
    assert len(p.actions) == 2 and p.actions[0] == p.actions[1]
    method, data = p.actions[0]
    assert method == 'Player.Seek'
    t = data['value']['time']
    assert t['seconds']*1000+t['milliseconds'] == ms


@pytest.mark.parametrize('event', ['native_ok','undershoot','unacknowledged','delayed','new_seek','same_seek',
                                    'different_target','another_key','resume','new_file','another_profile',
                                    'another_scope','close','new_playback','moving','stale','hidden','stopped'])
def test_no_old_chapter_correction_after_a_new_intent_or_uncertain_frame(paused_local, event):
    p = paused_local
    p.tap('chapter_next')
    if event not in ('unacknowledged', 'delayed'):
        p.actor.player.onPlayBackSeek(9000 if event == 'different_target' else 10500, 0)
    p.state.position = {'native_ok':10.438, 'undershoot':.021}.get(event, 20.854)
    p.tick(.22)
    if event == 'delayed':
        p.actor.player.onPlayBackSeek(10500, 0)
    if event in ('new_seek', 'same_seek'):
        p.actor.player.onPlayBackSeek(20000 if event == 'new_seek' else 10500, 0)
    if event == 'another_key':
        p.tap('chapter_next')
    if event == 'resume':
        p.state.paused = False
    if event == 'new_file':
        p.state.url = '/storage/something-else.mkv'
    if event == 'another_profile':
        p.profile = False
    if event == 'another_scope':
        p.props[K.TAP_SCOPE] = 'f' * 32
    if event == 'close':
        p.osd.close()
    if event == 'new_playback':
        p.actor.player.onAVStarted()
    if event == 'moving':
        p.state.position = 21.3
    if event == 'hidden':
        p.active.clear()
    if event == 'stopped':
        p.state.playing = False
    p.tick(1. if event == 'stale' else .11)
    p.tick(.15)
    assert p.osd.chapter is None and len(p.actions) == 1 and not p.notices


@pytest.mark.parametrize('mode', ['playing', 'software', 'unknown_mount'])
def test_do_not_watch_normal_playback_or_unverified_files(paused_local, monkeypatch, mode):
    from bobbi_platform import local_sidecars
    p = paused_local
    if mode == 'playing':
        p.state.paused = False
    if mode == 'software':
        p.labels['Player.Process(videodecoder)'] = 'ff-h264'
    if mode == 'unknown_mount':
        monkeypatch.setattr(local_sidecars, 'local_chapters', lambda *_: ())
    p.tap('chapter_next')
    assert p.osd.chapter is None and len(p.actions) == 1
    assert p.actions[0][1]['value']['time']['milliseconds'] == (0 if mode == 'unknown_mount' else 500)


@pytest.mark.parametrize('revoke', ['seek', 'busy', 'resume', 'profile'])
def test_handoff_during_final_chapter_read_cannot_rearm_the_old_command(paused_local, monkeypatch, revoke):
    p = paused_local
    p.tap('chapter_next')
    p.actor.player.onPlayBackSeek(10500, 0)
    p.state.position = 20.854
    p.tick(.21)
    read = p.osd.kodi.getCondVisibility
    checks = []
    def changed(key):
        if key.startswith('Player.Seeking'):
            checks.append(key)
            if len(checks) == 1:
                return False
            if revoke == 'seek':
                p.actor.player.onPlayBackSeek(5000, 0)
            if revoke == 'resume':
                p.osd.notify('xbmc', 'Player.OnResume')
            if revoke == 'profile':
                p.profile = False
            return revoke == 'busy'
        return read(key)
    monkeypatch.setattr(p.osd.kodi, 'getCondVisibility', changed)
    p.tick(.11)
    p.tick(.25)
    assert len(checks) == 2 and p.osd.chapter is None and len(p.actions) == 1 and not p.notices


def test_a_second_key_waiting_in_the_same_input_batch_retires_the_first_check(paused_local):
    p = paused_local
    for action in ('chapter_next', 'resume'):
        p.osd.notify('bobbi.osd', 'Other.BobbiTap.' + action + '.' + p.props[K.TAP_SCOPE])
    p.osd.process()
    p.actor.player.onPlayBackSeek(10500, 0)
    p.state.position = 20.854
    p.tick(.22)
    p.tick(.12)
    assert p.osd.chapter is None and len(p.actions) == 2 and not p.notices


def test_failed_binding_leaves_only_the_stock_fallback_enabled(pad, monkeypatch):
    pad.active.add('videoosd')
    pad.props.pop(K.TAP_SCOPE, None)
    pad.props[K.TRANSPORT_SCOPE] = pad.props[K.NEXT_SCOPE]
    monkeypatch.setattr(pad.actor.player, 'getPlayingFile', lambda: 'https://another.invalid/video')
    pad.notify('Other.BobbiRefresh')
    assert not pad.props.get(K.TAP_SCOPE)
    assert not pad.props.get(K.TRANSPORT_SCOPE)
    assert not pad.osd.visit.scope


def test_default_remote_back_stops_once_without_a_dialog(pad):
    pad.active.add('1126')
    seed = pad.props[K.NEXT_SCOPE]
    pad.dialog.yesno = lambda *a: pytest.fail('unexpected modal')
    pad.notify('Other.BobbiConfirm.' + seed)
    pad.notify('Other.BobbiConfirm.' + seed)
    assert pad.actions.count(('Player.Stop', {'playerid': 1})) == 1
    assert pad.osd.worker is None
