"""Coalesced account revocation always precedes the next playback action."""
import pytest
from bobbi_platform.host import Host, _Call


def test_account_change_signal_coalesces_and_precedes_owner_calls(tmp_path):
    h = Host(tmp_path)
    order = []
    h.bind_owner(lambda value: order.append('call'), lambda: order.append('revoke'))
    for _ in range(100):
        h._account_changed({}, {})
    h.calls.put(_Call({'operation': 'snapshot'}))
    h.tick()
    assert order == ['revoke', 'call'] and not h.account_changes.is_set()


def test_failed_revocation_is_retried_not_lost(tmp_path):
    h = Host(tmp_path)
    calls = []
    def revoke():
        calls.append('revoke')
        if len(calls) == 1:
            raise OSError('temporary storage failure')
    h.bind_owner(lambda value: None, revoke)
    h._account_changed({}, {})
    h.tick()
    assert not h.owner_work_pending()
    h.tick()
    assert calls == ['revoke', 'revoke'] and not h.account_changes.is_set()


@pytest.mark.parametrize('response', ['pending', 'error'])
def test_repeated_revocation_is_deferred_but_new_owner_calls_still_wake(tmp_path, response):
    h = Host(tmp_path)
    events = []
    def revoke():
        events.append(1)
        if response == 'error':
            raise OSError('temporarily unavailable')
        return 'pending'
    h.bind_owner(lambda value: None, revoke)
    h._account_changed({}, {})
    assert h.owner_work_pending()
    for _ in range(3):
        h.tick()
        assert not h.owner_work_pending()
    assert len(events) == 3
    h.calls.put(_Call({'operation': 'snapshot'}))
    assert h.owner_work_pending()
