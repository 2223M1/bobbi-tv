"""Signed program removal against actual ZIPs and files. Only Kodi host calls are simulated."""
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
from zipfile import ZipFile
from pathlib import Path
from types import SimpleNamespace as NS
import os
import sys

import pytest

from bobbi_platform import ce_glass_units as units
from bobbi_platform import ce_install_ui as ui, ce_removal as removal, catalog_compatibility as catalog
from bobbi_platform.ce_installer import ENTRY, MANAGED, blocked, installed_watermark, installed_sequence
from bobbi_platform.offline_updates import SignedBundle
from bobbi_platform.remote_presets import _marker
from bobbi_platform.updates import UpdateError
from test_ce_general_installer import environment, signing, package


@pytest.fixture
def installed(environment, signing, monkeypatch):
    import test_ce_general_installer as fixture
    original = fixture.archive
    def archive(name, version):
        raw = original(name, version)
        if name != catalog.CORE:
            return raw
        buffer = BytesIO()
        with ZipFile(BytesIO(raw)) as old, ZipFile(buffer, 'w') as new:
            for info in old.infolist():
                new.writestr(info, old.read(info))
            for item in (catalog.REGISTRY_PROGRAM, catalog.PROGRAM):
                new.writestr(name + '/' + item, (Path(__file__).parents[1] / 'addons' / name / item).read_bytes())
        return buffer.getvalue()
    monkeypatch.setattr(fixture, 'archive', archive)
    e = environment
    e.bundle = package(e.root / 'input.zip', signing, sequence=7)
    e.installer.apply(e.bundle)
    with SignedBundle(e.bundle, e.installer.trust, 'coreelec') as signed:
        from bobbi_platform.ce_entry import _signed_entry
        entry, tree = _signed_entry(signed)
        assert entry['id'] == ENTRY
        for parts, data in tree.items():
            dest = e.addons.joinpath(ENTRY, *parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    e.payload = e.addons / ENTRY / 'resources/complete.bobbi-update.zip'
    e.payload.parent.mkdir(exist_ok=True)
    e.payload.write_bytes(e.bundle.read_bytes())
    e.presets = e.root / 'userdata/keymaps/bobbi_remote.xml'
    e.presets.parent.mkdir()
    data = b'<keymap/>'
    e.presets.write_bytes(_marker(data) + b'\n' + data)
    e.host.check_idle = lambda: None
    e.host.check_dependants = lambda: None
    e.host.prepare_install_skin = lambda: e.calls.append('switch')
    e.host.remove_sound_theme = lambda current: None
    e.host.remove_subtitle_defaults = lambda current: None
    e.host.disable_programs = lambda: e.host.restore(None, [])
    e.host.close = lambda: e.calls.append('close')
    e.host.monitor = NS(abortRequested=lambda: False)
    e.host.xbmc = NS(executebuiltin=e.calls.append)
    e.host.restore_keymaps = ui.KodiHost.restore_keymaps.__get__(e.host)
    e.state = e.installer._read()
    e.remove = lambda: removal.remove(e.installer, e.state, lambda: True)
    e.calls.clear()
    return e


def unchanged(e):
    assert (e.user / 'watching').read_text() == 'user-history'
    assert (e.addons / 'plugin.user.other/keep').read_text() == 'other-addon'
    assert (e.addons / 'script.module.requests/origin').read_text() == 'original-kodi-repository'


def test_remove_every_owned_addon_retains_profile_and_allows_only_exact_reinstall(installed, signing):
    e = installed
    state = e.remove()
    assert not e.presets.exists() and e.calls.count('Action(ReloadKeymaps)') == 1
    assert not any((e.addons / n).exists() for n in MANAGED | {ENTRY})
    assert state == e.installer._read() and state['phase'] == 'removed'
    assert installed_watermark(state) == 7 and not installed_sequence(state) and blocked(e.work)
    assert not e.installer.recover() and not list(e.work.glob('removed-*'))
    unchanged(e)
    for seq in (6, 7):
        with pytest.raises(UpdateError, match='GENERATION_NOT_NEWER'):
            e.installer.apply(package(e.root / f'other-{seq}.zip', signing, sequence=seq, version='1.0.1'))
    e.installer.apply(e.bundle)
    assert not blocked(e.work) and installed_sequence(e.installer._read()) == 7
    assert all((e.addons / n / 'addon.xml').exists() for n in MANAGED)
    unchanged(e)


@pytest.mark.parametrize('which', ['program', 'extra', 'launcher', 'payload', 'directory', 'hard_link', 'symlink'])
def test_non_owned_content_is_preserved_before_any_service_or_skin_change(installed, which):
    e = installed
    folder = e.addons / 'plugin.video.bobbi'
    dest = folder / 'note'
    if which == 'hard_link':
        try:
            os.link(e.user / 'watching', dest)
        except OSError:
            pytest.skip('Volume has no hard links')
    elif which == 'symlink':
        try:
            dest.symlink_to(e.user / 'watching')
        except OSError:
            pytest.skip('Volume has no symbolic links')
    elif which == 'directory':
        dest.mkdir()
    else:
        dest = dict(launcher=e.addons / ENTRY / 'default.py', payload=e.payload,
                    program=folder / 'addon.xml').get(which, dest)
        dest.write_bytes(b'personal')
    with pytest.raises(UpdateError, match='CUSTOM_FILES|SPECIAL_FILE'):
        e.remove()
    assert dest.exists() and not e.calls and e.installer._read() == e.state
    unchanged(e)


@pytest.mark.parametrize('failure', ['switch', 'quiesce', 'first', 'last', 'refresh'])
def test_restore_uncommitted_removal_after_process_loss(installed, monkeypatch, failure):
    e = installed
    def crash(*args):
        raise SystemExit('power loss')
    count = []
    with monkeypatch.context() as m:
        if failure in ('first', 'last'):
            move = removal._move
            def interrupted(src, dst):
                move(src, dst)
                count.append(src.name)
                if len(count) == (1 if failure == 'first' else len(MANAGED)):
                    crash()
            m.setattr(removal, '_move', interrupted)
        else:
            m.setattr(e.host, 'prepare_install_skin' if failure == 'switch' else failure, crash)
        with pytest.raises(SystemExit):
            e.remove()
    assert blocked(e.work) == (failure != 'switch')
    assert (e.addons / ENTRY / 'addon.xml').is_file()
    e.installer.recover()
    assert e.installer._read() == e.state
    assert all((e.addons / n / 'addon.xml').is_file() for n in MANAGED)
    assert e.presets.is_file()
    assert not list(e.work.glob('removed-*'))
    unchanged(e)


def test_commit_cleanup_cannot_target_the_next_installers_directory(installed, monkeypatch):
    e = installed
    with monkeypatch.context() as m:
        m.setattr(removal, '_cleanup', lambda *_: sys.exit('power loss'))
        with pytest.raises(SystemExit):
            e.remove()
    assert e.installer._read()['phase'] == 'removed'
    e.payload.parent.mkdir(parents=True)
    e.payload.write_text('new installation')
    e.installer.recover()
    assert e.payload.read_text() == 'new installation'
    assert not list(e.work.glob('removed-*'))
    unchanged(e)


def test_foreign_preset_and_discarded_skin_are_handled_independently(installed):
    e = installed
    e.presets.write_text('edited user preset')
    (e.addons / 'skin.bobbi.cinema').rename(e.root / 'manually-removed')
    e.remove()
    assert e.presets.read_text() == 'edited user preset' and 'Action(ReloadKeymaps)' not in e.calls
    unchanged(e)


@pytest.mark.parametrize('other,allowed', [(True, False), (False, True)])
def test_another_kodi_addons_required_import_blocks_removal(monkeypatch, other, allowed):
    host = ui.KodiHost.__new__(ui.KodiHost)
    def rpc(method, args):
        assert method == 'Addons.GetAddons' and args['enabled'] == 'all' and args['installed']
        return {'addons': [dict(addonid='script.other', dependencies=[
            dict(addonid='plugin.video.bobbi', optional=not other)])]}
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    if allowed:
        host.check_dependants()
    else:
        with pytest.raises(UpdateError, match='REMOVAL_DEPENDANT'):
            host.check_dependants()


@pytest.mark.parametrize('kind', ['foreign', 'changed', 'owned'])
def test_only_verified_owned_startup_files_are_removed(installed, monkeypatch, kind):
    from bobbi_platform import ce_installer as ce
    e = installed
    s = e.root / 'storage'
    monkeypatch.setattr(e.installer, '_storage_root', lambda: s)
    calls = []
    e.host.systemctl_runner = lambda cmd: calls.append(cmd) or True
    # A real script is needed for both snapshot and drop-in verification.
    raw = Path(ce.__file__).with_name('ce_glass_boot.py').read_bytes()
    digest = sha256(raw).hexdigest()
    assert digest in units.OPT_IN
    drop = s / ce._GLASS_DROP_REL
    snapshot = s / ce._GLASS_OPTIN_DIR_REL / digest / 'ce_glass_boot.py'
    for path in (drop, snapshot):
        path.parent.mkdir(parents=True)
    drop.write_bytes(units.unit_bytes(digest, 'opt_in') if kind != 'foreign' else b'custom')
    snapshot.write_bytes(b'modified' if kind == 'changed' else raw)
    e.remove()
    assert drop.exists() == (kind == 'foreign')
    assert snapshot.exists() == (kind != 'owned')
    assert bool(calls) == (kind != 'foreign')
    unchanged(e)


@pytest.mark.parametrize('skin,stored,exists,result', [
    ('skin.estuary', 'skin.estuary', True, 'skin.bobbi.cinema'),
    ('skin.bobbi.cinema', 'skin.arctic.fuse.3', True, 'skin.arctic.fuse.3'),
    ('skin.bobbi.cinema', 'skin.legacy', False, 'skin.estuary'),
    ('skin.bobbi.cinema', 'skin.bobbi.cinema', True, 'skin.estuary'),
    ('skin.bobbi.cinema', 'untrusted', True, 'skin.estuary'),
    ('skin.other', '', True, None),
])
def test_switch_uses_native_settings_without_a_player_or_restart(monkeypatch, skin, stored, exists, result):
    host = NS(skin=lambda: skin, details=lambda _: dict(enabled=exists), monitor=NS(abortRequested=lambda: False),
              wait_for_skin=lambda target: True, restore_stock_font=lambda: None)
    changes = []
    def rpc(method, params):
        assert method == 'Settings.SetSettingValue' and params['setting'] == 'lookandfeel.skin'
        changes.append(params['value'])
        return True
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    ui._switch_skin(host, dict(return_skin=stored), skin if result else 'skin.estuary')
    assert changes == ([result] if result else [])


@pytest.mark.parametrize('inactive', ['cancel', 'switched', 'locked', 'secondary', 'playing'])
def test_direct_uninstall_is_an_attended_master_profile_operation(installed, monkeypatch, inactive):
    e = installed
    active = [True]
    host = e.host
    host.locale = lambda: 'zh_cn'
    host.xbmc.getCondVisibility = lambda expr: expr == 'System.HasLocks' and inactive == 'locked'
    calls = []
    def yesno(*args):
        assert args[2:] == ('取消', '卸载')
        assert '所有档案' in args[1] and '账号、资料库和观看记录会保留' in args[1]
        calls.append(args)
        if inactive == 'switched':
            active[0] = False
        return inactive != 'cancel'
    def check():
        if inactive == 'playing':
            raise ui.PlaybackActive('PLAYBACK_ACTIVE')
    host.check_idle = check
    dialog = NS(yesno=yesno, ok=lambda *args: calls.append(args))
    monkeypatch.setattr(ui, 'installation_root', lambda: e.work)
    monkeypatch.setattr(ui, '_StartProfileBinding', lambda: NS(
        is_current=lambda: active[0], root=lambda _: e.root if inactive == 'secondary' else e.work))
    if inactive == 'playing':
        with pytest.raises(ui.PlaybackActive):
            ui._remove_interactive(e.installer, host, dialog, e.state)
    else:
        ui._remove_interactive(e.installer, host, dialog, e.state)
    assert not e.calls and e.installer._read() == e.state and e.payload.exists()
    unchanged(e)


def test_real_skin_removal_does_not_uninstall_siblings_or_touch_a_custom_keymap(installed, monkeypatch):
    e = installed
    from bobbi_platform import paths, ce_installer
    monkeypatch.setattr(paths, 'installation_root', lambda: e.work)
    monkeypatch.setattr(ce_installer, 'Installer', lambda *a: e.installer)
    monkeypatch.setattr(ui, 'KodiHost', lambda: e.host)
    e.host.details = lambda _: None
    assert not removal.detached(e.addons)  # Switching to a different skin is not removal.
    assert e.presets.exists()
    (e.addons / 'skin.bobbi.cinema').rename(e.root / 'removed-by-kodi')
    e.host.details = lambda _: {'enabled': False}
    assert not removal.detached(e.addons)  # Wait until Kodi confirms the removal.
    e.host.details = lambda _: None
    assert removal.detached(e.addons)
    assert not e.presets.exists()
    assert all((e.addons / addon).is_dir() for addon in (MANAGED | {ENTRY}) - {'skin.bobbi.cinema'})
    e.presets.write_text('custom')
    assert removal.detached(e.addons) and e.presets.read_text() == 'custom'
    unchanged(e)


@pytest.mark.parametrize('action', ['full', 'native', 'changed', 'failed'])
def test_signed_removal_releases_only_confirmed_sounds_before_disabling_the_resource(installed, monkeypatch, action):
    from bobbi_platform import paths, ce_installer, sound_theme as sound
    e = installed
    userdata = e.root / 'userdata'
    monkeypatch.setitem(sys.modules, 'xbmcvfs', NS(
        translatePath=lambda s: str(userdata / 'addon_data' / s.rsplit('/', 1)[-1])))
    settings = {'lookandfeel.skin': sound.CINEMA, sound.THEME: sound.KODI, sound.MODE: 1, sound.GAIN: 43}
    writes = []
    def rpc(method, params):
        key = params['setting']
        if method == 'Settings.GetSettingValue':
            return {'value': settings[key]}
        assert method == 'Settings.SetSettingValue' and key == sound.THEME
        assert (e.addons / sound.BOBBI).is_dir() and sound.BOBBI in e.host.enabled()
        writes.append(params['value'])
        if action == 'failed' and params['value'] == sound.KODI:
            return False
        settings[key] = params['value']
        return True
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    e.host.xbmc.getSkinDir = e.host.skin = lambda: settings['lookandfeel.skin']
    e.host.xbmc.getCondVisibility = lambda _: False
    e.host.monitor.waitForAbort = lambda _: False
    e.host.xbmc.Player = lambda: NS(isPlaying=lambda: False)
    e.host.details = lambda key: {'enabled': True} if key != sound.CINEMA else None
    e.host.remove_sound_theme = ui.KodiHost.remove_sound_theme.__get__(e.host)
    theme = sound.SoundTheme(e.host)
    theme.choose(theme.preview(), True)
    assert writes == [sound.BOBBI]
    def leave():
        settings['lookandfeel.skin'] = 'skin.estuary'
    e.host.prepare_install_skin = leave
    if action == 'native':
        monkeypatch.setattr(paths, 'installation_root', lambda: e.work)
        monkeypatch.setattr(ce_installer, 'Installer', lambda *a: e.installer)
        monkeypatch.setattr(ui, 'KodiHost', lambda: e.host)
        leave()
        (e.addons / sound.CINEMA).rename(e.root / 'removed-by-kodi')
        assert removal.detached(e.addons)
        assert (e.addons / sound.BOBBI).is_dir()
    elif action == 'failed':
        assert e.remove()['phase'] == 'removed' and not (e.addons / sound.BOBBI).exists()
        unchanged(e)
        assert theme.file.path.exists() and writes == [sound.BOBBI, sound.KODI]
        return
    else:
        if action == 'changed':
            settings[sound.THEME] = 'resource.uisounds.custom'
        assert e.remove()['phase'] == 'removed'
    assert not theme.file.path.exists() and settings[sound.GAIN] == 43 and settings[sound.MODE] == 1
    assert writes == ([sound.BOBBI] if action == 'changed' else [sound.BOBBI, sound.KODI])
    assert settings[sound.THEME] == ('resource.uisounds.custom' if action == 'changed' else sound.KODI)
    unchanged(e)


@pytest.mark.parametrize('mode', ['native', 'full', 'failed'])
def test_confirmed_subtitle_default_is_restored_before_signed_or_native_removal(installed, monkeypatch, mode):
    from bobbi_platform import ce_installer, paths, subtitle_defaults as defaults
    e = installed
    monkeypatch.setitem(sys.modules, 'xbmcvfs', NS(translatePath=lambda path:
        str(e.root / 'userdata/addon_data' / path.rsplit('/', 1)[-1])))
    monkeypatch.setattr(defaults, 'installation_root', lambda: e.work)
    settings = {'lookandfeel.skin': defaults.CINEMA, 'subtitles.movie': '', 'subtitles.tv': 'service.custom'}
    writes = []
    def rpc(method, params):
        key = params['setting']
        if method == 'Settings.GetSettingValue':
            return {'value': settings[key]}
        assert method == 'Settings.SetSettingValue' and key in defaults.SETTINGS
        assert (e.addons / defaults.SERVICE).is_dir() and defaults.SERVICE in e.host.enabled()
        writes.append((key, params['value']))
        if mode == 'failed' and params['value'] == 'service.custom':
            return False
        settings[key] = params['value']
        return True
    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    e.host.xbmc.getSkinDir = e.host.skin = lambda: settings['lookandfeel.skin']
    e.host.xbmc.getCondVisibility = lambda _: False
    e.host.xbmc.Player = lambda: NS(isPlaying=lambda: False)
    e.host.details = lambda key: {'enabled': True} if key != defaults.CINEMA else None
    e.host.remove_subtitle_defaults = ui.KodiHost.remove_subtitle_defaults.__get__(e.host)
    owner = defaults.SubtitleDefaults(e.host)
    owner.choose(NS(yesno=lambda *_: True), lambda _, zh, en: zh)
    assert writes == [(key, defaults.SERVICE) for key in defaults.SETTINGS]
    settings['subtitles.movie'] = 'service.user'
    settings['lookandfeel.skin'] = 'skin.estuary'
    if mode == 'failed':
        assert e.remove()['phase'] == 'removed' and not (e.addons / defaults.SERVICE).exists()
        assert owner.file.path.exists()
        unchanged(e)
        return
    if mode == 'native':
        monkeypatch.setattr(paths, 'installation_root', lambda: e.work)
        monkeypatch.setattr(ce_installer, 'Installer', lambda *a: e.installer)
        monkeypatch.setattr(ui, 'KodiHost', lambda: e.host)
        (e.addons / defaults.CINEMA).rename(e.root / 'removed-by-kodi')
        assert removal.detached(e.addons)
    else:
        assert e.remove()['phase'] == 'removed'
    assert writes[2:] == [('subtitles.tv', 'service.custom')] and not owner.file.path.exists()
    assert settings['subtitles.movie'] == 'service.user'
    unchanged(e)


@pytest.mark.parametrize('unknown', [True, False])
def test_partial_program_cleanup_requires_signed_subset_and_preserves_foreign_data(installed, monkeypatch, unknown):
    e = installed
    def interrupted(folder):
        (folder / 'addon.xml').unlink()
        if unknown:
            (folder / 'user-note').write_text('personal')
        raise SystemExit('power lost')
    with monkeypatch.context() as m:
        m.setattr(removal.shutil, 'rmtree', interrupted)
        with pytest.raises(SystemExit):
            e.remove()
    state = e.installer._read()
    assert state['phase'] == 'removed'
    retired = removal._retired(e.installer, state)
    if unknown:
        assert not e.installer.recover()
        assert e.installer._read()['phase'] == 'removed'
        assert next(retired.glob('*/user-note')).read_text() == 'personal'
    else:
        e.installer.recover()
        assert not retired.exists()
    unchanged(e)


def test_switch_after_drain_keeps_all_files_and_restores_the_previous_vector(installed):
    e = installed
    active = [True]
    e.host.quiesce = lambda: active.__setitem__(0, False)
    with pytest.raises(UpdateError, match='CANCELLED'):
        removal.remove(e.installer, e.state, lambda: active[0])
    assert all((e.addons / n).is_dir() for n in MANAGED)
    e.installer.recover()
    assert e.installer._read() == e.state
    unchanged(e)


def retained_registry(e):
    userdata = e.root / 'userdata'
    root = userdata / 'profiles/independent'
    root.mkdir(parents=True)
    (userdata / 'profiles.xml').write_text('<profiles><profile><directory/></profile>'
        '<profile><directory>profiles/independent/</directory></profile></profiles>')
    path = root / 'addon_data' / catalog.REGISTRY
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=1')
        db.execute('CREATE TABLE sources(record TEXT NOT NULL)')
        db.execute('INSERT INTO sources VALUES (?)', (json.dumps(dict(kind='media_server',
                   metadata=dict(provider='plex', schema=2))),))
    assert catalog.registry_requirements(userdata) == {'multi_server_v2'}
    return path


@pytest.mark.parametrize('fault', ['none', 'before-swap', 'after-first', 'verification'])
def test_reinstall_with_retained_multi_server_profile_and_an_empty_program_vector(installed, fault, monkeypatch):
    e = installed
    path = retained_registry(e)
    kept = path.read_bytes()
    e.remove()
    assert not (e.addons / catalog.CORE).exists()
    if fault != 'none':
        with monkeypatch.context() as m:
            def fail(*_):
                raise SystemExit('interrupted reinstall')
            # A process exit does not run the in-process rollback handler.
            m.setattr(e.installer, '_restore', fail)
            if fault == 'before-swap':
                m.setattr(e.host, 'quiesce', fail)
            elif fault == 'after-first':
                move = os.replace
                def crash(a, b):
                    move(a, b)
                    if Path(b).parent == e.addons:
                        fail()
                m.setattr(os, 'replace', crash)
            else:
                m.setattr(e.host, 'verify', fail)
            with pytest.raises(SystemExit, match='interrupted reinstall'):
                e.installer.apply(e.bundle)
        assert blocked(e.work)
        assert e.installer.recover()
        assert e.installer._read()['phase'] == 'removed'
        assert installed_watermark(e.installer._read()) == 7
        assert not any((e.addons / n).exists() for n in MANAGED)
    e.installer.apply(e.bundle)
    assert e.installer._read()['phase'] == 'complete' and not blocked(e.work)
    assert path.read_bytes() == kept
    unchanged(e)


def test_one_locked_retired_folder_does_not_prevent_uninstall_or_retry(installed, monkeypatch):
    e = installed
    original = removal.shutil.rmtree

    def locked(folder):
        if folder.name == 'plugin.video.bobbi':
            raise PermissionError()
        original(folder)

    with monkeypatch.context() as m:
        m.setattr(removal.shutil, 'rmtree', locked)
        state = e.remove()
        assert state['phase'] == 'removed'
        retired = removal._retired(e.installer, state)
        assert [p.name for p in retired.iterdir()] == ['plugin.video.bobbi']
    assert not e.installer.recover() and not retired.exists()
    unchanged(e)
