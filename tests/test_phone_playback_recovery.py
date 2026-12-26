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
        phone.expected = dict(phone.expected, epoch=2)
    for _ in range(2):
        with pytest.raises(phone.module.PhoneError) as error:
            invoke(phone, action, request)
        assert error.value.status == (403 if state == 'live' else 401)
    assert all(name == 'pan_status' for name, _ in phone.calls)
    if state == 'live':
        grant, _ = phone.manager.handle('/manage/api/session', phone.headers, b'{}')
        assert 'playback_operations' not in grant
        assert invoke(phone, 'catalog_items') == phone.result


def test_reload_keeps_the_same_browser_receipt_but_no_player_actions(phone):
    grant, _ = pair(phone)
    request_id = 'f' * 32
    phone.result = dict(status='found', items=[dict(status='applied', revision=2)])
    before = invoke(phone, 'catalog_receipt', dict(request_id=request_id))
    live, _ = phone.manager.handle('/manage/api/session', phone.headers, b'{}')
    assert live['csrf'] == grant['csrf'] and 'playback_operations' not in live
    assert invoke(phone, 'catalog_receipt', dict(request_id=request_id)) == before
    assert [body['request_id'] for name, body in phone.calls if name=='catalog_receipt'] == [request_id]*2
    assert not [name for name, _ in phone.calls if name in ('playback', 'catalog_apply')]
