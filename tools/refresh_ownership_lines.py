"""Relocate reviewed ownership anchors when only their line numbers changed."""
import json
from pathlib import Path


def refresh(root):
    root = root.resolve()
    path = root / 'docs/architecture/ownership-manifest.json'
    raw = path.read_bytes()
    manifest = json.loads(raw)
    changed = 0
    files = {}
    for edge in manifest['edges']:
        evidence = edge['evidence']
        source = (root / evidence['path']).resolve()
        if not source.is_relative_to(root):
            raise ValueError('Evidence outside repository')
        if source not in files:
            files[source] = [s.strip() for s in source.read_text(encoding='utf-8-sig').splitlines()]
        lines = files[source]
        line, anchor = evidence['line'], evidence['anchor']
        if 1 <= line <= len(lines) and lines[line - 1] == anchor:
            continue
        if not anchor or lines.count(anchor) != 1:
            raise ValueError(f"Review missing or ambiguous anchor in {source} at line {line}")
        evidence['line'] = lines.index(anchor) + 1
        changed += 1
    if changed:
        payload = (json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode()
        path.write_bytes(payload.replace(b'\n', b'\r\n') if b'\r\n' in raw else payload)
    return changed


if __name__ == '__main__':
    print('Ownership line numbers updated:', refresh(Path(__file__).resolve().parents[1]))
