"""No local or catalog permission can be expanded into a retired browser grant."""
import pytest
from test_ce2097_phone_management import phone, pair, invoke


@pytest.mark.parametrize('scope', ['playback_read', 'playback_control', 'stremio_addons', 'subtitle_upload', 'source_import'])
def test_catalog_cannot_be_mixed_with_other_permissions(phone, scope):
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        phone.module.PhoneManagement(phone.expected, phone.manager.origin, rpc=phone.manager.rpc,
                                     scopes=phone.module.SCOPES | {scope})


@pytest.mark.parametrize('action', ['playback_presentation', 'playback_command', 'playback_receipt',
                                    'playback_forget', 'stremio_list', 'stremio_detail', 'stremio_validate',
                                    'stremio_add', 'stremio_toggle', 'stremio_remove'])
def test_old_catalog_grant_never_expands_to_another_task(phone, action):
    result, _ = pair(phone)
    assert set(result['scopes']) == phone.module.SCOPES
    assert 'playback_operations' not in result
    with pytest.raises(phone.module.PhoneError, match='ACTION_FORBIDDEN'):
        invoke(phone, action)
    assert all(action == 'pan_status' for action, _ in phone.calls)
