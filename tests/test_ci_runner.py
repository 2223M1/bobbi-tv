"""The release runner must reject missing work even when every subprocess exits zero."""
import importlib.util
from pathlib import Path
import sys
import time

import pytest

spec = importlib.util.spec_from_file_location('bobbi_ci', Path(__file__).resolve().parents[1]/'tools/ci.py')
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


def test_ci_distributes_the_whole_collection_deterministically(tmp_path):
    log = tmp_path/'collect.log'
    files = [f'tests/test_case_{i}.py' for i in range(40)]
    log.write_text(''.join(f'{path}::test_name[param {i}]\n' for path in files for i in (1, 2)))
    counts = ci.collect(log)
    assert set(counts) == set(files) and sum(counts.values()) == 80
    for width in (4, 5, 6):
        parts = ci.partition(counts, width, {'test_case_1':20})
        assert len(parts) == width and sorted(sum(parts, [])) == sorted(files)
        assert parts == ci.partition(reversed(files), width, {'test_case_1':20})
        assert parts[0] == [files[1]]


def test_ci_never_accepts_a_partial_or_duplicated_junit_file(tmp_path):
    item = '<testcase classname="tests.test_one" name="test_a" time=".1"/>'
    contents = '<testsuites><testsuite>' + item + '</testsuite></testsuites>'
    for key in ('a', 'b'):
        (tmp_path / f'{key}.xml').write_text(contents)
    ci.combine(tmp_path, ['a'], {'tests/test_one.py':1})
    with pytest.raises(ValueError, match='Incomplete'):
        ci.combine(tmp_path, ['a'], {'tests/test_one.py':2})
    with pytest.raises(ValueError, match='Duplicate'):
        ci.combine(tmp_path, ['a', 'b'], {'tests/test_one.py':2})


@pytest.mark.parametrize('code', [3, 124])
def test_gate_stops_before_the_next_command_and_reaps_the_child(tmp_path, code):
    start = time.monotonic()
    script = 'raise SystemExit(3)' if code == 3 else 'import time;time.sleep(4)'
    commands = {'first':[sys.executable,'-c',script], 'next':[sys.executable,'-c','pass']}
    result = ci.batch(tmp_path, commands, 'fixture', limit=.5 if code==124 else 3, slots=1)
    assert [r['exit'] for r in result] == [code] and not (tmp_path/'next.log').exists()
    assert time.monotonic() - start < 3.5
