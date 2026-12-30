"""Never treat a different active item as proof of a causal handoff."""
import ast
from pathlib import Path

import pytest

from test_standard_product import handoff, product, selected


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


@pytest.mark.parametrize('terminal', ['ENDED', 'STOPPED', 'ERROR', 'idle'])
def test_resident_waits_for_matched_video_end_and_idle_before_handoff(product, terminal):
    actor, state, now = product.actor, product.state, product.clock
    data = selected(product)
    actor.session.next_loader = lambda *_: dict(data, request_id='b' * 32, url='https://media.example/child')
    handoff(product, data)
    actor.session.worker.join(1)
    state.position = 99.
    actor.tick()
    actor.player.onPlayBackEnded()  # An old callback while Kodi still plays.
    actor.tick()
    state.playing = False
    actor.tick()
    now[0] += .5
    actor.tick()
    assert len(state.opened) == 1 and not state.saved[-1]['completed']
    if terminal == 'ENDED':
        actor.player.onPlayBackEnded()
    elif terminal == 'STOPPED':
        actor.player.onPlayBackStopped()
    elif terminal == 'ERROR':
        actor.player.onPlayBackError()
    actor.tick()
    now[0] += .2
    actor.tick()
    assert len(state.opened) == 1
    now[0] += .1
    actor.tick()
    actor.tick()
    assert len(state.opened) == 1 + int(terminal == 'ENDED')
    assert state.saved[-1]['completed'] == (terminal == 'ENDED')
