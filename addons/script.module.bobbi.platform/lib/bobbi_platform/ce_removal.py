"""Withdraw only programs proven to belong to the active signed release.

Before commit, recovery puts the exact directories back. After commit it can
only finish cleaning the private retirement directory, never a new install.
"""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import PurePosixPath
import re
import shutil
from uuid import uuid4
from zipfile import ZipFile

from .ce_installer import ENTRY, MANAGED, installed_sequence, installed_watermark, program_tree
from .ce_recovery import RecoveryStore
from .offline_updates import SignedBundle
from .updates import _Lock, _safe_path, _sync_dir, archive_rows, UpdateError


def _digest(value):
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) is not None


def validate(state):
    receipt = state.get('removal')
    if (type(state.get('sequence')) is not int or state['sequence'] < 1
            or not isinstance(receipt, dict) or type(receipt.get('ticket')) is not str
            or not re.fullmatch('[0-9a-f]{32}', receipt['ticket'])
            or receipt.get('original') not in ('complete', 'restored')
            or not _digest(receipt.get('release'))
            or not isinstance(receipt.get('programs'), dict)
            or not receipt['programs'].keys() <= MANAGED | {ENTRY}
            or not all(_digest(v) for v in receipt['programs'].values())
            or not isinstance(receipt.get('enabled'), list)
            or not all(isinstance(n, str) and n in MANAGED for n in receipt['enabled'])
            or state.get('high_watermark', 0) < state['sequence']):
        raise UpdateError('INSTALLATION_JOURNAL_INVALID')


def _release(signed):
    return sha256(signed.archive.read('release.json')).hexdigest()


def exact_reinstall(state, signed, watermark):
    return bool(state and state['phase'] == 'removed'
                and signed.manifest['sequence'] == state['sequence'] == watermark
                and _release(signed) == state['removal']['release'])


def _components(signed):
    from .ce_entry import _signed_entry
    for row in signed.manifest['components']:
        if row['id'] not in MANAGED:
            continue
        with ZipFile(BytesIO(signed.read(row['file'], row['size']))) as archive:
            yield row['id'], {PurePosixPath(member.filename).parts[1:]: sha256(archive.read(member)).hexdigest()
                              for member in archive_rows(archive, row) if not member.is_dir()}
    _, launcher = _signed_entry(signed)
    files = {name: sha256(content).hexdigest() for name, content in launcher.items()}
    digest = sha256()
    signed.archive.fp.seek(0)
    for block in iter(lambda: signed.archive.fp.read(1024 * 1024), b''):
        digest.update(block)
    files[('resources', 'complete.bobbi-update.zip')] = digest.hexdigest()
    yield ENTRY, files


def _source(installer, state):
    backup = state.get('recovery_archive') or {}
    bundle = installer.addons / ENTRY / 'resources' / 'complete.bobbi-update.zip'
    if backup.get('saved'):
        try:
            bundle = RecoveryStore(installer.work, installer.trust).path(backup.get('name'))
        except FileNotFoundError:
            pass
    return SignedBundle(bundle, installer.trust, 'coreelec')


def _inventory(installer, state):
    programs = {}
    with _source(installer, state) as signed:
        manifest = signed.check_all()
        versions = {row['id']: row['version'] for row in manifest['components'] if row['id'] in MANAGED}
        if (manifest['sequence'] != installed_sequence(state)
                or set(versions) != MANAGED or state['versions'] != versions):
            raise UpdateError('REMOVAL_PROOF_REQUIRED')
        for name, files in _components(signed):
            path = _safe_path(installer.addons / name)
            if path.exists():
                programs[name] = program_tree(path, expected_files=files)
        return dict(ticket=uuid4().hex, release=_release(signed), original=state['phase'],
                    enabled=installer.host.enabled(), programs=programs)


def _retired(installer, state):
    return _safe_path(installer.work / ('removed-' + state['removal']['ticket']))


def _check(path, expected):
    if program_tree(path) != expected:
        raise UpdateError('REMOVAL_CUSTOM_FILES:' + path.name)


def _move(source, target):
    if _safe_path(target).exists():
        raise UpdateError('REMOVAL_DIRECTORY_CHANGED')
    os.replace(_safe_path(source), target)
    _sync_dir(source.parent)
    _sync_dir(target.parent)


def _cleanup(installer, state):
    """The launcher can be reinstalled at any time. Never touch its live path here."""
    retired = _retired(installer, state)
    if not retired.is_dir():
        return
    for name, tree in state['removal']['programs'].items():
        try:
            path = _safe_path(retired / name)
            if not path.exists():
                continue
            if program_tree(path) != tree:
                # A power loss may leave only a subset. Recheck every file.
                with _source(installer, state) as signed:
                    signed.check_all()
                    if _release(signed) != state['removal']['release']:
                        continue
                    approved = next((files for key, files in _components(signed) if key == name), None)
                    if not approved:
                        continue
                    program_tree(path, expected_files=approved)
            shutil.rmtree(path)
        except (OSError, UpdateError):
            continue  # Never touch unverified leftovers or block a reinstall.
    try:
        retired.rmdir()
    except OSError:
        pass  # Committed removal; retry private cleanup on the next launch.


def recover(installer, state):
    validate(state)
    if state['phase'] == 'removed' and not _retired(installer, state).exists():
        return False
    if not installer.preferences.samefile(installer.work):
        raise UpdateError('REMOVAL_MASTER_REQUIRED')
    if state['phase'] == 'removed':
        if not state['removal'].get('integrations_cleared'):
            _finish_cleanup(installer, state)
        _cleanup(installer, state)
        return False
    # Process loss before commit. Restore the program vector without changing
    # the user's skin, starting a player or copying any account files.
    installer._check_idle()
    host = installer.host
    receipt = state['removal']
    retired = _retired(installer, state)
    for name, tree in receipt['programs'].items():
        if name == ENTRY:
            continue
        source, dest = _safe_path(retired / name), _safe_path(installer.addons / name)
        if source.exists():
            _check(source, tree)
            _move(source, dest)
        else:
            _check(dest, tree)
    host.refresh()
    state.pop('removal')
    state['phase'] = receipt['original']
    installer._write(state)
    host.restore(None, receipt['enabled'])
    if retired.exists():
        retired.rmdir()
    return True


def _finish_cleanup(installer, state):
    if state.get('glass_opt_in'):
        installer._revert_glass_opt_in(state)
        installer._write(state)
        installer._cleanup_reverted_glass_snapshot(state)
    installer.host.restore_keymaps(installer.userdata)
    state['removal']['integrations_cleared'] = True
    installer._write(state)


def _restore_preferences(host, current):
    """Optional settings may have vanished along with a native skin."""
    for restore in (host.remove_sound_theme, host.remove_subtitle_defaults):
        if not current():
            return
        try:
            restore(current)
        except UpdateError as error:
            if str(error) not in ('REMOVAL_SOUND_UNCONFIRMED', 'REMOVAL_SUBTITLES_UNCONFIRMED'):
                raise


def detached(addons, *, current=lambda: True):
    """Kodi's own add-on manager removed the skin. Do not restart the cinema.

    Distinguish a real uninstall from a skin switch, a disabled add-on, or an
    update's short rename window. No other program is removed by this path.
    """
    from .ce_install_ui import KodiHost
    from .ce_installer import Installer
    from .paths import installation_root
    host = KodiHost()
    installer = Installer(addons, installation_root(), host)
    with _Lock(installer.work / 'installation.lock'):
        skin = 'skin.bobbi.cinema'
        state = installer._read()
        if (not current() or not installed_sequence(state) or skin not in state.get('versions', {})
                or host.details(skin) is not None or _safe_path(installer.addons / skin).exists()):
            return False
        _restore_preferences(host, current)
        if not current():
            return False
        plan = installer._plan_glass_opt_in_revert(None)
        if plan and not host.monitor.abortRequested():
            state['glass_opt_in'] = plan
            installer._revert_glass_opt_in(state)
            installer._write(state)
            installer._cleanup_reverted_glass_snapshot(state)
        host.restore_keymaps(installer.userdata)
        return True


def remove(installer, expected, current, *, progress=None):
    """Called only from a confirmed, attended operation in the master profile."""
    host = installer.host
    with _Lock(installer.work / 'installation.lock'):
        state = installer._read()
        if not current() or state != expected or installed_sequence(state) is None:
            raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
        host.check_idle()
        host.check_dependants()
        if progress:
            progress('verify', 5)
        receipt = _inventory(installer, state)
        if not current():
            raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
        if progress:
            progress('handoff', 40)
        host.prepare_install_skin()
        if not current():
            raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
        host.check_idle()
        # Restore before the resource is disabled. Afterwards Kodi can reset
        # the setting itself, so the original write could no longer be proved.
        _restore_preferences(host, current)
        if not current():
            raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
        host.check_idle()
        state.update(high_watermark=installed_watermark(state), phase='removing', removal=receipt)
        validate(state)
        retired = _retired(installer, state)
        retired.mkdir()
        installer._write(state)
        try:
            if progress:
                progress('programs', 45)
            host.quiesce()
            if not current():
                raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
            host.check_dependants()
            plan = installer._plan_glass_opt_in_revert(None)
            host.disable_programs()
            for index, (name, tree) in enumerate(receipt['programs'].items()):
                if progress:
                    progress('programs', 50 + 42 * index // len(receipt['programs']))
                if name == ENTRY:
                    continue
                if not current():
                    raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
                host.check_idle()
                _check(installer.addons / name, tree)
                _move(installer.addons / name, retired / name)
            host.refresh()
            if not current() or host.enabled() or any((installer.addons / name).exists() for name in MANAGED):
                raise UpdateError('REMOVAL_DIRECTORY_CHANGED')
            host.check_idle()
            for name, tree in receipt['programs'].items():
                if name != ENTRY:
                    _check(retired / name, tree)
            state.pop('previous_program', None)
            state.pop('glass_opt_in', None)
            if plan:
                state['glass_opt_in'] = plan
            state.update(phase='removed', items=[])
            installer._write(state)
            _finish_cleanup(installer, state)
            # The bootstrap is the last program detached. A failure before
            # this point always leaves the installer available to recover.
            if ENTRY in receipt['programs'] and current():
                source = installer.addons / ENTRY
                _check(source, receipt['programs'][ENTRY])
                _move(source, retired / ENTRY)
                host.refresh()
            _cleanup(installer, state)
            return state
        finally:
            host.close()
