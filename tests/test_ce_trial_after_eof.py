"""A test driver may proceed after proven EOF, never an unfinished selection."""
import ast
from copy import deepcopy
from pathlib import Path
import pytest

tree = ast.parse((Path(__file__).parents[1] / 'tools/ce_trial_remote.py').read_text(encoding='utf-8'))
function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'can_start_trial')
scope = {}
exec(compile(ast.Module(body=[function], type_ignores=[]), '<real-trial-start-guard>', 'exec'), scope)
can_start = scope['can_start_trial']


@pytest.mark.parametrize('desired', [None, {'request_id': 'a' * 32, 'cancelled': True}])
def test_retired_or_empty_standard_selection_allows_manual_trial(desired):
    assert can_start({'adapter': 'standard', 'desired': desired})


@pytest.mark.parametrize('cancelled', [None, False, 1, 'true'])
def test_old_terminal_or_unconfirmed_request_cannot_authorize_manual_trial(cancelled):
    assert not can_start(dict(desired=dict(request_id='a' * 32, cancelled=cancelled),
                              terminal={'reason': 'NATURAL_EOF'}))


def test_picker_guard_requires_idle_and_the_same_retired_request():
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'assert_picker_idle')
    state = dict(adapter='standard', desired=dict(request_id='a'*32, cancelled=True))
    players = []
    env = dict(can_start_trial=can_start, snapshot=lambda: deepcopy(state), rpc=lambda method: players)
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<picker-idle>', 'exec'), env)
    env['assert_picker_idle']({'prior_request':'a'*32})
    with pytest.raises(AssertionError, match='USER_CHANGED_SELECTION'):
        env['assert_picker_idle']({'prior_request':'b'*32})
    state['desired']['cancelled'] = False
    with pytest.raises(AssertionError, match='UNEXPECTED_SELECTION'):
        env['assert_picker_idle']({'prior_request':'a'*32})
    players.append({'type': 'video', 'playerid': 1})
    with pytest.raises(AssertionError, match='UNEXPECTED_PLAYBACK'):
        env['assert_picker_idle']({'prior_request':'a'*32})
