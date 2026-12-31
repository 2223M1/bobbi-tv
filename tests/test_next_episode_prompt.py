"""Exercise the stock owner, ListItem, Kodi callbacks and scoped remote input."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core.next_episode_summary import NextPrompt
from bobbi_core.ui_properties import OsdProperties as K
from test_standard_osd import pad
from test_standard_product import handoff, product, selected


ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / 'addons/skin.bobbi.cinema/1080p'


@pytest.fixture
def episodes(product, pad, monkeypatch):
    """Use the real resident OSD and a fixed sequence of prepared episodes."""
    from lib.services import startup_tracks

    # Startup preferences can independently send Player.SetSubtitle on AV
    # start. Keep the remote command log exclusive to the tested interaction.
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: None)
    monkeypatch.setattr(startup_tracks, '_audio', lambda: None)
    monkeypatch.setattr(pad.osd.gui, 'getCurrentWindowDialogId',
                        lambda: 12901 if 'videoosd' in pad.active else 0, raising=False)
    actor, state, session = product.actor, product.state, product.actor.session
    settings = dict(cinema_continuity_enabled=True, autoscrape_next_episode=False,
                    playnext_threshold='1')
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=settings.get))
    session.next_policy = product.module._next_enabled
    state.total, state.position = 1000., 10.
    calls = []

    def load(current, cancelled):
        assert not cancelled()
        calls.append(deepcopy(current))
        current.reply.proof = EpisodeProof('115', recheck=True)
        episode = current.media['tv_data']['episode'] + 1
        return dict(request_id=f'{episode:032x}', _account=deepcopy(current.media['_account']),
                    url=f'https://media.example/{episode}.mkv', mode='tv', ids={'tmdb_id': 123},
                    tv_data={'season': 1, 'episode': episode}, selection_policy='exact',
                    file_evidence='AUTO_VERIFIED_FILE',
                    prepared_version_key='b'*64, prepared_source_info_hash='c'*40,
                    video_context={'selected': {'torrent_file_id': episode}})

    session.next_loader = load

    def manual(letter='b', **extra):
        data = selected(product, letter)
        data.update(ids={'tmdb_id': 123}, prepared_source_info_hash='c'*40,
                    prepared_version_key='b'*64)
        data.update(extra)
        state.position = 10.
        handoff(product, data)
        actor.player.onAVStarted()
        actor.tick()
        assert session.current.next_episode.auto_count is None
        return data

    def settle():
        if session.worker:
            session.worker.join(1)
            assert not session.worker.is_alive()
            actor.tick()

    def move(position):
        state.position = position
        actor.tick()
        settle()

    def finish():
        move(999.5)
        state.playing = False
        actor.player.onPlayBackEnded()
        actor.tick()
        settle()
        product.clock[0] += .3
        actor.tick()
        assert state.saved[-1]['terminal_reason'] == 'NATURAL_EOF'
        assert not any(k.startswith(K.NEXT_PREFIX) for k in state.props)

    def start_child(count, *, report=True):
        row = session.current
        assert row.state == 'submitted'
        state.url, state.item = state.opened[-1]
        state.playing, state.position = True, 1.
        actor.tick()
        assert row.state == 'submitted' and session.current.next_episode.auto_count == count - 1
        if report:
            actor.player.onAVStarted()
            actor.tick()
            assert session.current.next_episode.auto_count == count

    state.opened.clear()  # The OSD fixture originally played an unrelated film.
    manual()
    return SimpleNamespace(actor=actor, view=pad, state=state, settings=settings, calls=calls,
                           props=state.props, session=session, manual=manual, move=move,
                           finish=finish, child=start_child, clock=product.clock)


@pytest.mark.parametrize('case', ['no_sample', 'one', 'static', 'gap', 'early_end', 'double_end',
                                  'rewind', 'pause', 'stop', 'error', 'stale_end', 'expired', 'disabled'])
def test_exact_end_seek_keeps_the_bookmark_and_never_synthesizes_completion(episodes, case):
    e = episodes
    e.move(600)
    source = e.session.current
    events = []
    e.session.observer = events.append
    if case == 'stale_end':
        e.actor.player.onPlayBackEnded()
    e.actor.player.onPlayBackSeek(1000000, 400000)
    if case not in ('no_sample', 'stale_end'):
        for _ in range(4 if case == 'static' else 1):
            e.clock[0] += .1
            e.move(1000)
    if case == 'gap':
        e.state.total = 0
        e.actor.tick()
    if case == 'rewind':
        e.actor.player.onPlayBackSeek(90000, -910000)
        e.move(1000)  # The old clock survived one more tick.
    if case == 'pause':
        e.actor.player.onPlayBackPaused()
    if case == 'disabled':
        e.settings['cinema_continuity_enabled'] = False
    if case == 'expired':
        e.clock[0] += 5
    if case in ('stop', 'error'):
        getattr(e.actor.player, 'onPlayBackStopped' if case == 'stop' else 'onPlayBackError')()
        e.actor.tick()
        e.clock[0] += .8
    if case == 'early_end':
        e.actor.player.onPlayBackEnded()
        e.actor.tick()
    e.state.playing = False
    if case not in ('stale_end', 'early_end'):
        e.actor.player.onPlayBackEnded()
    if case == 'double_end':
        e.actor.player.onPlayBackEnded()
    for elapsed in (0, .1, .3, 1):
        e.clock[0] += elapsed
        e.actor.tick()
        if e.session.worker:
            e.session.worker.join(1)
    expected = case in ('no_sample', 'one', 'static', 'gap', 'early_end', 'double_end')
    assert len(e.state.opened) == 1 + expected
    saved = [row for row in e.state.saved if row['request_id'] == source.request_id]
    assert all(not row['completed'] and row['current_time'] <= 600 for row in saved)
    assert all(event['position'] <= 600 for event in events)
    if expected:
        assert saved[-1]['terminal_reason'] == 'STOP' and saved[-1]['current_time'] == 600
        assert len([event for event in events if event['event'] == 'TERMINAL']) == 1


@pytest.mark.parametrize('case', ['matched', 'missed_frame', 'slow', 'rpc', 'late_open', 'stale_control',
                                  'lost_sample', 'paused', 'stop', 'error', 'changed', 'disable', 'expired',
                                  'rewind', 'after_stop', 'quota', 'zero', 'returns', 'stale_landing',
                                  'read_error', 'idle_gap', 'early_remote', 'focus_only',
                                  'late_seek', 'late_pause', 'late_av', 'late_frame', 'drift',
                                  'rounded_then_script', 'fresh_drag'])
def test_a_slow_end_drag_is_an_input_decision_not_a_watched_clock(episodes, monkeypatch, case):
    e = episodes
    e.state.total = 1480.94
    e.move(3.336 if case == 'late_frame' else 3.538)
    row = e.session.current
    condition = e.view.osd.kodi.getCondVisibility
    tip = True

    def visible(key):
        if key == 'Control.HasFocus(87) + !System.IdleTime(1)':
            return case not in ('rpc', 'early_remote')
        if key == 'Control.IsVisible(6687)':
            return tip and case != 'focus_only'
        return condition(key)
    monkeypatch.setattr(e.view.osd.kodi, 'getCondVisibility', visible)
    if case != 'late_open':
        e.view.open()
    if case == 'stale_control':
        e.props.pop(K.DECISION_SCOPE, None)
    if case == 'after_stop':
        e.view.tap('stop_after')
    if case == 'quota':
        row.next_episode.auto_count = 1
    if case in ('rounded_then_script', 'fresh_drag'):
        # A native gesture 128ms short of the end still displays 100%.
        e.actor.player.onPlayBackSeek(1480812, 1477274)
        e.clock[0] += .11
        e.move(3.538)
        e.view.osd.process()
        if case == 'fresh_drag':
            tip = False
            e.clock[0] += 1.5
            e.move(3.538)
            e.view.osd.process()
            tip = True
    e.actor.player.onPlayBackSeek(1480940, 1477401 if case == 'late_frame' else 1477402)
    for i in range(73):
        e.clock[0] += .31 if case == 'slow' else .11
        if i == 9:
            if case == 'late_open':
                e.view.open()
            elif case == 'lost_sample':
                e.clock[0] += 4
            elif case == 'paused':
                e.actor.player.onPlayBackPaused()
            elif case == 'changed':
                e.actor.player.onAVChange()
            elif case == 'rewind':
                e.actor.player.onPlayBackSeek(3500, -1477440)
            elif case == 'disable':
                e.settings['cinema_continuity_enabled'] = False
            elif case == 'read_error':
                with monkeypatch.context() as temp:
                    def missing():
                        raise RuntimeError('old playback clock unavailable')
                    temp.setattr(e.actor.player, 'getTime', missing)
                    e.actor.tick()
            elif case == 'idle_gap':
                e.state.playing = False
                e.actor.tick()
                e.state.playing = True
        position = 3.539 if case == 'drift' and i == 11 else 3.538
        e.move(0 if case == 'zero' and i == 11 else position)
        e.view.osd.process()
    if case != 'missed_frame':
        for _ in range(40 if case == 'stale_landing' else 1):
            e.clock[0] += .11
            e.move(1480.94)
    if case == 'returns':
        e.move(3.538)
    if case == 'expired':
        e.clock[0] += 60
    if case == 'early_remote':
        e.actor.player.onPlayBackEnded()
        e.actor.tick()
    e.clock[0] += .099
    e.state.playing = False
    if case == 'stop':
        e.actor.player.onPlayBackStopped()
    elif case == 'error':
        e.actor.player.onPlayBackError()
    if case != 'early_remote':
        e.actor.player.onPlayBackEnded()
    if case in ('late_seek', 'late_pause', 'late_av'):
        e.actor.tick()
        if case == 'late_seek':
            e.actor.player.onPlayBackSeek(1000, -1479940)
        elif case == 'late_pause':
            e.actor.player.onPlayBackPaused()
        else:
            e.actor.player.onAVChange()
    for _ in range(5):
        e.actor.tick()
        if e.session.worker:
            e.session.worker.join(1)
        e.clock[0] += .1
    assert not any(s['completed'] for s in e.state.saved)
    automatic = case in ('matched', 'slow', 'missed_frame', 'late_frame', 'fresh_drag')
    assert len(e.state.opened) == 1 + automatic
    if case in ('rpc', 'stale_control', 'late_open', 'early_remote', 'focus_only', 'rounded_then_script'):
        assert row.recovery.episode and row.recovery.episode[1].detail == 'confirm_tail'
    if automatic:
        assert e.state.saved[-1]['current_time'] == 3.538
        assert e.state.saved[-1]['terminal_reason'] == 'STOP'


@pytest.mark.parametrize('hold', [.4, 3.2, 89.5])
@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('early_event', [False, True])
def test_a_repeated_tail_clock_cannot_renew_completion(episodes, hold, resume, early_event):
    e = episodes
    for position in (997, 997.5, 998):
        e.clock[0] += .5
        e.move(position)
    # A live demuxer can report the same valid time while it waits for data.
    # These are separate successful reads, not one sample followed by a gap.
    for _ in range(8):
        e.clock[0] += hold / 8
        e.move(998)
    if resume:
        e.clock[0] += .5
        e.move(998.5)
    e.state.playing = early_event
    e.actor.player.onPlayBackEnded()
    e.actor.tick()
    e.state.playing = False
    for _ in range(4):
        e.clock[0] += .1
        e.actor.tick()
        if e.session.worker:
            e.session.worker.join(1)
    expected = resume or hold < 3
    assert any(record['completed'] for record in e.state.saved) == expected
    assert len(e.state.opened) == (2 if expected else 1)


@pytest.mark.parametrize('after', ['idle', 'advance', 'late', 'error', 'stop', 'stream_changed'])
def test_early_natural_end_requires_prior_motion_then_immediate_matching_idle(episodes, after):
    e = episodes
    for position in (998, 998.5, 999):
        e.clock[0] += .5
        e.move(position)
    e.actor.player.onPlayBackEnded()
    e.actor.tick()
    assert not e.state.saved[-1]['completed']
    if after == 'advance':
        e.clock[0] += .25
        e.move(999.25)
    elif after == 'late':
        e.clock[0] += 10
    elif after == 'stream_changed':
        e.actor.player.onAVChange()
    elif after in ('error', 'stop'):
        getattr(e.actor.player, 'onPlayBackStopped' if after == 'stop' else 'onPlayBackError')()
    e.state.playing = False
    e.actor.tick()
    assert e.state.saved[-1]['completed'] == (after == 'idle')


@pytest.mark.parametrize('rewind', [False, True])
@pytest.mark.parametrize('landing', [False, True])
def test_native_clock_can_advance_before_the_seek_lands(episodes, landing, rewind):
    e = episodes
    e.state.total = 60
    e.move(.909)
    e.clock[0] += .524
    e.actor.player.onPlayBackSeek(60000, 58888)
    if rewind:
        e.actor.player.onPlayBackSeek(30000, -30000)
    e.move(1.111)
    e.clock[0] += .505
    if landing:
        e.move(60)
    e.state.playing = False
    e.actor.player.onPlayBackEnded()
    e.actor.tick()
    if e.session.worker:
        e.session.worker.join(1)
    e.clock[0] += .3
    e.actor.tick()
    assert not e.state.saved[-1]['completed'] and e.state.saved[-1]['current_time'] <= 1.111
    assert len(e.state.opened) == (1 if rewind else 2)


@pytest.mark.parametrize('signal', ['stop', 'error', 'cancel', 'pending', 'closing', 'duplicate'])
def test_autoplay_claim_checks_for_input_received_while_building_the_listitem(episodes, monkeypatch, signal):
    from bobbi_platform import kodi
    e = episodes
    make_item = kodi.make_item
    row = e.session.current

    def build(*args):
        item = make_item(*args)
        if signal == 'pending':
            e.view.pending = True
        elif signal == 'cancel':
            e.actor.dispatch(dict(operation='cancel', request_id=row.request_id))
        elif signal == 'closing':
            e.actor.host.stopping.set()
        else:
            getattr(e.actor.player, 'onPlayBack' + dict(stop='Stopped', error='Error', duplicate='Ended')[signal])()
        return item

    monkeypatch.setattr(kodi, 'make_item', build)
    e.finish()
    assert len(e.state.opened) == 1 + int(signal == 'duplicate')


def test_paused_native_seek_wrap_to_zero_cannot_erase_the_bookmark(episodes):
    e = episodes
    e.move(600)
    e.actor.player.onPlayBackSeek(1000000, 400000)
    e.actor.player.onPlayBackPaused()
    e.state.paused = True
    e.move(1000)
    e.clock[0] += 15
    e.move(0)
    e.state.playing = False
    e.actor.player.onPlayBackStopped()
    e.actor.tick()
    assert e.state.saved[-1]['current_time'] == 600 and len(e.state.opened) == 1


def test_failed_seek_does_not_suppress_subsequent_progress(episodes):
    e = episodes
    e.move(600)
    e.actor.player.onPlayBackSeek(1000000, 400000)
    e.clock[0] += 6
    e.move(605)
    e.state.playing = False
    e.actor.player.onPlayBackStopped()
    e.actor.tick()
    assert e.state.saved[-1]['current_time'] == 605
    assert not e.state.saved[-1]['completed']


@pytest.mark.parametrize('rewind', [False, True])
def test_late_endpoint_after_buffering_or_rewind_is_not_a_watched_episode(episodes, rewind):
    e = episodes
    e.move(600)
    e.actor.player.onPlayBackSeek(1000000, 400000)
    if rewind:
        e.actor.player.onPlayBackSeek(600000, -400000)
    e.actor.tick()
    e.clock[0] += 4
    e.move(600.2)
    e.move(1000)
    e.state.playing = False
    e.actor.player.onPlayBackEnded()
    e.actor.tick()
    assert e.state.saved[-1]['current_time'] < 601 and not e.state.saved[-1]['completed']
    assert len(e.state.opened) == 1


def test_rejected_end_seek_still_allows_playing_through_the_tail(episodes):
    e = episodes
    e.move(993)
    e.actor.player.onPlayBackSeek(1000000, 7000)
    e.actor.tick()
    for pos in range(994, 1000):
        e.clock[0] += 1
        e.move(pos)
    e.finish()
    assert len(e.state.opened) == 2


@pytest.mark.parametrize('invalid', ['pause_first', 'track_first', 'late_track', 'chapter', 'wrong_start',
                                    'rewind_late_tail', 'old_keeps_playing', 'rejected', 'wrong_duration'])
def test_skip_requires_the_same_live_clock_until_the_matching_end(episodes, invalid):
    e = episodes
    e.move(600)
    player = e.actor.player
    if invalid == 'pause_first':
        player.onPlayBackPaused()
    if invalid == 'track_first':
        player.onAVChange()
    player.onPlayBackSeek(1000000, 100000 if invalid == 'wrong_start' else 400000)
    if invalid == 'late_track':
        player.onPlayBackEnded()
        e.actor.tick()
        player.onAVChange()
    if invalid == 'chapter':
        player.onPlayBackSeekChapter(2)
    if invalid == 'rewind_late_tail':
        player.onPlayBackSeek(600000, -400000)
        e.move(600)
        e.move(1000)
    if invalid == 'old_keeps_playing':
        for i in range(1, 6):
            e.clock[0] += .2
            e.move(600 + i * .2)
    if invalid == 'rejected':
        e.move(810)
    if invalid == 'wrong_duration':
        e.state.total = 2000
        e.move(1000)
    e.state.playing = False
    if invalid != 'late_track':
        player.onPlayBackEnded()
    for _ in range(4):
        e.clock[0] += .35
        e.actor.tick()
        if e.session.worker:
            e.session.worker.join(1)
    assert len(e.state.opened) == 1 and not any(row['completed'] for row in e.state.saved)


@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('case', ['open', 'back', 'reopen', 'reopen_tap', 'stop', 'new_av', 'profile', 'old_visit'])
def test_transport_can_arrive_before_the_pause_owner_wakes(episodes, monkeypatch, direction, case):
    e = episodes
    e.manual('c', tv_data=dict(season=1, episode=12))
    e.state.paused = True
    e.move(600)
    view, calls = e.view, []
    monkeypatch.setattr(e.session, 'change_episode', lambda request, step: calls.append((request, step)))
    previous = view.open()
    notify = lambda name: view.osd.notify('bobbi.osd', 'Other.Bobbi' + name)
    e.props.pop(K.TAP_SCOPE)
    seed = e.props[K.TRANSPORT_SCOPE] = e.props[K.NEXT_SCOPE]
    key = 'Tap.transport_previous.' if direction < 0 else 'Tap.transport_next.'
    notify('Refresh')
    notify(key + (previous if case == 'old_visit' else seed))
    if case in ('back', 'reopen', 'reopen_tap'):
        e.props.pop(K.TRANSPORT_SCOPE)
        notify('Hide')
        if case == 'back':
            view.active.clear()
        else:
            e.props[K.TRANSPORT_SCOPE] = e.props[K.NEXT_SCOPE]
            notify('Refresh')
            if case == 'reopen_tap':
                notify(key + seed)
    if case in ('stop', 'new_av'):
        view.osd.notify('xbmc', 'Player.OnStop' if case == 'stop' else 'Player.OnAVStart')
    if case == 'profile':
        view.profile = False
    view.osd.process()
    expected = [(e.session.current.request_id, direction)] if case in ('open', 'reopen_tap') else []
    assert calls == expected and not view.actions
    if case == 'stop':
        assert K.TRANSPORT_SCOPE not in e.props
    if case == 'new_av':
        assert e.props[K.TRANSPORT_SCOPE] == e.props[K.TAP_SCOPE] != seed
        view.notify('Other.Bobbi' + key + seed)
        assert not calls


@pytest.mark.parametrize('repeat', [1, 9, 10, 11, 24])
@pytest.mark.parametrize('split', [False, True])
def test_back_and_reopen_survive_a_burst_of_previous_episode_taps(episodes, monkeypatch, repeat, split):
    e = episodes
    e.manual('c', tv_data=dict(season=1, episode=12))
    e.move(600)
    view, calls = e.view, []
    monkeypatch.setattr(e.session, 'change_episode', lambda request, step: calls.append(step))
    view.active.add('videoosd')
    seed = e.props[K.TRANSPORT_SCOPE] = e.props[K.NEXT_SCOPE]
    notify = lambda command: view.osd.notify('bobbi.osd', 'Other.Bobbi' + command)
    notify('Refresh')
    if split:
        # The second onload already ran on the GUI thread. The owner
        # processes the first Refresh before receiving Tap, Hide, Refresh.
        view.osd.process()
    for _ in range(repeat):
        notify('Tap.transport_previous.' + seed)
    notify('Hide')
    notify('Refresh')
    notify('Tap.transport_next.' + seed)
    assert len(view.osd.events) <= 12
    view.osd.process()
    assert calls == [1]


def test_unbound_toolbar_tap_cannot_cross_a_replacement_before_monitor_av(episodes, monkeypatch):
    e = episodes
    e.manual('c', tv_data=dict(season=1, episode=12))
    e.move(600)
    e.view.notify('Player.OnAVStart', 'xbmc')
    e.view.active.add('videoosd')
    seed = e.props[K.TRANSPORT_SCOPE] = e.props[K.NEXT_SCOPE]
    e.manual('d', tv_data=dict(season=1, episode=11))
    e.move(10)
    calls = []
    monkeypatch.setattr(e.session, 'change_episode', lambda request, step: calls.append((request, step)))
    e.view.osd.notify('bobbi.osd', 'Other.BobbiRefresh')
    e.view.notify('Other.BobbiTap.transport_next.' + seed)
    assert not calls and e.props[K.TRANSPORT_SCOPE] == e.props[K.TAP_SCOPE] != seed
    e.view.tap('transport_previous')
    assert calls == [(e.session.current.request_id, -1)]


@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('case', ['playing', 'paused', 'back', 'closing', 'closing_item', 'stop', 'disabled', 'duplicate', 'track',
                                  'account', 'item_failed', 'lost_reply', 'late_end', 'idle', 'monitor'])
def test_toolbar_owns_one_verified_change_until_back_stop_or_handoff(episodes, monkeypatch, direction, case):
    from bobbi_platform import kodi
    e = episodes
    e.manual('c', tv_data=dict(season=1, episode=12))
    e.state.paused = case == 'paused'
    e.settings['cinema_continuity_enabled'] = case != 'disabled'
    e.move(999.5 if case in ('late_end', 'idle', 'monitor') else 600)
    source = e.session.current
    before = len(e.state.opened)
    e.view.open()
    if case == 'playing':
        e.view.tap('stop_after')
    call, release, entered = [], Event(), Event()
    target = 12 + direction

    def find(current, cancelled):
        call.append(current.intent.direction)
        assert current.intent.final
        entered.set()
        assert release.wait(2)
        return dict(request_id='d'*32, _account=deepcopy(current.media['_account']),
                    mode='tv', ids=current.media['ids'], tv_data=dict(season=1, episode=target),
                    selection_policy='exact', url=f'https://media.example/{target}.mkv',
                    subtitles_path=[f'/captions/{target}.zh.ass'])

    def fail(*a):
        raise RuntimeError('before sending')

    def close_osd():
        # The native top dialog remains 12901 until WindowClose has finished.
        monkeypatch.setattr(e.view.osd.gui, 'getCurrentWindowDialogId', lambda: 12901)
        e.view.active.clear()

    if case == 'item_failed':
        monkeypatch.setattr(kodi, 'make_item', fail)
    elif case == 'closing_item':
        make = kodi.make_item
        def close_after_build(*args):
            item = make(*args)
            close_osd()
            return item
        monkeypatch.setattr(kodi, 'make_item', close_after_build)
    elif case == 'lost_reply':
        player = sys.modules['xbmc'].Player
        send = player.play
        def timeout(*args):
            send(*args)
            raise TimeoutError
        monkeypatch.setattr(player, 'play', timeout)
    e.session.next_loader = find
    key = 'transport_previous' if direction < 0 else 'transport_next'
    try:
        e.view.tap(key)
        assert entered.wait(1) and e.props[K.PREPARING] == 'true' and e.props[K.EPISODE_STATUS]
        assert e.state.playing and e.session.current is source
        if case == 'duplicate':
            for _ in range(8):
                e.view.tap(key)
        elif case == 'track':
            e.actor.player.onAVChange()
            e.view.notify('Player.OnAVChange', sender='xbmc')
            e.actor.tick()
        elif case == 'back':
            e.view.notify('Other.BobbiHide')
        elif case == 'closing':
            close_osd()
        elif case == 'account':
            e.actor.host.accounts.is_current = lambda _: False
        elif case in ('stop', 'late_end', 'idle', 'monitor'):
            e.state.playing = False
            if case == 'monitor':
                e.view.notify('Player.OnStop', sender='xbmc')
            elif case == 'idle':
                e.actor.tick()
                e.view.osd.process()
            if case == 'stop':
                e.actor.player.onPlayBackStopped()
            else:
                e.actor.player.onPlayBackEnded()
            e.actor.tick()
    finally:
        release.set()
    for delay in (.05, .3, 1):
        if e.session.worker:
            e.session.worker.join(1)
        e.clock[0] += delay
        e.actor.tick()
        e.view.osd.process()
    assert call == [direction] and K.PREPARING not in e.props
    if case in ('back', 'closing', 'closing_item', 'stop', 'account', 'item_failed'):
        assert len(e.state.opened) == before and e.session.current is source
        if case.startswith('closing'):
            assert not e.view.notices
        if case in ('item_failed', 'back', 'closing', 'closing_item'):
            assert source.state == 'playing' and not source.cancel.is_set()
        return
    assert len(e.state.opened) == before + 1
    if case not in ('late_end', 'idle', 'monitor'):
        assert e.view.actions.count('Dialog.Close(videoosd)') == 1
    e.state.url, e.state.item = e.state.opened[-1]
    assert e.state.url.endswith(f'/{target}.mkv') and e.state.item.tag.episode == target
    assert e.state.item.subs == [f'/captions/{target}.zh.ass']
    if case not in ('late_end', 'idle', 'monitor'):
        assert not e.state.saved[-1]['completed'] and e.state.saved[-1]['current_time'] == 600
    e.state.playing, e.state.paused, e.state.position = True, False, 1.
    e.actor.player.onAVStarted()
    e.actor.tick()
    assert e.session.current.clock.av_started and e.session.current.next_episode.auto_count is None


def test_same_pack_without_prefetch_is_media_timed_and_rechecked_once(episodes, monkeypatch):
    e = episodes
    row = e.session.current
    row.preparation.advance_request = 'd'*32
    row.data.update(_continuation_final=True, _continuation_order=[], _continuation_request_id='e'*32,
                       _continuation_video_context={'foreign': True})
    e.move(879)
    assert not e.calls and K.NEXT_CARD not in e.props
    e.move(880)
    first, = e.calls
    assert first.intent.same_pack and first.intent.advance_request == 'd'*32
    assert not first.intent.final and first.reply.order is None and first.intent.video is None
    assert K.NEXT_CARD not in e.props
    e.move(950)
    assert e.props[K.NEXT_CARD] == 'notice' and e.props[K.NEXT_CHOICE] == 'auto'
    assert e.props[K.NEXT_STATE] == 'preparing' and e.props[K.NEXT_LABEL] == '即将播放下一集 · S01E02'
    assert not any('media.example' in v or 'd'*32 in v for v in e.props.values())
    e.move(990)
    assert e.props[K.NEXT_CARD] == 'countdown'
    rev = e.props[K.NEXT_REVISION]
    writes = []
    setter = e.state.home.setProperty
    monkeypatch.setattr(e.state.home, 'setProperty', lambda k, v: (writes.append(k), setter(k, v)))
    for i in range(1, 10):
        e.clock[0] += 5
        e.move(990 + i)
    assert not writes and e.props[K.NEXT_REVISION] == rev
    assert len(e.calls) == len(e.state.opened) == 1
    e.move(1000)
    assert K.NEXT_CARD not in e.props and len(e.calls) == 1
    e.finish()
    assert len(e.calls) == 2 and e.calls[1].intent.final is True
    assert e.calls[1].intent.video == {'selected': {'torrent_file_id': 2}}
    assert not e.calls[1].intent.same_pack
    assert len(e.state.opened) == 2 and e.state.opened[-1][0].endswith('/2.mkv')


@pytest.mark.parametrize('response', ['none', 'arbitrary', 'forged', 'stop', 'confirm', 'confirm_then_stop'])
def test_quota_and_explicit_responses_do_not_control_the_current_player(episodes, response):
    e = episodes
    e.finish()
    e.child(1)
    e.actor.player.onAVStarted()  # Duplicate callback is not another automatic episode.
    e.move(993)
    row = e.session.current
    row.recovery.picker = dict(media={'mode': 'tv'})
    assert e.session.current.next_episode.auto_count == 1 and e.props[K.NEXT_CHOICE] == 'ask'
    assert '还在看吗' in e.props[K.NEXT_LABEL]
    if response != 'none':
        e.view.open()
    if response == 'arbitrary':
        e.view.notify('Other.BobbiHide')
    if response == 'forged':
        e.props[K.NEXT_CHOICE] = 'confirmed'
        e.view.notify('Other.BobbiTap.continue_next.' + 'e'*32)
    if response.startswith('confirm'):
        e.view.tap('continue_next')
        assert e.props[K.NEXT_CHOICE] == 'confirmed'
        assert '继续连播' in e.props[K.NEXT_LABEL]
    if response.endswith('stop'):
        e.view.tap('stop_after')
        assert K.NEXT_CARD not in e.props and e.props[K.NEXT_CHOICE] == 'stop'
        assert '停止连播' in e.props[K.NEXT_LABEL]
    assert row.state == 'playing' and len(e.state.opened) == 2
    assert not e.view.actions and not e.view.notices
    before = len(e.calls)
    e.finish()
    if response == 'confirm':
        assert len(e.calls) == before + 1 and len(e.state.opened) == 3
        e.child(1)
        e.move(994)
        assert e.props[K.NEXT_CHOICE] == 'ask'
    else:
        assert row.state == 'retired' and row.recovery.picker is None
        assert e.session.current.next_episode.choice == ('stop' if response.endswith('stop') else 'expired')
        assert not e.state.commands and len(e.calls) == before and len(e.state.opened) == 2


@pytest.mark.parametrize('loss', ['pause', 'seek', 'visit', 'profile', 'selection', 'account', 'video', 'off'])
def test_queued_confirm_is_lost_with_its_scope(episodes, loss):
    e = episodes
    e.finish()
    e.child(1)
    e.move(995)
    row = e.session.current
    e.view.open()
    token = e.props[K.DECISION_SCOPE]
    if loss == 'pause':
        e.state.paused = True
        e.actor.tick()
    elif loss == 'seek':
        e.actor.player.onPlayBackSeek(10000, -985000)
        e.move(10)
    elif loss == 'visit':
        e.view.open()
        assert token != e.props[K.DECISION_SCOPE]
    elif loss == 'profile':
        e.view.profile = False
    elif loss == 'selection':
        e.manual('e')
    elif loss == 'account':
        e.actor.host.accounts.is_current = lambda _: False
        e.actor.tick()
    elif loss == 'video':
        e.state.url += '.replacement'
        e.actor.tick()
    else:
        e.settings['cinema_continuity_enabled'] = False
    e.view.notify('Other.BobbiTap.continue_next.' + token)
    assert e.session.current.next_episode.choice is None and not e.view.actions
    if loss in ('pause', 'seek', 'selection', 'account', 'video'):
        assert K.NEXT_CARD not in e.props


@pytest.mark.parametrize('action,choice', [('stop_after', 'stop'), ('continue_next', 'confirmed')])
def test_seek_inside_osd_renews_only_the_episode_buttons_after_a_matching_clock(episodes, action, choice):
    e = episodes
    if action == 'continue_next':
        e.finish()
        e.child(1)
    e.move(949)
    row = e.session.current
    visit = e.view.open()
    before = len(e.state.opened)
    previous = e.props[K.DECISION_SCOPE]
    e.view.osd.monitor.on_input('bobbi.osd', 'Other.BobbiTap.' + action + '.' + previous)
    e.actor.player.onPlayBackSeek(979000, 30000)
    e.view.osd.process()
    assert K.DECISION_SCOPE not in e.props and e.session.current.next_episode.choice is None
    e.state.total = 0
    e.move(979)
    e.view.osd.process()
    assert K.DECISION_SCOPE not in e.props
    e.state.total = 1000
    e.move(979)
    e.view.osd.process()
    renewed = e.props[K.DECISION_SCOPE]
    assert renewed != previous and e.props[K.TAP_SCOPE] == visit
    e.clock[0] += 5
    e.move(984)
    e.view.notify('Other.BobbiTap.' + action + '.' + previous)
    e.view.notify('Other.BobbiTap.' + action + '.' + visit)
    assert e.session.current.next_episode.choice is None and e.props[K.DECISION_SCOPE] == renewed
    e.view.tap(action)
    assert e.props[K.NEXT_CHOICE] == choice and not e.view.notices and not e.view.actions
    e.view.notify('Other.BobbiHide')
    assert K.DECISION_SCOPE not in e.props
    e.clock[0] += 14
    e.move(998)
    e.clock[0] += 1.5
    e.finish()
    assert len(e.state.opened) == before + int(action == 'continue_next')


@pytest.mark.parametrize('top', [10116, 11144, 11145, 0])
@pytest.mark.parametrize('action', ['stop_after', 'continue_next'])
def test_episode_choice_requires_the_actual_topmost_video_osd(episodes, monkeypatch, top, action):
    e = episodes
    e.finish()
    e.child(1)
    e.move(995)
    e.view.open()
    token = e.props[K.DECISION_SCOPE]
    e.view.osd.monitor.on_input('bobbi.osd', 'Other.BobbiTap.' + action + '.' + token)
    monkeypatch.setattr(e.view.osd.gui, 'getCurrentWindowDialogId', lambda: top)
    assert e.view.osd._visible('videoosd')  # Kodi can report the covered OSD as active.
    e.view.osd.process()
    assert e.session.current.next_episode.choice is None and e.props[K.NEXT_CHOICE] == 'ask'
    assert not e.view.notices and not e.view.actions


@pytest.mark.parametrize('limit', ['0', '3', None])
def test_default_eight_and_explicit_zero_count_only_automatic_starts(episodes, limit):
    e = episodes
    if limit is None:
        del e.settings['playnext_threshold']
    else:
        e.settings['playnext_threshold'] = limit
    allowed = 3 if limit == '3' else 8
    for count in range(1, allowed + 1):
        e.finish()
        e.child(count)
    e.move(994)
    assert e.props[K.NEXT_CHOICE] == ('auto' if limit == '0' else 'ask')
    e.finish()
    if limit == '0':
        e.child(9)
    else:
        assert e.session.current.state == 'retired'
        assert len(e.state.opened) == allowed + 1


def test_missing_av_and_hidden_notice_do_not_bypass_protection(episodes):
    e = episodes
    e.finish()
    e.child(1, report=False)
    e.move(994)
    assert K.NEXT_CARD not in e.props
    e.finish()
    assert len(e.state.opened) == 2
    e.settings['playnext_dialog_enabled'] = False
    e.manual('c')
    e.finish()
    e.child(1)
    e.move(994)
    assert K.NEXT_CARD not in e.props
    e.finish()
    assert len(e.state.opened) == 4 and e.session.current.state == 'retired'


@pytest.mark.parametrize('action', ['stop', 'error', 'timeout'])
def test_only_av_starts_the_successor_not_a_stale_clock_or_a_late_stop(episodes, action):
    e = episodes
    e.finish()
    e.child(1, report=False)
    child = e.session.current
    if action == 'timeout':
        e.state.playing = False
        e.clock[0] += 21
        e.actor.tick()
        assert child.state == 'retired' and not child.clock.has_progress
        return
    getattr(e.actor.player, 'onPlayBackStopped' if action == 'stop' else 'onPlayBackError')()
    e.actor.tick()
    e.actor.player.onAVStarted()
    e.move(12)
    assert child.clock.av_started and child.clock.position == 12 and not child.pending_stop


def test_manual_selection_resets_quota_and_cannot_import_a_private_choice(episodes):
    e = episodes
    e.finish()
    e.child(1)
    e.move(995)
    assert e.props[K.NEXT_CHOICE] == 'ask'
    e.manual('c', next_choice='confirmed', auto_count=50, auto_from=49, av_reported=True,
             _continuation_same_pack=False, _continuation_order=[], _continuation_request_id='f'*32)
    e.move(995)
    assert e.props[K.NEXT_CHOICE] == 'auto' and e.calls[-1].intent.advance_request is None
    assert e.calls[-1].reply.order is None and e.calls[-1].intent.same_pack
    e.finish()
    e.child(1)
    e.move(995)
    assert e.props[K.NEXT_CHOICE] == 'ask'


def test_existing_menu_can_still_cancel_autoplay_when_paused(episodes):
    e = episodes
    e.move(995)
    e.view.open()
    e.state.paused = True
    e.actor.tick()
    assert K.NEXT_CARD not in e.props
    e.view.tap('stop_after')
    assert e.props[K.NEXT_CHOICE] == 'stop'
    e.state.paused = False
    e.finish()
    assert len(e.state.opened) == 1 and not e.view.actions


def test_stop_after_without_candidate_never_asks_to_find_a_source(episodes):
    e = episodes
    row = e.session.current
    row.recovery.picker = dict(media={'mode': 'tv'})
    e.view.open()
    e.view.tap('stop_after')
    assert e.props[K.NEXT_CHOICE] == 'stop' and row.recovery.blocked and row.recovery.picker is None
    assert not e.view.actions and not e.view.notices and not e.calls
    e.finish()
    assert len(e.state.opened) == 1 and not e.calls


def test_repeated_cancel_discards_a_late_preview_and_its_order(episodes):
    e = episodes
    started, release = Event(), Event()
    cancelled = []

    def slow(current, guard):
        started.set()
        release.wait(2)
        cancelled.append(guard())
        current.reply.order = []
        return {'url': 'https://media.example/late'}

    e.session.next_loader = slow
    e.state.position = 995.
    e.actor.tick()
    assert started.wait(1)
    try:
        e.view.open()
        e.view.tap('stop_after')
        e.view.tap('stop_after')
    finally:
        release.set()
    e.session.worker.join(1)
    e.actor.tick()
    row = e.session.current
    assert cancelled == [True] and not e.view.actions and not e.view.notices
    assert e.session.current.next_episode.candidate is None and e.session.current.next_episode.order is None
    assert e.props[K.NEXT_CHOICE] == 'stop' and K.NEXT_CARD not in e.props
    e.finish()
    assert len(e.state.opened) == 1


def test_osd_can_renew_a_limit_without_prefetch_or_an_unverified_card(episodes):
    e = episodes
    e.finish()
    e.child(1)
    e.session.current.data.pop('prepared_source_info_hash')
    e.session.next_loader = lambda current, cancelled: e.calls.append(current)
    e.move(998)
    assert K.NEXT_CARD not in e.props and e.props[K.NEXT_CHOICE] == 'ask'
    before = len(e.calls)
    e.view.open()
    e.view.tap('continue_next')
    assert e.props[K.NEXT_CHOICE] == 'confirmed' and len(e.calls) == before
    e.finish()
    assert len(e.calls) == before + 1 and e.calls[-1].intent.final
    assert len(e.state.opened) == 2


def test_idle_tick_withdraws_the_card_without_inventing_an_end(episodes):
    e = episodes
    e.move(999)
    assert e.props[K.NEXT_CARD] == 'countdown'
    e.state.playing = False
    e.actor.tick()
    assert e.session.current.state == 'playing' and K.NEXT_CARD not in e.props
    assert len(e.calls) == 1 and e.state.saved[-1]['terminal_reason'] == 'STARTED'
    e.clock[0] += .25
    e.actor.player.onPlayBackEnded()
    e.actor.tick()
    assert e.state.saved[-1]['terminal_reason'] == 'NATURAL_EOF'


def test_disable_during_kodi_item_creation_still_prevents_submission(episodes, monkeypatch):
    from bobbi_platform import kodi
    e = episodes
    original = kodi.make_item

    def disable(url, data):
        item = original(url, data)
        e.settings['cinema_continuity_enabled'] = False
        return item

    monkeypatch.setattr(kodi, 'make_item', disable)
    e.finish()
    assert len(e.state.opened) == 1 and e.actor.last_handoff['status'] == 'cancelled'


@pytest.mark.parametrize('foreign', [False, True])
def test_a_duplicate_episode_or_different_show_cannot_start_another_run(episodes, foreign):
    e = episodes
    original = e.session.next_loader

    def changed(current, cancelled):
        candidate = original(current, cancelled)
        if foreign:
            candidate['ids'] = {'tmdb_id': 456}
        else:
            candidate['tv_data'] = current.media['tv_data']
        return candidate

    e.session.next_loader = changed
    e.move(994)
    assert K.NEXT_CARD not in e.props and not e.props[K.NEXT_LABEL]
    e.finish()
    assert len(e.state.opened) == 1


@pytest.mark.parametrize('event', ['onPlayBackStopped', 'onPlayBackError', 'early'])
def test_reaching_countdown_is_not_completion_or_a_play_permit(episodes, event):
    e = episodes
    e.move(993 if event == 'early' else 999)
    assert e.props[K.NEXT_CARD] == 'countdown'
    e.state.playing = False
    getattr(e.actor.player, 'onPlayBackEnded' if event == 'early' else event)()
    e.actor.tick()
    e.clock[0] += 1
    e.actor.tick()
    assert not e.state.saved[-1]['completed'] and len(e.state.opened) == 1
    assert not any(k.startswith(K.NEXT_PREFIX) for k in e.props)


@pytest.mark.parametrize('withdraw', ['before_preview', 'before_eof', 'before_handoff'])
def test_prepared_playback_binding_is_checked_before_each_stage(episodes, monkeypatch, withdraw):
    from bobbi_core import prepared_transport
    e = episodes
    row = e.session.current
    row.data.update(prepared_resource_id='a'*64, video_context={'selected': {}})
    calls = []

    def verified(current):
        assert current is row
        calls.append(current.state)
        return len(calls) < {'before_preview': 1, 'before_eof': 2, 'before_handoff': 3}[withdraw]

    monkeypatch.setattr(prepared_transport, 'verified_playback', verified, raising=False)
    e.move(984)
    assert (K.NEXT_CARD in e.props) == (withdraw != 'before_preview')
    e.finish()
    expected = {'before_preview': 0, 'before_eof': 1, 'before_handoff': 2}[withdraw]
    assert calls == ['playing'] + ['ended'] * expected
    assert len(e.calls) == expected and len(e.state.opened) == 1


def test_same_pack_preview_never_reserves_a_transport_or_contacts_a_direct_provider(product, monkeypatch):
    from lib.utils.player import bt_continuity, direct_continuity

    def forbidden(*args, **kwargs):
        pytest.fail('a same-pack preview can only read the index and status')

    index = {'titles': []}
    client = SimpleNamespace(load_prepared_index=lambda *, session: index)
    monkeypatch.setitem(sys.modules, 'lib.clients.bobbi_library', client)
    monkeypatch.setattr(product.module, 'resolve_selected', forbidden)
    monkeypatch.setattr(product.module, '_prepare_caption', forbidden)
    monkeypatch.setattr(direct_continuity, 'next_direct_data', forbidden)
    monkeypatch.setattr(bt_continuity, 'resolve_standard', forbidden)
    calls = []

    def choose(current, snapshot, cancelled, **kw):
        assert snapshot is index and not cancelled()
        calls.append(kw)
        current.reply.proof = EpisodeProof('115', recheck=True)
        return dict(prepared_resource_id='b'*64)

    monkeypatch.setattr(bt_continuity, 'choose_next', choose)
    current = EpisodeHandoff.start(dict(selected(product), prepared_source_info_hash='d'*40), same_pack=True)
    preview = product.module.next_data(current, lambda: False)
    assert current.reply.proof.recheck is True and 'url' not in preview
    for foreign in (dict(direct_source={}), dict(_owned_next={}), dict(file_evidence='USER_CONFIRMED_FILE')):
        assert product.module.next_data(EpisodeHandoff.start(dict(current.media, **foreign), same_pack=True), lambda: False) is None
    assert calls == [dict(session=None, same_pack_only=True)]


@pytest.mark.parametrize('visible', [True, False])
def test_special_visibility_is_rechecked_after_the_worker_returns(episodes, monkeypatch, visible):
    from lib.utils.player import continuity
    e = episodes
    original = e.session.next_loader

    def special(current, cancelled):
        return dict(original(current, cancelled), tv_data={'season': 0, 'episode': 1})

    e.session.next_loader = special
    monkeypatch.setattr(continuity, 'specials_visible', lambda: True, raising=False)
    e.move(995)
    assert 'S00E01' in e.props[K.NEXT_LABEL]
    monkeypatch.setattr(continuity, 'specials_visible', lambda: visible)
    e.finish()
    assert len(e.state.opened) == 1 + int(visible)


def test_confirmed_end_and_transient_miss_are_distinct(episodes):
    e = episodes
    def lookup(current, cancelled):
        e.calls.append(current.media['request_id'])
        if len(e.calls) > 1:
            current.reply.order = []
    e.session.next_loader = lookup
    e.move(920)
    assert e.props[K.NEXT_STATE] == 'unavailable' and K.NEXT_CARD not in e.props
    e.clock[0] += 6
    e.move(926)
    assert e.props[K.NEXT_STATE] == 'complete' and K.NEXT_CHOICE not in e.props
    e.session.current.recovery.picker = dict(media={'mode': 'tv'})
    e.finish()
    assert len(e.calls) == 2 and len(e.state.opened) == 1 and not e.state.commands


@pytest.mark.parametrize('seconds,percentage,duration,begin', [
    (50, None, 1000, 950), (180, None, 1200, 1020), (10, 75, 2400, 1800), (120, 99, 600, 594)])
def test_trigger_modes_use_media_seconds_not_elapsed_wall_time(seconds, percentage, duration, begin):
    prompt = NextPrompt.read(dict(playnext_time=str(seconds), playnext_use_percentage=percentage is not None,
                                  playnext_percentage=str(percentage), playnext_auto_timeout='5').get)
    assert not prompt.card(begin - .01, duration)
    assert prompt.card(begin, duration) == 'notice'
    if duration - begin > 10:
        assert not prompt.card(begin + 5, duration)
    assert prompt.card(duration - 5, duration) == 'countdown'
    assert not prompt.card(duration, duration)


def test_early_percentage_miss_reserves_retries_for_the_tail(episodes):
    e = episodes
    e.settings.update(playnext_use_percentage=True, playnext_percentage=75)
    e.manual('c')
    original = e.session.next_loader
    e.session.next_loader = lambda current, cancelled: e.calls.append(current)
    e.move(750)
    e.clock[0] += 20
    e.move(770)
    assert len(e.calls) == 1
    e.session.next_loader = original
    e.move(880)
    assert len(e.calls) == 2 and e.props[K.NEXT_CARD] == 'notice'
    e.move(890)
    assert K.NEXT_CARD not in e.props
    e.move(991)
    assert e.props[K.NEXT_CARD] == 'countdown'


def test_new_settings_keep_explicit_opt_out_and_reject_invalid_limit():
    values = ET.parse(ROOT / 'addons/plugin.video.bobbi/resources/settings.xml')
    limit = values.find(".//setting[@id='playnext_threshold']")
    assert limit.findtext('default') == '8' and limit.findtext('constraints/minimum') == '0'
    for raw in (None, False, True, '-1', '11', 'bad'):
        assert NextPrompt.read(dict(playnext_threshold=raw).get).threshold == 8
    assert NextPrompt.read(dict(playnext_threshold='0').get).threshold == 0


@pytest.mark.parametrize('saved,expected', [('', 8), (' default="true">0', 8), ('>0', 0), ('>6', 6)])
def test_profile_distinguishes_old_default_from_an_explicit_zero(product, tmp_path, monkeypatch, saved, expected):
    root = ROOT / 'addons/plugin.video.bobbi'
    settings = ET.parse(root / 'resources/settings.xml')
    defaults = {item.get('id'): item.findtext('default') for item in settings.iter('setting')}
    addon = SimpleNamespace(getSetting=defaults.get, getAddonInfo=lambda _: str(tmp_path))
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGINFO', 1, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda: addon))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        File=open, listdir=None, delete=None, translatePath=lambda path: path))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        addDirectoryItems=None, endOfDirectory=None, setResolvedUrl=None))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.logging', SimpleNamespace(kodilog=None))
    spec = importlib.util.spec_from_file_location('prompt_settings', root / 'lib/utils/kodi/utils.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', module)
    if saved:
        (tmp_path / 'settings.xml').write_text(
            f'<settings><setting id="playnext_threshold"{saved}</setting></settings>', encoding='utf-8')
    assert product.module._next_prompt().threshold == expected


def test_no_idle_settings_or_player_work(product, monkeypatch):
    actor = product.actor
    def unexpected(*args):
        pytest.fail('idle playback should not check settings or start work')
    actor.session.next_prompt = actor.session.next_policy = actor.session.next_loader = unexpected
    with monkeypatch.context() as idle:
        idle.setattr(sys.modules['xbmcgui'], 'Window', unexpected)
        for _ in range(500):
            actor.tick()
    assert actor.session.worker is None and not product.state.opened


def test_card_is_read_only_and_uses_native_remaining_time_without_focus_or_id_zero():
    full = ET.parse(SKIN / 'VideoFullScreen.xml')
    card = full.find("./controls/control[@id='9850']")
    assert full.findtext('defaultcontrol') == '-'
    assert not any(card.findall('.//' + tag) for tag in ('onfocus', 'onload', 'onunload', 'onclick', 'onback'))
    controls = list(card.iter('control'))
    assert all(node.get('type') in ('label', 'image', 'group') for node in controls)
    ids = [int(node.get('id', 0)) for node in controls]
    assert 0 not in ids and len(set(ids)) == len(ids)
    visible = card.findtext('visible')
    for term in ('Player.Paused', 'Player.Seeking', 'Player.Forwarding', 'Player.Rewinding', 'Player.Caching',
                 'System.HasVisibleModalDialog', 'Window.IsVisible(videoosd)', 'Window.IsVisible(seekbar)',
                 'Window.IsVisible(1144)', 'Window.IsVisible(1145)', 'Window.IsVisible(DialogSubtitles.xml)',
                 'Window.IsVisible(DialogFullScreenInfo.xml)'):
        assert '!' + term in visible
    assert 'Integer.IsGreater(Player.TimeRemaining(secs),0)' in visible and 'String.IsEmpty(Player.SeekNumeric)' in visible
    variables = ET.parse(SKIN / 'Includes_OSD.xml')
    clock = variables.find("variable[@name='BobbiNextClock']")
    assert '$INFO[Player.TimeRemaining(secs)]' in clock[0].text
    assert '$INFO[Player.TimeRemaining]' in clock[1].text


def test_choices_are_scoped_native_osd_tools_on_the_existing_five_chip_row():
    osd = ET.parse(SKIN / 'VideoOSD.xml')
    tools = osd.find(".//control[@id='720']")
    assert int(tools.findtext('width')) == 5 * int(tools.find('itemlayout').get('width'))
    for action in ('continue_next', 'stop_after'):
        item, = [i for i in tools.findall('content/item')
                 if any('BobbiTap.' + action + '.' in n.text for n in i.findall('onclick'))]
        tap, = item.findall('onclick')
        assert tap.text == f'NotifyAll(bobbi.osd,BobbiTap.{action}.$INFO[Window(Home).Property(Bobbi.OSD.DecisionScope)])'
        assert 'Bobbi.OSD.DecisionScope' in item.findtext('visible')
        assert '$EXP[BoundOSD]' in item.findtext('visible') and '$EXP[BoundOSD]' in tap.get('condition')


def test_version_selection_only_excludes_actual_time_in_the_dialog(episodes):
    e = episodes
    e.move(80)
    row = e.session.current
    started = e.clock[0]
    def load(data, cancelled):
        e.clock[0] += 19
        assert not cancelled()
        def choose(labels):
            e.clock[0] += 14.5
            assert not cancelled()
            return labels[0]
        assert cancelled.choose(choose, ['first']) == 'first'
        assert cancelled.choose(choose, ['duplicate']) is None
        assert not cancelled()
        e.clock[0] += 1.1
        assert cancelled()
    e.session.next_loader = load
    assert e.session.change_episode(row.request_id, 1)
    job = e.session.change
    job.join(2)
    assert not job.is_alive() and job.deadline == started + 34.5
    assert e.session.take_change().detail == 'timeout'
