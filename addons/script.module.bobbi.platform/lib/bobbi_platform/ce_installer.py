"""Kodi-local, journalled component installation. Never copies a user profile.

Kodi owns upstream dependencies and enabling/disabling addons. This transaction
only stages signed Bobbi code, with a launch gate until the complete vector is
verified. It is intentionally not the exit-only native UpdateEngine lifecycle.
"""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid

from .offline_updates import SignedBundle, load_trust
from .updates import UpdateEngine, UpdateError, _safe_path, _Lock, _atomic, _json
from .upstream_addons import OWNED_COMPONENTS, UPSTREAM_COMPONENTS, compare_versions
from .ce_storage import install_plan, program_budget, require_space
from . import catalog_compatibility

ENTRY = 'script.bobbi.start'
MANAGED = OWNED_COMPONENTS - {ENTRY}
# A verified file vector may boot while its idempotent Kodi operations are
# pending. This is deliberately different from a completed transaction.
RUNNABLE = ('activation_pending', 'restore_pending', 'complete', 'restored')

_GLASS_DROP_REL = Path('.config/system.d/kodi.service.d/86-bobbi-opt-in-glass.conf')
_GLASS_OPTIN_DIR_REL = Path('.local/share/bobbi-glass-optin')
_GLASS_BOOT_REL = Path('script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py')
_GLASS_OPT_IN_TPL = (
    '# Bobbi TV: user-enabled CE optics\n[Service]\n'
    'RuntimeDirectory=bobbi-glass\nRuntimeDirectoryMode=0700\n'
    'ExecStartPre=-/usr/bin/python3 -IB /storage/.local/share/bobbi-glass-optin/{}/ce_glass_boot.py'
    ' --opt-in\nEnvironmentFile=-/run/bobbi-glass/loader.env\n'
)
_GLASS_STOCK_TPL = (
    '# Bobbi TV: user-enabled stock CE optics\n[Service]\n'
    'RuntimeDirectory=bobbi-glass\nRuntimeDirectoryMode=0700\n'
    'ExecStartPre=-/usr/bin/python3 -IB /storage/.local/share/bobbi-glass-optin/{}/ce_glass_boot.py'
    ' --stock-opt-in\nEnvironmentFile=-/run/bobbi-glass/loader.env\n'
)
_GLASS_KNOWN_OPTIN_HASHES = frozenset((
    '2df0d3a6679b0e6ef68786e7235551c4a759d7adddd7f41fb579dc36ee7f4d04',
    '9f102047d81f5338e053c9f20ae6821f0524826f852131f6396f3540d96bf8c5',
    '7e5ca0ce06ecc778943979d6df6baf64748d54d499add35bdda492fdf94da704',
    '3906d9351749e1ffd35edee01951e20505b6070058778ca6ff130f54e5b65a97',
    '2de4f5e5dd11059ebb55304b5d2b6e5482ad17b9c1fa80346773c5d48a5195dd',
    '91d9edcec1b6b080609659a8eb82b59a8c32f0e8bc8fe63a704eabcbf4432f3b',
    'c4bcf36c5b3b6c78b6b4ce6459ae6112ff4d7eac50db9ac73956825e271131a1',
    '7af6146ab37682a6391e40640eef7a44621bd397bc03a2fb63c2b04294356f54',
    '5aa0da92b88ea36cb033f3750712d1179af1e59bd8eb773b10a9b301ebf3c605',
    '45219e670abe3884bbc30c84a89e978ba7ece2298b028500ed4a14207673ea34',
    '2dc5b5a1063ea6f4d89348bc8dc2fd8d3fe1ae19f02909dacebe2a8cf4286e90',
))
_GLASS_KNOWN_STOCK_HASHES = frozenset((
    '58eb1babf11a506fde4fb7e6bfc7acfaa6c43b3e8bc607deefb0197cdb3af0b3',
    '810db4ef0e4ad787cc450e651d068c0926141050bc9fdb2055cfa99f0caedff6',
    '51cc4c15f7e7d4a99f63181e26ec3f5c79e31d63186d71a0ee8dabff10c4dbd7',
    '08576e40aae95c1bc37fc7c5b43ce115a6bd34b42e74ff4e6bee9930a074ee38',
    'b6ea905c6f5d96731f37bc474f08c423d89d7d35fa0821aaa456d71ee2f376d2',
))


def _glass_unit_bytes(digest, kind):
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        return None
    if kind == 'opt_in':
        return _GLASS_OPT_IN_TPL.format(digest).encode('ascii')
    if kind == 'stock':
        return _GLASS_STOCK_TPL.format(digest).encode('ascii')
    return None


def _bounded_file(safe, limit):
    info = safe.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        return None
    with safe.open('rb') as stream:
        raw = stream.read(info.st_size + 1)
    return raw if len(raw) == info.st_size else None


def _read_ordinary_bytes(path, limit):
    try:
        return _bounded_file(_safe_path(path), limit)
    except (OSError, UpdateError):
        return None


def _place_exclusive_bytes(path, content):
    safe = _safe_path(path)
    if safe.exists():
        return False
    safe.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    safe = _safe_path(safe)
    fd, tmp_name = tempfile.mkstemp(prefix='.bobbi-glass-', dir=str(safe.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, safe)
            return True
        except FileExistsError:
            return False
    finally:
        tmp.unlink(missing_ok=True)


def _bounded_daemon_reload(runner=None):
    if runner is not None:
        try:
            return bool(runner(['systemctl', 'daemon-reload']))
        except (OSError, ValueError, RuntimeError, TimeoutError, subprocess.SubprocessError):
            return False
    systemctl = shutil.which('systemctl')
    if not systemctl:
        return False
    try:
        proc = subprocess.run(
            [systemctl, 'daemon-reload'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _inspect_glass_drop_in(path, expected):
    """Classify the 86 drop-in conservatively; never confuse unreadable/external with absent."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'unreliable'
    if not stat.S_ISREG(info.st_mode):
        return 'special'
    raw = _read_ordinary_bytes(path, limit=4096)
    if raw is None:
        return 'unreliable'
    return 'owned' if raw == expected else 'external'


def program_tree(path, *, expected_files=None):
    """Bounded receipt of code bytes, paths and modes, not account data.

    Generated CPython bytecode is not a program source. Still inspect its
    entry types: symlinks/special files are never silently ignored.
    """
    path = _safe_path(path)
    if not path.is_dir():
        raise UpdateError('PREVIOUS_PROGRAM_INCOMPLETE')
    digest, count, total = hashlib.sha256(), 0, 0
    if expected_files is not None:
        approved_dirs = {parts[:i] for parts in expected_files for i in range(1, len(parts))}
    def unreadable(error):
        raise error
    for root, dirs, files in os.walk(path, followlinks=False, onerror=unreadable):
        for name in sorted(dirs + files):
            item = Path(root) / name
            info = item.lstat()
            if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)):
                raise UpdateError('PREVIOUS_PROGRAM_SPECIAL_FILE')
            relative = item.relative_to(path)
            count += 1
            total += info.st_size if stat.S_ISREG(info.st_mode) else 0
            if count > 100000 or total > 4 * 1024**3:
                raise UpdateError('PREVIOUS_PROGRAM_LIMIT')
            if '__pycache__' in relative.parts and (item.is_dir() or item.suffix == '.pyc'):
                continue
            if expected_files is not None:
                if stat.S_ISDIR(info.st_mode):
                    if relative.parts not in approved_dirs:
                        raise UpdateError('REMOVAL_CUSTOM_FILES:' + path.name)
                elif info.st_nlink != 1 or relative.parts not in expected_files:
                    raise UpdateError('REMOVAL_CUSTOM_FILES:' + path.name)
            digest.update(json.dumps([relative.as_posix(), stat.S_IMODE(info.st_mode),
                'dir' if item.is_dir() else info.st_size], separators=(',', ':')).encode())
            if stat.S_ISREG(info.st_mode):
                member = hashlib.sha256() if expected_files is not None else None
                with item.open('rb') as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise UpdateError('PREVIOUS_PROGRAM_INCOMPLETE')
                    for block in iter(lambda: stream.read(1024*1024), b''):
                        digest.update(block)
                        if member is not None:
                            member.update(block)
                if member is not None and member.hexdigest() != expected_files[relative.parts]:
                    raise UpdateError('REMOVAL_CUSTOM_FILES:' + path.name)
        dirs.sort()
    return digest.hexdigest()


class PlaybackActive(UpdateError):
    """Host refusal before any quiesce effects; never used after draining starts."""


def blocked(work):
    try:
        state = read_installation(work)
        return state is not None and state['phase'] not in RUNNABLE
    except (OSError, ValueError, UpdateError):
        return True


def read_installation(work):
    """Inspect the same validated journal as the installer, without creating or recovering anything."""
    path = _safe_path(Path(work) / 'installation.json')
    if not path.exists():
        return None
    raw = _bounded_file(path, 1024 * 1024)
    if raw is None:
        raise UpdateError('INSTALLATION_JOURNAL_INVALID')
    try:
        value = _json(raw)
    except RecursionError:
        raise UpdateError('INSTALLATION_JOURNAL_INVALID') from None
    if (not isinstance(value, dict) or not isinstance(value.get('tx'), str)
            or not re.fullmatch('[0-9a-f]{32}', value['tx'])
            or not isinstance(value.get('items'), list)
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] not in MANAGED
                   or type(row.get('had_old')) is not bool for row in value['items'])
            or len({row['id'] for row in value['items']}) != len(value['items'])
            or type(value.get('schema')) is not int or value['schema'] != 1
            or value.get('phase') not in ('staged', 'switching', 'restoring', 'removing', 'removed') + RUNNABLE
            or (value.get('host_pending') is not None
                and (value['host_pending'] != 'restore' or value['phase'] != 'restored'))
            or type(value.get('sequence')) is not int or value['sequence'] < 1
            or type(value.get('high_watermark', 0)) is not int
            or value.get('high_watermark', 0) < 0):
        raise UpdateError('INSTALLATION_JOURNAL_INVALID')
    if value['phase'] in ('removing', 'removed'):
        from .ce_removal import validate
        validate(value)
    previous = value.get('previous_program')
    if previous is not None and (
            not isinstance(previous, dict) or set(previous) - {'sequence', 'versions', 'recovery_archive'}
            or type(previous.get('sequence')) is not int
            or not 0 < previous['sequence'] <= value.get('high_watermark', 0)
            or not isinstance(previous.get('versions'), dict) or set(previous['versions']) != MANAGED
            or not all(row['had_old'] for row in value['items'])):
        raise UpdateError('INSTALLATION_JOURNAL_INVALID')
    return value


def installed_watermark(state):
    """Only a verified generation advances the floor, including after rollback."""
    if not state:
        return 0
    if state.get('phase') in ('complete', 'activation_pending'):
        return max(state.get('high_watermark', 0), state.get('sequence', 0))
    return state.get('high_watermark', state.get('sequence', 0))


def installed_sequence(state):
    """Legacy restored journals name the attempted generation, not the live one."""
    if not state or state.get('host_pending'):
        return None
    if state.get('phase') == 'complete' or (
            state.get('phase') == 'restored' and type(state.get('attempted_sequence')) is int):
        return state['sequence']
    return None


def _had_no_program(state):
    """Only a complete absence of add-ons can recover without a catalog reader."""
    items = state['items']
    return (state.get('enabled') == [] and not state.get('previous_program')
            and {row['id'] for row in items} == MANAGED and not any(r['had_old'] for r in items))


def _staging_path(root):
    """Use Win32 long paths only for our private on-disk transaction tree.

    Kodi 21.3 embeds a Python that otherwise reports ENOENT below a long
    staging directory. Keep Kodi-facing paths and SQLite URIs conventional.
    The caller already checked ownership, reparse points and root separation.
    """
    if os.name != 'nt':
        return root
    name = str(root)
    if name.startswith(('\\\\?\\', '\\\\.\\')):
        raise UpdateError('INSTALLATION_PATHS_INVALID')
    if name.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + name[2:])
    if re.match(r'^[A-Za-z]:\\', name):
        return Path('\\\\?\\' + name)
    raise UpdateError('INSTALLATION_PATHS_INVALID')


class Installer:
    def __init__(self, addons, work, host, trust=None):
        self.addons, self.work = _safe_path(addons), _safe_path(work)
        self.host, self.trust = host, trust or load_trust()
        self.preferences = self.work
        self.work.mkdir(parents=True, exist_ok=True)
        self.addons.mkdir(parents=True, exist_ok=True)
        if (self.work == self.addons or self.addons in self.work.parents
                or self.work in self.addons.parents or self.work.stat().st_dev != self.addons.stat().st_dev):
            raise UpdateError('INSTALLATION_PATHS_INVALID')
        self.work = _staging_path(self.work)
        self.state = self.work / 'installation.json'
        # Add-ons are shared even when this entry runs from a secondary profile.
        self.userdata = self.addons.parent / 'userdata'

    def _write(self, state):
        _atomic(self.state, state)

    def _read(self):
        return read_installation(self.work)

    def _storage_root(self):
        # CoreELEC installs place Kodi under <storage>/.kodi/addons.
        if self.addons.parent.name != '.kodi':
            return None
        try:
            return _safe_path(self.addons.parent.parent)
        except (OSError, UpdateError):
            return None

    def _plan_glass_opt_in_revert(self, stage):
        """Identify a proven self-owned 86 drop-in that a restored generation will not recognize."""
        storage = self._storage_root()
        if storage is None:
            return None
        raw = _read_ordinary_bytes(storage / _GLASS_DROP_REL, limit=4096)
        if raw is None:
            return None
        optin_hashes = set(_GLASS_KNOWN_OPTIN_HASHES)
        live_boot = _read_ordinary_bytes(self.addons / _GLASS_BOOT_REL, limit=256 * 1024)
        if live_boot is not None:
            optin_hashes.add(hashlib.sha256(live_boot).hexdigest())
        matched = None
        for digest in sorted(optin_hashes):
            if raw == _glass_unit_bytes(digest, 'opt_in'):
                matched = (digest, 'opt_in')
                break
        if matched is None:
            for digest in sorted(_GLASS_KNOWN_STOCK_HASHES):
                if raw == _glass_unit_bytes(digest, 'stock'):
                    matched = (digest, 'stock')
                    break
        if matched is None:
            return None
        digest, kind = matched
        target_boot = _read_ordinary_bytes(stage / _GLASS_BOOT_REL, limit=256 * 1024) if stage is not None else None
        target_hash = hashlib.sha256(target_boot).hexdigest() if target_boot is not None else None
        if target_hash == digest:
            return None
        snapshot = storage / _GLASS_OPTIN_DIR_REL / digest / 'ce_glass_boot.py'
        snap_raw = _read_ordinary_bytes(snapshot, limit=256 * 1024)
        had_snapshot = snap_raw is not None and hashlib.sha256(snap_raw).hexdigest() == digest
        return dict(
            action='revert',
            digest=digest,
            kind=kind,
            unit_sha256=hashlib.sha256(raw).hexdigest(),
            had_snapshot=had_snapshot,
        )

    @staticmethod
    def _valid_glass_revert_plan(state):
        plan = state.get('glass_opt_in')
        if not isinstance(plan, dict) or plan.get('action') != 'revert':
            return None
        digest, kind = plan.get('digest'), plan.get('kind')
        expected = _glass_unit_bytes(digest, kind)
        if expected is None or plan.get('unit_sha256') != hashlib.sha256(expected).hexdigest():
            return None
        if type(plan.get('had_snapshot')) is not bool:
            return None
        return digest, kind, expected, plan['had_snapshot']

    def _revert_glass_opt_in(self, state):
        parsed = self._valid_glass_revert_plan(state)
        if parsed is None:
            return
        storage = self._storage_root()
        if storage is None:
            return
        plan = state['glass_opt_in']
        _digest, _kind, expected, _had_snapshot = parsed
        drop = storage / _GLASS_DROP_REL
        status = _inspect_glass_drop_in(drop, expected)
        if status == 'owned':
            _safe_path(drop).unlink()
            plan['removed_by_tx'] = True
            plan['reload_confirmed'] = False
            plan['outcome'] = 'reload_pending'
            self._write(state)
            reloaded = _bounded_daemon_reload(getattr(self.host, 'systemctl_runner', None))
            plan['reload_confirmed'] = reloaded
            plan['outcome'] = 'reverted' if reloaded else 'reload_pending'
            return
        if status == 'missing':
            if plan.get('removed_by_tx') is True:
                reloaded = _bounded_daemon_reload(getattr(self.host, 'systemctl_runner', None))
                plan['reload_confirmed'] = reloaded
                plan['outcome'] = 'reverted' if reloaded else 'reload_pending'
            else:
                plan['removed_by_tx'] = False
                plan['reload_confirmed'] = False
                plan['outcome'] = 'absent_external'
            return
        plan['removed_by_tx'] = False
        plan['reload_confirmed'] = False
        plan['outcome'] = 'preserved_' + status

    def _cleanup_reverted_glass_snapshot(self, state):
        parsed = self._valid_glass_revert_plan(state)
        if parsed is None:
            return False
        storage = self._storage_root()
        if storage is None:
            return False
        plan = state['glass_opt_in']
        if plan.get('removed_by_tx') is not True or plan.get('reload_confirmed') is not True:
            return False
        digest, _kind, expected, _had_snapshot = parsed
        if _inspect_glass_drop_in(storage / _GLASS_DROP_REL, expected) != 'missing':
            return False
        snapshot = storage / _GLASS_OPTIN_DIR_REL / digest / 'ce_glass_boot.py'
        raw = _read_ordinary_bytes(snapshot, limit=256 * 1024)
        if raw is None or hashlib.sha256(raw).hexdigest() != digest:
            return False
        try:
            _safe_path(snapshot).unlink()
            try:
                _safe_path(snapshot.parent).rmdir()
            except OSError:
                pass
            plan['snapshot_cleaned'] = True
            self._write(state)
            return True
        except (OSError, UpdateError):
            return False

    def _glass_reload_pending(self, state):
        if not isinstance(state, dict) or state.get('phase') != 'complete':
            return False
        if self._valid_glass_revert_plan(state) is None:
            return False
        plan = state['glass_opt_in']
        return (plan.get('removed_by_tx') is True
                and plan.get('reload_confirmed') is not True
                and plan.get('outcome') == 'reload_pending')

    def _confirm_pending_glass_reload(self, state):
        parsed = self._valid_glass_revert_plan(state)
        if parsed is None:
            return False
        storage = self._storage_root()
        if storage is None:
            return False
        plan = state['glass_opt_in']
        _digest, _kind, expected, _had_snapshot = parsed
        status = _inspect_glass_drop_in(storage / _GLASS_DROP_REL, expected)
        if status != 'missing':
            plan['reload_confirmed'] = False
            plan['outcome'] = 'preserved_' + status
            self._write(state)
            return True
        reloaded = _bounded_daemon_reload(getattr(self.host, 'systemctl_runner', None))
        if not reloaded:
            return False
        plan['reload_confirmed'] = True
        plan['outcome'] = 'reverted'
        self._write(state)
        self._cleanup_reverted_glass_snapshot(state)
        return True

    def _restore_glass_opt_in(self, state):
        parsed = self._valid_glass_revert_plan(state)
        if parsed is None:
            return
        plan = state['glass_opt_in']
        if str(plan.get('outcome', '')).startswith('preserved_'):
            return
        storage = self._storage_root()
        if storage is None:
            return
        digest, _kind, expected, had_snapshot = parsed
        try:
            drop = _safe_path(storage / _GLASS_DROP_REL)
        except (OSError, UpdateError):
            return
        if drop.exists() or drop.is_symlink():
            return
        snapshot = storage / _GLASS_OPTIN_DIR_REL / digest / 'ce_glass_boot.py'
        if had_snapshot:
            snap_raw = _read_ordinary_bytes(snapshot, limit=256 * 1024)
            if snap_raw is None or hashlib.sha256(snap_raw).hexdigest() != digest:
                live_boot = _read_ordinary_bytes(self.addons / _GLASS_BOOT_REL, limit=256 * 1024)
                if live_boot is None or hashlib.sha256(live_boot).hexdigest() != digest:
                    return
                if not _place_exclusive_bytes(snapshot, live_boot):
                    snap_raw = _read_ordinary_bytes(snapshot, limit=256 * 1024)
                    if snap_raw is None or hashlib.sha256(snap_raw).hexdigest() != digest:
                        return
        if _place_exclusive_bytes(drop, expected):
            _bounded_daemon_reload(getattr(self.host, 'systemctl_runner', None))

    def _restore(self, state):
        self._restore_preflight(state)
        tx = _safe_path(self.work / state['tx'])
        abandoned = tx / 'abandoned'
        abandoned.mkdir(exist_ok=True)
        for row in reversed(state['items']):
            name = row['id']
            live, old, staged = (self.addons / name, tx / 'backup' / name, tx / 'stage' / name)
            for path in (live, old, staged):
                _safe_path(path)
            # Moves, not deletion: interrupted or failed code stays recoverable.
            if old.exists():
                if live.exists():
                    os.replace(live, abandoned / (name + '-' + uuid.uuid4().hex))
                os.replace(old, live)
            elif not row['had_old'] and not staged.exists() and live.exists():
                os.replace(live, abandoned / (name + '-' + uuid.uuid4().hex))
        self._restore_preflight(state)
        if any(not row['had_old'] and (self.addons / row['id']).exists() for row in state['items']):
            raise UpdateError('PREVIOUS_PROGRAM_INCOMPLETE')
        self._restore_glass_opt_in(state)
        # All original paths are back before opening the boot gate. A crash
        # or RPC failure from here on resumes host state, never repeats moves.
        # CE2009's restored service only understands complete/restored. Expose
        # its verified FILE state using that compatible phase, but retain the
        # unfinished host operation independently. The new entry bootstrap
        # remains installed and must honor host_pending on every reopening.
        state.update(phase='restored', host_pending='restore')
        self._write(state)
        self._finish_restore(state)

    def _restore_preflight(self, state):
        # Complete-vector check BEFORE quiesce or any move. On re-entry, a
        # missing backup is acceptable only when live is already the exact old
        # vector (including the process-loss gap immediately after a move).
        for row in state['items']:
            backup = _safe_path(self.work / state['tx'] / 'backup' / row['id'])
            if not row['had_old']:
                if backup.exists():
                    raise UpdateError('PREVIOUS_PROGRAM_INCOMPLETE')
                continue
            receipt = row.get('old_tree')
            if not isinstance(receipt, str) or len(receipt) != 64:
                raise UpdateError('PREVIOUS_PROGRAM_RECEIPT_REQUIRED')
            source = backup if backup.exists() else self.addons / row['id']
            if program_tree(source) != receipt:
                raise UpdateError('PREVIOUS_PROGRAM_INCOMPLETE')
        # An empty pre-install vector cannot open a database. The incoming
        # signed reader is checked both before staging and after drainage.
        # Never exempt a manual rollback or even one retained component.
        if state['phase'] in ('staged', 'switching', 'restoring') and _had_no_program(state):
            return
        core = next((row for row in state['items'] if row['id'] == catalog_compatibility.CORE), None)
        backup = self.work / state['tx'] / 'backup' / catalog_compatibility.CORE
        target = backup if core and core['had_old'] and backup.exists() else self.addons / catalog_compatibility.CORE
        if core and not core['had_old']:
            # Restoring an empty generation cannot retain a readable catalog.
            target = backup
        catalog_compatibility.check_program(self.userdata, target)

    def _finish_restore(self, state):
        empty = _had_no_program(state) and not any((self.addons / name).exists() for name in MANAGED)
        if not empty:
            catalog_compatibility.check_program(self.userdata, self.addons / catalog_compatibility.CORE)
        if state['phase'] == 'restore_pending':  # Intermediate CE2010 journal.
            state.update(phase='restored', host_pending='restore')
            self._write(state)
        self.host.refresh()
        self.host.restore(state.get('previous_skin'), state.get('enabled', []))
        if (set(self.host.enabled()) != set(state.get('enabled', []))
                or (state.get('previous_skin') and self.host.skin() != state['previous_skin'])):
            raise UpdateError('HOST_RESTORE_NOT_CONFIRMED')
        state['phase'] = 'restored'
        state.pop('host_pending', None)
        if empty and state.get('removed_before'):
            # Preserve the original reinstall receipt on a failed retry.
            prior = state.pop('removed_before')
            state.update(phase='removed', items=[], sequence=prior['sequence'], removal=prior['removal'])
            from .ce_removal import validate
            validate(state)
            self._write(state)
            return
        previous = state.pop('previous_program', None)
        if previous is not None:
            # _restore_preflight verified the complete old vector, and Kodi
            # just acknowledged its enablement. Do not lower the high watermark.
            state['attempted_sequence'] = state['sequence']
            state.pop('recovery_archive', None)
            state.update(previous)
        self._publish_terminal(state)

    def _publish_terminal(self, state):
        from .ce_recovery import record_transaction
        # A crash after publishing a terminal journal must not leave the glass
        # loader without proof. Before publication recovery is still repeatable.
        try:
            record_transaction(self, state)
        except (OSError, ValueError, UpdateError):
            pass  # An unproven tree stays protected and cannot qualify live glass.
        self._write(state)

    def _activate(self, state):
        catalog_compatibility.check_program(self.userdata, self.addons / catalog_compatibility.CORE)
        self.host.activate(state['versions'])
        if not set(state['versions']).issubset(self.host.enabled()):
            raise UpdateError('HOST_ACTIVATION_NOT_CONFIRMED')
        self._revert_glass_opt_in(state)
        state['phase'] = 'complete'
        state.pop('removed_before', None)
        self._publish_terminal(state)
        from .ce_recovery import prune_retired_backups
        try:
            prune_retired_backups(self, state)
        except (OSError, ValueError, UpdateError):
            pass  # Best-effort backup pruning never invalidates a completed install.
        self._cleanup_reverted_glass_snapshot(state)

    def _check_idle(self):
        # New Kodi hosts reject known active playback before a completed
        # generation is replaced by a pending journal. Older host adapters
        # retain quiesce as their authoritative, mandatory replacement barrier.
        check = getattr(self.host, 'check_idle', None)
        if check is not None:
            check()

    def _undo_unstarted_journal(self, previous, state):
        # Only the typed, pre-effect quiesce refusal may reopen the old gate.
        # Keep the rejected attempt for diagnosis, including on first install.
        target = _safe_path(self.work / state['tx'] / ('refused-' + uuid.uuid4().hex + '.json'))
        _atomic(target, state)
        if previous is None:
            os.replace(self.state, target)
        else:
            self._write(previous)

    def recover(self):
        with _Lock(self.work / 'installation.lock'):
            state = self._read()
            if state and state['phase'] in ('removing', 'removed'):
                from .ce_removal import recover
                return recover(self, state)
            if state and (state.get('host_pending') or state['phase'] not in ('complete', 'restored')):
                if state['phase'] == 'activation_pending':
                    self.host.refresh()
                    self.host.verify(state['versions'])
                    self._activate(state)
                elif state['phase'] == 'restore_pending' or state.get('host_pending') == 'restore':
                    self._finish_restore(state)
                else:
                    self._restore_preflight(state)
                    self.host.quiesce()
                    state['phase'] = 'restoring'
                    self._write(state)
                    self._restore(state)
                return True
            if self._glass_reload_pending(state):
                confirmed = self._confirm_pending_glass_reload(state)
                from .ce_recovery import clear_preparations
                clear_preparations(self)
                return confirmed
            from .ce_recovery import clear_preparations
            clear_preparations(self)
        return False

    def rollback(self):
        with _Lock(self.work / 'installation.lock'):
            state = self._read()
            if not state or state['phase'] not in ('complete', 'activation_pending'):
                raise UpdateError('NO_PREVIOUS_PROGRAM_GENERATION')
            self._check_idle()
            self._restore_preflight(state)
            previous = dict(state)
            prepare_skin = getattr(self.host, 'prepare_install_skin', None)
            if prepare_skin:
                prepare_skin()
            state['phase'] = 'restoring'
            self._write(state)
            try:
                self.host.quiesce()
            except PlaybackActive:
                self._undo_unstarted_journal(previous, state)
                raise
            self._restore(state)

    def plan_space(self, bundle):
        """Read-only preview; apply repeats it under its own transaction lock."""
        with _Lock(self.work / 'installation.lock'):
            previous = self._read()
            if previous and (previous.get('host_pending') or previous['phase'] not in ('complete', 'restored', 'removed')):
                raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
            self._check_idle()
            with SignedBundle(bundle, self.trust, 'coreelec') as signed:
                signed.check_all()
                return install_plan(signed, self.addons, self.work, previous, MANAGED)

    def saved_generations(self):
        from .ce_recovery import RecoveryStore
        with _Lock(self.work / 'installation.lock'):
            state = self._read()
            if state and (state.get('host_pending') or state['phase'] not in ('complete', 'restored')):
                raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
            return RecoveryStore(self.work, self.trust).list()

    def restore_saved(self, name, *, progress=None):
        from .ce_recovery import RecoveryStore
        # The private apply path repeats validation under the transaction lock.
        return self._apply(RecoveryStore(self.work, self.trust).path(name), restoring=True, progress=progress)

    def apply(self, bundle, *, progress=None):
        return self._apply(bundle, progress=progress)

    def _stage(self, signed, tx, stage, count, notify):
        manifest = signed.manifest
        engine = UpdateEngine(self.addons, tx / 'validator', self.trust['components'],
            manifest['channel'], 'coreelec', lambda *_: False, lambda *_: None,
            lambda: False, nullcontext, offline=True)
        written = 0

        def advanced(files):
            nonlocal written
            written += files
            notify(phase, 5 + 70 * written // max(count, 1))

        engine.stage_progress = advanced
        phases = {'skin.bobbi.cinema': 'skin', 'script.module.bobbi.catalog': 'catalog'}
        for row in manifest['components']:
            phase = phases.get(row['id'], 'files')
            advanced(0)
            engine._extract(signed.read(row['file'], row['size']), row, stage)

    def _apply(self, bundle, restoring=False, progress=None):
        def notify(phase, percent):
            if progress:
                try:
                    progress(phase, percent)
                except Exception:
                    pass  # A closed or reloaded window cannot change a transaction.

        with _Lock(self.work / 'installation.lock'):
            previous = self._read()
            if previous and (previous.get('host_pending') or previous['phase'] not in ('complete', 'restored', 'removed')):
                raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
            self._check_idle()
            notify('verify', 1)
            with SignedBundle(bundle, self.trust, 'coreelec') as signed:
                manifest = signed.check_all()
                # Before preparation cleanup, dependencies, journals or code
                # changes. Sequence alone says nothing about data readability.
                catalog_compatibility.check_bundle(self.userdata, signed)
                watermark = installed_watermark(previous)
                if restoring:
                    from .ce_recovery import RecoveryStore
                    store = RecoveryStore(self.work, self.trust)
                    point = store.inspect(Path(bundle).name)
                    if not previous or point['sequence'] > watermark or store.path(point['name']) != Path(bundle):
                        raise UpdateError('RECOVERY_POINT_INVALID')
                elif manifest['sequence'] <= watermark:
                    # Reinstall only the exact signed release the user removed.
                    # A different release at the same sequence is still rejected.
                    from .ce_removal import exact_reinstall
                    if not exact_reinstall(previous, signed, watermark):
                        raise UpdateError('GENERATION_NOT_NEWER')
                from .ce_recovery import (record_preparation, preparation_transaction,
                                          clear_preparation, clear_preparations, PREPARATION)
                clear_preparations(self)
                space = install_plan(signed, self.addons, self.work, previous, MANAGED)
                require_space(space)  # Refuse before creating an orphan transaction.
                txid = uuid.uuid4().hex
                tx = self.work / txid
                stage, backup = tx / 'stage', tx / 'backup'
                tx.mkdir()
                try:
                    record_preparation(self.work, txid, manifest['sequence'])
                    stage.mkdir()
                    backup.mkdir()
                    self._stage(signed, tx, stage, space['stage_files'], notify)
                    notify('dependencies', 77)
                    # Kodi's independently installed dependencies remain installed.
                    self.host.dependencies(stage)
                    require_space(program_budget(self.addons, self.work, MANAGED,
                        phase='after-dependencies', retain=False).report())
                    items = [dict(id=name, had_old=(self.addons / name).exists()) for name in sorted(MANAGED)]
                    for item in items:
                        if item['had_old']:
                            item['old_tree'] = program_tree(self.addons / item['id'])
                    state = dict(schema=1, phase='staged', tx=txid, items=items,
                        sequence=manifest['sequence'], high_watermark=watermark, previous_skin=self.host.skin(),
                        enabled=self.host.enabled(), versions={r['id']: r['version'] for r in manifest['components']
                            if r['id'] in MANAGED})
                    if previous:
                        state['previous_tx'] = previous['tx']
                        if previous['phase'] == 'removed' and _had_no_program(state):
                            state['removed_before'] = dict(sequence=previous['sequence'], removal=previous['removal'])
                        if state['previous_skin'] == 'skin.bobbi.cinema':
                            state['return_skin'] = previous.get('return_skin') or previous.get('previous_skin')
                        live = installed_sequence(previous)
                        if (live and live <= watermark and all(r['had_old'] for r in items)
                                and set(previous.get('versions', {})) == MANAGED):
                            state['previous_program'] = dict(sequence=live, versions=previous['versions'])
                            if previous.get('recovery_archive'):
                                state['previous_program']['recovery_archive'] = previous['recovery_archive']
                    if restoring:
                        glass_plan = self._plan_glass_opt_in_revert(stage)
                        if glass_plan is not None:
                            state['glass_opt_in'] = glass_plan
                    check_pre_handoff = getattr(self.host, 'check_pre_handoff', None)
                    if callable(check_pre_handoff):
                        check_pre_handoff()
                    prepare_skin = getattr(self.host, 'prepare_install_skin', None)
                    if prepare_skin:
                        notify('handoff', 80)
                        prepare_skin()
                    self._check_idle()
                    self._write(state)  # From this point only journal recovery owns tx.
                    (tx / PREPARATION).unlink()
                except BaseException:
                    try:
                        proof = preparation_transaction(self.work, txid, self._read())
                        if proof:
                            clear_preparation(self, txid, proof)
                    except (OSError, ValueError, UpdateError):
                        pass  # Preserve the original error and unproven recovery data.
                    raise
                notify('switch', 83)
                quiesced = False
                try:
                    self.host.quiesce()
                    quiesced = True
                    # A profile migration may have committed during drainage.
                    catalog_compatibility.check_bundle(self.userdata, signed)
                    self._restore_preflight(state)
                    require_space(program_budget(self.addons, self.work, MANAGED,
                        phase='before-switch', retain=False).report())
                    state['phase'] = 'switching'
                    self._write(state)
                    for row in items:
                        name = row['id']
                        live = _safe_path(self.addons / name)
                        if row['had_old']:
                            os.replace(live, backup / name)
                        os.replace(stage / name, live)
                    self.host.refresh()
                    self.host.verify(state['versions'])
                    state['phase'] = 'activation_pending'
                    # The verified generation can now start; retain the high
                    # watermark even if activation or a later rollback fails.
                    state['high_watermark'] = max(watermark, manifest['sequence'])
                    self._write(state)
                except BaseException as error:
                    if isinstance(error, PlaybackActive) and not quiesced:
                        self._undo_unstarted_journal(previous, state)
                        raise
                    state['phase'] = 'restoring'
                    self._write(state)
                    if not quiesced:
                        # An unacknowledged drain is not a fresh stop request.
                        # No program moved. Leave explicit recovery in charge.
                        raise
                    self.host.quiesce()
                    self._restore(state)
                    raise
                # Transient RPC failure keeps activation pending, not a falsely
                # complete install or an unnecessary destructive swap-back.
                self._activate(state)
                notify('recovery', 90)
                # Optional complete-package retention cannot undo a successful
                # install. Original one-step rollback remains independent.
                from .ce_recovery import RecoveryStore
                import zipfile
                try:
                    state['recovery_archive'] = RecoveryStore(self.work, self.trust).remember(
                        signed, protected=((previous.get('recovery_archive') or {}).get('name'),) if previous else ())
                except (OSError, ValueError, UpdateError, zipfile.BadZipFile):
                    state['recovery_archive'] = dict(saved=False, reason='unavailable')
                self._write(state)
                return manifest
