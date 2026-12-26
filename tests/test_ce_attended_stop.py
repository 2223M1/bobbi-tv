"""The operator can stop a confirmed stock video once. Idle does not establish an EOF reason."""
from hashlib import sha256
import json
from pathlib import Path
import sys

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import ce_attended_player_action as tool
from ce_stock_control import stock_action
from ce_stock_player import stock_rpc, stock_trace, stock_video


REQUEST = 'a' * 32
ADDRESS = 'http://private/path?secret=hidden'
FILE = sha256(ADDRESS.encode()).hexdigest()


class Stock:
    def __init__(self, case='normal'):
        self.case = case
        self.calls = []
        self.writes = []
        self.items = 0

    def __call__(self, method, params=None):
        self.calls.append(method)
        if method == 'Player.GetActivePlayers':
            if self.case == 'idle' or (self.writes and self.case == 'normal'):
                return []
            if self.case == 'ambiguous':
                return [dict(type='video', playerid=1), dict(type='audio', playerid=0)]
            return [dict(type='video', playerid=1)]
        if method == 'Player.GetItem':
            self.items += 1
            changed = self.case == 'switched' and self.items >= 3 or self.case == 'after' and self.writes
            request = 'b' * 32 if self.case == 'request' else REQUEST
            return dict(item=dict(file=('other' if changed else ADDRESS) + '|Cookie=secret',
                                  uniqueid=dict(bobbi_request=request), label='Private Title'))
        if method == 'Player.GetProperties':
            return dict(speed=1, currentaudiostream={'index': 0, 'name': 'Private audio',
                        'language': 'eng'}, audiostreams=[dict(index=0)])
        if method not in ('Player.Stop', 'Player.SetAudioStream'):
            pytest.fail(method)
        self.writes.append((method, params))
        if self.case == 'lost':
            raise TimeoutError('secret')
        return False if self.case == 'refused' else 'OK'


@pytest.mark.parametrize('case', ['idle', 'ambiguous', 'request', 'switched'])
def test_changed_or_unknown_item_never_receives_control(case):
    api = Stock(case)
    with pytest.raises(ValueError):
        stock_action(api, 'stop', file_sha256=FILE, request=REQUEST, wait=lambda _: None)
    assert not api.writes


@pytest.mark.parametrize('case,expected', [('normal','idle_observed'), ('after','different_item_observed'),
                                           ('lost','unconfirmed'), ('refused','action_rejected'), ('no_end','unconfirmed')])
def test_stop_acknowledgement_never_replays_or_claims_terminal_reason(case, expected):
    api = Stock(case)
    result = stock_action(api, 'stop', file_sha256=FILE, request=REQUEST, wait=lambda _: None)
    assert api.writes == [('Player.Stop', {'playerid': 1})]
    assert result['state'] == expected and result['atomic_instance_bound'] is False
    assert result['retry_allowed'] is False
    assert not any(value in json.dumps(result) for value in ('secret', 'Private', 'Cookie', 'NATURAL_EOF', 'STOP'))


def test_trace_requires_first_request_and_does_not_report_causal_handoffs():
    api = Stock('request')
    result = stock_trace(api, 30, REQUEST, wait=lambda _: None)
    assert len(result['samples']) == 1 and result['samples'][0]['state'] == 'unavailable'
    assert not result['causal_handoff_verified'] and not api.writes
    result = stock_trace(Stock(), 2, REQUEST, wait=lambda _: None)
    assert len(result['samples']) == 4 and result['samples'][0]['video']['file_sha256'] == FILE
    assert 'secret' not in str(result)


def test_tcp_client_handles_partial_utf8_and_unrelated_notifications_in_one_connection(monkeypatch):
    import socket
    messages = iter([b'{"method":"Player.OnPlay"}\n{"id":709,"result":"\xe8', b'\xa7\x86\xe9\xa2\x91"}'])
    calls = []

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def sendall(self, raw): calls.append(json.loads(raw))
        def recv(self, size): return next(messages)
        def settimeout(self, delay): assert 0 < delay <= 3

    def connect(address, timeout):
        assert address == ('127.0.0.1', 9090) and timeout == 3
        return Connection()

    monkeypatch.setattr(socket, 'create_connection', connect)
    assert stock_rpc('Player.GetActivePlayers') == '视频'
    assert len(calls) == 1 and calls[0]['method'] == 'Player.GetActivePlayers'


def test_remote_script_accepts_only_bound_stock_inputs():
    compile(tool.REMOTE, '<attended>', 'exec')
    for field in ('../media', '', 'a'*32):
        with pytest.raises(ValueError):
            stock_action(Stock(), 'stop', file_sha256=field)
