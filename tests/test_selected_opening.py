"""Selected-file timing and waiting decisions under a deterministic local clock."""
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread, current_thread, enumerate as threads
from types import SimpleNamespace

import pytest
import requests

from test_bobbi_torrent_adapter import (Clock, FakeOwner, Session, Response, HASH, FILE,
                                       RID, config, status, request, _mkv_duration_header)
from bobbi_torrent.backend import Backend, BackendError
from bobbi_torrent.opening import MIB, GIB, EXTRA_SECONDS, SMALL_RESERVE_SECONDS, SMALL_RESERVE_BYTES, extra_prefix, ranges
from bobbi_torrent.owner import Owner
from bobbi_torrent.resolver import Resolver
from bobbi_torrent.stock import Selection


class PacedMedia(Session):
    def __init__(self, clock, length, rate, header_wait=0):
        super().__init__([])
        self.clock, self.length, self.rate = clock, length, rate
        self.header_wait, self.started = header_wait, Event()

    def get(self, url, **options):
        start, end = map(int, options['headers']['Range'][6:].split('-'))
        self.calls.append((start, end))
        media = self

        class Part(Response):
            def iter_content(self, chunk_size):
                header = _mkv_duration_header(1602.7) if not start else b''
                if not start:
                    media.clock.now += media.header_wait
                    media.started.set()
                for offset in range(start, end+1, chunk_size):
                    count = min(end+1-offset, chunk_size)
                    media.clock.now += count / media.rate
                    yield header + bytes(count-len(header))
                    header = b''

        part = Part(b'', 206)
        part.headers = {'Content-Range': f'bytes {start}-{end}/{self.length}'}
        return part


def make_opening(clock, length, rate, header_wait=0, budget=90):
    media = PacedMedia(clock, length, rate, header_wait)
    backend = Backend(config(buffering_seconds=budget), Session([]), clock, media_session_factory=lambda: media)
    opened = backend.selected_opening(HASH, dict(FILE, length=length), 524288, clock()+budget)
    return opened, media


@pytest.mark.parametrize('consent', [False, True])
def test_optional_read_uses_only_explicitly_authorized_seconds(consent):
    clock = Clock()
    opening, media = make_opening(clock, 1255184472, .22 * MIB)
    if consent:
        opening.continued(360)
    with opening:
        assert opening.done.wait(2)
        assert opening.snapshot()[0]
    head, tail, extra = media.calls
    assert head == (0, 2*MIB-1) and tail[0] == media.length-MIB
    assert extra[0] == head[1]+1 and extra[1] < tail[0]
    if consent:
        assert extra[1] > 20*MIB and clock.now < 360
    else:
        # 90s minus 3 MiB at .22 MiB/s, retaining the 15s reserve and .75 cap.
        assert extra[1]-extra[0]+1 == 10*MIB and clock.now < 90


@pytest.mark.parametrize('answer', ['continue', 'cancel'])
def test_no_tail_request_or_completion_crosses_an_unanswered_deadline(answer):
    clock = Clock()
    opening, media = make_opening(clock, 600*MIB, MIB, header_wait=91)
    with opening:
        assert media.started.wait(2)
        assert not opening.done.wait(.08)
        assert len(media.calls) == 1
        if answer == 'continue':
            opening.continued(361)
            assert opening.done.wait(2) and opening.snapshot()[0]
    assert media.closed and len(media.calls) == (2 if answer == 'continue' else 1)
    assert not opening.thread.is_alive()


def test_slow_first_byte_alone_cannot_expand_a_fast_selected_file():
    clock = Clock()
    opening, media = make_opening(clock, 1255184472, 4*MIB, header_wait=10)
    with opening:
        assert opening.done.wait(2) and opening.snapshot()[0]
    assert len(media.calls) == 2
    head = opening.detail()['ranges']['head']
    assert head['first_byte_ms'] >= 10000 and head['delivery_bps'] == 4*MIB


def test_no_seed_preload_can_be_declined_early_without_a_second_preload():
    clock, prompts = Clock(), []
    owner = FakeOwner(clock)
    owner.wait_for_buffer = lambda detail: prompts.append((clock(), detail)) or False
    control = Session([Response(b'')] + [Response(status(ready=False)) for _ in range(30)])
    backend = Backend(config(buffering_seconds=90), control, clock)
    resolver = Resolver(backend, owner, Session([]), clock)
    with pytest.raises(BackendError, match='TORRENT_BUFFER_TIMEOUT'):
        resolver._small_file(HASH, FILE, 90, lambda *_: None)
    (at, detail), = prompts
    assert at == 15 and detail['wait_reason'] == 'stalled'
    assert not detail.get('ranges') and sum('/stream?' in call[1] for call in control.calls) == 1


@pytest.mark.parametrize('stage', ['headers', 'body'])
def test_back_interrupts_direct_torrent_download_before_add(stage):
    blocked, disconnected = Event(), Event()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_GET(self):
            if stage == 'body':
                self.send_response(200)
                self.send_header('Content-Length', '65536')
                self.end_headers()
                self.wfile.write(b'd')
                time.sleep(.08)
            blocked.set()
            self.connection.settimeout(2)
            try:
                if not self.connection.recv(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()
            except TimeoutError:
                pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as server, requests.Session() as download:
        service = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        service.start()
        backend = SimpleNamespace(ready=lambda check: check(), add=lambda *_: pytest.fail('late add'))
        owner = FakeOwner(Clock())
        def active():
            if blocked.is_set():
                raise BackendError('TORRENT_CANCELLED', 'cancelled')
        owner.active = active
        try:
            selected = request(action='play_url', url=f'http://127.0.0.1:{server.server_port}/fixture.torrent')
            began = time.monotonic()
            with pytest.raises(BackendError, match='TORRENT_CANCELLED') as failure:
                Resolver(backend, owner, download).resolve(selected)
            assert time.monotonic() - began < 1.5 and disconnected.wait(.5)
            assert failure.value.diagnostic['stage'] == 'download'
            assert not any(t.name == 'bobbi-control-io' for t in threads())
        finally:
            server.shutdown()
            service.join()


@pytest.mark.parametrize('case', ['normal', 'back', 'generation', 'late', 'deadline'])
def test_torrent_download_polls_cancellation_locally_and_rechecks_before_add(case, monkeypatch):
    from bobbi_core import torrent_startup
    waiting, disconnected = Event(), Event()
    checks, adds = [], []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_GET(self):
            waiting.set()
            if case in ('normal', 'late'):
                time.sleep(1 if case == 'normal' else .1)
                self.send_response(302)
                self.send_header('Location', 'magnet:?xt=urn:btih:' + HASH)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.connection.settimeout(2)
            try:
                if not self.connection.recv(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()
            except TimeoutError:
                pass

    def host(action, body):
        if body['operation'] == 'torrent_current':
            checks.append(current_thread().name)
        stale = case in ('generation', 'late') and waiting.is_set()
        return dict(request_id=RID, selection_identity=body['selection_identity'],
                    generation=2 if stale else 1, state='selected', account={})

    def add(*_):
        adds.append(True)
        raise BackendError('STOP_BEFORE_ADD')

    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as server, requests.Session() as download:
        service = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        service.start()
        try:
            selected = dict(request_id=RID, action='play_url', url=f'http://127.0.0.1:{server.server_port}/fixture')
            window = SimpleNamespace(getProperty=lambda key: RID if key == 'bobbi.portable_selection' else '',
                                     setProperty=lambda *_: None)
            owner = Owner(RID, Selection(selected, host, prepare=True), window,
                          SimpleNamespace(abortRequested=lambda: False))
            owner.cancel_probe = lambda: case == 'back' and waiting.is_set()
            backend = SimpleNamespace(ready=lambda *_: None, add=add)
            if case == 'deadline':
                monkeypatch.setattr(torrent_startup, 'DOWNLOAD_SECONDS', .18)
            with pytest.raises(BackendError) as failure:
                Resolver(backend, owner, download).resolve(selected)
            expected = {'normal': 'STOP_BEFORE_ADD', 'back': 'TORRENT_CANCELLED',
                        'deadline': 'TORRENT_DOWNLOAD_TIMEOUT'}.get(case, 'TORRENT_SELECTION_CHANGED')
            assert failure.value.code == expected and len(adds) == int(case == 'normal')
            if case == 'normal':
                assert 1 <= checks.count('bobbi-control-io') <= 3
            if case in ('back', 'generation', 'deadline'):
                assert disconnected.wait(.5)
            assert not any(t.name == 'bobbi-control-io' for t in threads())
        finally:
            server.shutdown()
            service.join()


@pytest.mark.parametrize('mode', ['stall', 'moving', 'decline', 'superseded'])
def test_one_prompt_uses_selected_file_stall_even_if_swarm_reports_speed(mode):
    clock, prompts = Clock(), []
    owner = FakeOwner(clock)
    row = dict(FILE, length=600*MIB)

    def choose(detail):
        prompts.append((clock(), detail))
        clock.now += 24.5
        owner.cancel = mode == 'superseded'
        return mode != 'decline'

    class Opening:
        extended = None
        closed = False
        def __enter__(self): return self
        def __exit__(self, *_): self.closed = True
        def wait(self, seconds): owner.wait(seconds)
        def snapshot(self): return bool(self.extended), MIB, 2*MIB, False
        def detail(self):
            idle = .2 if mode == 'moving' else clock()
            return {'ranges': {'head': {'bytes': MIB}, 'tail': {'bytes': 0, 'idle_ms': round(1000*idle)}}}
        def continued(self, deadline): self.extended = deadline

    opening = Opening()
    backend = SimpleNamespace(config=config(buffering_seconds=90), selected_opening=lambda *_: opening,
                              status=lambda *_: dict(status(row), download_speed=40*MIB))
    owner.wait_for_buffer = choose
    resolver = Resolver(backend, owner, Session([]), clock)
    if mode in ('decline', 'superseded'):
        with pytest.raises(BackendError):
            resolver._seekable_opening(HASH, row, 90, lambda *_: None)
        assert opening.extended is None
    else:
        resolver._seekable_opening(HASH, row, 90, lambda *_: None)
        assert opening.extended == pytest.approx(384.5 if mode == 'moving' else 360)
    (at, detail), = prompts
    assert detail['wait_reason'] == ('deadline' if mode == 'moving' else 'stalled')
    assert 89.99 <= at <= 90 if mode == 'moving' else 15 <= at <= 15.5
    assert resolver.buffer_snapshot['prompt_ms'] == 24500
    assert opening.closed


@pytest.mark.parametrize('answer', [1, 0, 2, -1])
def test_slow_dialog_continues_only_on_explicit_yes_and_cancels_once(monkeypatch, answer):
    shown, cancelled = [], []
    dialog = SimpleNamespace(yesnocustom=lambda *a, **kw: shown.append((a, kw)) or answer)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: dialog))
    owner = Owner(RID, SimpleNamespace(cancel=lambda: cancelled.append(True)), SimpleNamespace(), SimpleNamespace())
    owner.active = lambda: None
    owner.diagnostic = lambda _: None
    detail = dict(wait_reason='stalled', download_bps=999999999,
                  ranges={'tail': {'idle_ms': 15400, 'bytes': 0}})
    if answer == 1:
        assert owner.wait_for_buffer(detail) is True
    else:
        with pytest.raises(BackendError) as failure:
            owner.wait_for_buffer(detail)
        assert failure.value.category == 'cancelled'
    assert len(cancelled) == int(answer == 2)
    assert '15' in shown[0][0][1] and '999' not in shown[0][0][1]
    assert shown[0][1]['autoclose'] == 30000


@pytest.mark.parametrize('length', [2*MIB, 2*MIB+1, 3*MIB, 247*MIB, GIB-1, GIB, GIB+1, 12*GIB])
def test_prefix_never_overlaps_verified_seek_bytes_or_guesses_metadata(length):
    spans = ranges(length, 524288)
    assert spans[0][0] == 0 and spans[-1][1] == length-1
    assert spans[-1][0] <= length-524288
    if len(spans) == 1:
        return
    prefix, tail = spans[0][1]+1, spans[1][0]
    assert extra_prefix(length, None, 102400, 90, tail, prefix) == 0
    for fraction in (.1, .85, .95, 1., 4.):
        rate = fraction * length / 1602.7
        extra = extra_prefix(length, 1602.7, rate, 90, tail, prefix)
        assert 0 <= extra <= tail-prefix
        if length <= GIB:
            assert extra <= min(SMALL_RESERVE_BYTES, rate*SMALL_RESERVE_SECONDS, rate*(90-15))
        if fraction >= 1:
            assert extra == 0


def test_small_known_shortfall_is_bridged_only_when_affordable():
    length = 600*MIB
    clock = Clock()
    rate = .95 * length / 1602.7
    opening, media = make_opening(clock, length, rate)
    with opening:
        assert opening.done.wait(2) and opening.snapshot()[0]
    head, tail, extra = media.calls
    assert extra[0] == head[1]+1 and extra[1] < tail[0]
    assert 0 < extra[1]-extra[0]+1 <= min(2*MIB, rate*6)
    assert extra[1]+1 + rate*60 >= length/1602.7*60
    partial = extra_prefix(length, 1602.7, rate/2, 90, tail[0], head[1]+1)
    assert MIB < partial <= rate/2*SMALL_RESERVE_SECONDS/3


def test_cold_episode_keeps_a_bounded_reserve_even_if_full_deficit_does_not_fit():
    length, rate = 324083158, 99255
    # Observed at the box: 11.996 s for the first MiB, 7.284 s for EOF.
    remaining = 90 - 11.996 - 7.284
    extra = extra_prefix(length, 1444.986, rate, remaining, length - MIB, MIB)
    assert 0 < extra <= rate * SMALL_RESERVE_SECONDS/3
    assert extra_prefix(length, 1444.986, rate, 21, length - MIB, MIB) <= rate * 6
    assert extra_prefix(length, 1444.986, 300000, remaining, length - MIB, MIB) == 0
    clock = Clock()
    opened, reader = make_opening(clock, length, rate)
    with opened:
        assert reader.started.wait(2)
        assert not opened.done.wait(.12)
        # The original 90 seconds are exhausted. More download time
        # requires an explicit decision, without another head/EOF request.
        assert not opened.snapshot()[3] and 90 <= clock.now < 91
        opened.continued(630)
        assert opened.done.wait(2)
        assert opened.snapshot()[0]
    assert reader.calls[2] == (MIB, MIB + extra - 1)
    assert reader.calls[3][0] == reader.calls[2][1] + 1
    assert reader.calls[3][1] < min(96*MIB, length - MIB)
    assert opened.extra_exit == 'complete' and 90 < clock.now < 630


@pytest.mark.parametrize('case', ['head_cancel', 'tail_cancel', 'extra_cancel', 'extra_headers',
                                  'extra_body', 'extra_invalid', 'extra_changed'])
def test_blocked_io_joins_and_optional_timeout_cannot_override_identity(monkeypatch, case):
    from bobbi_torrent import opening
    # Force this IO edge independently of the measured-rate policy above.
    monkeypatch.setattr(opening, 'extra_prefix', lambda *args: 65536)
    monkeypatch.setattr(opening, 'EXTRA_SECONDS', .25)
    length = 600*MIB if case == 'extra_body' else GIB+1
    row = dict(FILE, length=length)
    entered, disconnected, prompts, calls = Event(), Event(), [], []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_GET(self):
            start, end = map(int, self.headers['Range'][6:].split('-'))
            name = 'head' if not start else 'tail' if end == length-1 else 'extra'
            calls.append(name)
            blocked = case.startswith(name) and case != 'extra_invalid'
            if not blocked or case == 'extra_body':
                self.send_response(200 if name == 'extra' and case == 'extra_invalid' else 206)
                self.send_header('Content-Range', f'bytes {start}-{end}/{length}')
                self.send_header('Content-Length', str(end-start+1))
                self.end_headers()
                self.wfile.write(b'x' if blocked else bytes(end-start+1))
            if blocked:
                entered.set()
                self.connection.settimeout(4)
                try:
                    if not self.connection.recv(1):
                        disconnected.set()
                except ConnectionResetError:
                    disconnected.set()

    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as server:
        service = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        service.start()
        owner = FakeOwner(Clock())
        owner.cache_chunk_size = lambda: 524288
        owner.wait_for_buffer = lambda detail: prompts.append(detail) or False
        cfg = config(endpoint=f'http://127.0.0.1:{server.server_port}', buffering_seconds=90)
        backend = Backend(cfg)
        backend.status = lambda *_: status(dict(row, id=3) if case == 'extra_changed' else row)

        def active():
            if entered.is_set() and case.endswith('cancel'):
                raise BackendError('TORRENT_CANCELLED', 'cancelled')

        owner.active = active
        resolve = Resolver(backend, owner, Session([]))
        failures = dict(extra_changed='SELECTED_FILE_CHANGED', extra_invalid='RANGE_INVALID')
        try:
            began = time.monotonic()
            def run():
                return resolve._seekable_opening(HASH, row, began+90, lambda *_: None)
            if case.endswith('cancel') or case in failures:
                with pytest.raises(BackendError, match=failures.get(case, 'CANCELLED')):
                    run()
            else:
                assert run()['file_stats'] == [row]
            if case != 'extra_invalid':
                assert entered.is_set() and disconnected.wait(1)
            assert list(resolve.buffer_snapshot['ranges']) == calls
            if case in ('extra_body', 'extra_headers', 'extra_changed'):
                assert resolve.buffer_snapshot['extra_exit'] == 'timeout'
            assert time.monotonic() - began < 2.5 and not prompts
            assert calls == ['head', 'tail', 'extra'][:len(calls)]
            assert not any(t.name in ('bobbi-selected-file-opening', 'bobbi-control-io') for t in threads())
        finally:
            backend.close()
            server.shutdown()
            service.join()


def test_growing_reserve_shows_progress_instead_of_freezing_at_99_percent():
    from bobbi_torrent.opening import progress_percent
    spans = {}
    detail = {'ranges': spans}
    assert progress_percent(detail, MIB, 2*MIB) == 25
    spans['extra'] = {'bytes': 2*MIB}
    assert progress_percent(detail, 4*MIB, 6*MIB) == 62
    spans['reserve'] = {'bytes': 0}
    assert progress_percent(detail, 6*MIB, 46*MIB) == 75
    spans['reserve']['bytes'] = 20*MIB
    assert progress_percent(detail, 26*MIB, 46*MIB) == 87
    spans['reserve']['bytes'] = 40*MIB
    assert progress_percent(detail, 46*MIB, 46*MIB) == 99


def test_capacity_check_requires_persistent_shortfall_and_a_known_duration():
    from bobbi_torrent.opening import reserve_end
    def timed(rate):
        return SimpleNamespace(start=0, finished=10, received=rate*10, delivery_rate=lambda: rate)
    slow = {key:timed(120000) for key in ('head', 'tail', 'extra')}
    assert reserve_end(800*MIB, 1400, slow, 750*MIB, 1000) == 96*MIB
    assert reserve_end(800*MIB, 1400, slow, 55*MIB, 900) == 55*MIB
    assert not reserve_end(800*MIB, None, slow, 750*MIB, 900)
    for key in slow:
        assert not reserve_end(800*MIB, 1400, dict(slow, **{key:timed(MIB)}), 750*MIB, 900)


def test_cancelling_a_reserve_without_authorizing_more_time_closes_the_reader():
    clock = Clock()
    opened, reader = make_opening(clock, 324083158, 99255)
    with opened:
        assert reader.started.wait(2)
        assert not opened.done.wait(.15)
        assert 'reserve' in opened.detail()['ranges']
    assert reader.closed and not opened.thread.is_alive()
    assert opened.error.code == 'TORRENT_CANCELLED'


@pytest.mark.parametrize('length, rate', [(1255184472, 100000), (324083158, 75000)])
def test_steady_slow_supply_can_finish_inside_one_extension(length, rate):
    clock = Clock()
    opened, reader = make_opening(clock, length, rate)
    with opened:
        assert reader.started.wait(2) and not opened.done.wait(.12)
        assert 90 <= clock.now < 91
        opened.continued(630)
        assert opened.done.wait(2) and opened.snapshot()[0]
    assert len(reader.calls) == 4 and opened.reads['reserve'].received > MIB
    assert clock.now < 615


def test_reserve_rate_collapse_after_consent_keeps_confirmed_head_and_eof():
    clock = Clock()
    opened, media = make_opening(clock, 324083158, 99255)
    with opened:
        assert media.started.wait(2) and not opened.done.wait(.12)
        assert 'reserve' in opened.detail()['ranges']
        media.rate = 15000
        opened.continued(360)
        assert opened.done.wait(2)
        finished, received, target, base_ready = opened.snapshot()
    assert finished and base_ready and 2*MIB < received < target
    assert opened.extra_exit == 'timeout' and media.closed
    assert 360 <= clock.now < 365


def test_reserve_consent_is_explicit_and_does_not_extend_a_stalled_head(monkeypatch):
    from bobbi_core.torrent_startup import continued_buffer_seconds as allowance
    assert allowance(90) == 270
    assert allowance(90, reserve=True) == 540
    assert allowance(300, reserve=True) == 600
    shown = []
    dialog = SimpleNamespace(yesnocustom=lambda *a, **kw: shown.append((a, kw)) or 1)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: dialog))
    owner = Owner(RID, SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    owner.active = lambda: None
    owner.diagnostic = lambda _: None
    assert owner.wait_for_buffer(dict(reserve_seconds=540, selected_opening_bytes=14*MIB))
    assert '540' in shown[0][0][1] and '14.0' in shown[0][0][1]
    assert shown[0][1]['autoclose'] == 30000


def test_declining_speed_during_probe_still_reaches_reserve_decision():
    length = 655703121
    extra = extra_prefix(length, 1481, 252598, 65, length-MIB, MIB)
    assert extra / 203409 < SMALL_RESERVE_SECONDS


def test_cold_head_and_tail_keep_control_after_a_six_second_probe_gap():
    # A real 65,537 byte start was followed by a six-second gap. Slow start
    # must stay on the cancellable control loop until the probe can finish.
    clock = Clock()
    opened, media = make_opening(clock, 324083158, 99255)
    original = media.get
    def pause_probe(url, **options):
        part = original(url, **options)
        if len(media.calls) != 3:
            return part
        blocks = part.iter_content
        def paused(size):
            for i, data in enumerate(blocks(size)):
                yield data
                if i == 0:
                    clock.now += EXTRA_SECONDS + .1
        part.iter_content = paused
        return part
    media.get = pause_probe
    with opened:
        assert media.started.wait(2) and not opened.done.wait(.15)
        assert 'reserve' in opened.detail()['ranges']
        opened.continued(630)
        assert opened.done.wait(2) and opened.snapshot()[0]
    assert media.closed and len(media.calls) == 4
    assert opened.extra_exit == 'complete'


def test_adjacent_reserve_uses_recent_rate_after_a_long_tail_wait():
    from bobbi_torrent.opening import reserve_end
    def probe(n, seconds, rate):
        return SimpleNamespace(start=0, finished=seconds, received=n, delivery_rate=lambda: rate)
    reads = dict(head=probe(MIB, 19, 67000), tail=probe(MIB, 39, 222000),
                 extra=probe(655360, 3.5, 186000))
    assert 40*MIB < reserve_end(661793136, 1440, reads, 660744560, 290) < 50*MIB


def test_early_prompt_only_unlocks_longer_limit_for_the_verified_reserve():
    clock = Clock()
    owner = FakeOwner(clock)
    calls = []
    owner.wait_for_buffer = lambda detail: calls.append(detail) or True
    class Opening:
        deadlines = []
        def detail(self):
            key = 'reserve' if self.deadlines else 'head'
            return {'ranges': {key: {'bytes': MIB, 'idle_ms': 16000}}}
        def snapshot(self): return len(self.deadlines) == 2, MIB, 2*MIB, False
        def wait(self, seconds):
            assert clock() < 3
            owner.wait(seconds)
        def continued(self, deadline): self.deadlines.append(deadline)
    backend = SimpleNamespace(config=config(buffering_seconds=90))
    opening = Opening()
    Resolver(backend, owner, Session([]), clock)._wait_opening(opening, HASH, FILE, 90, lambda *_: None)
    assert len(calls) == 1 and calls[0]['slow_limit'] == 540
    assert opening.deadlines == [360, 630]
