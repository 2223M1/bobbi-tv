"""Reload recovery retains correlation, never a second playback authority."""
import pytest

from test_ce2097_phone_management import phone, pair, invoke


@pytest.mark.parametrize('action', ['playback_command', 'playback_receipt', 'playback_forget'])
@pytest.mark.parametrize('state', ['live', 'expired', 'revoked', 'changed'])
def test_reload_or_replayed_user_stop_never_reaches_the_owner(phone, action, state):
    pair(phone)
    request = dict(action='user_stop', expected={'request_id': 'a' * 32}, command_id='b' * 32, params={})
    if state == 'expired':
        phone.now += 901
    if state == 'revoked':
        phone.manager.revoke()
    if state == 'changed':
        phone.current = phone.current.parent / 'B'
    for _ in range(2):
        with pytest.raises(phone.module.PhoneError) as error:
            invoke(phone, action, request)
        assert error.value.status == (403 if state == 'live' else 401)
    assert not phone.calls
    if state == 'live':
        grant, _ = phone.manager.handle('/manage/api/session', phone.headers, b'{}')
        assert 'playback_operations' not in grant
        assert invoke(phone)['state'] == 'idle'


def test_reload_keeps_the_same_transfer_grant_but_no_player_or_catalogue_access(phone):
    grant, _ = pair(phone)
    live, _ = phone.manager.handle('/manage/api/session', phone.headers, b'{}')
    assert live['csrf'] == grant['csrf'] and 'playback_operations' not in live
    for action in ('catalog_receipt', 'catalog_apply', 'playback_command'):
        with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
            invoke(phone, action, dict(request_id='f'*32))
    assert not phone.calls
