"""Compare shipped appearance files with a readable per-file review receipt.

Run without arguments to check. After reviewing a visual change, --record writes
the new receipt. XML comments and the root addon's version have no visual effect.
Rendering, focus and fallback behavior are tested separately through skin tests.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path('tests/fixtures/appearance.json')
PATHS = ('addons/skin.bobbi.cinema',
         'addons/plugin.video.bobbi/resources/skins/Default')


def fingerprint(name, raw):
    if name.endswith('.xml'):
        if name.endswith('/addon.xml'):
            raw, count = re.subn(rb'(<addon\s[^>]*\bversion=")[^"]*(")', rb'\1VERSION\2', raw, count=1)
            if count != 1:
                raise ValueError('Missing addon version in ' + name)
        raw = ET.canonicalize(raw, with_comments=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def capture(root=ROOT):
    root = Path(root)
    result = {}
    for source in PATHS:
        folder = root / source
        if not folder.is_dir():
            raise ValueError('Appearance directory missing ' + source)
        for path in sorted(folder.rglob('*')):
            if '__pycache__' in path.parts or path.suffix == '.pyc':
                continue
            if path.is_symlink():
                raise ValueError('Appearance symlink ' + str(path))
            if path.is_file():
                name = path.relative_to(root).as_posix()
                result[name] = fingerprint(name, path.read_bytes())
    return result


def changes(expected, actual):
    """Identify each changed file without reconstructing historical layouts."""
    return {name: ('added' if name not in expected else
                   'removed' if name not in actual else 'changed')
            for name in sorted(expected.keys() | actual.keys())
            if expected.get(name) != actual.get(name)}


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))['files']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--record', action='store_true', help='Record the reviewed current files')
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--snapshot', type=Path, default=None)
    args = parser.parse_args(argv)
    target = args.snapshot or args.root / SNAPSHOT
    actual = capture(args.root)
    if args.record:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(dict(schema=1, files=actual), ensure_ascii=False, indent=2) + '\n',
                          encoding='utf-8', newline='\n')
        print('Recorded', len(actual), 'appearance files in', target)
        return 0
    different = changes(load(target), actual)
    for name, reason in different.items():
        print(reason, name)
    if different:
        print('Review these files, then record their intended appearance with --record.')
        return 1
    print('Appearance matches', len(actual), 'reviewed files')
    return 0


if __name__ == '__main__':
    sys.exit(main())
