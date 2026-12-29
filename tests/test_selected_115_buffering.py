"""One verified cloud result may win while the original local opener is still pending."""
from types import SimpleNamespace

import pytest

from test_bobbi_torrent_adapter import RID, HASH, FILE, BackendError, Resolver, config, request, status
from test_manual_offline_115 import offline, ready
from bobbi_torrent import opening
from bobbi_torrent.offline_115 import prepared_media
from bobbi_torrent.owner import Owner
from bobbi_torrent.stock import Selection


@pytest.mark.parametrize('case', ['small', 'seekable', 'final_read', 'cancel', 'new_selection',
                                  'submitted', 'logout', 'wrong_file', 'local_only'])
def test_pending_115_read_is_bound_to_the_original_selection_during_local_buffering(
        offline, ready, monkeypatch, case):
    wait, clock, calls = offline
    events, nonces = [], []
    selected = request()

    def control(*args, **kwargs):
        return dict(ready.owner) if ready.accounts.is_current(ready.account) else {}

    monitor = SimpleNamespace(abortRequested=lambda: False, waitForAbort=wait.wait)
    window = SimpleNamespace(getProperty=lambda k: RID if k == 'bobbi.portable_selection' else '',
                             setProperty=lambda *_: None)
    owner = Owner(RID, Selection(selected, control, prepare=True), window, monitor,
                  prepared_session=None if case == 'local_only' else wait.prepared_session)
    owner.progress = lambda *_: owner.active()
    owner.diagnostic = lambda *_: None
    owner.cache_chunk_size = lambda: None
    if case != 'local_only':
        owner.offline_data = wait.offline_data
    else:
        selected['ready_context'] = 'ignored'  # A URL cannot override a forced local choice.

    def verify(*args, **kwargs):
        if clock() < 98:
            return None
        nonces.append(kwargs['verification_id'])
        if clock() <= 100:
            raise TimeoutError('verification already pending')
        if case == 'wrong_file':
            ready.projection['titles'][0]['sources'][0]['video_context']['selected']['torrent_file_id'] += 1
        result = ready.verify(*args, **kwargs)
        if case == 'cancel':
            owner.cancel_probe = lambda: True
        elif case == 'new_selection':
            ready.owner['generation'] += 1
        elif case == 'submitted':
            ready.owner['state'] = 'submitted'
        elif case == 'logout':
            ready.accounts.logout(ready.account)
        return result
    wait.prepared_session.verified_entry = verify

    class Opening:
        def __enter__(self):
            events.append('buffer')
            return self
        def __exit__(self, *_):
            events.append('close')
        def snapshot(self):
            return clock() >= 101, 0, 1, False
        def detail(self):
            return {}
        def wait(self, seconds):
            wait.wait(seconds)

    if case == 'seekable':
        monkeypatch.setattr(opening, 'SMALL_FILE', 0)

    def read(*_):
        if case == 'final_read':
            wait.wait(.5)
        return True

    backend = SimpleNamespace(config=config(buffering_seconds=5), ready=lambda *_: None,
        add=lambda *_: events.append('add'), preload=lambda *_: events.append('buffer'),
        status=lambda *_: status(ready=case in ('local_only', 'final_read') or clock() >= 101),
        opening_readable=read, selected_opening=lambda *_: Opening(),
        stream_url=lambda *_: 'http://127.0.0.1:18090/stream/selected')
    resolver = Resolver(backend, owner, SimpleNamespace(), clock)
    if case in ('local_only', 'wrong_file'):
        result = resolver.resolve(selected)
        assert result['file'] == FILE and events == ['add', 'buffer']
        if case == 'local_only':
            assert not calls and not nonces
        else:
            changed = ready.projection['titles'][0]['sources'][0]['video_context']['selected']
            assert changed['torrent_file_id'] != FILE['id'] and not ready.provider_calls
        return
    with pytest.raises(BackendError) as error:
        resolver.resolve(selected)
    assert events == (['add', 'buffer', 'close'] if case == 'seekable' else ['add', 'buffer'])
    assert [method for method, _ in calls].count('prepare_selected') == 1
    assert 100 < clock() < 101 and len(set(nonces)) == 1
    if case in ('cancel', 'new_selection', 'submitted', 'logout'):
        assert error.value.category == ('cancelled' if case == 'cancel' else 'superseded')
    else:
        assert error.value.category == 'prepared_ready'
        assert prepared_media(owner, owner.ready_probe.ready)['_torrent'] == dict(info_hash=HASH, file=FILE)
        assert ready.provider_calls == 1
