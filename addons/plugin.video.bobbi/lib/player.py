"""Reserve, resolve and hand off one explicit selection on its original Kodi profile."""
from copy import deepcopy
from uuid import uuid4


def _prepared_session(client, data, account):
    if not any(data.get(key) for key in ('prepared_resource_id', 'direct_cloud_required', 'direct_cloud_key')):
        return None
    try:
        from bobbi_platform.prepared_sessions import PreparedSession
        return PreparedSession(client.binding.root('plugin.video.bobbi'), client.host_call,
                               account, client.binding.is_current)
    except (AttributeError, OSError, RuntimeError, ValueError, TypeError):
        return None


def play_selection(data, resolve, *, client):
    """A cancelled or lost request can never select again on a replacement host."""
    from lib.stock_player import JacktookPLayer

    call = client.host_call
    if call('status', {}, timeout=.25).get('playback_adapter') != 'standard':
        raise ValueError('PLAYBACK_ADAPTER_UNAVAILABLE')
    account = call('account_status', {})
    if data.get('_account') is not None and data['_account'] != account:
        raise ValueError('STANDARD_SELECTION_CHANGED')
    history = None
    if (data.get('resolved_backend') == 'local_torrserver' or '_bt_history_key' in data
            or (data.get('type') == 'Torrent' and '_torrent' in data and not data.get('prepared_resource_id'))):
        # Rebuild a source request. A historical file or next-episode proof
        # must not constrain the picker or supply tracks to the new selection.
        history = data
        keys = ('url', 'magnet', 'info_hash', 'type', 'indexer', 'source_title',
                'title', 'query', 'ids', 'mode', 'media_type', 'tv_data', 'anime',
                'year', 'showtitle', 'poster', 'description', 'fanart', 'thumb',
                'require_catalog_episode_binding', 'direct_playback_handoff')
        data = {key: data[key] for key in keys if key in data}
        data['_bobbi_start_over'] = True
    request = uuid4().hex
    selected = dict(data, request_id=request, _ui_reserved_request=request, selection_policy='exact',
                    _account=deepcopy(account))
    for key in ('_selection_context', '_parent_request_id', '_continuation_token'):
        selected.pop(key, None)
    submitted = False
    player = None
    try:
        result = call('standard_playback', dict(operation='select', request_id=request, account=account))
        if not isinstance(result, dict) or result.get('request_id') != request:
            raise ValueError('STANDARD_SELECTION_CHANGED')
        resolved = resolve(selected, playback_client=client)
        if not resolved:
            return False
        if (not isinstance(resolved, dict) or resolved.get('request_id') != request
                or resolved.get('_ui_reserved_request') != request or resolved.get('_account') != account):
            raise ValueError('STANDARD_SELECTION_CHANGED')
        player = JacktookPLayer(host_call=call, prepared_session=_prepared_session(client, resolved, account))
        player.run(data=resolved, bt_history=history)
        submitted = player._resolution_answered
        return submitted
    finally:
        # Once Kodi may have accepted the URL, keep observing this one
        # request until a matching first frame, explicit stop or timeout.
        if not submitted and getattr(player, '_startup_failure_category', None) != 'submission_unknown':
            try:
                call('standard_playback', dict(operation='cancel', request_id=request))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                pass
