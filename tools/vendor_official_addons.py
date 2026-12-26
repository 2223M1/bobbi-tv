"""Restore only stock Omega add-ons from the reviewed dependency lock."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import stat
from urllib.request import urlopen
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
MIRROR = 'https://mirrors.kodi.tv/addons/omega/'


def restore(addon, record, destination, *, archives=None):
    version = record['version']
    filename = f'{addon}-{version}.zip'
    size = record['archive_bytes']
    if (not re.fullmatch(r'script\.module\.[a-z0-9_.-]+', addon)
            or not re.fullmatch(r'[a-zA-Z0-9.+~-]+', version)
            or record['archive_url'] != MIRROR + addon + '/' + filename
            or type(size) is not int or not 0 < size <= 16 * 1024**2):
        raise ValueError('Unreviewed official add-on')
    source = ((Path(archives) / filename).open('rb') if archives is not None
              else urlopen(record['archive_url'], timeout=60))
    with source:
        data = source.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != record['archive_sha256']:
        raise ValueError('Official archive differs from lock: ' + addon)
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if sum(info.file_size for info in entries) > 64 * 1024**2:
            raise ValueError('Oversized official archive')
        members = {}
        for info in entries:
            path = PurePosixPath(info.filename)
            if (not path.parts or path.parts[0] != addon or '..' in path.parts
                    or '\\' in info.filename or ':' in info.filename
                    or stat.S_ISLNK(info.external_attr >> 16)):
                raise ValueError('Unsafe archive member')
            if info.is_dir():
                continue
            name = path.relative_to(addon).as_posix()
            if name in members or name not in record['files']:
                raise ValueError('Unexpected member')
            body = archive.read(info)
            if hashlib.sha256(body).hexdigest() != record['files'][name]:
                raise ValueError('Member differs from lock')
            members[name] = body
        if set(members) != set(record['files']):
            raise ValueError('Incomplete official archive')
        meta = ET.fromstring(members['addon.xml'])
        if meta.get('id') != addon or meta.get('version') != version:
            raise ValueError('Wrong official package metadata')
    root = destination.resolve() / addon
    pending = []
    for name, payload in members.items():
        path = root / name
        if path.resolve() != path or root not in path.parents or (path.exists() and path.read_bytes() != payload):
            raise ValueError('Refusing to overwrite an existing vendor edit')
        if not path.exists():
            pending.append((path, payload))
    for path, payload in pending:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as stream:
            stream.write(payload)
    return len(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archives', type=Path, help='Use previously downloaded ZIPs offline')
    args = parser.parse_args()
    lock = json.loads((ROOT / 'release/kodi-vendors.json').read_bytes())
    for addon, record in lock.items():
        if record.get('archive_url', '').startswith(MIRROR):
            count = restore(addon, record, ROOT / 'third_party/addons', archives=args.archives)
            print(addon, record['version'], 'files restored:', count)


if __name__ == '__main__':
    main()
