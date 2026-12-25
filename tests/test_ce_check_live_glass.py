"""The device gate must distinguish disk contents, process identity and successful draws."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import importlib.util
import json
import os
import shutil
import sys

import pytest

from bobbi_platform import ce_glass_boot as boot, ce_glass_host as host

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('case', ['official', 'private_host', 'different_library', 'wrong_inode',
                                  'static', 'restarted', 'qualified_other'])
def test_live_proof_requires_same_executable_mapped_inode_and_new_swaps(tmp_path, monkeypatch, case):
    spec = importlib.util.spec_from_file_location('device_glass_probe', ROOT / 'tools/ce_check_live_glass.py')
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    pid = 123
    proc = tmp_path / 'proc'
    folder = proc / str(pid)
    folder.mkdir(parents=True)
    (proc / 'stat').write_text('btime 1700000000\n')
    (folder / 'exe').write_bytes(b'official' if case not in ('private_host', 'qualified_other') else b'private')
    monkeypatch.setattr(boot, 'STOCK_CE213_AMLOGIC_NG', hashlib.sha256(b'official').hexdigest())
    monkeypatch.setattr(boot, 'opted_in', lambda _: True)
    monkeypatch.setattr(boot, '_release', lambda *a: {'sequence': 1234})
    monkeypatch.setattr(boot, 'verified_module', lambda _s, addons, _exe, **kw: addons / boot.PACKAGED_FILE)
    runtime = tmp_path / 'run'
    runtime.mkdir()
    monkeypatch.setattr(boot, 'RUNTIME', runtime)
    library = runtime / 'libbobbi_liquid_glass.so'
    shutil.copyfile(ROOT / 'addons' / boot.PACKAGED_FILE, library)
    if case == 'different_library':
        library.write_bytes(b'legacy')
        monkeypatch.setattr(boot, 'CE2254_PROBE_RENDERER', boot.sha(library))
    details = library.stat()
    if not hasattr(os, 'major'):
        monkeypatch.setattr(os, 'major', lambda dev: 0, raising=False)
        monkeypatch.setattr(os, 'minor', lambda dev: 1, raising=False)
    dev = f'{os.major(details.st_dev):x}:{os.minor(details.st_dev):x}'
    ino = details.st_ino + int(case == 'wrong_inode')
    (folder / 'maps').write_text(f'001-100 r-xp 000 {dev} {ino} {library}\n')
    monkeypatch.setattr(checker, 'subprocess', SimpleNamespace(
        run=lambda *a, **kw: SimpleNamespace(stdout=str(pid))))
    clock = [10.]
    def publish(step):
        clock[0] += step
        ticks = 1000 if case == 'restarted' and step else 500
        (folder / 'stat').write_text(f'{pid} (kodi.bin) S ' + '0 ' * 18 + str(ticks))
        swaps = 100 if case == 'static' else round(clock[0] * 10)
        (runtime / 'stats.json').write_text(json.dumps(dict(pid=pid, starttime_ticks=ticks,
            enabled=1, total_swaps=swaps, tags_registered=2, blur_runs=2, glass_quads_last_frame=1)))
    publish(0)
    monkeypatch.setattr(checker, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=publish))
    result = checker.check(1, official=case != 'qualified_other', proc=proc, storage=tmp_path)
    assert result['passed'] == (case in ('official', 'qualified_other')), result
    if result['passed']:
        assert result['swap_delta'] == 1 and result['mapped_sha256'] == boot.PACKAGED_RENDERER
        assert result['official_ce213'] == (case == 'official')
