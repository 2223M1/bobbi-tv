"""Verify and atomically synchronize the launcher with its signed platform modules."""
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile
from zipfile import BadZipFile

from .ce_installer import read_installation
from .offline_updates import SignedBundle
from .updates import UpdateError, _Lock, _safe_path, archive_rows
from .upstream_addons import compare_versions, kodi_version

# CE2255 copies these platform files by name and all files in the signed
# launcher. Ship new dependencies there too so the old installer can assemble newer entries.
_LEGACY_BOOTSTRAP = (
    '__init__.py', 'bootstrap_i18n.py', 'ce_installer.py', 'ce_install_ui.py', 'android_ui.py',
    'ce_storage.py', 'ce_recovery.py', 'offline_updates.py', 'catalog_compatibility.py',
    'optimization.py', 'updates.py', 'upstream_addons.py', 'signatures.py', 'release_trust.json',
    'paths.py', 'kodi.py', 'playback.py', 'capabilities.py', 'runtime.py', 'instance_lock.py',
    'online_updates.py', 'online_transport.py', 'online_partial.py', 'online_components.py',
)
_CE2262_EXTENSIONS = ('ce_glass_units.py', 'sound_theme.py')
ENTRY_EXTENSIONS = (
    'direct_http.py', 'ce_removal.py', 'profile_files.py', 'remote_presets.py',
    'ce_entry.py', 'ce_install_language.py', 'ce_install_errors.py', 'ce_kodi_host.py',
    *_CE2262_EXTENSIONS, 'subtitle_defaults.py',
)
_ENTRY_BOOTSTRAP_FILES = _LEGACY_BOOTSTRAP + ENTRY_EXTENSIONS


def _plain_path(value):
    raw = str(value)
    if os.name == 'nt':
        if raw.startswith('\\\\?\\UNC\\'):
            return Path('\\\\' + raw[8:])
        if raw.startswith('\\\\?\\'):
            return Path(raw[4:])
    return Path(value)


def _extract_expected_entry_tree(entry_bytes, entry_row, plat_bytes, plat_row):
    expected = {}
    with zipfile.ZipFile(BytesIO(entry_bytes)) as ezf:
        for row in archive_rows(ezf, entry_row):
            rel_parts = PurePosixPath(row.filename).parts[1:]
            if rel_parts and not row.is_dir():
                expected[tuple(rel_parts)] = ezf.read(row)
    with zipfile.ZipFile(BytesIO(plat_bytes)) as pzf:
        archive_rows(pzf, plat_row)
        names = set(pzf.namelist())
        # Older recovery archives predate the split. Verify exactly the
        # modules that their own signed launcher could have installed.
        modern = compare_versions(entry_row['version'], '0.2.176') >= 0
        for fname in _ENTRY_BOOTSTRAP_FILES if modern else _LEGACY_BOOTSTRAP:
            member = 'script.module.bobbi.platform/lib/bobbi_platform/' + fname
            target = ('bootstrap', 'bobbi_platform', fname)
            # Earlier launchers had neither the shared unit table nor the sound receipt reader.
            if (fname in _CE2262_EXTENSIONS and compare_versions(entry_row['version'], '0.2.181') <= 0
                    and target not in expected and member not in names):
                continue
            if (fname == 'subtitle_defaults.py' and compare_versions(entry_row['version'], '0.2.202') <= 0
                    and target not in expected and member not in names):
                continue
            if member not in names:
                raise UpdateError('ENTRY_BOOTSTRAP_INCOMPLETE')
            content = pzf.read(member)
            if target in expected and expected[target] != content:
                raise UpdateError('ENTRY_BOOTSTRAP_INCOMPLETE')
            expected[target] = content
    if ('addon.xml',) not in expected or ('default.py',) not in expected:
        raise UpdateError('ENTRY_BOOTSTRAP_INCOMPLETE')
    return expected


def _signed_entry(signed):
    """The launcher is assembled only from these two signed components."""
    rows = {row['id']: row for row in signed.manifest['components']}
    entry = rows.get('script.bobbi.start')
    platform = rows.get('script.module.bobbi.platform')
    if not entry or not platform:
        return None, None
    return entry, _extract_expected_entry_tree(
        signed.read(entry['file'], entry['size']), entry,
        signed.read(platform['file'], platform['size']), platform)


def _entry_tree_matches_live(live_entry, expected_files):
    if not live_entry.is_dir() or live_entry.is_symlink():
        return False
    try:
        for rel_parts, expected_raw in expected_files.items():
            dest = live_entry.joinpath(*rel_parts)
            if dest.is_symlink() or not dest.is_file() or dest.read_bytes() != expected_raw:
                return False
    except OSError:
        return False
    return True


def _heal_interrupted_entry_backup(root):
    live_entry = _safe_path(root / 'script.bobbi.start')
    backup_entry = _safe_path(root / '.bobbi-entry-backup')
    if not live_entry.exists() and not live_entry.is_symlink() and backup_entry.is_dir() and not backup_entry.is_symlink():
        os.replace(backup_entry, live_entry)


def _sync_entry_core(bundle_path, root, active_trust, *, host=None, work_path=None, expected_sequence=None, outcome=None):
    out = outcome if isinstance(outcome, dict) else {}
    _heal_interrupted_entry_backup(root)
    if work_path is not None:
        state = read_installation(work_path)
        if state is not None:
            if state.get('host_pending') or state.get('phase') not in ('complete', 'restored'):
                out.update(status='skipped_pending')
                return False
            if state.get('phase') == 'restored':
                out.update(status='skipped_restored')
                return False
            if expected_sequence is not None and state.get('sequence') != expected_sequence:
                out.update(status='skipped_sequence')
                return False
    with SignedBundle(bundle_path, active_trust, 'coreelec') as signed:
        manifest = signed.check_all()
        if expected_sequence is not None and manifest.get('sequence') != expected_sequence:
            out.update(status='skipped_sequence')
            return False
        entry_row, expected_files = _signed_entry(signed)
        if entry_row is None:
            out.update(status='skipped_missing_component')
            return False

    live_entry = _safe_path(root / 'script.bobbi.start')
    live_xml = live_entry / 'addon.xml'
    live_ver = None
    if live_xml.is_file() and not live_entry.is_symlink() and not live_xml.is_symlink():
        try:
            parsed_ver = ET.fromstring(live_xml.read_bytes()).get('version')
            if isinstance(parsed_ver, str):
                kodi_version(parsed_ver)
                live_ver = parsed_ver
        except (OSError, ET.ParseError, UpdateError):
            live_ver = None

    if live_ver is not None:
        cmp = compare_versions(live_ver, entry_row['version'])
        if cmp > 0:
            # Never downgrade a newer installed offline script.bobbi.start or delete its embedded bundle.
            out.update(status='kept_newer', version=live_ver)
            return False
        if cmp == 0 and _entry_tree_matches_live(live_entry, expected_files):
            out.update(status='unchanged', version=live_ver)
            return False

    for child in list(root.iterdir()):
        if child.name.startswith('.bobbi-entry-stage-') and not child.is_symlink() and child.is_dir():
            shutil.rmtree(child, ignore_errors=True)

    stage_entry = _safe_path(root / ('.bobbi-entry-stage-' + uuid.uuid4().hex))
    backup_entry = _safe_path(root / '.bobbi-entry-backup')
    try:
        for rel_parts, file_bytes in expected_files.items():
            dest = stage_entry.joinpath(*rel_parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(file_bytes)
        if live_ver is not None and compare_versions(live_ver, entry_row['version']) == 0:
            embedded_zip = live_entry / 'resources' / 'complete.bobbi-update.zip'
            if embedded_zip.is_file() and not embedded_zip.is_symlink():
                (stage_entry / 'resources').mkdir(parents=True, exist_ok=True)
                shutil.copy2(embedded_zip, stage_entry / 'resources' / 'complete.bobbi-update.zip')

        if not _entry_tree_matches_live(stage_entry, expected_files):
            raise UpdateError('ENTRY_STAGE_INCOMPLETE')

        if live_entry.exists() and backup_entry.exists() and not backup_entry.is_symlink():
            shutil.rmtree(backup_entry)

        moved_old = False
        try:
            if live_entry.exists():
                os.replace(live_entry, backup_entry)
                moved_old = True
            os.replace(stage_entry, live_entry)
        except BaseException:
            if moved_old and not live_entry.exists() and backup_entry.exists():
                try:
                    os.replace(backup_entry, live_entry)
                except OSError:
                    pass  # Keep backup_entry on disk so next startup heals live_entry.
            raise

        if _entry_tree_matches_live(live_entry, expected_files) and backup_entry.exists() and not backup_entry.is_symlink():
            shutil.rmtree(backup_entry, ignore_errors=True)
    finally:
        if stage_entry.exists() and not stage_entry.is_symlink():
            shutil.rmtree(stage_entry, ignore_errors=True)

    if host is not None and callable(getattr(host, 'refresh', None)):
        host.refresh()
    out.update(status='updated', version=entry_row['version'])
    return True


def sync_entry_from_bundle(
    bundle,
    addons_root,
    trust=None,
    *,
    host=None,
    work=None,
    expected_sequence=None,
    report_outcome=None,
    _already_locked=False,
):
    """Keep script.bobbi.start & its bootstrap synchronized from the verified signed bundle."""
    out = report_outcome if isinstance(report_outcome, dict) else {}
    if bundle is None or addons_root is None:
        out.update(status='skipped_invalid_args')
        return False
    bundle_path = Path(bundle)
    if not bundle_path.is_file():
        out.update(status='skipped_missing_bundle')
        return False
    try:
        root = _safe_path(addons_root)
        if not root.is_dir():
            out.update(status='skipped_missing_addons_root')
            return False
        from .offline_updates import load_trust
        active_trust = trust or load_trust()
        work_path = _safe_path(_plain_path(work)) if work is not None else None
        if work_path is not None and not _already_locked:
            work_path.mkdir(parents=True, exist_ok=True)
            with _Lock(work_path / 'installation.lock'):
                return _sync_entry_core(
                    bundle_path, root, active_trust,
                    host=host, work_path=work_path,
                    expected_sequence=expected_sequence, outcome=out,
                )
        return _sync_entry_core(
            bundle_path, root, active_trust,
            host=host, work_path=work_path,
            expected_sequence=expected_sequence, outcome=out,
        )
    except (OSError, ValueError, UpdateError, BadZipFile) as err:
        out.update(status='failed', error=str(err) or type(err).__name__)
        return False


def ensure_entry_synced_from_recovery(work, addons_root=None, trust=None, *, host=None, report_outcome=None):
    """Self-heal script.bobbi.start from the active generation's verified recovery-v1 bundle."""
    out = report_outcome if isinstance(report_outcome, dict) else {}
    try:
        from .ce_recovery import NAME, RecoveryStore
        from .offline_updates import load_trust
        work_path = _safe_path(_plain_path(work))
        if not work_path.is_dir():
            out.update(status='skipped_no_work')
            return False
        if addons_root is None:
            import xbmcvfs
            addons_root = xbmcvfs.translatePath('special://home/addons')
        root = _safe_path(addons_root)
        active_trust = trust or load_trust()
        with _Lock(work_path / 'installation.lock'):
            _heal_interrupted_entry_backup(root)
            state = read_installation(work_path)
            if not state or state.get('phase') != 'complete' or state.get('host_pending'):
                out.update(status='skipped_inactive')
                return False
            seq = state.get('sequence')
            if type(seq) is not int or seq < 1:
                out.update(status='skipped_invalid_sequence')
                return False
            store = RecoveryStore(work_path, active_trust)
            if not store.root.is_dir():
                out.update(status='skipped_no_recovery_dir')
                return False
            candidates = []
            rec_meta = state.get('recovery_archive')
            if isinstance(rec_meta, dict) and rec_meta.get('saved') is True and isinstance(rec_meta.get('name'), str):
                candidates.append(rec_meta['name'])
            prefix = f'{seq}-'
            for child in sorted(store.root.iterdir()):
                if child.name.startswith(prefix) and NAME.fullmatch(child.name) and child.name not in candidates:
                    candidates.append(child.name)
            for name in candidates:
                try:
                    # This no-op check cannot replace the launcher. Verify the
                    # signed manifest and the two component hashes needed for an
                    # exact comparison. A repair still validates the full archive.
                    candidate = store.path(name)
                    with SignedBundle(candidate, active_trust, 'coreelec') as signed:
                        if signed.manifest['sequence'] != seq:
                            continue
                        entry, files = _signed_entry(signed)
                        if entry and _entry_tree_matches_live(root / 'script.bobbi.start', files):
                            out.update(status='unchanged', version=entry['version'])
                            return False
                    point = store.inspect(name)
                except (OSError, ValueError, UpdateError, BadZipFile):
                    continue
                if point.get('sequence') != seq:
                    continue
                synced = sync_entry_from_bundle(
                    store.path(name),
                    root,
                    trust=active_trust,
                    host=host,
                    work=work_path,
                    expected_sequence=seq,
                    report_outcome=out,
                    _already_locked=True,
                )
                if synced:
                    if host is None:
                        try:
                            import xbmc
                            xbmc.executebuiltin('UpdateLocalAddons', False)
                        except Exception:
                            pass
                    return True
                if out.get('status') in ('unchanged', 'kept_newer'):
                    return False
            return False
    except Exception as err:
        out.update(status='failed', error=type(err).__name__)
        return False
