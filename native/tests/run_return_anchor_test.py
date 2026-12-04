"""Compile verbatim production CGUIWindowManager return-anchor methods with negative control."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

METHODS = (
    'void CGUIWindowManager::Remove(int id)',
    'void CGUIWindowManager::PreviousWindow()',
    'void CGUIWindowManager::ActivateWindow_Internal(',
)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def extract_method(text, signature):
    assert text.count(signature) == 1, 'PRODUCTION_METHOD_DRIFT:' + signature
    start = text.index(signature)
    brace = text.index('{', start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


def strip_blocks(candidate, blocks):
    out = candidate
    for block in blocks:
        assert out.count(block) == 1, 'EXPECTED_ANCHOR_BLOCK_MISSING:' + block[:60]
        out = out.replace(block, '', 1)
    return out


REMOVE_BLOCK = '    CBobiGuiGate::Get().ClearReturnAnchorIfWindow(id);\n'
LEAVE_BLOCK = '  CBobiGuiGate::Get().ClearReturnAnchorIfWindow(currentWindow);\n'
SKIP_BLOCK = '''  while (m_windowHistory.size() >= 2)
  {
    const int candidate = m_windowHistory[m_windowHistory.size() - 2];
    if (!CBobiGuiGate::Get().ShouldSkipHistoryWindow(
            candidate, currentWindow, WINDOW_FULLSCREEN_VIDEO, CBobiOpenGate::Get().Epoch()))
      break;
    m_windowHistory.erase(m_windowHistory.end() - 2);
    CBobiGuiGate::Get().ClearReturnAnchorIfWindow(candidate);
  }\n'''
ACTIVATE_BLOCK = '''  const int retiredAnchor = CBobiGuiGate::Get().RetireReturnAnchorIfOtherWindow(
      iWindowID, WINDOW_FULLSCREEN_VIDEO, WINDOW_SCREENSAVER);
  if (retiredAnchor > 0)
  {
    m_windowHistory.erase(
        std::remove(m_windowHistory.begin(), m_windowHistory.end(), retiredAnchor),
        m_windowHistory.end());
  }\n'''


def run(source, output):
    source, output = Path(source), Path(output)
    output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='return-anchor-', dir=output))
    wm_path = source / 'xbmc/guilib/GUIWindowManager.cpp'
    wm_text = wm_path.read_text()
    candidate = '\n\n'.join(extract_method(wm_text, sig) for sig in METHODS) + '\n'
    assert 'ShouldSkipHistoryWindow' in candidate and 'RetireReturnAnchorIfOtherWindow' in candidate
    baseline = strip_blocks(candidate, (REMOVE_BLOCK, LEAVE_BLOCK, SKIP_BLOCK, ACTIVATE_BLOCK))
    no_skip = strip_blocks(candidate, (SKIP_BLOCK,))
    assert 'ShouldSkipHistoryWindow' not in baseline and 'ShouldSkipHistoryWindow' not in no_skip

    fixture = Path(__file__).with_name('return_anchor_test.cpp')
    report = dict(
        scope='verbatim CGUIWindowManager::Remove/PreviousWindow/ActivateWindow_Internal + CBobiGuiGate/CBobiOpenGate',
        source_sha256={
            'xbmc/guilib/GUIWindowManager.cpp': sha(wm_path),
            'xbmc/cores/BobiGuiGate.h': sha(source / 'xbmc/cores/BobiGuiGate.h'),
            'xbmc/cores/BobiOpenGate.h': sha(source / 'xbmc/cores/BobiOpenGate.h'),
        },
        fixture_sha256=sha(fixture),
        tests=[],
    )
    variants = (
        ('candidate', candidate, None),
        ('pre_fix_negative_control', baseline, 'FAIL Scenario A3 explicit Back on 13000 did not retire anchor'),
        ('without_history_skip_negative_control', no_skip, 'FAIL Scenario B1 takeover stop wrongly returned to 13000'),
    )
    for label, text, expected_failure in variants:
        folder = work / label
        folder.mkdir()
        (folder / 'actual_window_manager.inc').write_text(text)
        binary = folder / 'return-anchor-test'
        command = [
            'g++', '-std=c++17', '-O1', '-Wall', '-Wextra', '-Werror', '-UNDEBUG',
            '-Wno-unused-parameter',
            '-I' + str(folder),
            '-I' + str(source / 'xbmc'),
            str(fixture),
            '-o', str(binary),
        ]
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=90)
        assert compiled.returncode == 0, compiled.stdout + compiled.stderr
        trial = subprocess.run([str(binary)], capture_output=True, text=True, timeout=15)
        passed = trial.returncode == 0 if expected_failure is None else (
            trial.returncode == 1 and expected_failure in trial.stderr
        )
        report['tests'].append(dict(
            name=label, passed=passed, exit_code=trial.returncode,
            output=trial.stdout + trial.stderr,
            extracted_sha256=sha(folder / 'actual_window_manager.inc'),
            binary_sha256=sha(binary), command=command,
        ))
    report['passed'] = all(row['passed'] for row in report['tests'])
    path = work / 'result.json'
    path.write_text(json.dumps(report, indent=2) + '\n')
    assert report['passed'], 'RETURN_ANCHOR_TEST_FAILED:' + json.dumps(report['tests'])
    return path, report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    path, report = run(args.source, args.output)
    print(json.dumps(dict(result=str(path), passed=report['passed'])))
