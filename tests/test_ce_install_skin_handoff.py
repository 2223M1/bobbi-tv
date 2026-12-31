"""Cross the stock skin-confirmation window before disturbing a live cinema."""
from types import SimpleNamespace as NS
from contextlib import nullcontext

import pytest
from bobbi_platform import ce_kodi_host as ui, runtime
from test_ce_general_installer import environment, signing, package
from test_online_updates import entry


@pytest.mark.parametrize('route', ['online', 'offline'])
@pytest.mark.parametrize('decision', ['keep', 'decline', 'unavailable', 'switched', 'playing'])
def test_manual_upgrade_returns_to_cinema_once_and_never_reopens_setup(
        entry, signing, monkeypatch, route, decision):
    from bobbi_platform import ce_install_ui as install, online_updates
    from test_online_updates import Response, offer_for
    import xbmcvfs

    env = entry.env
    env.installer.apply(package(env.root / 'previous.zip', signing, 1))
    bundle = package(env.root / 'candidate.zip', signing, 2, '2.0.0')
    raw = bundle.read_bytes()
    cinema, stock = 'skin.bobbi.cinema', 'skin.estuary'
    switches = []
    binding = NS(root=lambda _: env.work, is_current=lambda: not (
        decision == 'switched' and switches))
    monkeypatch.setattr(install, '_StartProfileBinding', lambda: binding)
    monkeypatch.setattr(online_updates, 'latest', lambda *a, **kw: offer_for(raw, 2))
    monkeypatch.setattr(online_updates, '_open', lambda _: Response(raw))
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda path: str(env.addons) if path.startswith('special:') else path)
    entry.dialog.browse = lambda *a, **k: str(bundle)
    entry.choice = 1
    env.host.skin = lambda: switches[-1] if switches else cinema
    env.host.xbmc = NS(Player=lambda: NS(isPlaying=lambda: bool(decision == 'playing' and switches)))
    env.host.prepare_install_skin = lambda: switches.append(stock)

    def restore(target):
        assert env.installer._read()['phase'] == 'complete'
        switches.append(target)
        if decision == 'unavailable':
            raise RuntimeError('host rejected the setting')
        return decision == 'keep'

    env.host.restore_skin_after_install = restore
    install.main(online=route == 'online')
    assert env.installer._read()['sequence'] == 2
    assert not entry.commands
    if decision in ('switched', 'playing'):
        assert switches == [stock] and not entry.dialogs
    else:
        assert switches == [stock, cinema]
        assert not entry.dialogs and len(entry.notices) == 1
        assert ('重新进入影院' in entry.notices[0][1]) == (decision != 'keep')


@pytest.mark.parametrize('outcome', ['keep', 'decline', 'never-loaded', 'missed-dialog', 'started-playing'])
def test_kodi_skin_handoff_waits_for_native_decision(monkeypatch, outcome):
    clock, setting, events = [0.], ['skin.bobbi.cinema'], []
    target = 'skin.estuary'
    def wait(dt):
        clock[0] = round(clock[0] + dt, 4)
        if outcome == 'decline' and clock[0] >= 1.4:
            setting[0] = 'skin.bobbi.cinema'
        return False
    def change(method, args):
        assert method == 'Settings.SetSettingValue' and args['value'] == target
        setting[0] = target
        events.append('request')
        return True
    host = ui.KodiHost.__new__(ui.KodiHost)
    host.unattended = False
    host.skin = lambda: setting[0]
    host.monitor = NS(waitForAbort=wait, abortRequested=lambda: False)
    host._queue_fence = lambda: nullcontext(lambda: clock[0] >= .7)
    host.xbmc = NS(getSkinDir=lambda: target if clock[0] >= .7 and outcome != 'never-loaded' else 'skin.bobbi.cinema',
        getCondVisibility=lambda _: 1 <= clock[0] < 1.4 and outcome != 'missed-dialog',
        executebuiltin=lambda cmd, *_: events.append(cmd),
        getInfoLabel=lambda _: 'Keep skin?', getLocalizedString=lambda n: 'Keep skin?' if n == 13123 else '',
        Player=lambda: NS(isPlaying=lambda: outcome == 'started-playing' and clock[0] > .8))
    monkeypatch.setattr(ui, 'time', NS(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ui.kodi, 'rpc', change)
    if outcome in ('keep', 'missed-dialog'):
        host.prepare_install_skin()
        assert 1 <= clock[0] < 2
    else:
        with pytest.raises(ui.UpdateError, match='PLAYBACK_ACTIVE|INSTALL_SKIN_NOT_CONFIRMED'):
            host.prepare_install_skin()
    assert events == ['request'] + (['SendClick(yesnodialog,11)'] if outcome in ('keep', 'decline') else [])


@pytest.mark.parametrize('operation', ['apply', 'rollback'])
def test_declined_native_confirmation_preserves_previous_receipt(environment, signing, operation):
    e = environment
    e.installer.apply(package(e.root/'one.zip', signing, 1))
    e.installer.apply(package(e.root/'two.zip', signing, 2, '2.0.0'))
    prior = e.installer.state.read_bytes()
    def declined():
        raise ui.UpdateError('INSTALL_SKIN_NOT_CONFIRMED')
    e.host.prepare_install_skin = declined
    e.calls.clear()
    with pytest.raises(ui.UpdateError, match='INSTALL_SKIN_NOT_CONFIRMED'):
        if operation == 'apply':
            e.installer.apply(package(e.root/'three.zip', signing, 3, '3.0.0'))
        else:
            e.installer.rollback()
    assert e.installer.state.read_bytes() == prior and 'quiesce' not in e.calls
    assert (e.user/'watching').read_text() == 'user-history'


@pytest.mark.parametrize('drained', [True, False])
def test_unknown_drain_response_is_reconciled_only_by_lease(tmp_path, monkeypatch, drained):
    from bobbi_platform.instance_lock import InstanceLock
    marker = tmp_path/'runtime.json'
    marker.write_text('{}')
    lease = InstanceLock(str(marker) + '.lock')
    lease.acquire()
    clock, sent, disabled = [0.], [], []
    def call(action, body, timeout):
        if action == 'status':
            return {'quiesce_protocol': 1}
        assert action == 'quiesce' and not sent
        sent.append(action)
        if drained:
            lease.close()
        raise OSError('lost response')
    host = ui.KodiHost.__new__(ui.KodiHost)
    host.skin = lambda: 'skin.estuary'
    host.check_idle = lambda: None
    host.xbmc = NS(Player=lambda: NS(isPlaying=lambda: False))
    host.monitor = NS(waitForAbort=lambda dt: clock.__setitem__(0, clock[0]+dt) or False)
    host.details = lambda name: {'enabled': name == 'plugin.video.bobbi' and not disabled}
    monkeypatch.setattr(ui, 'profile', lambda **k: marker)
    monkeypatch.setattr(ui, 'time', NS(monotonic=lambda: clock[0]))
    monkeypatch.setattr(runtime, 'call', call)
    monkeypatch.setattr(ui.kodi, 'rpc', lambda method, args: disabled.append(args['addonid']))
    try:
        if drained:
            host.quiesce()
            assert disabled == ['plugin.video.bobbi']
        else:
            with pytest.raises(ui.UpdateError, match='CINEMA_SERVICE_NOT_STOPPED'):
                host.quiesce()
            assert not disabled and marker.exists()
        assert sent == ['quiesce']
    finally:
        host.close()
        lease.close()


@pytest.mark.parametrize('attended', [True, False])
@pytest.mark.parametrize('scenario', ['delayed_dialog', 'rpc_false', 'foreign_dialog', 'reverted_timeout', 'already_active'])
def test_restore_skin_after_install_and_confirmer_contracts(monkeypatch, scenario, attended):
    clock = [0.0]
    setting = ['skin.bobbi.cinema' if scenario == 'already_active' else 'skin.estuary']
    clicks = []
    dialog_state = {'visible': False, 'heading': '', 'body': ''}

    def wait(dt):
        clock[0] = round(clock[0] + dt, 4)
        if scenario == 'delayed_dialog':
            # Kodi Omega getSkinDir() updates immediately, while ReloadSkin(confirm) opens #13123 asynchronously at 0.3s
            if 0.3 <= clock[0] < 0.7 and 'SendClick(yesnodialog,11)' not in clicks:
                dialog_state.update(visible=True, heading='Keep skin?', body='Would you like to keep this change?')
            if 'SendClick(yesnodialog,11)' in clicks:
                dialog_state.update(visible=False, heading='', body='')
        elif scenario == 'foreign_dialog':
            if .3 <= clock[0] < .4:
                dialog_state.update(visible=True, heading='Keep skin?', body='Would you like to keep this change?')
            elif .4 <= clock[0] < 1:
                dialog_state.update(visible=True, heading='Delete source?', body='Keep this change?')
            else:
                dialog_state.update(visible=False, heading='', body='')
        elif scenario == 'reverted_timeout':
            if 0.3 <= clock[0] < 2.0:
                dialog_state.update(visible=True, heading='Keep skin?', body='Would you like to keep this change?')
            elif clock[0] >= 2.0:
                dialog_state.update(visible=False, heading='', body='')
                setting[0] = 'skin.estuary'
        return False

    def exec_builtin(cmd, *_a):
        clicks.append(cmd)
        if scenario == 'delayed_dialog' and cmd == 'SendClick(yesnodialog,11)':
            dialog_state.update(visible=False, heading='', body='')

    def fake_rpc(method, args):
        if method == 'Settings.SetSettingValue':
            if scenario == 'rpc_false':
                return False
            setting[0] = args['value']
            return True
        raise AssertionError(method)

    host = ui.KodiHost.__new__(ui.KodiHost)
    host.unattended = not attended
    host.skin = lambda: setting[0]
    host.details = lambda name: {'enabled': True, 'version': '0.1.44'}
    host.monitor = NS(waitForAbort=wait, abortRequested=lambda: False)
    host._queue_fence = lambda: nullcontext(lambda: clock[0] >= .7)
    host.xbmc = NS(
        # Mirror Kodi Omega ModuleXbmc.cpp: getSkinDir() reads lookandfeel.skin setting directly!
        getSkinDir=lambda: setting[0],
        getCondVisibility=lambda c: dialog_state['visible'] if c == 'Window.IsVisible(yesnodialog)' else False,
        getInfoLabel=lambda c: dialog_state['heading'] if c == 'Control.GetLabel(1)' else (
            dialog_state['body'] if c == 'Control.GetLabel(2)' else ''
        ),
        getLocalizedString=lambda n: 'Keep skin?' if n == 13123 else '',
        executebuiltin=exec_builtin,
        Player=lambda: NS(isPlaying=lambda: False),
    )
    monkeypatch.setattr(ui, 'time', NS(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ui.kodi, 'rpc', fake_rpc)

    result = host.restore_skin_after_install('skin.bobbi.cinema')
    assert result is (scenario not in ('rpc_false', 'reverted_timeout'))
    assert clicks == (['SendClick(yesnodialog,11)'] if scenario in ('delayed_dialog', 'reverted_timeout') else [])
    if scenario == 'already_active':
        assert clock[0] == 0.0
    if scenario == 'delayed_dialog':
        assert .7 <= clock[0] < 2 and setting[0] == 'skin.bobbi.cinema'


@pytest.mark.parametrize('action', ['rollback', 'restore', 'cancel'])
def test_recovery_main_single_confirmation_and_cinema_return(entry, signing, monkeypatch, action):
    from bobbi_platform import ce_install_ui as install
    env, cinema, stock = entry.env, 'skin.bobbi.cinema', 'skin.estuary'
    env.host.skin = lambda: cinema
    env.installer.apply(package(env.root / 'previous.zip', signing, 1))
    env.installer.apply(package(env.root / 'candidate.zip', signing, 2, '2.0.0'))
    switches = []
    binding = NS(root=lambda _: env.work, is_current=lambda: True)
    monkeypatch.setattr(install, '_StartProfileBinding', lambda: binding)
    env.host.xbmc = NS(Player=lambda: NS(isPlaying=lambda: False))
    env.host.skin = lambda: switches[-1] if switches else cinema
    env.host.prepare_install_skin = lambda: switches.append(stock)
    env.host.restore_skin_after_install = lambda target: switches.append(target) or True
    restore_vector = env.host.restore

    def restore_skin_and_vector(skin, enabled):
        restore_vector(skin, enabled)
        switches.append(skin)

    env.host.restore = restore_skin_and_vector
    env.host.finish_skin_restore = lambda: True
    choices = iter([2] if action == 'rollback' else [6, 1])
    entry.dialog.select = lambda *a, **kw: next(choices)
    entry.dialog.yesno = lambda *a: entry.confirmations.append(a) or action != 'cancel'
    install.main()
    assert len(entry.confirmations) == 1 and not entry.dialogs and not entry.textviews
    assert bool(entry.notices) == (action != 'cancel')
    assert env.installer._read()['sequence'] == (2 if action == 'cancel' else 1)
    assert env.installer._read()['high_watermark'] == 2
    assert switches == ([] if action == 'cancel' else [stock, cinema])
