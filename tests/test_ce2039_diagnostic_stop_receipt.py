"""A stock 115 observation cannot silently stop playback or execute a stale receipt."""
import json
from pathlib import Path
import sys

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import ce_115_direct_start as driver
import ce_115_direct_remote as shared


def owned_record():
    return dict(run_id='a'*32, request_id='b'*32, file_sha256='c'*64)


def run_stop(tmp_path, record, action):
    program = driver.stop_code(record)
    prefix, suffix = program.split('folder = Path(', 1)
    namespace = {}
    exec(prefix, namespace)
    namespace.update(Path=lambda _:tmp_path, stock_action=action)
    exec('folder = Path(' + suffix, namespace)


@pytest.mark.parametrize('field', ['request_id','run_id','file_sha256'])
def test_changed_trial_is_rejected_before_input(tmp_path, field):
    current = owned_record()
    stale = dict(current)
    stale[field] = 'd' * len(stale[field])
    (tmp_path/'result.json').write_text(json.dumps(current))
    with pytest.raises(ValueError, match='DIAGNOSTIC_SCOPE'):
        run_stop(tmp_path, stale, lambda *a, **k: pytest.fail('Unowned action'))
    assert not (tmp_path/'attended-stop.json').exists()


@pytest.mark.parametrize('field', ['request_id','run_id','file_sha256'])
def test_invalid_or_old_receipt_has_no_stop_route(field):
    stale = owned_record()
    stale[field] = '../unsafe'
    with pytest.raises(shared.DiagnosticError):
        driver.stop_code(stale)


def test_stop_is_one_explicit_command_with_independent_immutable_start_record(tmp_path):
    current = owned_record()
    original = json.dumps(current)
    (tmp_path/'result.json').write_text(original)
    calls = []

    def action(rpc, name, **params):
        calls.append((name, params))
        assert json.loads((tmp_path/'attended-stop.json').read_text()) == dict(state='unconfirmed', retry_allowed=False)
        return dict(state='idle_observed', retry_allowed=False, atomic_instance_bound=False)

    run_stop(tmp_path, current, action)
    assert (tmp_path/'result.json').read_text() == original
    assert calls == [('stop', dict(request=current['request_id'], file_sha256=current['file_sha256']))]
    assert json.loads((tmp_path/'attended-stop.json').read_text())['state'] == 'idle_observed'
    with pytest.raises(FileExistsError):
        run_stop(tmp_path, current, action)
    assert len(calls) == 1
