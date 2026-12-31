"""Remote back stays in the provider and never reuses a stale account scope."""
from types import SimpleNamespace
import sys

import pytest

from bobbi_platform import cloud_ui, i18n, pan_ui
from bobbi_platform.pan_accounts import NAMES, empty_scope


class Remote:
    def __init__(self, keys):
        self.keys = iter(keys)
        self.views = []

    def select(self, heading, items, autoclose=0, preselect=-1):
        self.views.append((heading, items, preselect))
        return next(self.keys)


def row(provider, epoch=0):
    account = empty_scope(provider)
    if epoch:
        account.update(authenticated=True, epoch=epoch, account_id=provider + ':' + str(epoch) * 64)
    return dict(provider=provider, capabilities=['qr_login', 'list_files'], account=account)


@pytest.fixture(autouse=True)
def kodi(monkeypatch):
    monitor = SimpleNamespace(abortRequested=lambda: False)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: monitor))
    monkeypatch.setattr(pan_ui.cd2_mounts, 'discover', lambda: [])
    monkeypatch.setattr(pan_ui, 'is_english', lambda: True)


@pytest.mark.parametrize('provider', tuple(NAMES))
def test_cancel_scan_then_back_each_from_its_own_layer(monkeypatch, provider):
    rows = [row(key) for key in NAMES]
    monkeypatch.setattr(pan_ui, '_status', lambda: rows)
    scans = []
    monkeypatch.setattr(pan_ui, 'login', lambda current, dialog: scans.append(current['provider']))
    monkeypatch.setattr(cloud_ui, 'login', lambda *, qr_only=False: scans.append('115' if qr_only else 'manager'))
    index = list(NAMES).index(provider)
    remote = Remote([index, 0, -1, -1])
    pan_ui.manage(remote)
    assert scans == [provider]
    assert [head for head, _, _ in remote.views] == [
        remote.views[0][0], pan_ui.provider_display_name(provider),
        pan_ui.provider_display_name(provider), remote.views[0][0],
    ]
    assert [focus for _, _, focus in remote.views] == [-1, -1, 0, index]


def test_account_switch_rebuilds_actions_from_the_new_owner(monkeypatch):
    snapshot = row('quark')
    monkeypatch.setattr(pan_ui, '_status', lambda: [snapshot])
    browsed = []
    def login(current, dialog):
        nonlocal snapshot
        assert not current['account']['authenticated']
        snapshot = row('quark', 2)
    monkeypatch.setattr(pan_ui, 'login', login)
    monkeypatch.setattr(pan_ui, 'browse', lambda current, dialog: browsed.append(current['account']) or True)
    remote = Remote([0, 0, 1])
    assert pan_ui.manage(remote) is True
    assert len(remote.views[1][1]) == 1
    assert remote.views[2][1][1] == 'Browse My Files'
    assert browsed == [snapshot['account']]


def test_successful_logout_does_not_focus_a_removed_action(monkeypatch):
    snapshot = row('quark', 1)
    monkeypatch.setattr(pan_ui, '_status', lambda: [snapshot])
    def logout(action, body):
        nonlocal snapshot
        assert action == 'pan_logout' and body == {'expected': snapshot['account']}
        snapshot = row('quark')
    monkeypatch.setattr(pan_ui, 'call', logout)
    remote = Remote([0, 2, -1, -1])
    remote.yesno = lambda *args: True
    pan_ui.manage(remote)
    assert remote.views[2][1:] == (['QR Sign-In / Switch Account'], -1)


@pytest.mark.parametrize('qr_only', [True, False])
def test_115_only_prompts_for_signout_in_manager(monkeypatch, tmp_path, qr_only):
    remote = Remote([-1])
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: remote))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=str))
    monkeypatch.setattr(cloud_ui, 'private_path', lambda *args: tmp_path / 'synthetic.json')
    account = row('115', 1)['account']
    def status(action, body):
        assert action == 'account_status'
        return {k: v for k, v in account.items() if k != 'provider'}
    monkeypatch.setattr(cloud_ui, 'call', status)
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    from contextlib import nullcontext
    windows = []
    monkeypatch.setattr(cloud_ui, 'login_dialog',
                        lambda *a, **kw: windows.append(kw['title']) or nullcontext((None, None, None)))
    monkeypatch.setattr(cloud_ui, 'scan_115', lambda *a: False)
    result = cloud_ui.login(qr_only=True) if qr_only else cloud_ui.login()
    assert result is False
    if qr_only:
        assert not remote.views and windows == ['115']
        return
    assert not windows
    heading, labels, _ = remote.views[0]
    opts = [option for option in labels if option == 'Sign Out']
    assert heading == ('Choose 115 sign-in client' if qr_only else '115 Share Playback')
    assert opts == ([] if qr_only else ['Sign Out'])
