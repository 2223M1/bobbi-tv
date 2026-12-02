import importlib.util
import json
from pathlib import Path

path = Path(__file__).resolve().parents[1] / 'tools/home_menu_trace.py'
spec = importlib.util.spec_from_file_location('home_menu_trace', path)
trace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trace)


def test_menu_returns_to_same_card_and_anchor_without_retaining_titles():
    now = [0.0]
    def tick(n):
        now[0] += n
    count = 0
    def rpc(method, **params):
        nonlocal count
        tick(.005)
        if method == 'XBMC.GetInfoLabels':
            count += 1
            if count == 2:
                raise OSError('secret path or account')
            anchor = 'different' if count == 3 else 'secret anchor'
            return dict(zip(params['labels'], ('Home.xml', '9810', '8', '3', 'secret title', anchor, 'secret key')))
        if method == 'GUI.GetProperties':
            return {'currentwindow': {'id': 10106}}
    result = trace.measure(rpc, 9810, clock=lambda: now[0], wait=tick)
    assert result['restored'] and result['back_to_card_ms'] == 95
    assert len(result['events']) == 7 and result['events'][4]['error'] == 'OSError'
    assert 'secret' not in json.dumps(result)


def test_unconfirmed_menu_does_not_send_back_to_home():
    now = [0.0]
    def tick(n): now[0] += n
    def rpc(method, **kwargs):
        if method == 'XBMC.GetInfoLabels':
            return dict(zip(kwargs['labels'], ('Home.xml','9810','8','4','card','anchor','')))
        if method == 'GUI.GetProperties':
            return {'currentwindow': {'id': 10000}}
        assert method == 'Input.ContextMenu'
    result = trace.measure(rpc, 9810, clock=lambda: now[0], wait=tick, timeout=.1)
    assert result['status'] == 'menu_not_confirmed' and not result['restored']


def test_unsettled_scroll_does_not_take_different_anchor_as_return_target():
    now = [0.]
    def tick(n): now[0] += n
    def rpc(method, **params):
        assert method == 'XBMC.GetInfoLabels'
        return dict(zip(params['labels'], ('Home.xml', '9810', '8', '4', 'title', str(now), 'key')))
    result = trace.measure(rpc, 9810, settle=.2, clock=lambda: now[0], wait=tick)
    assert result['status'] == 'card_unsettled' and not result['restored']
    assert len(result['events']) == 5 and all(ev['anchor_changed_before_menu'] for ev in result['events'][1:])
