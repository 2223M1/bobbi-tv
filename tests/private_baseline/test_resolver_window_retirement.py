"""Saved pack and subtitle actions submit once and close only their own dialog."""
from types import SimpleNamespace as NS

import pytest
import xbmc

from bobbi_platform import playback_client, prepared_sessions
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.playback import Handoff
from bobbi_platform.standard_session import StandardSession
from lib import stock_player
from lib.domain.torrent import TorrentStream
from lib.gui import resolver_window as ui


@pytest.fixture
def scene(tmp_path, monkeypatch):
    state = NS(profile='A', account=dict(account_id='', epoch=1, authenticated=False),
               calls=[], opened=[], dialogs=[], notices=[], after_select=lambda: None,
               while_resolving=lambda: None, while_building=lambda: None, unknown=False)
    owner = state.owner = StandardSession(NS(require_current=lambda *a, **k: None,
                                              is_current=lambda a: a == state.account))
    binding = ProfileBinding(lambda addon: tmp_path / state.profile / addon)
    def call(name, body, **kwargs):
        binding.require_current()
        if name == 'account_status':
            return dict(state.account)
        assert name == 'standard_playback'
        state.calls.append((body['operation'], body['request_id']))
        if body['operation'] == 'subtitle_start':
            return {}
        result = owner.dispatch(body)
        if body['operation'] == 'select':
            state.after_select()
        return result
    def handoff(identity, handle, ready):
        def item(url, data):
            state.while_building()
            return data['request_id']
        def play(url, request):
            state.opened.append(request)
            if state.unknown:
                raise OSError('lost response')
        return Handoff(identity, -1, None, play, item, ready)
    def resolve(source):
        state.while_resolving()
        return dict(url=source.url, title=source.title)

    monkeypatch.setattr(playback_client, 'capture_transport', lambda: (binding, object(), call))
    monkeypatch.setattr(prepared_sessions, 'capture', lambda *a, **kw: NS(account=dict(state.account)))
    monkeypatch.setattr(ui, 'notification', lambda *args, **kw: state.notices.append(args))
    monkeypatch.setattr(ui, 'get_setting', lambda *a: False)
    monkeypatch.setattr(ui.BaseWindow, 'show', lambda self: state.dialogs.append('open'))
    monkeypatch.setattr(ui.BaseWindow, 'close', lambda self: state.dialogs.append('close'))
    monkeypatch.setattr(stock_player, 'standard_handoff', handoff)
    monkeypatch.setattr(xbmc, 'executebuiltin', lambda *a: pytest.fail('unrelated Kodi command'))
    monkeypatch.setattr(xbmc, 'Player', lambda: pytest.fail('resolver must not stop the global player'))
    state.window = ui.ResolverWindow('resolver.xml', '', source=TorrentStream(
        title='Fixture', type='Direct', url='https://fixture.invalid/movie.mkv'),
        item_information={'direct_playback_handoff': True})
    state.window._ensure_playback_info = resolve
    try:
        yield state
    finally:
        owner.close()


def test_successful_resolver_closes_without_claiming_playback_started(scene):
    assert scene.window.doModal()
    assert scene.dialogs == ['open', 'close']
    assert scene.opened == [scene.owner.current['request_id']]
    assert scene.owner.current['state'] == 'submitted'
    assert not scene.notices
    assert [op for op, _ in scene.calls].count('select') == 1
    assert [op for op, _ in scene.calls].count('register') == 1


@pytest.mark.parametrize('moment', ['after_select', 'while_resolving', 'while_building'])
@pytest.mark.parametrize('why', ['back', 'profile', 'account', 'replace'])
def test_revocation_or_back_closes_only_this_dialog(scene, moment, why):
    def change():
        if why == 'back':
            scene.window.onAction(NS(getId=lambda: 92))
        elif why == 'profile':
            scene.profile = 'B'
        elif why == 'account':
            scene.account['epoch'] += 1
        else:
            scene.owner.select('b'*32, scene.account)
    setattr(scene, moment, change)
    assert scene.window.doModal() is False
    assert scene.dialogs == ['open', 'close']
    assert not scene.opened and not scene.notices
    assert all(req != 'b'*32 for _, req in scene.calls)
    if why == 'replace':
        assert scene.owner.current_request('b'*32)


def test_lost_submission_is_not_replayed_or_cancelled(scene):
    scene.unknown = True
    assert not scene.window.doModal()
    assert len(scene.opened) == 1
    assert scene.dialogs == ['open', 'close']
    assert not any(op == 'cancel' for op, _ in scene.calls)
