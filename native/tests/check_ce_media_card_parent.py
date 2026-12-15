"""Test the CE media-card patch on a disposable copy of the pinned Kodi source."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
PATCHES = HERE.parent / 'patches'
UNIT = 'xbmc/windows/GUIMediaWindow.cpp'
OBJECT = 'build/windows/CMakeFiles/windows.dir/GUIMediaWindow.cpp.o'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def contract(code, work, patched):
    helper = ''
    if patched:
        start = code.index('bool IsBobbiMediaCardDirectory(')
        helper = code[start:code.index('\n}', start) + 2]
    begin = code.index('if (!bHideParent', code.index('bool CGUIMediaWindow::GetDirectory('))
    guard = code[begin:code.index('\n  {\n    CFileItemPtr pItem(new CFileItem(".."));', begin)]
    template = (HERE / 'ce_media_card_parent.cpp.in').read_text()
    src = work / ('candidate.cpp' if patched else 'baseline.cpp')
    src.write_text(template.replace('@HELPER@', helper).replace('@GUARD@', guard))
    exe = src.with_suffix('.bin')
    subprocess.run(['g++', '-std=c++17', '-Wall', '-Werror', '-UNDEBUG',
                    f'-DPATCHED={int(patched)}', str(src), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True, timeout=10)


def compile_object(database, original, candidate):
    """Reuse a trusted local CMake entry. Keep all generated files in the scratch tree."""
    row, = (entry for entry in json.loads(database.read_text()) if entry['output'] == OBJECT)
    args = shlex.split(row['command'])
    assert Path(row['file']).resolve() == original.resolve()
    assert args[-4:] == ['-o', OBJECT, '-c', row['file']]
    target = candidate.with_suffix('.o')
    args[-4:] = ['-iquote', str(original.parent), '-o', str(target), '-c', str(candidate)]
    subprocess.run(args, check=True, cwd=row['directory'], timeout=180,
                   env=dict(os.environ, CCACHE_DISABLE='1'))
    # Little-endian ELF32, ET_REL, EM_ARM.
    header = target.read_bytes()[:20]
    assert header[:6] == b'\x7fELF\x01\x01' and header[16:] == b'\x01\x00\x28\x00'
    return target.stat().st_size


def check(tree, database):
    series = json.loads((PATCHES / 'ce-media-card-parent-series.json').read_text())
    entry, = series['patches']
    patch = PATCHES / 'ce-media-card-parent.patch'
    original = tree.resolve() / UNIT
    assert series['source'] == UNIT and series['source_sha256'] == digest(original)
    assert entry['file'] == patch.name and entry['sha256'] == digest(patch)
    report = dict(patch_sha256=digest(patch), source_sha256=digest(original))
    with tempfile.TemporaryDirectory(prefix='ce-media-parent-') as folder:
        work = Path(folder)
        candidate = work / UNIT
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(original.read_bytes())
        for flags in (['--check'], []):
            subprocess.run(['git', 'apply', *flags, str(patch)], cwd=work, check=True)
        before, after = original.read_text(), candidate.read_text()
        # Keep the empty-folder fallback, history restoration and Back handler intact.
        for method in ('bool CGUIMediaWindow::OnBack(', 'void CGUIMediaWindow::OnFilterItems(',
                       'void CGUIMediaWindow::RestoreSelectedItemFromHistory('):
            assert before[before.index(method):before.index('\n}', before.index(method)) + 2] in after
        contract(before, work, False)
        contract(after, work, True)
        report.update(contracts='passed', patched_sha256=digest(candidate))
        if database:
            report.update(arm_object_bytes=compile_object(database, original, candidate),
                          state='COMPILED_NOT_LINKED')
    assert digest(original) == report['source_sha256']
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tree', type=Path, help='CoreELEC Kodi 21.3 source root')
    parser.add_argument('--compile-db', type=Path, help='Trusted CE compile_commands.json')
    args = parser.parse_args()
    check(args.tree, args.compile_db)
