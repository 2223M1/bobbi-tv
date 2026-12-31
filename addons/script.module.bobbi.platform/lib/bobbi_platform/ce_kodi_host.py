"""The stock Kodi adapter for verified installation, activation and rollback."""
from contextlib import contextmanager
import os
import shutil
import time
import uuid

from . import kodi
from .bootstrap_i18n import is_cjk_locale
from .ce_installer import MANAGED, PlaybackActive, _read_ordinary_bytes, program_tree
from .paths import ProfileBinding, profile
from .updates import UpdateError, _atomic, _json, _safe_path, _sync_dir
from .upstream_addons import (DIRECTORY_CONFLICT, MISSING_SEEDABLE, NEEDS_UPGRADE, STATE_UNKNOWN,
                              UPSTREAM_COMPONENTS, compare_versions, plan_dependencies)


class _StartProfileBinding(ProfileBinding):
    ADDONS = ('script.bobbi.start',)


def check_host_crypto():
    # Kodi's native provider registers under Crypto (CE) or Cryptodome
    # (official Windows). Import success alone does not prove a working ABI.
    from importlib import import_module
    expected = bytes.fromhex('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
    for name in ('Crypto.Hash.SHA256', 'Cryptodome.Hash.SHA256'):
        try:
            if import_module(name).new(b'abc').digest() == expected:
                return
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError, TypeError):
            continue
    raise UpdateError('CRYPTO_DEPENDENCY_UNUSABLE')


class KodiHost:
    install_profile = None
    _restored_skin = None

    def __init__(self, dialog=None, *, unattended=False):
        import xbmc
        self.xbmc = xbmc
        self.monitor = xbmc.Monitor()
        self.dialog = dialog
        self.unattended = bool(unattended)

    def _is_keep_skin_dialog(self, expected_skin=None):
        if not self.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)'):
            return False
        if expected_skin is not None and (self.skin() != expected_skin or self.xbmc.getSkinDir() != expected_skin):
            return False
        # Stock Omega asks exactly #13123 / #13111. Never click a different
        # confirmation just because its text happens to mention a skin.
        heading = self.xbmc.getInfoLabel('Control.GetLabel(1)')
        return bool(heading and heading == self.xbmc.getLocalizedString(13123))

    def skin(self):
        reply = kodi.rpc('Settings.GetSettingValue', {'setting': 'lookandfeel.skin'})
        skin = reply.get('value') if isinstance(reply, dict) else None
        if not isinstance(skin, str) or not skin:
            raise UpdateError('INSTALL_SKIN_NOT_CONFIRMED')
        return skin

    def locale(self):
        return kodi.rpc('Settings.GetSettingValue', {'setting': 'locale.language'}).get('value')

    def details(self, name):
        try:
            value = kodi.rpc('Addons.GetAddonDetails', {'addonid': name,
                'properties': ['version', 'enabled']})['addon']
        except (RuntimeError, KeyError, TypeError, ValueError):
            # A failed detail RPC is not evidence of absence. Only a complete
            # installed-addon enumeration can prove the addon does not exist.
            try:
                listing = kodi.rpc('Addons.GetAddons', {'enabled': 'all', 'properties': ['enabled', 'version']})
            except (RuntimeError, KeyError, TypeError, ValueError) as error:
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name) from error
            rows = listing.get('addons', []) if isinstance(listing, dict) else None
            if not isinstance(rows, list) or any(not isinstance(r, dict) or 'addonid' not in r for r in rows):
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
            matches = [r for r in rows if r['addonid'] == name]
            if not matches:
                return None
            if len(matches) != 1:
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
            value = matches[0]
        if (not isinstance(value, dict) or type(value.get('enabled')) is not bool
                or not isinstance(value.get('version'), str)):
            raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
        return value

    def enabled(self):
        return [name for name in sorted(MANAGED) if (self.details(name) or {}).get('enabled')]

    @contextmanager
    def _queue_fence(self):
        """Yield until a queued Kodi command has passed the main message loop."""
        import xbmcgui
        key = 'bobbi.install.refresh.' + uuid.uuid4().hex
        try:
            self.xbmc.executebuiltin('SetProperty(%s,ready,10000)' % key, False)
            # A skin reload replaces Home. Never retain a native window
            # reference across the reload.
            yield lambda: xbmcgui.Window(10000).getProperty(key) == 'ready'
        finally:
            xbmcgui.Window(10000).clearProperty(key)

    def refresh(self):
        # Synchronous executebuiltin retains the Python lock on Omega.
        deadline = time.monotonic() + 15
        self.xbmc.executebuiltin('UpdateLocalAddons', False)
        with self._queue_fence() as ready:
            while not ready():
                if self.monitor.waitForAbort(.05):
                    raise UpdateError('ADDON_REFRESH_CANCELLED')
                if time.monotonic() >= deadline:
                    raise UpdateError('ADDON_REFRESH_NOT_CONFIRMED')

    def _capture_profile_guard(self):
        try:
            import xbmcvfs
            initial = str(xbmcvfs.translatePath('special://profile/'))
        except Exception:
            xbmcvfs = None
            initial = None

        def ensure_active():
            monitor = getattr(self, 'monitor', None)
            abort = getattr(monitor, 'abortRequested', None) if monitor is not None else None
            if callable(abort) and abort():
                raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
            if initial is not None and xbmcvfs is not None:
                try:
                    current = str(xbmcvfs.translatePath('special://profile/'))
                except Exception:
                    raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED') from None
                if current != initial:
                    raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
        return ensure_active

    def remember_stock_font(self):
        """Remember a readable stock choice for this profile only."""
        try:
            if (self.skin() == 'skin.estuary' and is_cjk_locale(self.locale())
                    and kodi.rpc('Settings.GetSettingValue', {'setting': 'lookandfeel.font'}).get('value') == 'Arial'):
                from .profile_files import ProfileFile
                binding = _StartProfileBinding()
                target = ProfileFile(binding.root('script.bobbi.start'), 'estuary-font.json')
                if target.read() is None:
                    target.replace(None, b'"Arial"', binding.is_current)
        except (OSError, RuntimeError, AttributeError, ImportError, ValueError):
            pass

    def restore_stock_font(self):
        """Kodi resets non-default fonts on every change of skin."""
        try:
            binding = _StartProfileBinding()
            path = binding.root('script.bobbi.start') / 'estuary-font.json'
            raw = _read_ordinary_bytes(path, 128)
            if (raw and _json(raw) == 'Arial' and binding.is_current() and not self.monitor.abortRequested()
                    and self.skin() == 'skin.estuary' and is_cjk_locale(self.locale())
                    and kodi.rpc('Settings.GetSettingValue', {'setting': 'lookandfeel.font'}).get('value') == 'Default'
                    and self.xbmc.getSkinDir() == 'skin.estuary' and binding.is_current()):
                kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.font', 'value': 'Arial'})
        except (OSError, RuntimeError, AttributeError, ImportError, ValueError):
            pass  # Optional typography must not alter installation or prompt ownership.

    def recover_dependency(self, root, work):
        """Undo a publication interrupted between the rename and Kodi readback."""
        import re
        marker = _safe_path(work / 'dependency-pending.json')
        if not marker.exists():
            return
        self.check_idle()
        row = _json(_read_ordinary_bytes(marker, 4096) or b'{}')
        if (not isinstance(row, dict) or set(row) != {'name', 'tx', 'old', 'new'}
                or any(not isinstance(v, str) for v in row.values()) or row['name'] not in UPSTREAM_COMPONENTS
                or not re.fullmatch('[a-f0-9]{32}', row['tx'])
                or any(not re.fullmatch('[a-f0-9]{64}', row[k]) for k in ('old', 'new'))):
            raise UpdateError('INSTALLATION_JOURNAL_INVALID')
        folder = _safe_path(work / 'dependency-backups' / row['tx'])
        live = _safe_path(root / row['name'])
        backup = _safe_path(folder / row['name'])
        if backup.exists():
            if program_tree(backup) != row['old']:
                raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + row['name'])
            if live.exists():
                if program_tree(live) != row['new'] or _safe_path(folder / 'failed').exists():
                    raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + row['name'])
                os.rename(live, folder / 'failed')
            os.rename(backup, live)
            _sync_dir(root)
            _sync_dir(folder)
        if program_tree(live) != row['old']:
            raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + row['name'])
        self.refresh()
        marker.unlink()
        _sync_dir(work)

    def _publish_dependency(self, root, staged, work, item, current):
        """Keep old files outside Kodi's scan roots. Both roots share a volume."""
        name = item['id']
        target = _safe_path(root / name)
        source = _safe_path(staged / name)
        if not target.is_dir() or self.details(name) != item['observed']:
            raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)
        tx = uuid.uuid4().hex
        folder = _safe_path(work / 'dependency-backups' / tx)
        folder.mkdir(parents=True, mode=0o700)
        _sync_dir(folder.parent)
        marker = _safe_path(work / 'dependency-pending.json')
        if marker.exists():
            raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
        row = dict(name=name, tx=tx, old=program_tree(target), new=program_tree(source))
        current()
        self.check_idle()
        _atomic(marker, row)
        try:
            current()
            self.check_idle()
            os.rename(target, folder / name)
            _sync_dir(folder)
            _sync_dir(root)
            os.rename(source, target)
            _sync_dir(root)
            self.refresh()
            current()
            self.check_idle()
            actual = self.details(name)
            if not actual or actual['version'] != item['bundled_version'] or program_tree(target) != row['new']:
                raise UpdateError('DEPENDENCY_UNAVAILABLE:' + name)
            marker.unlink()
            _sync_dir(work)
            return actual
        except Exception:
            self.recover_dependency(root, work)
            raise

    def dependencies(self, staged, dialog=None, *, verified_work=None):
        addons_attr = getattr(self, 'addons', None)
        if addons_attr is not None:
            root = _safe_path(addons_attr)
        else:
            try:
                import xbmcvfs
                root = _safe_path(xbmcvfs.translatePath('special://home/addons'))
            except ImportError:
                root = None
        staged_path = _safe_path(staged)
        ensure_active = self._capture_profile_guard()
        ensure_active()

        if verified_work is not None:
            verified_work = _safe_path(verified_work)
            if (root is None or staged_path.name != 'stage' or staged_path.parent.parent != verified_work
                    or verified_work.stat().st_dev != root.stat().st_dev):
                raise UpdateError('INSTALLATION_PATHS_INVALID')
        plan = plan_dependencies(root, staged_path, managed=MANAGED, details=self.details, strict_roots=True,
                                 bundled_updates=verified_work is not None)
        for name in plan['order']:
            item = plan['items'][name]
            if item['state'] == STATE_UNKNOWN:
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
            if item['state'] == DIRECTORY_CONFLICT:
                raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)
            if item['state'] == NEEDS_UPGRADE:
                raise UpdateError(f"DEPENDENCY_NEEDS_UPGRADE:{name}:{item['installed_version']}->{item['minimum']}")

        for name in plan['order']:
            ensure_active()
            if verified_work is not None:
                self.check_idle()
            item = plan['items'][name]
            minimum = item['minimum']
            state = item['state']
            installed = self.details(name)
            if item.get('bundled_version'):
                installed = self._publish_dependency(root, staged_path, verified_work, item, ensure_active)
            elif state == MISSING_SEEDABLE and not installed and name in UPSTREAM_COMPONENTS and root is not None:
                target = _safe_path(root / name)
                if target.exists() or target.is_symlink():
                    raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)
                temporary = _safe_path(root / ('.bobbi-dependency-' + uuid.uuid4().hex))
                try:
                    shutil.copytree(staged_path / name, temporary)
                    ensure_active()
                    if verified_work is not None:
                        self.check_idle()
                    os.rename(temporary, target)
                except BaseException:
                    if temporary.exists():
                        shutil.rmtree(temporary, ignore_errors=True)
                    raise
                self.refresh()
                installed = self.details(name)
            elif not installed:
                # Genuinely absent host dependency (e.g. pycryptodome): ask Kodi's installer.
                self.xbmc.executebuiltin('InstallAddon(%s)' % name, False)
                deadline = time.monotonic() + 15
                while True:
                    ensure_active()
                    installed = self.details(name)
                    if installed is not None:
                        break
                    monitor = getattr(self, 'monitor', None)
                    wait_abort = getattr(monitor, 'waitForAbort', None) if monitor is not None else None
                    if callable(wait_abort) and wait_abort(.1):
                        raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
                    if time.monotonic() >= deadline:
                        raise UpdateError('DEPENDENCY_UNAVAILABLE:' + name)
                if compare_versions(installed['version'], minimum) < 0:
                    raise UpdateError(f'DEPENDENCY_NEEDS_UPGRADE:{name}:{installed["version"]}->{minimum}')

            if installed and compare_versions(installed['version'], minimum) < 0:
                raise UpdateError(f'DEPENDENCY_NEEDS_UPGRADE:{name}:{installed["version"]}->{minimum}')

            if installed and not installed.get('enabled'):
                ensure_active()
                try:
                    kodi.rpc('Addons.SetAddonEnabled', {'addonid': name, 'enabled': True})
                except RuntimeError as error:
                    raise UpdateError('DEPENDENCY_ENABLE_FAILED:' + name) from error
                installed = self.details(name)

            if (not installed or not installed.get('enabled')
                    or compare_versions(installed['version'], minimum) < 0):
                raise UpdateError('DEPENDENCY_UNAVAILABLE:' + name)

    def _profile_current(self):
        return self.install_profile is None or (
            self.install_profile.is_current() and not self.monitor.abortRequested())

    def _require_profile(self):
        if not self._profile_current():
            raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')

    def _set_enabled(self, name, enabled):
        self._require_profile()
        kodi.rpc('Addons.SetAddonEnabled', {'addonid': name, 'enabled': enabled})

    def check_idle(self):
        """Reject an already active player before opening an install journal."""
        if getattr(self, 'install_profile', None):
            self._require_profile()
        if self.xbmc.Player().isPlaying():
            raise PlaybackActive('PLAYBACK_ACTIVE')

    def wait_for_skin(self, target, *, current=None, maintenance=False):
        """Kodi posts ReloadSkin(confirm) after changing the setting. Wait for
        the queue, not the setting alone. Only the installer's own handoff
        may accept a stable, localized Keep Skin prompt.
        """
        deadline = time.monotonic() + 28
        clicked = False
        stable_since = None
        with self._queue_fence() as ready:
            while time.monotonic() < deadline:
                if (current is not None and not current()) or self.skin() != target:
                    return False
                visible = self.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')
                if visible:
                    stable_since = None
                    if maintenance and not clicked and self._is_keep_skin_dialog(target):
                        if self.monitor.waitForAbort(.15) or (current is not None and not current()):
                            return False
                        if self._is_keep_skin_dialog(target):
                            self.xbmc.executebuiltin('SendClick(yesnodialog,11)', False)
                            clicked = True
                elif ready() and self.xbmc.getSkinDir() == target:
                    if stable_since is None:
                        stable_since = time.monotonic()
                    elif time.monotonic() - stable_since >= .35:
                        return self.skin() == target and (current is None or current())
                if self.monitor.waitForAbort(.05):
                    return False
        return False

    def _maintenance_current(self):
        return (self._profile_current() and not self.monitor.abortRequested()
                and not self.xbmc.Player().isPlaying())

    def kept_cinema(self, current):
        """The native dialog may close just before Kodi rolls the skin back."""
        target = 'skin.bobbi.cinema'
        return (self.wait_for_skin(target, current=current) and not self.monitor.waitForAbort(.35)
                and current() and self.xbmc.getSkinDir() == target and self.skin() == target)

    def prepare_install_skin(self):
        if self.skin() != 'skin.bobbi.cinema':
            return
        self.check_idle()
        target = getattr(self, 'return_skin', 'skin.estuary')
        if (kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': target}) is not True
                or not self.wait_for_skin(target, current=self._maintenance_current, maintenance=True)):
            raise UpdateError('INSTALL_SKIN_NOT_CONFIRMED')
        self.check_idle()
        if target == 'skin.estuary':
            self.restore_stock_font()

    def restore_skin_after_install(self, previous_skin):
        """Restore the cinema selected before this install."""
        target = 'skin.bobbi.cinema'
        if previous_skin != target:
            return True
        if not (self.details(target) or {}).get('enabled'):
            return False
        if (self.skin() == target and self.xbmc.getSkinDir() == target
                and not self.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')):
            return True
        if self.skin() != target:
            if self.skin() != getattr(self, 'return_skin', 'skin.estuary'):
                return False
            self.check_idle()
            if kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': target}) is not True:
                return False
        return self.wait_for_skin(target, current=self._maintenance_current, maintenance=True)

    def quiesce(self):
        self.check_idle()
        if self.skin() == 'skin.bobbi.cinema':
            self.prepare_install_skin()
        from .runtime import call
        runtime = profile(name='runtime.json')
        until = time.monotonic() + 15
        legacy = False
        if runtime.is_file():
            try:
                status = call('status', {}, timeout=.3)
            except (OSError, ValueError, RuntimeError):
                status = None
            if isinstance(status, dict) and status.get('quiesce_protocol') == 1:
                self._require_profile()
                try:
                    reply = call('quiesce', {'protocol': 1}, timeout=1)
                except OSError:
                    pass
                else:
                    if reply != {'accepted': True}:
                        raise UpdateError('CINEMA_STOP_NOT_ACCEPTED')
            legacy = (isinstance(status, dict) and 'quiesce_protocol' not in status
                      and status.get('ready') is True and status.get('version') == '0.1.0'
                      and all(type(status.get(key)) is bool for key in
                              ('native_owner', 'preparation', 'shares'))
                      and isinstance(status.get('account'), dict))
        if not legacy:
            self._acquire_runtime_lease(runtime, until)
        for name in ('plugin.video.bobbi', 'plugin.video.bobbi.torrent'):
            if (self.details(name) or {}).get('enabled'):
                self._set_enabled(name, False)
        self._acquire_runtime_lease(runtime, until)
        if any((self.details(n) or {}).get('enabled') for n in
               ('plugin.video.bobbi', 'plugin.video.bobbi.torrent')):
            raise UpdateError('CINEMA_DISABLE_NOT_CONFIRMED')
        self._require_profile()
        _safe_path(runtime)
        if runtime.exists():
            runtime.unlink()
        if self.xbmc.Player().isPlaying():
            raise UpdateError('PLAYBACK_STARTED_DURING_INSTALL')

    def _acquire_runtime_lease(self, runtime, until):
        from .instance_lock import InstanceLock
        while getattr(self, '_runtime_lease', None) is None:
            lease = InstanceLock(str(runtime) + '.lock')
            try:
                lease.acquire()
            except OSError:
                pass
            else:
                self._runtime_lease = lease
                break
            if self.monitor.waitForAbort(.1) or time.monotonic() >= until:
                raise UpdateError('CINEMA_SERVICE_NOT_STOPPED')

    def verify(self, versions):
        for name, version in versions.items():
            actual = self.details(name)
            if not actual or actual['version'] != version:
                raise UpdateError('COMPONENT_REGISTRATION_FAILED:' + name)
        check_host_crypto()
        from .capabilities import probe
        capabilities = probe(kodi.rpc, 'kodi')
        if not capabilities.get('standard_playback'):
            raise UpdateError('PLAYER_API_UNAVAILABLE:' + ','.join(capabilities.get('errors', [])))

    def activate(self, versions, *, profile_guard=None):
        self.close()
        for name in sorted(versions, key=lambda n: n == 'plugin.video.bobbi'):
            if not (self.details(name) or {}).get('enabled'):
                if profile_guard:
                    profile_guard()
                try:
                    self._set_enabled(name, True)
                except RuntimeError as error:
                    raise UpdateError('COMPONENT_ENABLE_FAILED:' + name) from error
        if not set(versions).issubset(self.enabled()):
            raise UpdateError('HOST_ACTIVATION_NOT_CONFIRMED')
        self._require_profile()
        self.ensure_running(profile_guard=profile_guard)

    def check_dependants(self):
        """Never strand another skin or plugin by removing a required dependency."""
        from .ce_installer import ENTRY
        owned = MANAGED | {ENTRY}
        listing = kodi.rpc('Addons.GetAddons', {'properties': ['dependencies'], 'installed': True, 'enabled': 'all'})
        rows = listing.get('addons') if isinstance(listing, dict) else None
        if not isinstance(rows, list) or not rows:
            raise UpdateError('REMOVAL_DEPENDENCY_UNKNOWN')
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('addonid'), str):
                raise UpdateError('REMOVAL_DEPENDENCY_UNKNOWN')
            if row['addonid'] in owned:
                continue
            requires = row.get('dependencies', [])
            if not isinstance(requires, list):
                raise UpdateError('REMOVAL_DEPENDENCY_UNKNOWN')
            for dep in requires:
                if not isinstance(dep, dict) or not isinstance(dep.get('addonid'), str):
                    raise UpdateError('REMOVAL_DEPENDENCY_UNKNOWN')
                if dep['addonid'] in owned and dep.get('optional') is not True:
                    raise UpdateError('REMOVAL_DEPENDANT:' + dep['addonid'])

    def disable_programs(self):
        # Detach UI and plugin dependants before shared Bobbi modules.
        for name in sorted(self.enabled(), key=lambda n: (n.startswith('script.module.'), n)):
            self.check_idle()
            self._set_enabled(name, False)
        if self.enabled():
            raise UpdateError('CINEMA_DISABLE_NOT_CONFIRMED')

    def restore_keymaps(self, userdata):
        from .catalog_compatibility import profile_roots
        from .remote_presets import remove_owned
        changed = False
        for root in profile_roots(userdata):
            if root == userdata or userdata in root.parents:
                try:
                    changed |= remove_owned(root, lambda: not self.monitor.abortRequested())
                except (OSError, ValueError):
                    continue  # Edited, busy or redirected maps belong to the user.
        if changed:
            self.xbmc.executebuiltin('Action(ReloadKeymaps)')

    def remove_sound_theme(self, current):
        try:
            from .sound_theme import SoundTheme
            SoundTheme(self, current=current).remove()
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise UpdateError('REMOVAL_SOUND_UNCONFIRMED') from error

    def remove_subtitle_defaults(self, current):
        try:
            from .subtitle_defaults import SubtitleDefaults
            SubtitleDefaults(self, current=current).remove()
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise UpdateError('REMOVAL_SUBTITLES_UNCONFIRMED') from error

    def restore(self, skin, enabled):
        self.close()
        for name in sorted(MANAGED, key=lambda n: n == 'plugin.video.bobbi'):
            actual = self.details(name)
            desired = name in enabled
            if actual and actual.get('enabled') != desired:
                self._set_enabled(name, desired)
        if skin and skin != self.skin():
            self._require_profile()
            kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': skin})
            self._restored_skin = skin
        if 'plugin.video.bobbi' in enabled:
            self.ensure_running()

    def finish_skin_restore(self):
        """Finish the rollback handoff outside the installation lock."""
        target, self._restored_skin = self._restored_skin, None
        if not target:
            return True

        def current():
            return not self.monitor.abortRequested() and self._profile_current() and not self.xbmc.Player().isPlaying()

        kept = self.wait_for_skin(target, current=current, maintenance=True)
        if not current():
            return False
        if not kept and self.skin() == 'skin.estuary':
            self.restore_stock_font()
        return True

    def close(self):
        lease = getattr(self, '_runtime_lease', None)
        if lease is not None:
            self._runtime_lease = None
            lease.close()

    def ensure_running(self, *, profile_guard=None):
        """Confirm a live owner-thread reply, not merely Kodi's enabled flag."""
        from .runtime import call
        from .instance_lock import InstanceLock
        deadline, launched = time.monotonic() + 15, False
        while True:
            self._require_profile()
            if profile_guard:
                profile_guard()
            try:
                reply = call('playback', {'operation': 'snapshot'}, timeout=.3)
                if isinstance(reply, dict) and reply.get('adapter') == 'standard':
                    return
            except (OSError, ValueError, RuntimeError):
                pass
            # A new profile is only attaching to installed programs. Let
            # Kodi finish enabling the service without disabling it again.
            if not launched and profile_guard is None:
                lease = InstanceLock(str(profile(name='runtime.json')) + '.lock')
                try:
                    lease.acquire()
                except OSError:
                    pass
                else:
                    try:
                        name = 'plugin.video.bobbi'
                        if not (self.details(name) or {}).get('enabled'):
                            raise UpdateError('CINEMA_PROVIDER_NOT_ENABLED')
                        self._set_enabled(name, False)
                        if (self.details(name) or {}).get('enabled'):
                            raise UpdateError('CINEMA_DISABLE_NOT_CONFIRMED')
                    finally:
                        lease.close()
                    self._set_enabled(name, True)
                    launched = True
            if self.monitor.waitForAbort(.1) or time.monotonic() >= deadline:
                raise UpdateError('CINEMA_SERVICE_NOT_READY')
