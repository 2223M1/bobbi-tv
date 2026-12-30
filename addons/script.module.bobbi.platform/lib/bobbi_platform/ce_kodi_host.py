"""The stock Kodi adapter for verified installation, activation and rollback."""
from contextlib import contextmanager
import os
import shutil
import threading
import time
import uuid

from . import kodi
from .bootstrap_i18n import is_cjk_locale, tr
from .ce_installer import MANAGED, PlaybackActive, _read_ordinary_bytes
from .paths import ProfileBinding, profile
from .updates import UpdateError, _json, _safe_path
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
        if expected_skin is not None and self.skin() != expected_skin:
            return False
        heading = self.xbmc.getInfoLabel('Control.GetLabel(1)') or ''
        body = self.xbmc.getInfoLabel('Control.GetLabel(2)') or ''
        keep_title = self.xbmc.getLocalizedString(13123) or ''
        return bool(
            (keep_title and heading == keep_title)
            or '保持皮肤' in heading or '保持皮肤' in body
            or 'keep this change' in body.lower()
        )

    @contextmanager
    def _skin_keep_confirmer(self, expected_skin=None):
        if not getattr(self, 'unattended', False):
            yield
            return
        stop = threading.Event()

        def _watch():
            while not stop.is_set():
                try:
                    if self._is_keep_skin_dialog(expected_skin):
                        if stop.wait(0.2):
                            break
                        if self._is_keep_skin_dialog(expected_skin):
                            self.xbmc.executebuiltin('SendClick(yesnodialog,11)', False)
                except Exception:
                    pass
                stop.wait(0.15)

        worker = threading.Thread(target=_watch, name='BobbiKeepSkinAuto', daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(1.0)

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

    def refresh(self):
        import xbmcgui
        window = xbmcgui.Window(10000)
        key = 'bobbi.install.refresh.' + uuid.uuid4().hex
        deadline = time.monotonic() + 15
        try:
            # Synchronous executebuiltin retains the Python lock on Omega.
            # Queue a FIFO fence and yield via Monitor, never wait in SendMsg.
            self.xbmc.executebuiltin('UpdateLocalAddons', False)
            self.xbmc.executebuiltin('SetProperty(%s,ready,10000)' % key, False)
            while window.getProperty(key) != 'ready':
                if self.monitor.waitForAbort(.05):
                    raise UpdateError('ADDON_REFRESH_CANCELLED')
                if time.monotonic() >= deadline:
                    raise UpdateError('ADDON_REFRESH_NOT_CONFIRMED')
        finally:
            window.clearProperty(key)

    def open_dependency_upgrade(self, addon_id):
        check = getattr(self, 'check_idle', None)
        if callable(check):
            check()
        self.xbmc.executebuiltin('ActivateWindow(AddonBrowser,addons://dependencies/,return)', False)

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

    def dependencies(self, staged, dialog=None):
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
        active_dialog = dialog if dialog is not None else getattr(self, 'dialog', None)
        ensure_active = self._capture_profile_guard()
        ensure_active()

        plan = plan_dependencies(root, staged_path, managed=MANAGED, details=self.details, strict_roots=True)

        # 1. Fail closed BEFORE any disk write if any required addon's RPC state is unknown.
        for name in plan['order']:
            if plan['items'][name]['state'] == STATE_UNKNOWN:
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name)

        # 2. Bounded single refresh & recheck for residual unregistered directory conflicts.
        # NEVER overwrite or delete a residual user directory!
        if any(plan['items'][name]['state'] == DIRECTORY_CONFLICT for name in plan['order']):
            ensure_active()
            self.refresh()
            plan = plan_dependencies(root, staged_path, managed=MANAGED, details=self.details, strict_roots=True)
            for name in plan['order']:
                if plan['items'][name]['state'] == STATE_UNKNOWN:
                    raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
                if plan['items'][name]['state'] == DIRECTORY_CONFLICT:
                    raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)

        # 3. Handle NEEDS_UPGRADE without ever calling InstallAddon(...) on an installed addon!
        for name in list(plan['order']):
            item = plan['items'][name]
            if item['state'] != NEEDS_UPGRADE:
                continue
            have = item['installed_version'] or '0.0.0'
            need = item['minimum']
            if active_dialog is not None and hasattr(active_dialog, 'yesno'):
                ensure_active()
                if not active_dialog.yesno(
                    tr('dep_upgrade_title', host=self),
                    tr('dep_upgrade_body', host=self, addon=name, have=have, need=need),
                ):
                    raise UpdateError(f'DEPENDENCY_NEEDS_UPGRADE:{name}:{have}->{need}')
                ensure_active()
                self.open_dependency_upgrade(name)
                raise UpdateError(f'DEPENDENCY_HANDOFF_OPENED:{name}:{have}->{need}')
            else:
                raise UpdateError(f'DEPENDENCY_NEEDS_UPGRADE:{name}:{have}->{need}')

        # 4. Execute topological seeding/host-install/enabling with readback verification.
        for name in plan['order']:
            ensure_active()
            item = plan['items'][name]
            minimum = item['minimum']
            state = item['state']
            if state == STATE_UNKNOWN:
                raise UpdateError('ADDON_STATE_UNKNOWN:' + name)
            if state == DIRECTORY_CONFLICT:
                raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)
            if state == NEEDS_UPGRADE:
                have = item['installed_version'] or '0.0.0'
                raise UpdateError(f'DEPENDENCY_NEEDS_UPGRADE:{name}:{have}->{minimum}')

            installed = self.details(name)
            if state == MISSING_SEEDABLE and not installed and name in UPSTREAM_COMPONENTS and root is not None:
                target = _safe_path(root / name)
                if target.exists() or target.is_symlink():
                    raise UpdateError('DEPENDENCY_DIRECTORY_CONFLICT:' + name)
                temporary = _safe_path(root / ('.bobbi-dependency-' + uuid.uuid4().hex))
                try:
                    shutil.copytree(staged_path / name, temporary)
                    ensure_active()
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

    def wait_for_skin(self, target, *, current=None):
        """Wait past Kodi's own Keep Skin prompt. The setting changes before the decision."""
        deadline = time.monotonic() + 28
        loaded = None
        saw_dialog = False
        while True:
            now = time.monotonic()
            if current is not None and not current():
                return False
            if self.skin() != target:
                return False
            if self.xbmc.getSkinDir() == target:
                if loaded is None:
                    loaded = now
                modal = self.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')
                if modal and self._is_keep_skin_dialog(target):
                    saw_dialog = True
                if not modal and (saw_dialog or now - loaded >= 12):
                    return self.skin() == target and self.xbmc.getSkinDir() == target
            if now >= deadline or self.monitor.waitForAbort(.1):
                return False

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
        with self._skin_keep_confirmer(expected_skin=target):
            if (kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': target}) is not True
                    or not self.wait_for_skin(target, current=lambda: self._profile_current()
                                              and not self.xbmc.Player().isPlaying())):
                raise UpdateError('INSTALL_SKIN_NOT_CONFIRMED')
        self.check_idle()
        if target == 'skin.estuary':
            self.restore_stock_font()

    def restore_skin_after_install(self, previous_skin):
        """Only an unattended update may confirm Kodi's own skin prompt."""
        target = 'skin.bobbi.cinema'
        if previous_skin != target:
            return True
        if not (self.details(target) or {}).get('enabled'):
            return False
        if (self.skin() == target and self.xbmc.getSkinDir() == target
                and not self.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')):
            return True
        with self._skin_keep_confirmer(expected_skin=target):
            if self.skin() != target:
                if self.skin() != getattr(self, 'return_skin', 'skin.estuary'):
                    return False
                self.check_idle()
                if kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': target}) is not True:
                    return False
            if not getattr(self, 'unattended', False):
                return self.skin() == target
            return self.wait_for_skin(target)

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
        from .sound_theme import SoundTheme
        try:
            SoundTheme(self, current=current).remove()
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise UpdateError('REMOVAL_SOUND_UNCONFIRMED') from error

    def remove_subtitle_defaults(self, current):
        from .subtitle_defaults import SubtitleDefaults
        try:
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
        """Wait outside the install lock. Kodi owns the viewer's Keep Skin decision."""
        target, self._restored_skin = self._restored_skin, None
        if not target:
            return True

        def current():
            return not self.monitor.abortRequested() and self._profile_current() and not self.xbmc.Player().isPlaying()

        kept = self.wait_for_skin(target, current=current)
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
