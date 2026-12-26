"""Real host, registry and standard session; no Kodi or media IO."""
from threading import Event, Thread
import pytest
from bobbi_core.library_contract import Source
from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry
from bobbi_platform.owned_playback import emby_source_scope, reserve_playback
from bobbi_platform.standard_session import StandardSession


@pytest.mark.parametrize("when", ["after_status", "after_reserve", "after_track", "during_current", "standard"])
def test_starting_reservation(tmp_path, when):
    src = Source('a' * 32, 'Synthetic', 'media_server', 'http://127.0.0.1:1',
                 password='synthetic', metadata=dict(schema=1, provider='emby', server_id='srv', user_id='u'))
    db = Registry(tmp_path / 'libraries.sqlite3')
    try:
        db.save(src)
        _, gen = db.source_snapshot(src.id)
    finally:
        db.close()
    scope = emby_source_scope(source_id=src.id, generation=gen, server_id='srv', user_id='u')
    host = Host(tmp_path)
    host.start()
    stop = Event()
    def pump():
        while not stop.wait(.005):
            host.tick()
    worker = Thread(target=pump, daemon=True)
    worker.start()
    try:
        calls, events = [], []
        session = StandardSession(host.playback_accounts, observer=events.append)
        def call(action, body, **kwargs):
            reply = host.dispatch(action, body)
            if action == 'status' and when == 'after_status':
                assert reply['playback_adapter'] == 'starting'
                host.bind_owner(session.dispatch)
            return reply
        def item(url, data):
            if when == 'after_track':
                host.bind_owner(session.dispatch)
            if when == 'during_current':
                original = host.playback_accounts.is_current
                def check(account):
                    host.playback_accounts.is_current = original
                    host.bind_owner(session.dispatch)
                    return original(account)
                host.playback_accounts.is_current = check
            return data
        if when == 'standard':
            host.bind_owner(session.dispatch)
        url = 'http://127.0.0.1:1/stream/' + 'b' * 32 + '/video.mkv'
        try:
            res = reserve_playback('emby://srv/u/fixture', scope, allow_starting=True,
                                   transport=(None, None, call))
        except (ValueError, RuntimeError) as e:
            assert when == 'after_status' and host.owner is not None and not host.owned_tracks
            assert str(e) == 'OWNED_SELECTION_SUPERSEDED' and not calls and host.emby_sessions is None
            return
        with res:
            if when == 'after_reserve':
                assert res.adapter == 'starting' and res.is_current()
                host.bind_owner(session.dispatch)
            current_before_submit = res.is_current()
            try:
                result = res.submit(1, url, title='Fixture', source_meta={'provider': 'emby'},
                                    item_factory=item, resolve_fn=lambda *a: calls.append('resolve'),
                                    play_fn=lambda *a: calls.append('play'))
                error = None
            except (ValueError, RuntimeError) as e:
                error = str(e)
                result = {}
            observed = session.observe(res.request_id, url, 1., 180.)
            if when == 'standard':
                assert result.get('opened') is True and error is None
                assert host.emby_sessions is not None
                assert host.playback_observers == [host.emby_sessions.on_playback_event]
                assert calls == ['resolve'] and observed and [e['event'] for e in events] == ['AV_START']
            else:
                assert when != 'after_status', 'Stale reserve was accepted after owner binding'
                assert not calls and error and not res.is_current() and not observed and not events
                if when == 'after_reserve':
                    assert not current_before_submit and host.emby_sessions is None
                    assert error == 'OWNED_SELECTION_SUPERSEDED'
                else:
                    assert error == 'HANDOFF_CANCELLED'
    finally:
        stop.set()
        worker.join(2)
        host.close()
