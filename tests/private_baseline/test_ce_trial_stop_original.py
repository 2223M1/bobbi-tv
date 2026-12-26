"""Use the actual stock Stop script and an isolated operator journal."""
import ast
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from ce_stock_control import stock_action
from ce_stock_player import stock_item


@pytest.fixture
def chain(tmp_path):
    request = 'e' * 32
    file = 'fixture://item'
    record = dict(request_id=request, file_sha256=sha256(file.encode()).hexdigest())
    path = tmp_path / 'trial.json'
    attempts = []
    events = []
    current = dict(status='unknown', file=file, request=request)
    source = ROOT / 'tools/ce_trial_remote.py'
    nodes = [n for n in ast.parse(source.read_text(encoding='utf-8')).body
             if isinstance(n, ast.FunctionDef) and n.name in ('state', 'stop_original')]

    def rpc(method, params=None):
        events.append(method)
        if method == 'Player.GetActivePlayers':
            return [] if attempts and current['status'] == 'applied' else [dict(type='video',playerid=1)]
        if method == 'Player.GetItem':
            return dict(item={'file':current['file'], 'uniqueid':{'bobbi_request':current['request']}})
        if method == 'Player.GetProperties':
            return dict(speed=1)
        assert method == 'Player.Stop' and params == {'playerid':1}
        pending = json.loads(path.with_suffix('.stock-stop.json').read_text())
        assert pending['state'] == 'unconfirmed' and pending['retry_allowed'] is False
        attempts.append(params)
        if current['status'] == 'unknown':
            raise TimeoutError('Private response')
        return 'OK' if current['status'] == 'applied' else False

    def settle(status='applied'):
        current['status'] = status

    def control(*args, **kwargs):
        return stock_action(*args, **kwargs, wait=lambda _: None)

    namespace = dict(time=time, re=re, json=json, rpc=rpc, stock_action=control, stock_item=stock_item,
                     snapshot=lambda: dict(adapter='standard', desired=dict(request_id=request, cancelled=False)),
                     save=lambda value: pytest.fail('Already bound'), RUN_ID='trial', attempt=1,
                     NAME='example', record_path=path)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), namespace)
    return SimpleNamespace(namespace=namespace, record=record, current=current, settle=settle,
        commands=attempts, requests=events, path=path.with_suffix('.stock-stop.json'),
        run=lambda: namespace['stop_original'](record))


@pytest.mark.parametrize('status,expected', [('applied','idle_observed'),('unknown','unconfirmed'),
                                             ('failed','action_rejected')])
def test_reopening_a_receipt_is_read_only_even_if_the_reply_was_lost(chain, status, expected):
    chain.settle(status)
    first = chain.run()
    assert first['state'] == expected and first['terminal_reason'] is None
    assert not first['atomic_instance_bound'] and not first['retry_allowed']
    original = chain.path.read_bytes()
    chain.requests.clear()
    chain.current['file'] = 'other'
    assert chain.run() == first
    assert chain.path.read_bytes() == original and len(chain.commands) == 1 and not chain.requests
    assert b'Private' not in original


@pytest.mark.parametrize('field', ['file','request'])
def test_a_different_video_never_receives_the_operator_action(chain, field):
    chain.current[field] = '1' * 32
    with pytest.raises(RuntimeError):
        chain.run()
    assert not chain.commands and not chain.path.exists()


@pytest.mark.parametrize('field', ['RUN_ID','NAME','attempt'])
def test_wrong_journal_scope_never_authorizes_a_replay(chain, field):
    chain.run()
    chain.namespace[field] = 'changed'
    with pytest.raises(ValueError, match='SCOPE_CHANGED'):
        chain.run()
    assert len(chain.commands) == 1


def test_invalid_journal_is_not_silently_overwritten(chain):
    chain.path.write_text('{')
    with pytest.raises(ValueError):
        chain.run()
    assert chain.path.read_text() == '{' and not chain.commands
