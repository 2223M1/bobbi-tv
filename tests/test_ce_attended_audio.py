"""Audio and subtitle controls only target an observed track and file."""
import pytest
from test_ce_attended_stop import Stock, FILE, REQUEST
from ce_stock_control import stock_action


@pytest.mark.parametrize('case', ['success', 'missing', 'duplicate', 'switched', 'lost', 'late_switch'])
def test_attended_audio_selection_rechecks_item_and_never_replays(case):
    api = Stock(case)
    def rpc(method, params=None):
        result = api(method, params)
        if method == 'Player.GetProperties':
            result['audiostreams'] = [] if case == 'missing' else [dict(index=0)] * (2 if case == 'duplicate' else 1)
            if case == 'late_switch':
                result['currentaudiostream']['index'] = 1
        return result
    if case in ('missing', 'duplicate', 'switched'):
        with pytest.raises(ValueError):
            stock_action(rpc, 'audio-index', file_sha256=FILE, index=0, wait=lambda _: None)
        assert not api.writes
        return
    result = stock_action(rpc, 'audio-index', file_sha256=FILE, request=REQUEST, index=0, wait=lambda _: None)
    assert api.writes == [('Player.SetAudioStream', {'playerid': 1, 'stream': 0})]
    assert result['atomic_instance_bound'] is False
    assert result['state'] == ('observed_after_action' if case == 'success' else
        'action_acknowledged_pending' if case == 'late_switch' else 'unconfirmed')


@pytest.mark.parametrize('action,index', [('subtitle-index', True), ('audio-index', -1), ('subtitle-index', 256),
                                           ('audio-index', None), ('pause', 0)])
def test_track_argument_is_validated_before_contacting_kodi(action, index):
    api = Stock()
    with pytest.raises(ValueError, match='ACTION_SCOPE'):
        stock_action(api, action, file_sha256=FILE, index=index)
    assert not api.calls


@pytest.mark.parametrize('action,method,arguments,extra', [
    ('seek-percent', 'Player.Seek', dict(value={'percentage': 55.0}), dict(percent=55.0)),
    ('pause', 'Player.PlayPause', dict(play=False), {}),
    ('resume', 'Player.PlayPause', dict(play=True), {}),
    ('subtitle-index', 'Player.SetSubtitle', dict(subtitle=2, enable=True), dict(index=2)),
    ('subtitle-off', 'Player.SetSubtitle', dict(subtitle='off'), {}),
])
def test_public_controls_send_one_typed_request_with_no_raw_media_address(action, method, arguments, extra):
    api = Stock()
    sent = []
    def rpc(name, params=None):
        if name == method:
            sent.append(params)
            return 'OK'
        if name == 'Player.GetProperties':
            return dict(percentage=55, speed=0 if action=='pause' else 1, subtitles=[dict(index=2)],
                        currentsubtitle={'index': 2}, subtitleenabled=action!='subtitle-off')
        return api(name, params)
    result = stock_action(rpc, action, file_sha256=FILE, request=REQUEST, wait=lambda _: None, **extra)
    assert sent == [dict(playerid=1, **arguments)]
    assert result['state'] == 'observed_after_action'
    assert 'secret' not in str(result)


def test_slow_preflight_cannot_issue_a_late_player_command(monkeypatch):
    import ce_stock_control
    clock = iter([0, 6])
    monkeypatch.setattr(ce_stock_control.time, 'monotonic', lambda: next(clock))
    api = Stock()
    with pytest.raises(TimeoutError, match='OBSERVATION_EXPIRED'):
        stock_action(api, 'stop', file_sha256=FILE)
    assert not api.writes
