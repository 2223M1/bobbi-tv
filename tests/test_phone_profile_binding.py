"""An old browser grant must never follow Kodi to a new profile/Host."""
from pathlib import Path

import pytest

from bobbi_platform.paths import ProfileBinding
from test_ce2097_phone_management import phone, pair, invoke


@pytest.mark.parametrize('during_reply', [False, True])
def test_profile_switch_revokes_even_with_same_cloud_account(phone, tmp_path, during_reply):
    current = [tmp_path / 'A']
    binding = ProfileBinding(lambda addon: current[0] / addon)
    phone.manager.profile_binding = binding
    pair(phone)
    original = phone.manager._handle_source_import
    calls = []
    def reply(action, args):
        response = original(action, args)
        current[0] = tmp_path / 'B'
        calls.append(action)
        return response
    phone.manager._handle_source_import = reply
    if not during_reply:
        current[0] = tmp_path / 'B'
    with pytest.raises(phone.module.PhoneError, match='ACCOUNT_OR_SERVICE_CHANGED'):
        invoke(phone)
    assert phone.manager.closed
    assert len(calls) == int(during_reply) and not phone.calls
    current[0] = tmp_path / 'A'
    with pytest.raises(phone.module.PhoneError):
        invoke(phone)


def test_default_transfer_captures_kodi_profile_and_never_binds_a_runtime(phone, monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    import bobbi_platform.runtime as runtime
    current = [tmp_path / 'A']
    captured = []
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda special: str(current[0] / special.rsplit('/', 1)[-1])))
    def bind(path):
        captured.append(path)
        pytest.fail('File upload must not open a Host transport')
    monkeypatch.setattr(runtime, 'bind_call', bind)
    manager = phone.module.PhoneManagement(phone.expected, 'http://127.0.0.1:8081',
                                           scopes=phone.module.SOURCE_IMPORT_SCOPES)
    assert not captured and manager._staging_dir.parent == tmp_path / 'A' / 'script.module.bobbi.platform'
    current[0] = tmp_path / 'B'
    with pytest.raises(phone.module.PhoneError, match='ACCOUNT_OR_SERVICE_CHANGED'):
        manager._live()
    assert not phone.calls
