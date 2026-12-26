"""Stock session revocation against a real profile and synthetic drive sign-ins."""
from types import SimpleNamespace

import pytest

from bobbi_platform.host import Host
from bobbi_platform.standard_session import StandardSession


def credential(provider):
    return dict(provider=provider, subject='123', access_token='fixture-access',
                refresh_token='fixture-refresh', device_id='fixture-device', expires_at=9999999999)


@pytest.fixture
def personal(tmp_path):
    host = Host(tmp_path)
    host.start()
    host.dispatch('pan_status', {})
    accounts = host.pans.accounts
    account = accounts.install(credential('xunlei'), accounts.snapshot('xunlei'))
    events = []
    session = StandardSession(host.playback_accounts, observer=events.append)
    request = 'a' * 32
    data = dict(request_id=request, _account=account, url='http://127.0.0.1:12345/fixture.mkv',
                _pan_file=True, selection_policy='exact', file_evidence='USER_CONFIRMED_FILE')
    try:
        session.select(request, account)
        yield SimpleNamespace(host=host, accounts=accounts, account=account, session=session,
                              request=request, data=data, events=events)
    finally:
        session.close()
        host.close()


def test_other_drive_logout_preserves_playback_but_own_logout_revokes_observation(personal):
    p = personal
    assert p.session.register(p.request, p.data)['accepted']
    assert p.session.observe(p.request, p.data['url'], 1, 100)
    other = p.accounts.install(credential('guangya'), p.accounts.snapshot('guangya'))
    p.accounts.logout(other)
    assert p.session.current_request(p.request)
    assert p.session.observe(p.request, p.data['url'], 2, 100)
    p.accounts.logout(p.account)
    assert not p.session.current_request(p.request)
    assert not p.session.observe(p.request, p.data['url'], 3, 100)


@pytest.mark.parametrize('registered', [False, True])
def test_sign_out_and_same_user_reauthentication_reject_late_file_and_first_frame(personal, registered):
    p = personal
    if registered:
        assert p.session.register(p.request, p.data)['accepted']
    fresh = p.accounts.install(credential('xunlei'), p.accounts.logout(p.account))
    assert fresh['account_id'] == p.account['account_id'] and fresh['epoch'] != p.account['epoch']
    assert not p.session.current_request(p.request)
    assert not p.session.register(p.request, p.data)['accepted']
    assert not p.session.observe(p.request, p.data['url'], 1, 100)
    assert not p.events


def test_late_drive_logout_and_cancel_leave_the_newer_selection_current(personal):
    p = personal
    assert p.session.register(p.request, p.data)['accepted']
    assert p.session.observe(p.request, p.data['url'], 1, 100)
    assert p.session.observe_other('b' * 32, 'http://127.0.0.1:12345/other.mkv')
    newer = 'c' * 32
    p.session.select(newer, p.host.dispatch('account_status', {}))
    p.accounts.logout(p.account)
    p.session.dispatch(dict(operation='cancel', request_id=p.request))
    assert p.session.current_request(newer)
    assert not p.session.observe(p.request, p.data['url'], 8, 100)
