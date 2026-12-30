"""The stock player's recovery prompts must lead to a real, still-owned action."""
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core.next_episode_summary import NextResolution
from bobbi_core.ui_properties import OsdProperties as K
from test_next_episode_prompt import episodes, product, pad


def pump(e, *delays):
    for delay in delays or (.1, .3, .2, .2, .2):
        e.clock[0] += delay
        for worker in (e.session.worker, e.view.osd.worker):
            if worker:
                worker.join(1)
                assert not worker.is_alive()
        e.actor.tick()
        e.view.osd.process()


def failures(e, result):
    calls = []
    original = e.session.next_loader

    def check(data, cancelled):
        if not data.get('_continuation_final'):
            return original(data, cancelled)
        calls.append(data.get('_continuation_direction'))
        if len(calls) == 1:
            data['_continuation_result'] = result
            return None
        return original(data, cancelled)

    e.session.next_loader = check
    return calls


@pytest.mark.parametrize('outcome,detail,label', [
    ('auth', 'auth_required', '检查连接'),
    ('auth', 'PAN_SERVER_FORBIDDEN', '检查账号'),
    ('error', 'order_unknown', '查看分集'),
    ('confirmed_end', 'confirmed_end', '查看分集'),
    ('offline', 'timeout', '重试'),
    ('offline', 'offline', '重试'),
    ('needs_selection', 'other_version', '选版本'),
    ('cancelled', '', '')])
def test_failed_button_preserves_the_current_file_and_executes_the_advertised_action(
        episodes, outcome, detail, label):
    e = episodes
    calls = failures(e, NextResolution(outcome, detail=detail))
    e.move(992)
    e.view.open()
    old = e.props[K.NEXT_EPISODE]
    e.view.tap('transport_next')
    pump(e)
    assert calls == [1] and len(e.state.opened) == 1 and e.state.playing and not e.view.notices
    assert K.PREPARING not in e.props and K.EPISODE_STATUS not in e.props
    if outcome == 'cancelled':
        assert e.props[K.NEXT_EPISODE] == old and not e.view.actions
        return
    assert label in e.props[K.NEXT_EPISODE] and '准备' not in e.props.get(K.NEXT_LABEL, '')
    e.view.tap('transport_next')
    pump(e)
    if label == '重试' or label == '选版本':
        assert calls == [1, 1] and len(e.state.opened) == 2
        assert e.state.opened[-1][0].endswith('/2.mkv')
    else:
        assert calls == [1] and len(e.state.opened) == 1 and e.state.playing
        if label == '检查连接':
            assert e.view.actions[-1] == 'RunScript(script.bobbi.setup,accounts,cloud)'
        elif label == '检查账号':
            assert '权限' in e.props[K.NEXT_LABEL] and '登录' not in e.props[K.NEXT_LABEL]
            assert e.view.actions[-1] == 'RunScript(script.bobbi.setup,accounts,servers)'
        else:
            target = e.view.actions[-1].split('"')[1]
            query = parse_qs(urlsplit(target).query)
            assert target.startswith('plugin://plugin.video.bobbi/?')
            assert query['action'] == ['show_episodes_details'] and query['season'] == ['1']
            assert 'media.example' not in target and 'account' not in target


@pytest.mark.parametrize('event', ['retry', 'cancel', 'stop', 'account', 'video', 'profile', 'view',
                                    'disabled', 'view_before', 'cancelled_lookup'])
def test_idle_recovery_is_single_use_scoped_and_never_retries_on_its_own(episodes, monkeypatch, event):
    from lib.utils.player import next_source_picker
    e = episodes
    view = ['original']
    monkeypatch.setattr(next_source_picker, 'current_view', lambda **kwargs: view[0])
    decisions = []
    owner = e.session.current
    owner.recovery.picker = dict(view='original', media=dict(mode='tv'))
    calls = failures(e, NextResolution('cancelled' if event == 'cancelled_lookup' else 'offline'))

    def select(title, labels, timeout):
        decisions.append((title, labels, timeout))
        return -1 if event == 'cancel' else 0

    e.view.dialog.select = select
    e.move(999)
    e.state.playing = False
    e.actor.player.onPlayBackEnded()
    if event == 'disabled':
        e.settings['cinema_continuity_enabled'] = False
    if event == 'view_before':
        view[0] = 'elsewhere'
    e.actor.tick()
    pump(e, .1, .3)
    if event == 'stop':
        e.actor.player.onPlayBackStopped()
    elif event == 'view':
        view[0] = 'elsewhere'
    elif event == 'video':
        e.state.url, e.state.playing = 'https://media.example/foreign', True
    elif event == 'account':
        e.actor.host.accounts.is_current = lambda _: False
    elif event == 'profile':
        e.view.profile = False
    pump(e)
    assert not e.state.commands  # The legacy directory prompt cannot fire as well.
    assert len(e.state.opened) == 1 + int(event == 'retry')
    if event == 'retry':
        assert calls == [None, 1] and len(decisions) == 1
        title, labels, timeout = decisions[0]
        assert '离线' in title and labels == ['重试', '查看分集', '返回'] and 0 < timeout <= 10000
    elif event in ('disabled', 'view_before', 'cancelled_lookup'):
        assert not decisions
    else:
        assert len(calls) == 1 and len(decisions) <= 1


@pytest.mark.parametrize('resume', [False, True])
def test_paused_end_seek_with_zero_wrap_offers_one_confirmed_step(episodes, monkeypatch, resume):
    from lib.utils.player import next_source_picker
    e = episodes
    monkeypatch.setattr(next_source_picker, 'current_view', lambda **kwargs: 'unchanged')
    dialogs = []

    def select(title, labels, timeout):
        dialogs.append((title, labels))
        return 0 if resume else -1

    e.view.dialog.select = select
    e.move(600)
    e.actor.player.onPlayBackSeek(1000000, 400000)
    e.actor.player.onPlayBackPaused()
    e.state.paused = True
    e.move(0)
    e.clock[0] += 2
    e.state.playing = e.state.paused = False
    e.actor.player.onPlayBackEnded()
    pump(e)
    assert len(dialogs) == 1 and dialogs[0][1][0] == '播放下一集'
    assert len(e.state.opened) == 1 + resume
    assert not e.state.saved[-1]['completed'] and e.state.saved[-1]['current_time'] == 600


def test_a_manual_finale_replaces_the_old_forward_preview(episodes):
    e = episodes
    e.move(993)
    assert e.session.current.next_episode.candidate
    checks = failures(e, NextResolution('confirmed_end'))
    e.view.open()
    e.view.tap('transport_next')
    pump(e)
    assert e.props[K.NEXT_STATE] == 'complete' and K.NEXT_CHOICE not in e.props
    assert not e.session.current.next_episode.candidate
    e.finish()
    assert checks == [1] and len(e.state.opened) == 1


def test_transient_manual_failure_still_pins_the_original_file_at_eof(episodes):
    e = episodes
    e.move(992)
    pinned = e.session.current.next_episode.candidate['video_context']
    calls = failures(e, NextResolution('offline'))
    e.view.open()
    e.view.tap('transport_next')
    pump(e)
    assert e.props[K.NEXT_STATE] == 'offline'
    e.finish()
    assert calls == [1, None] and e.calls[-1]['_continuation_video_context'] == pinned


def test_new_native_seek_supersedes_a_previous_button_even_in_one_callback_batch(episodes):
    e = episodes
    e.move(999.5)
    requests = []
    loader = e.session.next_loader

    def resolve(current, cancelled):
        direction = current.get('_continuation_direction')
        requests.append(direction)
        if direction == -1:
            return dict(e.session.current.next_episode.candidate, url='https://media.example/obsolete')
        return loader(current, cancelled)

    e.session.next_loader = resolve
    e.view.open()
    e.view.tap('transport_previous')
    e.session.worker.join(1)
    e.actor.player.onPlayBackSeek(1000000, 500)
    e.actor.player.onPlayBackEnded()
    e.state.playing = False
    pump(e)
    assert requests == [-1, None] and e.state.opened[-1][0].endswith('/2.mkv')
    assert len(e.state.opened) == 2 and not e.state.saved[-1]['completed']


@pytest.mark.parametrize('kind', ['movie', 'movies', '_mounted_path', '_pan_file', 'USER_CONFIRMED_FILE',
                                  'SOLE_ELIGIBLE_FILE'])
def test_single_file_and_movie_do_not_schedule_episode_lookups(episodes, kind):
    e = episodes
    e.settings['autoscrape_next_episode'] = True
    row = e.session.current
    if kind.startswith('_'):
        row.data[kind] = True
    elif kind.startswith('movie'):
        row.data['mode'] = kind
    else:
        row.data['file_evidence'] = kind
    for position in (880, 886, 902, 933, 964, 999.5):
        e.clock[0] += 30
        e.move(position)
    e.state.playing = False
    e.actor.player.onPlayBackEnded()
    pump(e)
    assert not e.calls and not e.session.worker and len(e.state.opened) == 1


@pytest.mark.parametrize('fault', ['before', 'unknown', 'arrived', 'stop', 'switch'])
def test_autoplay_distinguishes_failure_before_send_and_unconfirmed_start(episodes, monkeypatch, fault):
    from bobbi_platform import kodi
    from lib.utils.player import next_source_picker
    e = episodes
    monkeypatch.setattr(next_source_picker, 'current_view', lambda **kw: 'card')
    dialogs = []
    def choose(title, options, timeout):
        dialogs.append(options)
        return -1
    e.view.dialog.select = choose
    def fail(*args):
        raise RuntimeError('no acknowledgement')
    if fault == 'before':
        monkeypatch.setattr(kodi, 'make_item', fail)
    else:
        cls = sys.modules['xbmc'].Player
        send = cls.play
        def unknown(*args):
            if fault == 'arrived':
                send(*args)
            fail()
        monkeypatch.setattr(cls, 'play', unknown)
    e.move(999)
    e.state.playing = False
    e.actor.player.onPlayBackEnded()
    pump(e)
    if fault == 'before':
        assert dialogs == [['重试', '查看分集', '返回']]
        assert not e.view.notices and len(e.state.opened) == 1
        return
    assert e.view.notices == ['pending'] and not dialogs
    if fault == 'arrived':
        e.child(1)
    elif fault == 'stop':
        e.actor.player.onPlayBackStopped()
    elif fault == 'switch':
        e.actor.host.accounts.is_current = lambda _: False
    pump(e, .1, 21, .1, .2)
    assert dialogs == ([['查看分集', '返回']] if fault == 'unknown' else [])
    assert len(e.state.opened) == 1 + (fault == 'arrived')
