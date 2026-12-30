"""Coordinate the stock installer. File publication and recovery stay with Installer."""
from contextlib import contextmanager
from pathlib import Path
import re
import time

from . import kodi
from .bootstrap_i18n import active_locale, button_labels, normalize_locale, tr
from .ce_entry import _ENTRY_BOOTSTRAP_FILES, ensure_entry_synced_from_recovery, sync_entry_from_bundle
from .ce_install_errors import diagnosis, failure_message
from .ce_install_language import ensure_host_language, readable_text
from .ce_installer import Installer, MANAGED, PlaybackActive, _GLASS_DROP_REL, installed_sequence, installed_watermark
from .ce_kodi_host import KodiHost, _StartProfileBinding
from .paths import ProfileBinding, installation_root, profile
from .updates import UpdateError, _Lock, auto_update_enabled


def _refresh_upgrade_glass(installer, host, sequence=None):
    """Ask the running platform, never the launcher's frozen copy, before reporting success."""
    try:
        storage = installer._storage_root()
        if storage is None or not (storage / _GLASS_DROP_REL).is_file():
            return
        state = installer._read()
        if (not state or state['phase'] != 'complete'
                or (sequence is not None and state['sequence'] != sequence)
                or not installer.preferences.samefile(installer.work)):
            return
        from .runtime import call
        if call('refresh_owned_glass', {'tx': state['tx']}, timeout=12) is not False:
            return
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
        pass  # An optional launcher cannot undo a completed installation.
    xbmc = getattr(host, 'xbmc', None)
    if hasattr(xbmc, 'log'):
        xbmc.log('[bobbi-install] GLASS_REFRESH_UNCONFIRMED', getattr(xbmc, 'LOGWARNING', 2))


def recover_interactive(installer, dialog, report=None, *, host=None):
    """Persistent host failure must never hide rollback/exit behind recover."""
    while True:
        try:
            if installer.recover():
                _refresh_upgrade_glass(installer, host)
            return True
        except (OSError, ValueError, RuntimeError) as error:
            if report:
                report('recover', error)
            try:
                state = installer._read()
            except (OSError, ValueError, RuntimeError):
                state = None
            rollback = bool(state and state['phase'] in ('activation_pending', 'complete'))
            actions = (
                [tr('recover_retry', host=host)]
                + ([tr('recover_prev', host=host)] if rollback else [])
                + [tr('recover_exit', host=host)]
            )
            choice = dialog.select(tr('recover_title', host=host), actions, preselect=len(actions)-1)
            if choice == 0:
                continue
            if rollback and choice == 1:
                try:
                    installer.rollback()
                    return True
                except (OSError, ValueError, RuntimeError) as error:
                    if report:
                        report('rollback', error)
                    continue
            return False


def choose_package(dialog, payload, first, *, host=None):
    embedded = str(payload) if payload and Path(payload).is_file() else None
    if embedded and first:
        return embedded
    if embedded:
        choice = dialog.select(
            tr('source_title', host=host),
            [tr('source_browse', host=host), tr('source_embedded', host=host)],
        )
        if choice < 0:
            return None
        if choice == 1:
            return embedded
    return dialog.browse(1, tr('source_browse_heading', host=host), 'files', mask='.zip')


def confirm_local(dialog, host, plan):
    """Keep the capacity calculation mandatory and its breakdown optional."""
    from .ce_storage import plan_text, require_space
    require_space(plan)
    title = tr('install_confirm_title', host=host)
    message = tr('install_confirm_body', host=host,
                 required=plan['required_bytes']/1024**2, free=plan['free_bytes']/1024**2)
    details = tr('space_title', host=host)
    buttons = button_labels(host, 'install')
    choose = getattr(dialog, 'yesnocustom', None)
    if not callable(choose) or not plan.get('existing_sizes_complete', True):
        dialog.textviewer(details, plan_text(plan, host=host))
        host.check_idle()
        return dialog.yesno(title, message, *buttons)
    while True:
        host.check_idle()
        answer = choose(title, message, details, *buttons)
        if answer != 2:
            return type(answer) is int and answer == 1
        dialog.textviewer(details, plan_text(plan, host=host))


@contextmanager
def _install_progress(host, mode):
    """A non-modal view. Release its handle before Kodi replaces the skin."""
    import xbmcgui
    create = getattr(xbmcgui, 'DialogProgressBG', None)
    if mode == 'auto' or not callable(create):
        yield None
        return

    locale = active_locale(host=host)
    title = tr('menu_remove' if mode == 'remove' else 'install_confirm_title', locale)
    view = previous = None

    def close():
        nonlocal view
        old, view = view, None
        if old is not None:
            try:
                old.close()
            except (RuntimeError, AttributeError):
                pass

    def update(phase, percent):
        nonlocal view, previous
        if phase == 'handoff':
            close()
            return
        if previous == (phase, percent):
            return
        previous = phase, percent
        try:
            message = tr(('removal_' if mode == 'remove' else 'install_') + phase, locale)
            if view is None:
                view = create()
                view.create(title, message)
            view.update(percent, title, message)
        except (AttributeError, RuntimeError, TypeError):
            close()

    try:
        yield update
    finally:
        close()


def _install_selected(installer, host, selected, mode, sequence=None):
    """Use the generation that actually committed for all three install paths."""
    with _install_progress(host, mode) as progress:
        applied = installer.apply(selected, progress=progress) if progress else installer.apply(selected)
        if isinstance(applied, dict) and type(applied.get('sequence')) is int:
            sequence = applied['sequence']
        if sequence is None:
            sequence = (installer._read() or {}).get('sequence')
        if progress:
            progress('entry', 98)
        outcome = {}
        sync_entry_from_bundle(
            selected, getattr(installer, 'addons', None), getattr(installer, 'trust', None),
            host=host, work=getattr(installer, 'work', None), expected_sequence=sequence,
            report_outcome=outcome)
        _refresh_upgrade_glass(installer, host, sequence)
    status = outcome.get('status')
    pending = status not in ('updated', 'unchanged', 'kept_newer')
    xbmc = getattr(host, 'xbmc', None)
    if pending and hasattr(xbmc, 'log'):
        xbmc.log(f'[bobbi-install] {mode} · ENTRY_SYNC_FAILED', getattr(xbmc, 'LOGWARNING', 2))
    return status, pending


def install_online(installer, host, dialog, *, outcome=None):
    """A manual online action downloads first, then reuses the offline transaction."""
    import xbmcgui
    from .online_updates import latest, Cancelled, selected_track
    from .online_components import download
    host.check_idle()
    progress = xbmcgui.DialogProgress()
    selected = None
    try:
        progress.create(tr('online_title', host=host), tr('online_checking', host=host))
        cancelled = lambda: host.monitor.abortRequested() or progress.iscanceled()
        track, mirrors = selected_track(installer.preferences), {}
        offer = latest(cancelled, track=track, report=mirrors)
        state = installer._read() or {}
        watermark = installed_watermark(state)
        progress.close()
        if offer['sequence'] <= watermark and not (
                state.get('phase') == 'removed' and offer['sequence'] == watermark):
            prefix = (
                tr('online_stable_behind', host=host)
                if track == 'stable' and offer['sequence'] < watermark
                else ''
            )
            dialog.ok(tr('online_up_to_date_title', host=host), prefix + tr('online_up_to_date_body', host=host))
            return False
        mirror_lbl = {
            'synchronized': tr('mirror_sync', host=host),
            'out-of-sync': tr('mirror_out_of_sync', host=host),
            'unavailable': tr('mirror_unavailable', host=host),
        }.get(mirrors.get('mirrors'), tr('mirror_unreported', host=host))
        dialog.textviewer(
            tr('online_offer_title', host=host),
            tr(
                'online_offer_body',
                host=host,
                track=tr('track_stable' if track == 'stable' else 'track_preview', host=host),
                installed=installed_sequence(state) or tr('not_installed', host=host),
                tag=offer['tag'].upper(),
                mirror=mirror_lbl,
            ),
        )
        if not dialog.yesno(
            tr('online_confirm_title', host=host, tag=offer['tag'].upper()),
            tr('online_confirm_body', host=host, mb=(offer['size'] + 1024 * 1024 - 1) // (1024 * 1024)),
            *button_labels(host, 'update'),
        ):
            return False
        host.check_idle()
        progress.create(tr('online_title', host=host), tr('online_downloading', host=host))
        selected = download(offer, installer.work / 'downloads', installer.trust,
                            cancelled, lambda percent: progress.update(percent))
        if cancelled():
            return False
        host.check_idle()
        progress.close()
        status, pending = _install_selected(installer, host, selected, 'online', offer['sequence'])
        if isinstance(outcome, dict):
            outcome.update(entry_status=status, entry_pending=pending)
        ensure_host_language(host, installer, dialog, payload=selected)
        return True
    except Cancelled:
        return False
    finally:
        progress.close()
        if selected is not None:
            selected.unlink(missing_ok=True)


MIN_AUTO_IDLE_SECONDS = 20


def _profile_activation_needed(host, state):
    # Kodi tracks enabled add-ons separately in each independent profile.
    # An unavailable component must not hide recovery or manual installation.
    if not state or not state.get('sequence') or installed_sequence(state) is None:
        return False
    try:
        return any((host.details(name) or {}).get('enabled') is False for name in (
            'script.bobbi.setup', 'plugin.video.bobbi', 'skin.bobbi.cinema'))
    except UpdateError:
        return False


def _enable_in_profile(installer, host, state, dialog):
    """Attach one Kodi profile without installing, rolling back or changing the journal."""
    binding = _StartProfileBinding()

    def guard():
        if (host.monitor.abortRequested() or not binding.is_current()
                or binding.root('script.bobbi.start') != installer.preferences):
            raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
        host.check_idle()

    guard()
    if not dialog.yesno(
            tr('menu_enable', host=host), tr('profile_enable', host=host),
            *button_labels(host, 'enable')):
        return False
    with _Lock(installer.work / 'installation.lock'):
        guard()
        versions = state.get('versions')
        if (installer._read() != state or installed_sequence(state) is None
                or not isinstance(versions, dict) or set(versions) != MANAGED):
            raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
        host.verify(versions)
        host.activate(versions, profile_guard=guard)
        guard()
    return True


def install_auto_online(installer, host, *, outcome=None):
    """Unattended background online update when idle >= 20s and auto_update_enabled is True."""
    import xbmc as _xbmc
    import xbmcgui
    from .online_updates import latest, Cancelled, selected_track
    from .online_components import download
    preferences = getattr(installer, "preferences", installer.work)
    if not auto_update_enabled(preferences):
        return False
    xbmc_mod = getattr(host, 'xbmc', _xbmc)
    monitor = getattr(host, 'monitor', None)
    abort_fn = getattr(monitor, 'abortRequested', lambda: False) if monitor is not None else (lambda: False)
    cond_fn = getattr(xbmc_mod, 'getCondVisibility', lambda _c: False)
    player_fn = getattr(xbmc_mod, 'Player', None)
    idle_fn = getattr(xbmc_mod, 'getGlobalIdleTime', None)
    try:
        profile_binding = _StartProfileBinding()
        profile_ok = profile_binding.is_current
    except Exception:
        guard_builder = getattr(host, '_capture_profile_guard', None)
        if callable(guard_builder):
            raw_guard = guard_builder()
            def profile_ok():
                try:
                    raw_guard()
                    return True
                except UpdateError:
                    return False
        else:
            profile_ok = lambda: True

    selected = None
    try:
        track = selected_track(preferences)

        def ineligible():
            if abort_fn():
                return True
            if callable(player_fn) and player_fn().isPlaying():
                return True
            if callable(idle_fn) and idle_fn() < MIN_AUTO_IDLE_SECONDS:
                return True
            if cond_fn('System.HasVisibleModalDialog'):
                return True
            if not profile_ok():
                return True
            try:
                if not auto_update_enabled(preferences) or selected_track(preferences) != track:
                    return True
            except Exception:
                return True
            return False

        def _require_auto_pre_handoff():
            if ineligible():
                raise Cancelled('AUTO_PRE_HANDOFF_INELIGIBLE')

        host.check_idle()
        if ineligible():
            return False
        offer = latest(ineligible, track=track)
        state = installer._read() or {}
        watermark = installed_watermark(state)
        if offer['sequence'] <= watermark:
            return False
        previous_skin = host.skin() if callable(getattr(host, 'skin', None)) else None
        selected = download(offer, installer.work / 'downloads', installer.trust, ineligible)
        if ineligible():
            return False
        host.check_idle()
        prev_pre_handoff = getattr(host, 'check_pre_handoff', None)
        host.check_pre_handoff = _require_auto_pre_handoff
        try:
            entry_status, entry_pending = _install_selected(installer, host, selected, 'auto', offer['sequence'])
        finally:
            if prev_pre_handoff is None:
                try:
                    delattr(host, 'check_pre_handoff')
                except AttributeError:
                    pass
            else:
                host.check_pre_handoff = prev_pre_handoff
        ensure_host_language(host, installer, None, payload=selected)
        restore_skin = getattr(host, 'restore_skin_after_install', None)
        skin_ok = restore_skin(previous_skin) if callable(restore_skin) else True
        if skin_ok is False and hasattr(xbmc_mod, 'log'):
            xbmc_mod.log('[bobbi-install] auto · SKIN_RESTORE_INCOMPLETE', getattr(xbmc_mod, 'LOGWARNING', 2))
        if isinstance(outcome, dict):
            outcome.update(
                entry_status=entry_status,
                entry_pending=entry_pending,
                skin_ok=bool(skin_ok is not False),
            )
        en = normalize_locale(active_locale(host=host, rpc_fn=kodi.rpc)) == 'en_gb'
        notify_fn = getattr(xbmcgui.Dialog(), 'notification', None)
        if callable(notify_fn):
            tag_label = offer['tag'].upper()
            if entry_pending and skin_ok is False:
                notify_fn(
                    'Bobbi TV Core Updated' if en else '波比 TV 主程序已更新',
                    (f'Core updated to {tag_label}; launcher sync & skin switch pending'
                     if en else f'主程序已升至 {tag_label}，启动器待同步，请重新进入影院界面'),
                    sound=False,
                )
            elif entry_pending:
                notify_fn(
                    'Bobbi TV Core Updated' if en else '波比 TV 主程序已更新',
                    (f'Core updated to {tag_label}; launcher sync pending (auto-heals on restart)'
                     if en else f'主程序已升至 {tag_label}，启动器待同步（重启后自动补齐）'),
                    sound=False,
                )
            elif skin_ok is False:
                notify_fn(
                    'Bobbi TV Updated' if en else '波比 TV 已更新',
                    (f'Updated to {tag_label}; reopen Bobbi Cinema to switch skin'
                     if en else f'已升级至 {tag_label}，请重新进入影院界面'),
                    sound=False,
                )
            else:
                notify_fn(
                    'Bobbi TV Updated' if en else '波比 TV 已自动更新',
                    (f'Updated to {tag_label}' if en else f'已自动升级至 {tag_label}'),
                    sound=False,
                )
        return True
    except (Cancelled, PlaybackActive):
        return False
    finally:
        if selected is not None:
            selected.unlink(missing_ok=True)


def _resume_cinema(installer, host, binding, previous_tx):
    """Return from the temporary installer skin, with Kodi's own Keep prompt."""
    def current():
        return (binding.is_current() and not host.monitor.abortRequested()
                and not host.xbmc.Player().isPlaying())

    try:
        with _Lock(installer.work / 'installation.lock'):
            receipt = installer._read()
            if (not receipt or receipt.get('phase') != 'complete' or receipt.get('host_pending')
                    or receipt.get('previous_tx') != previous_tx or receipt.get('previous_skin') != 'skin.bobbi.cinema'
                    or host.skin() != getattr(host, 'return_skin', 'skin.estuary')):
                return False
            if not current() or not host.restore_skin_after_install(receipt['previous_skin']):
                return False
        return host.kept_cinema(current)
    except (OSError, ValueError, RuntimeError):
        # A denied or unavailable skin cannot undo the committed install.
        return False


def _return_skin(host, state):
    target = (state or {}).get('return_skin') or (state or {}).get('previous_skin')
    if (isinstance(target, str) and target not in ('skin.bobbi.cinema', 'skin.estuary')
            and re.fullmatch(r'skin\.[a-zA-Z0-9_.-]{1,110}', target)
            and (host.details(target) or {}).get('enabled')):
        return target
    return 'skin.estuary'


def _sound_offer_profile(host, state, skin):
    """Bind the optional choice to the profile that saw the launcher menu."""
    if not skin or skin == 'skin.bobbi.cinema' or getattr(host, 'unattended', False):
        return
    try:
        from .sound_theme import upgrade_offer
        binding = ProfileBinding()
        if upgrade_offer(binding, state) is not None:
            return binding
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass  # A missing optional resource must never prevent launcher recovery.


def _switch_skin(host, state, expected, *, sound_profile=None):
    """Only Kodi can keep the change. A skin switch never stops the player."""
    current = host.skin()
    if current != expected:
        return
    if current == 'skin.bobbi.cinema':
        target = _return_skin(host, state)
    else:
        target = 'skin.bobbi.cinema'
        if not (host.details(target) or {}).get('enabled'):
            raise UpdateError('COMPONENT_ENABLE_FAILED:' + target)
    if sound_profile is not None and not sound_profile.is_current():
        return
    if host.skin() == current and not host.monitor.abortRequested():
        if kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': target}) is not True:
            raise UpdateError('INSTALL_SKIN_NOT_CONFIRMED')
        if target == 'skin.estuary' and host.wait_for_skin(target):
            host.restore_stock_font()
        if target == 'skin.bobbi.cinema' and sound_profile is not None:
            # The standalone launcher includes the receipt reader, not the
            # full setup UI. Use its own locale reader for the same prompt.
            try:
                from .sound_theme import prompt_theme

                def active():
                    return (sound_profile.is_current() and not host.monitor.abortRequested()
                            and not host.xbmc.Player().isPlaying())

                if host.kept_cinema(active):
                    english = active_locale(host=host) == 'en_gb'
                    prompt_theme(host.dialog, host, sound_profile, lambda code, zh, en: en if english else zh, entry=state)
            except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
                pass  # Optional navigation sounds cannot fail the skin change.


def _restored(host, dialog):
    """Never cover Kodi's Keep Skin prompt with the result of a committed rollback."""
    if host.finish_skin_restore():
        dialog.ok(tr('restored_title', host=host), tr('restored_body', host=host))


def _remove_interactive(installer, host, dialog, state):
    from .ce_removal import remove
    binding = _StartProfileBinding()
    xbmc = host.xbmc

    def current():
        return (not host.monitor.abortRequested() and binding.is_current()
                and binding.root('script.bobbi.start') == installation_root().resolve()
                and (not xbmc.getCondVisibility('System.HasLocks') or xbmc.getCondVisibility('System.IsMaster')))

    title = tr('menu_remove', host=host)
    if not current():
        dialog.ok(title, tr('removal_master', host=host))
        return
    host.check_idle()
    if not dialog.yesno(title, tr('removal_confirm', host=host), *button_labels(host, 'remove')) or not current():
        return
    host.return_skin = _return_skin(host, state)
    with _install_progress(host, 'remove') as progress:
        remove(installer, state, current, progress=progress)
    if current():
        dialog.ok(title, tr('removal_done', host=host))


def main(payload=None, online=False, storage=False, auto=False, action=None):
    import xbmc
    import xbmcgui
    import xbmcvfs
    dialog = None if auto else xbmcgui.Dialog()
    host = None
    cinema = None
    from .optimization import observe
    from .paths import profile_root
    diagnostic_root = None
    started = time.monotonic()
    stage = 'init'
    def report(step, error):
        if diagnostic_root is not None:
            observe(diagnostic_root, {'online':'update','auto':'update','rollback':'rollback'}.get(step,'install'),
                    'space' if str(error).partition(':')[0] == 'INSTALLATION_SPACE_REQUIRED' else 'failed', started)
        line = diagnosis(step, error)
        try:
            import xbmcaddon
            version = xbmcaddon.Addon('script.bobbi.start').getAddonInfo('version')
            kodi_version_match = re.match(r'^[0-9]{1,2}\.[0-9]{1,2}(?:\.[0-9]{1,2})?', xbmc.getInfoLabel('System.BuildVersion'))
            if isinstance(version, str) and re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}', version) and kodi_version_match:
                line += ' · ZIP ' + version + ' / Kodi ' + kodi_version_match[0]
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
            pass
        if hasattr(xbmc, 'log'):
            xbmc.log('[bobbi-install] ' + line, getattr(xbmc, 'LOGWARNING', xbmc.LOGERROR) if auto else xbmc.LOGERROR)
        if not auto and dialog is not None and hasattr(dialog, 'ok') and (not cinema or cinema.is_current()):
            old = str(error) in ('PREVIOUS_PROGRAM_INCOMPLETE', 'PREVIOUS_PROGRAM_SPECIAL_FILE', 'PREVIOUS_PROGRAM_RECEIPT_REQUIRED')
            message = (tr('report_old_backup_body', host=host) if old
                       else failure_message(error, step, host=host))
            title = tr('report_old_backup_title' if old else 'report_failed_title', host=host)
            dialog.ok(title, message + tr('report_diag_prefix', host=host) + line)
    try:
        try:
            host = KodiHost(dialog=dialog, unattended=auto)
        except TypeError:
            host = KodiHost()
        try:
            diagnostic_root = profile_root()
        except (ValueError, OSError, RuntimeError, AttributeError, ImportError):
            pass
        installer = Installer(xbmcvfs.translatePath('special://home/addons'), installation_root(), host)
        installer.preferences = profile('script.bobbi.start')
        if auto:
            stage = 'auto'
            state_now = installer._read()
            if not state_now or state_now.get('host_pending') or state_now.get('phase') not in ('complete', 'restored'):
                return False
            auto_outcome = {}
            updated = install_auto_online(installer, host, outcome=auto_outcome)
            if updated and diagnostic_root is not None:
                obs_status = (
                    'handoff'
                    if (auto_outcome.get('entry_pending') or not auto_outcome.get('skin_ok', True))
                    else 'ok'
                )
                observe(diagnostic_root, 'update', obs_status, started)
            return updated
        if action in ('skin', 'remove'):
            stage = 'remove' if action == 'remove' else 'settings'
            state = installer._read()
            if installed_sequence(state) is None:
                raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
            if action == 'skin':
                skin = host.skin()
                _switch_skin(host, state, skin, sound_profile=_sound_offer_profile(host, state, skin))
            else:
                _remove_interactive(installer, host, dialog, state)
            return
        if not storage and callable(getattr(installer, '_read', None)):
            try:
                pending_state = installer._read()
            except (OSError, ValueError, RuntimeError):
                pending_state = 'invalid'
            if pending_state is None or (isinstance(pending_state, dict)
                    and not pending_state.get('host_pending')
                    and pending_state.get('phase') in ('complete', 'restored')):
                stage = 'lang'
                ensure_host_language(host, installer, dialog, payload=payload, before_install=True)
        stage = 'font'
        if not readable_text(host, dialog):
            return
        stage = 'recover'
        if not recover_interactive(installer, dialog, report, host=host):
            return
        stage = 'menu'
        state = installer._read()
        removed = bool(state and state.get('phase') == 'removed')
        active = bool(state and state.get('sequence') and installed_sequence(state))
        manual = not (storage or online)
        repair = (manual and active and (state.get('recovery_archive') or {}).get('saved')
                  and not (installer.addons / 'skin.bobbi.cinema').exists())
        attach = manual and not repair and _profile_activation_needed(host, state)
        menu_skin = host.skin() if active and not storage else ''
        cinema = _StartProfileBinding() if menu_skin == 'skin.bobbi.cinema' else None
        sound_profile = _sound_offer_profile(host, state, menu_skin)
        switch = 'menu_return_kodi' if not active or menu_skin == 'skin.bobbi.cinema' else 'menu_enter'
        first_action = 'menu_enable' if attach else 'menu_settings'
        actions = [
            tr('menu_repair' if repair else first_action, host=host),
            tr('menu_install_local', host=host),
            tr('menu_rollback', host=host),
            tr(switch, host=host),
            tr('menu_online', host=host),
            tr('menu_storage', host=host),
            tr('menu_recovery', host=host),
            tr('menu_track', host=host),
        ]
        if active:
            actions.append(tr('menu_remove', host=host))
        first = (state is None or removed) and not host.details('plugin.video.bobbi')
        choice = 5 if storage else (4 if online or (first and not (payload and Path(payload).is_file())) else (
            1 if first else dialog.select(tr('menu_title', host=host), actions)))
        if choice == 8 and len(actions) > 8:
            stage = 'remove'
            _remove_interactive(installer, host, dialog, state)
            return
        if choice == 0 and repair:
            stage = 'recover'
            binding = _StartProfileBinding()
            if not dialog.yesno(
                    tr('menu_repair', host=host), tr('repair_confirm', host=host),
                    *button_labels(host, 'repair')):
                return
            binding.require_current()
            if installer._read() != state:
                raise UpdateError('INSTALLATION_RECOVERY_REQUIRED')
            with _install_progress(host, 'repair') as progress:
                installer.restore_saved(state['recovery_archive']['name'], progress=progress)
            binding.require_current()
            first = True
        if choice == 0 and attach:
            stage = 'settings'
            if not _enable_in_profile(installer, host, state, dialog):
                return
            first = True
        if choice == 7:
            from .online_updates import selected_track, TRACKS
            current = selected_track(installer.preferences)
            selected = dialog.select(
                tr('track_title', host=host),
                [tr('track_opt_stable', host=host), tr('track_opt_preview', host=host)],
                preselect=TRACKS.index(current),
            )
            if selected in (0, 1) and (selected == 0 or dialog.yesno(
                    tr('track_preview_confirm_title', host=host),
                    tr('track_preview_confirm_body', host=host))):
                selected_track(installer.preferences, TRACKS[selected])
            return
        if choice in (2, 6) and cinema:
            host.install_profile = cinema
        if choice == 6:
            stage = 'rollback'
            from .ce_recovery import show
            if show(installer, host, dialog):
                _restored(host, dialog)
            return
        if choice == 5:
            stage = 'storage'
            from .ce_storage import show
            show(installer, host, dialog)
            return
        if choice in (1, 4) and cinema:
            host.install_profile = cinema
            def guard():
                if (not cinema.is_current() or cinema.root('script.bobbi.start') != installer.preferences
                        or host.monitor.abortRequested() or host.skin() != menu_skin):
                    raise UpdateError('DEPENDENCY_PREPARATION_CANCELLED')
            guard()
            host.check_pre_handoff = guard
        if choice == 4:
            stage = 'online'
            online_outcome = {}
            if not install_online(installer, host, dialog, outcome=online_outcome):
                return
            entry_pending = bool(online_outcome.get('entry_pending'))
        elif choice == 1:
            stage = 'validate'
            selected = choose_package(dialog, payload, first, host=host)
            if not selected:
                return
            selected = xbmcvfs.translatePath(selected)
            if not confirm_local(dialog, host, installer.plan_space(selected)):
                return
            host.check_idle()
            stage = 'apply'
            _, entry_pending = _install_selected(installer, host, selected, 'offline')
            ensure_host_language(host, installer, dialog, payload=selected)
        if choice in (1, 4):
            restored = not cinema or _resume_cinema(installer, host, cinema, state['tx'])
            if diagnostic_root is not None:
                observe(diagnostic_root, 'update' if choice == 4 else 'install',
                        'handoff' if entry_pending or not restored else 'ok', started)
            message = 'installed_online_body' if choice == 4 else 'installed_offline_body'
            if cinema:
                if not cinema.is_current() or host.monitor.abortRequested() or host.xbmc.Player().isPlaying():
                    return
                message = 'restored_body'
            if not first or entry_pending:
                body = tr(message, host=host)
                if entry_pending:
                    body += tr('installed_entry_pending_suffix', host=host)
                dialog.ok(tr('installed_title', host=host), body)
            if cinema:
                return
            choice = 0
        elif choice == 2:
            stage = 'rollback'
            if dialog.yesno(
                    tr('rollback_confirm_title', host=host), tr('rollback_confirm_body', host=host),
                    *button_labels(host, 'restore')):
                installer.rollback()
                _restored(host, dialog)
            return
        elif choice == 3:
            if active:
                _switch_skin(host, state, menu_skin, sound_profile=sound_profile)
            else:
                # A pre-journal install has no verified cinema to switch to.
                host.check_idle()
                kodi.rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.skin', 'value': 'skin.estuary'})
            return
        if choice == 0:
            stage = 'settings'
            command = 'RunScript(script.bobbi.setup,first_run)' if first else 'RunScript(script.bobbi.setup)'
            xbmc.executebuiltin(command)
    except Exception as error:
        if str(error).startswith('DEPENDENCY_HANDOFF_OPENED:'):
            if hasattr(xbmc, 'log'):
                xbmc.log('[bobbi-install] ' + diagnosis(stage, error), getattr(xbmc, 'LOGINFO', 1))
            return
        report(stage, error)
    finally:
        close = getattr(host, 'close', None)
        if close:
            close()
