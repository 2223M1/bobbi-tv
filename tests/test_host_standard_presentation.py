"""Stock OSD capability is explicit, never inferred from a failed native read."""

import pytest

from bobbi_platform.host import Host


PRESENTATION = dict(operation='playback_presentation', include_owner=True)
STANDARD = dict(available=False, mode='standard', transport='standard', reason='NATIVE_KODI_INTERACTION')


@pytest.mark.parametrize('action', ['playback', 'standard_playback'])
def test_configured_standard_reply_is_read_only_and_never_mints_expected(tmp_path, action):
    host = Host(tmp_path)
    host.accounts = object()
    host.bind_owner(lambda body: pytest.fail('Capability must not invoke the playback owner'))
    result = host.dispatch(action, dict(PRESENTATION))
    assert result == STANDARD and 'expected' not in result
    assert host.calls.empty()


def test_unconfigured_host_cannot_claim_standard_capability(tmp_path):
    host = Host(tmp_path)
    host.accounts = object()
    with pytest.raises(ValueError, match='^NATIVE_OWNER_UNAVAILABLE$'):
        host.dispatch('playback', dict(PRESENTATION))
    assert host.owner is None and host.calls.empty()


@pytest.mark.parametrize('body', [
    dict(operation='playback_presentation'),
    dict(operation='playback_presentation', include_owner=False),
    dict(operation='playback_presentation', include_owner='true'),
    dict(operation='playback_presentation', include_owner=1),
    dict(PRESENTATION, account_scope={'account_id': 'other'}),
    dict(operation='playback_command', include_owner=True),
])
def test_only_exact_owner_capability_query_gets_standard_reply(tmp_path, body):
    host = Host(tmp_path)
    host.accounts = object()
    host.bind_owner(lambda body: None)
    seen = []
    host._owner_request = lambda request: seen.append(request) or {'from_owner': True}
    assert host.dispatch('playback', body) == {'from_owner': True}
    assert seen == [body]


def test_standard_capability_still_obeys_profile_fence(tmp_path):
    current = [True]
    host = Host(tmp_path, profile_current=lambda: current[0])
    host.accounts = object()
    host.bind_owner(lambda body: None)
    assert host.dispatch('playback', dict(PRESENTATION)) == STANDARD
    current[0] = False
    with pytest.raises(OSError, match='^PROFILE_CHANGED$'):
        host.dispatch('playback', dict(PRESENTATION))
    current[0] = True
    with pytest.raises(OSError, match='^PROFILE_CHANGED$'):
        host.dispatch('playback', dict(PRESENTATION))
