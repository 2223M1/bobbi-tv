"""One verified cloud result may win while the original local opener is still pending."""
from types import SimpleNamespace

import pytest

from test_bobbi_torrent_adapter import RID, HASH, FILE, BackendError, Resolver, config, request, status
from test_manual_offline_115 import offline, ready
from bobbi_torrent import opening
from bobbi_torrent.offline_115 import prepared_media
from bobbi_torrent.owner import Owner
from bobbi_torrent.stock import Selection


def stock_selection(wait, ready, local_only=False):
    selected = request()

    def control(*args, **kwargs):
        return dict(ready.owner) if ready.accounts.is_current(ready.account) else {}

    monitor = SimpleNamespace(abortRequested=lambda: False, waitForAbort=wait.wait)
    window = SimpleNamespace(getProperty=lambda k: RID if k == 'bobbi.portable_selection' else '',
                             setProperty=lambda *_: None)
    owner = Owner(RID, Selection(selected, control, prepare=True), window, monitor,
                  prepared_session=None if local_only else wait.prepared_session)
    owner.progress = lambda *_: owner.active()
    owner.diagnostic = lambda *_: None
    owner.cache_chunk_size = lambda: None
    if not local_only:
        owner.offline_data = wait.offline_data
    else:
        selected['ready_context'] = 'ignored'  # A URL cannot override a forced local choice.
    return owner, selected


@pytest.mark.parametrize('case', ['small', 'seekable', 'final_read', 'cancel', 'new_selection',
                                  'submitted', 'logout', 'wrong_file', 'local_only'])
def test_pending_115_read_is_bound_to_the_original_selection_during_local_buffering(
        offline, ready, monkeypatch, case):
    wait, clock, calls = offline
    events, nonces = [], []
    owner, selected = stock_selection(wait, ready, local_only=case == 'local_only')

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


@pytest.mark.parametrize('seekable', [False, True], ids=['small', 'seekable'])
@pytest.mark.parametrize('case', ['continue', 'decline', 'expired', 'submitted', 'cancel'])
def test_cloud_published_during_final_status_uses_only_the_approved_window(
        offline, ready, monkeypatch, seekable, case):
    wait, clock, calls = offline
    owner, selected = stock_selection(wait, ready)
    events = []

    def confirm(detail):
        events.append((detail['wait_reason'], clock()))
        return case != 'decline'

    def verify(*args, **kwargs):
        if clock() < 198:
            return None
        events.append(('verify', clock()))
        return ready.verify(*args, **kwargs)

    def finish(*_):
        events.append(('buffered', clock()))
        return True

    def metadata(*_):
        if events and events[-1][0] == 'buffered':
            clock.now = 210 if case == 'expired' else round(clock() + 3, 1)
            events.append(('final', clock()))
            if case == 'submitted':
                ready.owner['state'] = 'submitted'
            elif case == 'cancel':
                owner.cancel_probe = lambda: True
        elif not seekable and 100 <= clock() < 197:
            # Progress continues so that only the 90s deadline triggers the prompt.
            return dict(status(), preloaded_bytes=int(clock() * 2), preload_size=1000)
        elif not seekable and clock() == 197:
            clock.now = 197.2
        return status()

    class Opening:
        def __enter__(self):
            return self
        def __exit__(self, kind, *_):
            if kind is None:
                finish()
        def snapshot(self):
            return clock() >= 197.2, 0, 1, False
        def detail(self):
            return {}
        def wait(self, seconds):
            clock.now = round(clock() + seconds, 3)
        def continued(self, deadline):
            assert deadline == 210

    if seekable:
        monkeypatch.setattr(opening, 'SMALL_FILE', 0)
    owner.wait_for_buffer = confirm
    wait.prepared_session.verified_entry = verify
    backend = SimpleNamespace(config=config(buffering_seconds=90), ready=lambda *_: None,
        add=lambda *_: None, preload=lambda *_: None, status=metadata, opening_readable=finish,
        selected_opening=lambda *_: Opening(), stream_url=lambda *_: 'http://127.0.0.1:18090/stream/selected')
    resolver = Resolver(backend, owner, SimpleNamespace(), clock)
    if case == 'expired':
        assert resolver.resolve(selected)['file'] == FILE
        assert events == [('deadline', 190), ('buffered', 197.2), ('final', 210)]
    else:
        with pytest.raises(BackendError) as error:
            resolver.resolve(selected)
        assert error.value.category == {'continue': 'prepared_ready', 'decline': 'buffer_timeout',
            'submitted': 'superseded', 'cancel': 'cancelled'}[case]
        expected = [('deadline', 190)]
        if case != 'decline':
            expected.extend([('buffered', 197.2), ('final', 200.2)])
        if case == 'continue':
            expected.append(('verify', 200.2))
        assert events == expected
    assert ready.provider_calls == int(case == 'continue')
    assert [method for method, _ in calls].count('prepare_selected') == 1
