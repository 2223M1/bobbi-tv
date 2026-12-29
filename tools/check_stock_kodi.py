"""Read-only release gate for stock Kodi components. Never stages a Kodi image."""
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import stat
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
PLATFORM = 'script.module.bobbi.platform'
RENDERER = PLATFORM + '/resources/renderer/ce-armhf/libbobbi_liquid_glass.so'
GLASS_BOOT = PLATFORM + '/lib/bobbi_platform/ce_glass_boot.py'
GLASS_UNITS = PLATFORM + '/lib/bobbi_platform/ce_glass_units.py'
LANGUAGE = PLATFORM + '/resources/language_packs/resource.language.zh_cn-11.0.105.zip'
_MAX = 256 * 1024 * 1024
_BINARY = (b'\x7fELF', b'MZ', b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08', b'dex\n',
           b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe')
_SUFFIXES = frozenset(('.py', '.xml', '.po', '.txt', '.json', '.md', '.js', '.html', '.pem', '.xsp',
                       '.ttf', '.png', '.jpg', '.svg', '.wav', '.sqlite3', '.xbt', '.hwdb', '.conf'))
_HOST_ACTION = re.compile(
    rb'(?:Bind(?:ReadOnly)?Paths\s*=(?!\(\?P<).*?(?:kodi\.bin|/usr/lib/kodi)|ExecStart\s*=.*(?:kodi\.bin|kodi\.exe|launch\.py)'
    rb'|\bmount\b.{0,100}(?:--bind|-o\s+bind)|\b(?:cp|mv|install|patch)\s+[^\n]{0,240}/(?:usr/lib/kodi|flash)/'
    rb'|(?:/usr/lib/kodi/|/flash/|system/addon-manifest\.xml)[^\n]{0,140}(?:\.write_(?:bytes|text)\(|[\'"](?:wb?|ab?)[\'"])'
    rb'|(?:copy(?:2|file)?|rename|replace|symlink|link)\([^\n]{0,240},\s*[\'"]/(?:usr/lib/kodi|flash)/'
    rb'|(?:^|\n)\s*(?:diff --git a/xbmc/|--- a/xbmc/))', re.I)
_PRIVATE_PLAYER = re.compile(rb'\b(?:Player|System)\.(?:On)?Bobi[A-Z_]', re.I)
_PRELOAD = re.compile(
    rb'\bLD_PRELOAD\s*=|[\'"]LD_PRELOAD[\'"]\s*(?:\]\s*=|:)|\bputenv\s*\(\s*[\'"]LD_PRELOAD[\'"]', re.I)


def _pin(module, name):
    """Read the reviewed constants without importing host code into the builder."""
    raw = (ROOT / 'addons' / module).read_bytes()
    pins = re.findall(rb'^' + name + rb'\s*=\s*[\'"]([a-f0-9]{64})[\'"]', raw, re.M)
    if len(pins) != 1:
        raise ValueError('Missing or ambiguous renderer approval')
    return pins[0].decode('ascii')


def _pairs(items):
    values = {}
    for key, value in items:
        if key in values:
            raise ValueError('Duplicate manifest key')
        values[key] = value
    return values


def _payload(name, data):
    if name == RENDERER:
        # The reviewed GLES2 library is the only binary in the Kodi distribution.
        info = json.loads((ROOT / 'addons' / PLATFORM / 'resources/renderer/glass_assets.json').read_bytes())
        if (data[:6] != b'\x7fELF\x01\x01' or data[16:20] != b'\x03\x00\x28\x00'
                or int.from_bytes(data[36:40], 'little') & 0x600 != 0x400
                or info['renderer'] != name or len(data) != info['renderer_bytes']
                or info['renderer_sha256'] != _pin(GLASS_BOOT, b'PACKAGED_RENDERER')
                or hashlib.sha256(data).hexdigest() != info['renderer_sha256']):
            raise ValueError('Unverified Liquid Glass renderer')
        return
    if name == LANGUAGE:
        info = json.loads((ROOT / 'addons' / PLATFORM / 'resources/language_packs/provenance.json').read_bytes())
        if len(data) != info['bytes'] or hashlib.sha256(data).hexdigest() != info['sha256']:
            raise ValueError('Unverified language resource')
        with ZipFile(BytesIO(data)) as pack:
            if (sorted(pack.namelist()) != sorted(info['members'])
                    or any(not path.startswith('resource.language.zh_cn/') for path in pack.namelist())):
                raise ValueError('Invalid language resource')
            for member in pack.infolist():
                if member.file_size > _MAX:
                    raise ValueError('Oversized language resource')
                _payload(member.filename, pack.read(member))
        return
    path = PurePosixPath(name.lower())
    if (path.suffix not in _SUFFIXES or data.startswith(_BINARY)
            or path.name in ('addon-manifest.xml', 'advancedsettings.xml', 'guisettings.xml')
            or 'system' in path.parts[1:] or 'userdata' in path.parts[1:]
            or (path.suffix in ('.conf', '.hwdb') and not re.fullmatch(
                r'skin\.bobbi\.cinema/extras/(?:ur02|cmbremote|zidoo)/[^/]+', name))):
        raise ValueError('Host, executable or unreviewed member in stock Kodi package: ' + name)
    if path.suffix in ('.py', '.xml', '.js', '.conf'):
        # Kodi 18 dropped this label. An unknown guard silently reads false,
        # allowing a refresh or an app restart over a user's open dialog.
        if b'system.hasmodaldialog' in data.lower():
            raise ValueError('Removed Kodi modal condition in ' + name)
        if _PRIVATE_PLAYER.search(data):
            raise ValueError('Private Kodi player method in ' + name)
        if _HOST_ACTION.search(data):
            raise ValueError('Host replacement instruction in ' + name)
        if name == GLASS_BOOT:
            if hashlib.sha256(data).hexdigest() != _pin(GLASS_UNITS, b'GUARD_HASH'):
                raise ValueError('Unapproved process injection guard')
        elif _PRELOAD.search(data):
            raise ValueError('Unapproved process injection in ' + name)


def _entrypoints(meta, hashes):
    for extension in meta.findall('./extension'):
        point = extension.get('point')
        if any(name.startswith('library_') for name in extension.attrib):
            raise ValueError('Binary Kodi extension')
        library = extension.get('library')
        if point in ('xbmc.python.pluginsource', 'xbmc.python.script', 'xbmc.subtitle.module', 'xbmc.service'):
            if not library or not library.endswith('.py') or library not in hashes:
                raise ValueError('Non-local Kodi entrypoint')
        elif point == 'xbmc.python.module':
            if not library or not any(name.startswith(library + '/') for name in hashes):
                raise ValueError('Non-local Kodi module')
        elif library is not None or point not in (
                'xbmc.gui.skin', 'xbmc.addon.metadata', 'xbmc.addon.repository', 'kodi.resource.uisounds'):
            raise ValueError('Unreviewed Kodi extension')


def check_component(archive, addon, version):
    """Inspect one already-open archive. Return hashes of the inspected payloads."""
    if not isinstance(addon, str) or not re.fullmatch(r'[a-z0-9]+(?:[_.-][a-z0-9]+)*', addon):
        raise ValueError('Invalid component ID')
    entries = archive.infolist()
    if len(entries) > 10000 or sum(member.file_size for member in entries) > _MAX:
        raise ValueError('Oversized component')
    seen, hashes = set(), {}
    for member in entries:
        name = member.filename
        path = PurePosixPath(name)
        mode = member.external_attr >> 16
        if (len(path.parts) < 2 or path.parts[0] != addon or path.as_posix() != name or '..' in path.parts
                or name != member.orig_filename or '\\' in name or ':' in name or member.flag_bits & 1
                or any(part.endswith((' ', '.')) for part in path.parts) or not name.isprintable()
                or name.casefold() in seen or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or mode & 0o111):
            raise ValueError('Unsafe component member')
        seen.add(name.casefold())
        data = archive.read(member)
        _payload(name, data)
        relative = name[len(addon) + 1:]
        if relative == 'addon.xml':
            if b'<!ENTITY' in data.upper() or b'<!DOCTYPE' in data.upper():
                raise ValueError('Invalid addon metadata')
            meta = ET.fromstring(data)
            if meta.tag != 'addon' or meta.get('id') != addon or meta.get('version') != version:
                raise ValueError('Component metadata mismatch')
        hashes[relative] = hashlib.sha256(data).hexdigest()
    if 'addon.xml' not in hashes:
        raise ValueError('Missing addon metadata')
    _entrypoints(meta, hashes)
    return hashes


def check_repository(directory, *, source_check, inventory=None):
    """Bind all component reads to frozen bytes, without installing or writing files."""
    directory = Path(directory).resolve()
    if inventory is None:
        inventory = json.loads((ROOT / 'release/source-inventory.json').read_bytes())['components']
    if any((directory / name).exists() for name in ('system', 'userdata', 'portable_data')):
        raise ValueError('Refusing a host or profile directory')
    manifest = directory / 'manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 2**20:
        raise ValueError('Invalid component manifest')
    built = json.loads(manifest.read_bytes(), object_pairs_hook=_pairs)
    if source_check:
        if built.get('channel') != 'source-check' or built.get('installable') is not False:
            raise ValueError('Non-installable source-check required')
    elif built.get('channel') == 'source-check' or built.get('installable') is False:
        raise ValueError('Source-check artifacts are not installable')
    rows = built.get('components')
    if not isinstance(rows, list) or len(rows) != len(inventory) or not rows:
        raise ValueError('Incomplete component generation')
    checked = set()
    for row in rows:
        addon, version = row['id'], row['version']
        if (not isinstance(addon, str) or addon not in inventory or addon in checked
                or not re.fullmatch(r'[a-z0-9]+(?:[_.-][a-z0-9]+)*', addon) or not isinstance(version, str)
                or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+(?:[+~-][a-zA-Z0-9._-]+)?', version)
                or row['file'] != f'{addon}/{addon}-{version}.zip'
                or type(row['bytes']) is not int or not 0 < row['bytes'] <= _MAX):
            raise ValueError('Invalid component row')
        checked.add(addon)
        target = directory / row['file']
        if (target.resolve() != target or directory not in target.parents or not target.is_file()
                or target.stat().st_size != row['bytes']):
            raise ValueError('Untrusted component path')
        with target.open('rb') as stream:
            snapshot = stream.read(row['bytes'] + 1)
        if len(snapshot) != row['bytes'] or hashlib.sha256(snapshot).hexdigest() != row['sha256']:
            raise ValueError('Component hash mismatch')
        with ZipFile(BytesIO(snapshot)) as archive:
            hashes = check_component(archive, addon, version)
        if not source_check and addon == 'script.module.bobbi.core':
            receipt = json.loads((directory / 'application-input.json').read_bytes(), object_pairs_hook=_pairs)
            digest = hashes.pop('resources/tmdb-project.json', None)
            if not digest or digest != receipt.get('sha256'):
                raise ValueError('Application resource differs from its receipt')
        if hashes != inventory[addon]:
            raise ValueError('Archive differs from reviewed source inventory: ' + addon)
    return dict(components=len(checked), source_check=source_check, host_modified=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='Component repository created by build_release.py')
    parser.add_argument('--source-check', action='store_true', help='Require non-installable CI artifacts')
    args = parser.parse_args()
    print(json.dumps(check_repository(args.directory, source_check=args.source_check)))
