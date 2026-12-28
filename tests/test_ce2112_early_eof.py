"""Require the observed clock and a matching Kodi event before natural completion."""
from types import SimpleNamespace
import pytest

from bobbi_platform.standard_session import StandardSession


@pytest.mark.parametrize('position,duration,age,natural', [
    (22.1, 1444.945, .5, False), (47, 1444.945, .5, False),
    (1443, 1444.945, .5, True), (1444.945, 1444.945, 2.9, True),
    (1444, 1444.945, 6, False), (0, 0, .5, False),
    (None, 1444.945, .5, False), (float('nan'), 1444.945, .5, False),
    (1444, float('inf'), .5, False), (True, 1, .5, False),
    (0, 2, .5, False), (.2, 2, .5, False), (1.95, 2, .5, True),
])
def test_actual_terminal_consumer_rejects_early_or_unproved_eof(position, duration, age, natural):
    now = [100.]
    accounts = SimpleNamespace(require_current=lambda *args, **kw: None, is_current=lambda value: True)
    session = StandardSession(accounts, clock=lambda: now[0])
    request, url = 'a'*32, 'http://127.0.0.1/sample.mkv'
    try:
        session.select(request, {})
        session.register(request, dict(request_id=request, _account={}, url=url))
        assert session.observe(request, url, position, duration)
        now[0] += age
        assert session.terminal(request, 'ENDED') is natural
        assert session.current['cancel'].is_set() is (not natural)
    finally:
        session.close()


def test_near_end_position_alone_cannot_grant_eof():
    from bobbi_core.playback_completion import observed_end
    assert observed_end(99,100,100,101)
    assert not observed_end(99,100,None,101)
    assert not observed_end(99,100,102,101)
