"""Real profile binding and stock Kodi control transport, including A/B/A."""
from copy import deepcopy
import json

import pytest

from bobbi_platform import paths, runtime


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert 0 <= seconds <= .05
        self.now += seconds


def capture(binding):
    from bobbi_platform.playback_client import capture as platform_capture
    return platform_capture(binding=binding)


def test_platform_bound_callback_keeps_timeout_and_checks_profile_before_and_after(tmp_path, monkeypatch):
    events = []
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    original = binding.require_current
    def current():
        events.append('profile')
        original()
    monkeypatch.setattr(binding, 'require_current', current)
    def bind(path):
        def host(action, body, timeout):
            assert 0 < timeout <= .125
            events.append('wire')
            return {'ok': True}
        return host
    monkeypatch.setattr(runtime, 'bind_call', bind)
    client = capture(binding)
    events.clear()
    assert client.host_call('standard_playback', {'operation': 'snapshot'}, timeout=.125) == {'ok': True}
    assert events == ['profile', 'wire', 'profile']


@pytest.mark.parametrize('timeout', [0, -1, True, None, float('nan'), float('inf')])
def test_platform_bound_callback_rejects_invalid_timeout_before_io(tmp_path, monkeypatch, timeout):
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    calls = []
    monkeypatch.setattr(runtime, 'bind_call', lambda _: lambda *args, **kwargs: calls.append(args))
    client = capture(binding)
    with pytest.raises(ValueError):
        client.host_call('standard_playback', {'operation': 'snapshot'}, timeout=timeout)
    assert calls == []


def test_failed_capture_cannot_adopt_a_host_that_appears_later(tmp_path, monkeypatch):
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    attempts = []
    def offline(path):
        attempts.append(path)
        raise OSError('not ready')
    monkeypatch.setattr(runtime, 'bind_call', offline)
    client = capture(binding)
    monkeypatch.setattr(runtime, 'bind_call', lambda path: pytest.fail('Old client captured a replacement'))
    for _ in range(2):
        with pytest.raises(OSError):
            client.host_call('standard_playback', {'operation': 'snapshot'})
    assert attempts == [binding.root() / 'runtime.json']
    assert client.binding is None


def test_capture_timeout_budget_is_spent_before_wire_and_not_restarted(tmp_path, monkeypatch):
    from bobbi_platform import playback_client
    clock = Clock()
    monkeypatch.setattr(playback_client, 'time', clock)
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    calls = []
    monkeypatch.setattr(runtime, 'bind_call', lambda _: lambda *args, **kwargs: calls.append(args))
    client = capture(binding)
    original = binding.require_current
    def slow_check():
        original()
        clock.now += .4
    monkeypatch.setattr(binding, 'require_current', slow_check)
    with pytest.raises(TimeoutError):
        client.host_call('standard_playback', {'operation': 'snapshot'}, timeout=.3)
    assert calls == []


def test_transient_read_error_retries_original_binding_without_recapture(tmp_path, monkeypatch):
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    binds, calls = [], []
    def bind(path):
        binds.append(path)
        def host(action, body, timeout):
            calls.append((action, deepcopy(body)))
            if len(calls) == 1:
                raise OSError('temporary observation timeout')
            return {'same_host': True}
        return host
    monkeypatch.setattr(runtime, 'bind_call', bind)
    client = capture(binding)
    with pytest.raises(OSError):
        client.host_call('standard_playback', {'operation': 'snapshot'})
    assert client.host_call('standard_playback', {'operation': 'snapshot'}) == {'same_host': True}
    assert len(binds) == 1
    assert calls == [('standard_playback', {'operation': 'snapshot'})] * 2


def test_real_runtime_profile_a_b_a_never_retargets_or_revives_old_client(tmp_path, monkeypatch):
    current, first_calls, second_calls = ['A'], [], []
    binding = paths.ProfileBinding(lambda addon: tmp_path / current[0] / addon)
    first = runtime.Runtime(lambda action, body: first_calls.append(action) or {'host': 'A'},
                            tmp_path / 'A/script.module.bobbi.platform/runtime.json')
    second = runtime.Runtime(lambda action, body: second_calls.append(action) or {'host': 'B'},
                             tmp_path / 'B/script.module.bobbi.platform/runtime.json')
    first.start()
    second.start()
    try:
        client = capture(binding)
        monkeypatch.setattr(runtime, 'profile', lambda **kwargs: second.path)
        assert client.host_call('standard_playback', {'operation': 'snapshot'}) == {'host': 'A'}
        current[0] = 'B'
        with pytest.raises((OSError, ValueError, RuntimeError)):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        current[0] = 'A'
        with pytest.raises((OSError, ValueError, RuntimeError)):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        assert first_calls == ['standard_playback'] and second_calls == []
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize('change', ['token', 'remove', 'invalid'])
def test_real_runtime_registration_change_permanently_revokes_client(tmp_path, change):
    binding = paths.ProfileBinding(lambda addon: tmp_path / addon)
    calls = []
    server = runtime.Runtime(lambda action, body: calls.append(action) or {}, binding.root() / 'runtime.json')
    server.start()
    try:
        client = capture(binding)
        original = server.path.read_bytes()
        if change == 'remove':
            server.path.unlink()
        else:
            server.path.write_text(json.dumps({'port': server.server.server_port, 'token': 'f' * 64})
                                   if change == 'token' else '{}', encoding='utf-8')
        with pytest.raises(OSError):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        server.path.write_bytes(original)
        with pytest.raises(OSError):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        assert calls == []
    finally:
        server.close()


@pytest.mark.parametrize('change', ['profile', 'token'])
def test_inflight_binding_change_discards_reply_and_cannot_revive(tmp_path, change):
    current, calls = ['A'], []
    binding = paths.ProfileBinding(lambda addon: tmp_path / current[0] / addon)
    def dispatch(action, body):
        calls.append(action)
        if change == 'profile':
            current[0] = 'B'
        else:
            server.path.write_text(json.dumps({'port': server.server.server_port, 'token': 'e' * 64}),
                                   encoding='utf-8')
        return {'must_not_escape': True}
    server = runtime.Runtime(dispatch, binding.root() / 'runtime.json')
    server.start()
    try:
        original = server.path.read_bytes()
        client = capture(binding)
        with pytest.raises((OSError, ValueError, RuntimeError)):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        current[0] = 'A'
        server.path.write_bytes(original)
        with pytest.raises((OSError, ValueError, RuntimeError)):
            client.host_call('standard_playback', {'operation': 'snapshot'})
        assert calls == ['standard_playback']
    finally:
        server.close()
