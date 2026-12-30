"""Exercise the foreground picker and stock BT resolver together, without backend IO."""
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from test_bobbi_torrent_adapter import FILE, HASH, MAGNET
from test_portable_picker import picker, source
from test_selected_115_preparation import scene
from bobbi_torrent import entry


@pytest.mark.parametrize('route', [
    'ordinary', 'local', 'offline_115', 'pack', 'private_pack', 'no_session',
])
def test_foreground_bt_keeps_source_options_out_of_stock_resolver(scene, picker, monkeypatch, route):
    local = route in ('local', 'private_pack')
    pack = route in ('pack', 'private_pack')
    offline = route == 'offline_115'
    window = picker.window([])
    window.item_information.update(mode='movies', title='Film', direct_playback_handoff=True)
    window._picker_account = scene.scope
    if route != 'no_session':
        window.prepared_session = scene.client
    card = source(type='Torrent', url=MAGNET, infoHash=HASH, title='Film', isPack=pack)
    if route == 'private_pack':
        card.private = True  # The picker itself must keep this selection local.
    opened_url = 'http://127.0.0.1:8090/stream/selected.mkv'
    calls = []

    def control(action, body):
        if action == 'account_status':
            return scene.scope
        assert action == 'standard_playback'
        if body['operation'] in ('register', 'current'):
            return scene.player.session.dispatch(body)
        return scene.player.dispatch(body)

    def ensure(chosen, *, offline_115=False, local_bt=False, defer_prepared=False):
        assert chosen is card
        assert (offline_115, local_bt, defer_prepared) == (offline, local, route in ('ordinary', 'pack'))
        query = urlencode(dict(request_id=window.item_information['request_id'],
                               selection_policy='exact', magnet=MAGNET))
        return dict(window.item_information, url='plugin://plugin.video.bobbi.torrent/play_magnet?' + query,
                    magnet=MAGNET, is_torrent=True, is_pack=pack, info_hash=HASH)

    def resolve(resolver, request):
        owner = resolver.owner
        assert owner.prepared_session is (None if local or route == 'no_session' else scene.client)
        assert owner.force_picker is pack
        assert (owner.offline_data is not None) is offline
        calls.append(request['request_id'])
        proof = owner.protocol.resolve_torrent(request['request_id'], request['magnet'], HASH, HASH)
        return dict(url=opened_url, info_hash=HASH, file=FILE, resolution=proof)

    def select():
        assert not window.closed, 'Unexpected picker retry'
        picker.module.queue_selected(window, card, local_bt=route == 'local', pack_select=pack, offline_115=offline)

    window._ensure_playback_info = ensure
    picker.module.call = control
    progress = picker.module.xbmcgui.DialogProgress()
    progress.update = lambda percent, message: None
    picker.module.xbmcgui.DialogProgress = lambda: progress
    monkeypatch.setattr(entry, 'playback_config', lambda cancelled: {})
    monkeypatch.setattr(entry, 'Backend', lambda config: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(entry.Resolver, 'resolve', resolve)
    assert picker.module.manual_modal(window, select)
    assert calls == [window.item_information['request_id']]
    assert len(picker.opened) == 1 and picker.opened[0][:2] == ('play', opened_url)
    row = scene.player.session.current
    assert row.state == 'submitted' and row.data['_torrent'] == dict(info_hash=HASH, file=FILE)
    assert (row.source.mode == 'local_bt') is local and (row.source.mode == 'offline_115') is offline
