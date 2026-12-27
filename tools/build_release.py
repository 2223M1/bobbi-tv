"""Reproducible offline Kodi components from a reviewed explicit inventory.

This delegates installation/update lifecycle to Kodi. It does NOT activate the
experimental custom atomic updater or claim real-device certification.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from delivery_policy import require_clean
from check_stock_kodi import check_component
from generate_home_rails import check_generated
from generate_source_rows import sync_source_rows
from update_glass_assets import DEFAULT_OUT_REL, build_manifest, render_manifest_bytes

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / 'release/source-inventory.json'
OFFICIAL = {'xbmc.python', 'xbmc.gui', 'script.module.pycryptodome'}  # Official Kodi ABI-native host modules.
LOCAL_RESOURCE = ('script.module.bobbi.core', 'resources/tmdb-project.json')


def sources():
    result = {}
    for base in (ROOT / 'addons', ROOT / 'third_party/addons'):
        for source in sorted(base.glob('*/addon.xml')):
            addon = ET.parse(source).getroot().attrib['id']
            if source.parent.name != addon or addon in result:
                raise ValueError('Duplicate or mismatched addon')
            result[addon] = source.parent
    return result


def _entry_extensions(root):
    """CE2255 copies only its original bootstrap plus the signed launcher's own files.

    Account for new modules in both signed inventories, always reading the
    same reviewed platform source. No generated copy lives in the checkout.
    """
    if root.name != 'script.bobbi.start':
        return {}
    import sys
    platform = root.parent / 'script.module.bobbi.platform/lib/bobbi_platform'
    sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.platform/lib'))
    try:
        from bobbi_platform.ce_entry import ENTRY_EXTENSIONS
    finally:
        sys.path.pop(0)
    return {'bootstrap/bobbi_platform/' + name: platform / name for name in ENTRY_EXTENSIONS}


def files(root):
    result = {}
    for path in sorted(root.rglob('*')):
        if '__pycache__' in path.parts or path.suffix == '.pyc':
            continue
        if path.is_symlink():
            raise ValueError('Symlink source')
        if path.is_file():
            name = path.relative_to(root).as_posix()
            if (root.name, name) == LOCAL_RESOURCE:
                continue  # Separate maintainer input; a clean Git clone stays testable.
            if (root.name == 'script.module.bobbi.catalog'
                    and name.casefold().startswith(('resources/catalog.sqlite3.', 'resources/catalog.sqlite3-'))):
                # Only the published database belongs here, never editor
                # backups or SQLite's private WAL/SHM/rollback journal.
                continue
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    for name, path in _entry_extensions(root).items():
        if name in result or path.is_symlink() or not path.is_file():
            raise ValueError('Invalid launcher extension: ' + name)
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    require_clean(result, root.name)
    if root.name == 'skin.bobbi.cinema':
        # Source retains historical design inputs and their provenance. Ship
        # every font used by a layout, including icon and fallback font sets.
        fonts = {'fonts/' + (node.text or '').strip() for xml in root.glob('*/Font.xml')
                 for node in ET.parse(xml).iter('filename')}
        if not fonts or not fonts <= result.keys():
            raise ValueError('Missing or invalid skin font reference')
        result = {name: digest for name, digest in result.items()
                  if not name.startswith('fonts/') or name in fonts}
    return result


def check_glass_materials(root):
    manifest = root / DEFAULT_OUT_REL
    if not manifest.is_file() or manifest.read_bytes() != render_manifest_bytes(build_manifest(root)):
        raise ValueError('Stale glass materials: run tools/update_glass_assets.py')


def refresh():
    sync_source_rows(ROOT)
    check_generated(ROOT)  # Never bless a stale generated skin by refreshing its hash.
    check_glass_materials(ROOT)
    content = {key: files(root) for key, root in sources().items()}
    with INVENTORY.open('w', encoding='utf-8', newline='\n') as output:
        output.write(json.dumps({'schema': 1, 'components': content}, indent=2) + '\n')
    preview = ROOT / 'release/preview-inputs.json'
    value = json.loads(preview.read_text())
    from build_preview import COMPONENTS
    value['components'] = {key: sorted(content[key]) for key in COMPONENTS}
    with preview.open('w', encoding='utf-8', newline='\n') as output:
        output.write(json.dumps(value, indent=2) + '\n')


def archive(root, names, output, extra=None):
    extensions = _entry_extensions(root)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as target:
        for name in sorted(names):
            info = zipfile.ZipInfo(root.name + '/' + name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            source = extensions.get(name, root / name)
            raw = source.read_bytes()
            if isinstance(names, dict) and hashlib.sha256(raw).hexdigest() != names[name]:
                raise ValueError('Packaging input changed: ' + name)
            target.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        for name, raw in sorted((extra or {}).items()):
            if name in names or (root.name, name) != LOCAL_RESOURCE:
                raise ValueError('Unreviewed local build resource')
            info = zipfile.ZipInfo(root.name + '/' + name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            target.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def project_resource(roots):
    """One explicit application input, frozen before packaging; never account state."""
    import importlib.util
    root = roots[LOCAL_RESOURCE[0]]
    spec = importlib.util.spec_from_file_location('build_project_metadata', root / 'lib/bobbi_core/project_metadata.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = root / LOCAL_RESOURCE[1]
    key = module.tmdb_key(path)
    if not key:
        raise ValueError('Maintainer TMDb project configuration required; no user account needed')
    # Canonicalize only already-validated application fields. The original file
    # is not re-read after validation, avoiding a check/package substitution.
    raw = json.dumps(dict(schema=1, application='Bobbi TV', api_key=key,
        use='personal-noncommercial', attribution=module.ATTRIBUTION),
        sort_keys=True, separators=(',', ':')).encode('utf-8')
    return raw


def source_provenance():
    """Identify reviewed bytes even for a dirty tree or an offline source copy."""
    result = dict(head_commit=None, head_tree=None, worktree_dirty=None,
        inventory_sha256=hashlib.sha256(INVENTORY.read_bytes()).hexdigest(),
        build_tool_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    try:
        def git(*args):
            return subprocess.check_output(['git', '-C', str(ROOT), *args],
                text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
        commit, tree = git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}')
        dirty = bool(git('status', '--porcelain=v1', '--untracked-files=normal'))
    except (OSError, subprocess.SubprocessError):
        return result  # Null means unavailable; never pretend an archive is clean.
    result.update(head_commit=commit, head_tree=tree, worktree_dirty=dirty)
    return result


def build(destination, *, source_check=False):
    sync_source_rows(ROOT)
    home_rails = check_generated(ROOT)  # Read-only, before any output or inventory work.
    check_glass_materials(ROOT)
    from vendor_licenses import verify, verify_component_archive
    notices = verify()
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    inventory = json.loads(INVENTORY.read_text(encoding='utf-8'))['components']
    roots = sources()
    if set(roots) != set(inventory):
        raise ValueError('Addon inventory changed; review before refreshing')
    # CI verifies the real inventory/archives without reading any local key.
    # This is explicitly not an installable/signable private release.
    local_resource = None if source_check else project_resource(roots)
    manifest = {'version': '0.2.0-private.1', 'channel': 'private-candidate', 'device_verified': False, 'components': []}
    manifest['notices'] = notices
    manifest['source'] = source_provenance()
    manifest['source_generation'] = {'home_rails': home_rails}
    manifest['distribution_cleared'] = not notices['unresolved_components']
    if source_check:
        manifest.update(channel='source-check', installable=False)
    xml = ET.Element('addons')
    for addon, root in roots.items():
        if files(root) != inventory[addon]:
            raise ValueError('Source inventory changed: ' + addon)
        meta = ET.parse(root / 'addon.xml').getroot()
        for dependency in meta.findall('./requires/import'):
            if dependency.get('addon') not in set(roots) | OFFICIAL and dependency.get('optional') != 'true':
                raise ValueError('Unresolved required dependency: ' + dependency.get('addon'))
        version = meta.attrib['version']
        filename = addon + '-' + version + '.zip'
        output = destination / addon / filename
        archive(root, inventory[addon], output,
                {LOCAL_RESOURCE[1]: local_resource}
                if addon == LOCAL_RESOURCE[0] and local_resource is not None else None)
        with zipfile.ZipFile(output) as packaged:
            check_component(packaged, addon, version)
            verify_component_archive(addon, packaged)
        output.with_suffix(output.suffix + '.sha256').write_text(
            hashlib.sha256(output.read_bytes()).hexdigest(), encoding='ascii')
        # Kodi uses raw artwork alongside repository zip paths.
        for node in meta.findall('./extension/assets/*'):
            if node.text and node.text in inventory[addon]:
                target = destination / addon / node.text
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / node.text, target)
        xml.append(meta)
        manifest['components'].append(dict(id=addon, version=version, file=addon + '/' + filename,
            sha256=hashlib.sha256(output.read_bytes()).hexdigest(), bytes=output.stat().st_size))
    raw = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(xml, encoding='utf-8') + b'\n'
    (destination / 'addons.xml').write_bytes(raw)
    # Kodi's checksum file is a change detector, not a security signature.
    (destination / 'addons.xml.md5').write_text(hashlib.md5(raw).hexdigest(), encoding='ascii')
    (destination / 'addons.xml.sha256').write_text(hashlib.sha256(raw).hexdigest(), encoding='ascii')
    application = dict(component=LOCAL_RESOURCE[0], resource=LOCAL_RESOURCE[1], account_state=False)
    if source_check:
        application.update(included=False, mode='source-check')
    else:
        application['sha256'] = hashlib.sha256(local_resource).hexdigest()
    # Identical UTF-8 and LF bytes on Windows and Linux, including the input receipt.
    for name, value in (('manifest.json', manifest), ('application-input.json', application)):
        (destination / name).write_bytes((json.dumps(value, indent=2) + '\n').encode('utf-8'))
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--refresh-inventory', action='store_true')
    parser.add_argument('--source-check', action='store_true',
                        help='No local application input; non-installable, non-signable CI check only')
    parser.add_argument('--output', type=Path, default=ROOT / 'repository')
    args = parser.parse_args()
    if args.refresh_inventory:
        refresh()
    manifest = build(args.output, source_check=args.source_check)
    print('Built', len(manifest['components']), 'components from explicit source inventory;', manifest['channel'])
