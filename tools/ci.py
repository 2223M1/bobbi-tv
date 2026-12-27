"""Fast preflight, then isolated Kodi test processes and reproducible builds."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
PY = [sys.executable, '-B']
ISOLATED = ('tests/private_baseline', 'tests/preparation_regression')
SMOKE = ('tests/test_n01_juku_account_convergence.py', 'tests/test_source_picker.py',
         'tests/test_catalog_batch_remote.py', 'tests/test_architecture_graph.py')
FAST_SECONDS = 45


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()


def partition(files, workers, history):
    """Schedule long files first. Keep every file's fixtures in one process."""
    parts = [[] for _ in range(workers)]
    load = [0.] * workers
    for path in sorted(files, key=lambda p: (-history.get(Path(p).stem, .5), p)):
        i = load.index(min(load))
        parts[i].append(path)
        load[i] += history.get(Path(path).stem, .5)
    return [sorted(part) for part in parts if part]


def collect(path):
    # Pytest itself decides which files and parameterized cases belong to primary.
    nodes = [line.split('::', 1)[0].replace('\\', '/') for line in path.read_text('utf8').splitlines()
             if line.startswith(('tests/', 'tests\\')) and '::' in line]
    if not nodes or any(f.startswith(ISOLATED) or not f.endswith('.py') for f in nodes):
        raise ValueError('Invalid primary collection')
    return Counter(nodes)


def combine(root, names, expected):
    suites = ET.Element('testsuites')
    seen, counts = set(), Counter()
    for name in names:
        report = ET.parse(root / (name+'.xml'))
        for suite in report.iter('testsuite'):
            suites.append(suite)
            for row in suite.iter('testcase'):
                key = row.get('classname'), row.get('name')
                if key in seen:
                    raise ValueError(f'Duplicate primary case {key}')
                seen.add(key)
                counts[key[0].split('.')[1]] += 1
    if counts != Counter({Path(f).stem:n for f,n in expected.items()}):
        raise ValueError(f'Incomplete primary report: {len(seen)} of {sum(expected.values())}')
    ET.ElementTree(suites).write(root/'primary.xml', encoding='utf-8', xml_declaration=True)


def batch(output, commands, head, *, limit=None, slots=6):
    """Finish or stop the children we launched before leaving either tier."""
    pending = list(commands.items())
    active, results = {}, []
    env = dict(os.environ, BOBBI_TEST_PYTHON=sys.executable, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
    deadline = time.monotonic() + limit if limit else None
    try:
        while pending or active:
            while pending and len(active) < slots:
                name, cmd = pending.pop(0)
                with (output/(name+'.log')).open('wb') as stream:
                    process = subprocess.Popen(cmd, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, env=env)
                active[name] = process, time.monotonic()
            for name, (proc, start) in list(active.items()):
                code = proc.poll()
                timed_out = code is None and deadline is not None and time.monotonic() >= deadline
                if code is None and not timed_out:
                    continue
                row = dict(name=name, exit=124 if timed_out else code, seconds=round(time.monotonic()-start, 2),
                           command=commands[name], commit=head)
                (output/(name+'.json')).write_text(json.dumps(row, indent=2), 'utf8')
                print(name, row['exit'], row['seconds'], flush=True)
                results.append(row)
                if code is not None:
                    del active[name]
                if row['exit']:
                    print((output/(name+'.log')).read_text('utf8', errors='replace')[-2500:], flush=True)
                    return results
            if active:
                time.sleep(.05)
    finally:
        for proc, _ in active.values():
            if proc.poll() is None:
                proc.terminate()
        for proc, _ in active.values():
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    return results


def run(out, workers):
    out.mkdir(parents=True, exist_ok=True)
    head = git('rev-parse', 'HEAD')
    if git('status', '--porcelain') or (out/'results.json').exists():
        raise ValueError('Use a clean checkout and a fresh evidence folder')

    def pytest(name, *files):
        return [*PY, '-m', 'pytest', '-p', 'no:cacheprovider', '-q', '-rs', *files, '--junitxml='+str(out/(name+'.xml'))]

    start = time.monotonic()
    quick = {
        'smoke': pytest('smoke', '-x', *SMOKE),
        'smoke-legacy': pytest('smoke-legacy', '-x', 'tests/private_baseline/test_ce2020_native_stop.py'),
        'collect': [*PY, '-m', 'pytest', '-p', 'no:cacheprovider', '-q', '--collect-only', 'tests',
                    *('--ignore='+d for d in ISOLATED)],
        'generated': [*PY, 'tools/generate_home_rails.py', '--check'],
        'versions': [*PY, 'tools/check_release_versions.py', '--published-feed', 'repository/stable/current.json'],
        'materials': [*PY, 'tools/update_glass_assets.py', '--check'],
        'appearance': [*PY, 'tools/appearance_snapshot.py'],
        'vendor': [*PY, 'tools/vendor_licenses.py'],
        'frontend': ['node', '--test', *map(str,sorted((ROOT/'tests/frontend').glob('test_*.cjs')))],
        'diagnostics': ['node', '--test', 'infra/diagnostics/intake.test.mjs'],
    }
    first = batch(out, quick, head, limit=FAST_SECONDS)
    quick_time = round(time.monotonic()-start, 2)
    checks = [r for r in first if r['name'] not in ('smoke', 'smoke-legacy', 'collect')]
    if not any(r['exit'] for r in first):
        expected = collect(out/'collect.log')
        history = json.loads(Path(__file__).with_name('ci-durations.json').read_text('utf8'))
        shards = {'primary-'+str(i): pytest('primary-'+str(i), *group)
                  for i,group in enumerate(partition(expected, workers, history), 1)}
        full = {
            **shards,
            'legacy': pytest('legacy', ISOLATED[0]),
            'preparation': pytest('preparation', ISOLATED[1]),
            'android': pytest('android', 'android/tests'),
            'vendor-runtime': pytest('vendor-runtime', 'tests/test_vendored_http_runtime.py'),
            'architecture': [*PY, 'tools/architecture_graph.py', '--revision', 'HEAD', '--output', str(out/'graph'),
                             '--manifest', 'docs/architecture/ownership-manifest.json', '--fail-on-boundary'],
            'source-first': [*PY, 'tools/build_release.py', '--source-check', '--output', str(out/'source-first')],
            'source-second': [*PY, 'tools/build_release.py', '--source-check', '--output', str(out/'source-second')],
        }
        began = time.monotonic()
        runs = batch(out, full, head, slots=workers+2)
        checks.extend(r for r in runs if r['name'] not in shards)
        done = [r for r in runs if r['name'] in shards]
        rc = next((r['exit'] for r in done if r['exit']), 0 if len(done)==len(shards) else 125)
        wall = round(time.monotonic()-began, 2)
        if rc == 0:
            combine(out, shards, expected)
        primary = dict(name='primary', exit=rc, seconds=wall, commit=head, shards=done)
        (out/'primary.json').write_text(json.dumps(primary, indent=2), 'utf8')
        checks.append(primary)
        if not any(r['exit'] for r in runs):
            checks.extend(batch(out, {
                'stock-only': [*PY, 'tools/check_stock_kodi.py', str(out/'source-first'), '--source-check'],
                'reproducible': [*PY, 'tools/check_repository.py', str(out/'source-first'), str(out/'source-second')],
            }, head))
    counts = {}
    for name in ('primary','legacy','preparation','android','vendor-runtime','windows'):
        path = out/(name+'.xml')
        if path.is_file() and path.stat().st_size:
            counts[name] = Counter(next((s for s in ('failure','error','skipped') if case.find(s) is not None), 'passed')
                                   for case in ET.parse(path).iter('testcase'))
    result = dict(commit=head, end=git('rev-parse','HEAD'), dirty=git('status','--porcelain'),
                  checks=checks, tests=counts, quick=first, quick_seconds=quick_time, seconds=round(time.monotonic()-start, 2))
    (out/'results.json').write_text(json.dumps(result, indent=2), 'utf8')
    print(json.dumps(dict(commit=head, tests=counts, exits={r['name']:r['exit'] for r in checks}, seconds=result['seconds'])))
    return int(len(checks)!=17 or any(r['exit'] for r in first+checks) or head!=result['end'] or bool(result['dirty']))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--workers', type=int, choices=(4,5,6), default=min(6, max(4, os.cpu_count() or 4)))
    args = parser.parse_args()
    raise SystemExit(run(args.output.resolve(), args.workers))
