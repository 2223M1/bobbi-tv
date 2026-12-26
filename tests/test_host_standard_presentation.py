"""A stock Kodi owner must not mint signatures for retired playback commands."""
import pytest
from bobbi_platform.host import Host


@pytest.mark.parametrize('action', ['playback', 'standard_playback'])
@pytest.mark.parametrize('op', ['playback_presentation', 'playback_command', 'transport_capture'])
def test_unknown_controls_fail_without_grant_or_fallback(tmp_path, action, op):
    from bobbi_platform.standard_session import StandardSession
    host = Host(tmp_path)
    host.accounts = object()
    session = StandardSession(host.accounts)
    host.bind_owner(session.dispatch)
    host._owner_request = session.dispatch
    try:
        with pytest.raises(ValueError):
            host.dispatch(action, dict(operation=op, include_owner=True))
        assert session.current is None
        host.profile_current = lambda: False
        with pytest.raises(OSError, match='PROFILE_CHANGED'):
            host.dispatch(action, {'operation':'snapshot'})
        host.profile_current = lambda: True
        with pytest.raises(OSError, match='PROFILE_CHANGED'):
            host.dispatch(action, {'operation':'snapshot'})
    finally:
        host.close()
