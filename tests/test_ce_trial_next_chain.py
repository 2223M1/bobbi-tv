"""Never treat a different active item as proof of a causal handoff."""
import ast
from pathlib import Path

import pytest


def observe(samples):
    path = Path(__file__).resolve().parents[1] / 'tools/ce_trial_remote.py'
    node = next(n for n in ast.parse(path.read_text(encoding='utf-8')).body
                if isinstance(n, ast.FunctionDef) and n.name == 'watch_next')
    def read(api, seconds, request):
        assert seconds == 12 and request == 'a' * 32
        return dict(samples=samples, mutation_performed=False, causal_handoff_verified=False)
    env = dict(stock_trace=read, rpc=lambda *args: pytest.fail('Unexpected player mutation'))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), env)
    return env['watch_next'](dict(request_id='a' * 32, file_sha256='1' * 64), 12)


@pytest.mark.parametrize('change', ['different', 'same_file', 'same_request', 'mismatch', 'gap', 'idle'])
def test_observation_keeps_gaps_and_does_not_promote_a_manual_selection(change):
    parent = dict(request_id='a' * 32, file_sha256='1' * 64)
    child = dict(request_id='b' * 32, file_sha256='2' * 64)
    if change == 'same_file':
        child['file_sha256'] = parent['file_sha256']
    if change == 'same_request':
        child['request_id'] = parent['request_id']
    if change == 'mismatch':
        parent['file_sha256'] = '3' * 64
    rows = [dict(state='active', video=parent), dict(state='idle', video=None)]
    if change == 'gap':
        rows.append(dict(state='unavailable'))
    if change != 'idle':
        rows.append(dict(state='active', video=child))
    settlement = observe(rows)
    assert settlement['item_changed'] == (change in ('different', 'gap'))
    assert settlement['acquisition_gaps'] == int(change == 'gap')
    assert settlement['parent_matched'] == (change != 'mismatch')
    assert settlement['passed'] is None and settlement['terminal_reason'] is None
    assert not settlement['causal_handoff_verified'] and not settlement['mutation_performed']


def test_reserved_next_waits_for_public_video_end_not_an_old_or_manual_stop(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    clock = [20.0]
    sends = [(20.15, 'other', '{"end":true}'), (20.4, 'xbmc', '{"end":false}'),
             (20.6, 'xbmc', '{"end":true,"player":{"playerid":0},"item":{"type":"song"}}'),
             (24.8, 'xbmc', '{"end":true,"item":{"type":"episode"}}')]

    class Monitor:
        def abortRequested(self):
            return False

        def waitForAbort(self, seconds):
            clock[0] += seconds
            while sends and sends[0][0] <= clock[0]:
                _, sender, body = sends.pop(0)
                self.onNotification(sender, 'Player.OnStop', body)
            return False

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=Monitor))
    path = Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi/lib/utils/player/kodi_end_drain.py'
    spec = importlib.util.spec_from_file_location('end_notice_for_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    watch = module.VideoEndMonitor()
    watch.onNotification('xbmc', 'Player.OnStop', '{"end":true}')
    clock[0] = 23.2  # Old notice predates this terminal window.
    assert watch.wait_for_reserved_next(23.2, lambda: False) == 'ready'
    assert 25.9 <= clock[0] < 26.4
    assert watch.wait_for_reserved_next(clock[0], lambda: True) == 'cancelled'
    clock[0] += 5
    start = clock[0]
    assert watch.wait_for_reserved_next(start, lambda: False) == 'timeout'
    assert abs((clock[0] - start) - 12) < 0.001
