"""Authenticated legacy browser requests are rejected at the real loopback HTTP gate."""
import json
import pytest

from test_ce2097_phone_management import phone, http_server


@pytest.mark.parametrize('action', ['playback_presentation', 'playback_command', 'playback_receipt',
                                    'playback_forget', 'stremio_list', 'stremio_detail', 'stremio_validate',
                                    'stremio_add', 'stremio_toggle', 'stremio_remove'])
def test_retired_action_rejected_on_pair_and_reload_without_credential_echo(http_server, action):
    request, grant = http_server
    code = grant.manager.pairing_url.split('#')[1]
    status, headers, data = request('/manage/api/pair', {'code': code})
    assert status == 200
    paired = json.loads(data)
    auth = {'Cookie': headers['Set-Cookie'].split(';')[0], 'X-Bobbi-CSRF': paired['csrf']}
    assert request('/manage/api/pair', {'code': code})[0] == 401
    for _ in range(2):
        old = dict(action=action, params=dict(action='user_stop', command_id='1'*32,
                                              url='https://site.invalid/private-path/manifest.json?key=private-key'))
        status, headers, raw = request('/manage/api', old, auth)
        assert status == 403 and json.loads(raw) == {'error': 'ACTION_FORBIDDEN'}
        assert 'Access-Control-Allow-Origin' not in headers
        status, _, data = request('/manage/api/session', {}, auth)
        assert status == 200 and json.loads(data) == paired
        assert b'private-' not in data and b'playback_operations' not in data
    assert not grant.calls
    assert request('/manage/api', dict(action='catalog_items', params={}), auth)[0] == 403
    assert request('/manage/api', dict(action='source_import_status', params={}), auth)[0] == 200


@pytest.mark.parametrize('path, method, status', [('/api/addons', 'GET', 404), ('/api/addons', 'POST', 404),
    ('/api/addons/old', 'DELETE', 404), ('/', 'GET', 404), ('/api/addons', 'OPTIONS', 403)])
def test_anonymous_legacy_routes_never_enter_the_grant(http_server, path, method, status):
    request, grant = http_server
    result, headers, _ = request(path, headers={'Origin': 'https://foreign.invalid'}, method=method)
    assert result == status and 'Access-Control-Allow-Origin' not in headers
    assert not grant.calls
