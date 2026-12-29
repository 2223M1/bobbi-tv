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
from bobbi_torrent.opening import MIB, GIB, ranges
from bobbi_torrent.delivery import Delivery, SHORT_LIMIT
from bobbi_torrent.owner import Owner
from bobbi_torrent.resolver import Resolver
from bobbi_torrent.stock import Selection


@pytest.mark.parametrize('target,bps', [(13, 24772), (9, 88955)])
def test_initial_trickle_offers_a_choice_before_waiting_the_entire_deadline(target, bps):
    clock = Clock()
    owner = FakeOwner(clock)
    prompts = []
    owner.wait_for_buffer = lambda detail: prompts.append((clock(), detail)) or False

    class Trickle:
        def snapshot(self):
            return False, round(clock() * bps), target * MIB, False

        def detail(self):
            head = dict(first_byte_ms=500, idle_ms=100, elapsed_ms=round(clock() * 1000),
                        bytes=self.snapshot()[1], delivery_bps=bps)
            return dict(ranges=dict(head=head), selected_opening_target=target*MIB)

        wait = staticmethod(owner.wait)

    backend = SimpleNamespace(status=lambda *_: dict(status(FILE), download_speed=20*MIB))
    with pytest.raises(BackendError) as failure:
        Resolver(backend, owner, Session([]), clock)._wait_opening(Trickle(), HASH, FILE, 90, lambda *_: None)
    assert failure.value.code == 'TORRENT_BUFFER_TIMEOUT'
    (at, detail), = prompts
    assert 20000 <= round(at * 1000) <= 20500 and detail['wait_reason'] == 'underfed'
    assert 'reserve_seconds' not in detail


def test_head_choice_keeps_cold_start_and_credits_recovery_without_affecting_tail():
    from collections import deque
    from bobbi_torrent.resolver import _head_behind
    samples = deque()
    head = dict(first_byte_ms=21000, delivery_bps=6000)
    detail = dict(ranges=dict(head=head), selected_opening_target=13*MIB)
    for sec in range(21, 26):
        head.update(elapsed_ms=sec*1000, bytes=1+(sec-21)*6000)
        assert not _head_behind(samples, detail, 90-sec)
    head.update(elapsed_ms=26000, bytes=3*MIB)
    assert not _head_behind(samples, detail, 64)
    detail['ranges']['tail'] = dict(bytes=0)
    assert not _head_behind(samples, detail, 1)


def test_visible_progress_is_the_selected_file_not_the_swarm_speed():
    from bobbi_torrent.owner import _buffer_status
    value = dict(percent=23, received=MIB//2, span=dict(bytes=MIB//2, elapsed_ms=2000, idle_ms=0))
    pct, text = _buffer_status(value)
    assert pct == 23 and '0.5 MiB' in text and '256.0 KiB/s' in text
    value['span']['idle_ms'] = 5200
    pct, text = _buffer_status(value)
    assert pct == 23 and '5' in text and '/s' not in text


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
def test_selected_underfeed_stops_for_one_decision_without_replaying_ranges(consent):
    clock = Clock()
    opening, media = make_opening(clock, 1255184472, .22 * MIB)
    with opening:
        assert opening.ask.wait(2) and not opening.done.is_set()
        assert 20 <= clock() < 20.5 and clock() - opening.reads['adjacent'].start >= 5
        assert opening.detail()['slow_source']
        if consent:
            confirmed = clock()
            opening.continued(confirmed + 20)
            assert opening.done.wait(2) and opening.snapshot()[3]
            assert 5 <= clock() - confirmed < 5.5
    head, tail, *extra = media.calls
    assert head == (0, 2*MIB-1) and tail[0] == media.length-MIB
    assert all(b[0] == a[1]+1 and b[1] < tail[0] for a,b in zip([head]+extra, extra))
    assert extra == [(2*MIB, SHORT_LIMIT-1)]
    assert opening.received <= SHORT_LIMIT+MIB
    assert bool(opening.error) is not consent
    assert media.closed and not opening.thread.is_alive()


@pytest.mark.parametrize('answer', ['continue', 'cancel'])
def test_no_tail_request_or_completion_crosses_an_unanswered_deadline(answer):
    clock = Clock()
    opening, media = make_opening(clock, 600*MIB, MIB, header_wait=91)
    with opening:
        assert media.started.wait(2)
        assert not opening.done.wait(.08)
        assert len(media.calls) == 1
        if answer == 'continue':
            opening.continued(clock() + 20)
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
    control = Session([Response(b'')] + [Response(status(ready=False)) for _ in range(40)])
    backend = Backend(config(buffering_seconds=90), control, clock)
    resolver = Resolver(backend, owner, Session([]), clock)
    with pytest.raises(BackendError, match='TORRENT_BUFFER_TIMEOUT'):
        resolver._small_file(HASH, FILE, 90, lambda *_: None)
    (at, detail), = prompts
    assert at == 20 and detail['wait_reason'] == 'stalled'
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
        assert opening.extended == pytest.approx(prompts[0][0] + 24.5 + 20)
    (at, detail), = prompts
    assert detail['wait_reason'] == ('deadline' if mode == 'moving' else 'stalled')
    assert 89.99 <= at <= 90 if mode == 'moving' else 19.99 <= at <= 20.5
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
                  ranges={'tail': {'idle_ms': 20400, 'bytes': 0}})
    if answer == 1:
        assert owner.wait_for_buffer(detail) is True
    else:
        with pytest.raises(BackendError) as failure:
            owner.wait_for_buffer(detail)
        assert failure.value.category == 'cancelled'
    assert len(cancelled) == int(answer == 2)
    assert '20' in shown[0][0][1] and '999' not in shown[0][0][1]
    assert shown[0][1]['autoclose'] == 30000


@pytest.mark.parametrize('length', [2*MIB, 2*MIB+1, 3*MIB, 247*MIB, GIB-1, GIB, GIB+1, 12*GIB])
def test_prefix_never_overlaps_verified_seek_bytes_or_guesses_metadata(length):
    spans = ranges(length, 524288)
    assert spans[0][0] == 0 and spans[-1][1] == length-1
    assert spans[-1][0] <= length-524288
    if len(spans) == 1:
        return
    prefix, tail = spans[0][1]+1, spans[1][0]
    assert prefix <= tail
    assert Delivery.for_file(None, None, None) is None


def test_warm_recovery_releases_in_one_rolling_window_after_consent():
    clock = Clock()
    opened, media = make_opening(clock, 655703121, 160000)
    with opened:
        assert opened.ask.wait(2)
        at = clock()
        assert 20 <= at < 20.5 and at - opened.reads['adjacent'].start >= 5
        media.rate = 950000
        opened.continued(at + 20)
        assert opened.done.wait(2) and opened.snapshot()[0]
        assert 0 < clock()-at < 5.6
    assert opened.received < 10*MIB and media.closed
    assert len(media.calls) == 3


@pytest.mark.parametrize('ratio', [.70, .75, .95, 1., 1.149])
def test_borderline_supply_is_bounded_by_elapsed_and_bytes(ratio):
    clock = Clock()
    length = 600*MIB
    opened, media = make_opening(clock, length, ratio * length/1602.7)
    with opened:
        assert opened.done.wait(2) and opened.snapshot()[0]
    head, tail, adjacent = media.calls
    assert adjacent[0] == head[1]+1 and adjacent[1] < tail[0]
    probe = opened.detail()['ranges']['adjacent']
    assert probe['bytes'] + MIB <= SHORT_LIMIT
    assert 0 < probe['elapsed_ms'] < 18300
    assert not opened.ask.is_set()


def test_rolling_rate_forgets_an_initial_burst_and_bounds_memory():
    d = Delivery(MIB, 0, MIB)
    for n in range(1, 10001):
        # 3 MiB arrive in an early burst; ten seconds later only 200 kB/s remain.
        assert d.observe(n/1000, 3*MIB + 200*n, False) == 'probe'
    assert len(d.samples) < 30 and d.rate == pytest.approx(200000)
    assert d.observe(16, 3*MIB + 3200000, False) == 'probe'
    assert d.observe(20.1, 3*MIB + 4020000, False) == 'slow'


def test_early_cancellation_leaves_no_pending_request():
    opened, media = make_opening(Clock(), 324083158, 99255)
    with opened:
        assert opened.ask.wait(2) and not opened.done.is_set()
    assert opened.error.code == 'TORRENT_CANCELLED' and media.closed
    assert not opened.thread.is_alive()


@pytest.mark.parametrize('case', ['head_cancel', 'tail_cancel', 'adjacent_cancel', 'adjacent_headers',
                                  'adjacent_body', 'adjacent_invalid', 'adjacent_changed'])
def test_blocked_io_joins_and_optional_timeout_cannot_override_identity(monkeypatch, case):
    from bobbi_torrent import opening
    # Force this IO edge independently of the measured-rate policy above.
    monkeypatch.setattr(opening, 'duration_hint', lambda _: 1500)
    monkeypatch.setattr(Delivery, 'for_file', lambda _, head, tail: Delivery(MIB, time.monotonic(), head.received))
    monkeypatch.setattr(opening, 'STALL_MS', 250)
    length = 600*MIB if case == 'adjacent_body' else GIB+1
    row = dict(FILE, length=length)
    entered, disconnected, prompts, calls = Event(), Event(), [], []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_GET(self):
            start, end = map(int, self.headers['Range'][6:].split('-'))
            name = 'head' if not start else 'tail' if end == length-1 else 'adjacent'
            calls.append(name)
            blocked = case.startswith(name) and case not in ('adjacent_invalid', 'adjacent_changed')
            if not blocked or case == 'adjacent_body':
                self.send_response(200 if name == 'adjacent' and case == 'adjacent_invalid' else 206)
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
        backend.status = lambda *_: status(dict(row, id=3) if case == 'adjacent_changed' else row)

        def active():
            if entered.is_set() and case.endswith('cancel'):
                raise BackendError('TORRENT_CANCELLED', 'cancelled')

        owner.active = active
        resolve = Resolver(backend, owner, Session([]))
        failures = dict(adjacent_changed='SELECTED_FILE_CHANGED', adjacent_invalid='RANGE_INVALID',
                        adjacent_headers='BUFFER_TIMEOUT', adjacent_body='BUFFER_TIMEOUT')
        try:
            began = time.monotonic()
            def run():
                return resolve._seekable_opening(HASH, row, began+90, lambda *_: None)
            if case.endswith('cancel') or case in failures:
                with pytest.raises(BackendError, match=failures.get(case, 'CANCELLED')):
                    run()
            else:
                assert run()['file_stats'] == [row]
            if case not in ('adjacent_invalid', 'adjacent_changed'):
                assert entered.is_set() and disconnected.wait(1)
            assert list(resolve.buffer_snapshot['ranges']) == calls
            assert len(prompts) == int(case in ('adjacent_body', 'adjacent_headers'))
            assert time.monotonic() - began < 2.5
            assert calls == ['head', 'tail', 'adjacent'][:len(calls)]
            assert not any(t.name in ('bobbi-selected-file-opening','bobbi-control-io') for t in threads())
        finally:
            backend.close()
            server.shutdown()
            service.join()


def test_native_dialog_offers_one_short_window(monkeypatch):
    from bobbi_core.torrent_startup import CONTINUE_SECONDS, budgets
    assert CONTINUE_SECONDS == 20
    assert budgets()['total'] == 30 + 30 + 2*30 + 90 + 20 + 30 + 60 + 45
    shown = []
    dialog = SimpleNamespace(yesnocustom=lambda *a, **kw: shown.append((a, kw)) or 1)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: dialog))
    owner = Owner(RID, SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
    owner.active = lambda: None
    owner.diagnostic = lambda _: None
    assert owner.wait_for_buffer(dict(reserve_seconds=5, selected_opening_bytes=14*MIB))
    assert '5' in shown[0][0][1] and '14.0' in shown[0][0][1]
    assert shown[0][1]['autoclose'] == 30000


def test_early_prompt_cannot_extend_the_deadline_again():
    clock = Clock()
    owner = FakeOwner(clock)
    calls = []
    owner.wait_for_buffer = lambda detail: calls.append(detail) or True
    class Opening:
        deadlines = []
        def detail(self):
            key = 'adjacent' if self.deadlines else 'head'
            return {'ranges': {key: {'bytes': MIB, 'idle_ms': 20000}}}
        def snapshot(self): return clock() > 0, MIB, 2*MIB, False
        def wait(self, seconds):
            assert clock() < 3
            owner.wait(seconds)
        def continued(self, deadline): self.deadlines.append(deadline)
    backend = SimpleNamespace(config=config(buffering_seconds=90))
    opening = Opening()
    Resolver(backend, owner, Session([]), clock)._wait_opening(opening, HASH, FILE, 90, lambda *_: None)
    assert len(calls) == 1 and 'slow_limit' not in calls[0]
    assert opening.deadlines == [20]


def test_probe_crossing_idle_gap_counts_only_recent_bytes():
    d = Delivery(MIB, 0, MIB)
    d.observe(.15, 7*MIB, False)
    assert d.observe(5.25, 7*MIB + 65536, False) == 'probe'
    assert d.rate == pytest.approx(65536/5)
    d = Delivery(MIB, 0, MIB)
    d.observe(.2, 4*MIB, False)
    assert d.observe(10, 11*MIB, False) == 'ready'
    assert d.rate == pytest.approx(7*MIB/5)


def test_reaching_byte_limit_does_not_authorize_read_or_prompt_before_underfeed():
    d = Delivery(10*MIB, 0, MIB)
    for step in range(1, 47):
        assert d.observe(step/10, step*MIB//2, False) == 'probe'
    assert d.observe(19.9, 23*MIB, False) == 'probe'
    assert d.observe(20, 23*MIB, False) == 'slow'
    assert d.rate == pytest.approx(5*MIB)
    d.resume(25)
    assert d.observe(25, 23*MIB, True) == 'ready'
    assert d.rate == pytest.approx(5*MIB)


@pytest.mark.parametrize('ratio,expected',[(.70, 'probe'), (1.15, 'ready')])
@pytest.mark.parametrize('start',[0, 60.2, 1000, 100000, 1e6])
def test_rolling_boundaries_are_inclusive_at_long_uptime(ratio,expected,start):
    flow = Delivery(MIB, start, MIB)
    n = 0
    while n/ratio < 5:
        n += 1/16
        state = flow.observe(start + n/ratio, int(n*MIB), False)
    assert state == expected
    assert flow.rate == pytest.approx(ratio*MIB)


def test_trickle_does_not_defer_adjacent_prompt_even_without_more_socket_data():
    from bobbi_torrent.opening import RangeRead
    clock = Clock()
    opened, _ = make_opening(clock, 600*MIB, 32768)
    for kind in ('head', 'tail', 'adjacent'):
        opened.reads[kind] = RangeRead(clock)
        opened.reads[kind].record(1)
    opened.delivery = Delivery(MIB, 0, MIB)
    clock.now = 14
    opened.reads['adjacent'].record(65536)
    assert not opened.snapshot()[0] and not opened.ask.is_set()
    clock.now = 20.1
    assert not opened.snapshot()[0] and opened.detail()['slow_source']
    assert not opened.base_ready


def test_confirmed_slow_source_needs_a_real_window_after_a_hot_first_piece():
    flow = Delivery(MIB, 40, MIB, slow_since=0)
    assert flow.observe(40.001, MIB, True) == 'probe'
    assert flow.observe(44.99, MIB, True) == 'probe'
    assert flow.observe(45, MIB, True) == 'ready'


def test_no_adjacent_byte_uses_the_stall_timer():
    flow = Delivery(MIB, 0, MIB)
    assert flow.observe(20, 0, False) == 'probe'
    flow.resume(20)
    assert flow.observe(24.9, 0, True) == 'probe'
    assert flow.observe(25, 0, True) == 'ready'


@pytest.mark.parametrize('accept', [True, False])
def test_weak_selection_returns_to_owner_once_without_reopening_or_reselecting(accept):
    clock = Clock()
    owner = FakeOwner(clock)
    length = 655703121
    row = dict(FILE, length=length)
    media = PacedMedia(clock, length, 182000)
    backend = Backend(config(buffering_seconds=90), Session([]), clock, media_session_factory=lambda: media)
    backend.status = lambda *_: status(row)
    events = []

    def choose(details):
        events.append((clock(), details))
        media.rate = MIB
        return accept

    owner.wait_for_buffer = choose
    resolver = Resolver(backend, owner, Session([]), clock)
    if accept:
        assert resolver._seekable_opening(HASH, row, 90, lambda *_: None)['file_stats'] == [row]
        assert clock() - events[0][0] < 5.5
    else:
        with pytest.raises(BackendError, match='TORRENT_BUFFER_TIMEOUT'):
            resolver._seekable_opening(HASH, row, 90, lambda *_: None)
    (at, prompt), = events
    assert 20 <= at <= 25 and prompt['wait_reason'] == 'underfed'
    assert 5 <= at - 3*MIB/182000 <= 5.5
    assert prompt['reserve_seconds'] == 5
    assert media.closed and len(media.calls) == 3 and not owner.bindings


@pytest.mark.parametrize('demand,head_tail,recovered', [
    (459572, 27.8, 772000), (455000, 33.1, 1340000)])
def test_long_mandatory_reads_do_not_spend_adjacent_recovery_window(demand, head_tail, recovered):
    def cold(start, end):
        return SimpleNamespace(start=start, finished=end, received=MIB, delivery_rate=lambda: demand*.4)
    flow = Delivery.for_file(demand, cold(0, 8), cold(8, head_tail))
    for tick in (.02, .25, 1, 2, 3, 4, 4.99):
        assert flow.observe(head_tail + tick, int(tick*recovered), False) == 'probe'
    assert flow.observe(head_tail + 5, 5*recovered, False) == 'ready'


def test_mandatory_reads_cannot_trigger_rate_prompt_or_authorize_handoff():
    from bobbi_torrent.opening import RangeRead
    clock = Clock()
    opened, _ = make_opening(clock, 600*MIB, 32768)
    opened.reads['head'] = RangeRead(clock)
    opened.reads['head'].record(65536)
    clock.now = 17
    opened.reads['head'].record(65536)
    assert not opened.snapshot()[0] and not opened.ask.is_set()


@pytest.mark.parametrize('rate', [120000, 327680])
def test_confirmed_shortfall_can_try_playback_after_one_more_window(rate):
    flow = Delivery(459571, 0, MIB, slow_since=-15)
    assert flow.observe(5, 1310000, False) == 'slow'
    flow.resume(30)
    for second in range(1, 5):
        assert flow.observe(30+second, 1310000 + second*rate, True) == 'probe'
    assert flow.observe(35, 1310000 + 5*rate, True) == 'ready'
    assert flow.rate == pytest.approx(rate)


@pytest.mark.parametrize('accept', [False, True])
def test_finished_slow_response_at_cap_waits_for_choice_without_new_get(monkeypatch, accept):
    from bobbi_torrent import opening
    clock, calls, complete = Clock(), [], Event()
    opened, _ = make_opening(clock, 600*MIB, 5*MIB)

    def counts(session, url, length, start, end, timeout, check, record, **kwargs):
        calls.append((start, end))
        for _ in range((end + 1 - start) // 65536):
            clock.now += 65536 / (5*MIB)
            check()
            assert record(65536)
        if start == MIB:
            complete.set()
        return b''

    monkeypatch.setattr(opening, 'read_range', counts)
    monkeypatch.setattr(opening, 'duration_hint', lambda _: 60)
    with opened:
        assert complete.wait(1)
        clock.now = 19.9
        assert not opened.snapshot()[0] and not opened.ask.is_set()
        clock.now = 20.1
        assert not opened.snapshot()[0] and opened.ask.is_set()
        measured = opened.detail()['recent_bps']
        assert measured == pytest.approx(5*MIB, abs=1)
        if accept:
            clock.now += 25
            opened.continued(clock()+20)
            assert opened.done.wait(1) and opened.snapshot()[3]
            assert opened.detail()['recent_bps'] == measured
    assert bool(opened.error) is not accept
    assert calls == [(0, MIB-1), (599*MIB, 600*MIB-1), (MIB, SHORT_LIMIT-1)]
    assert opened.received == SHORT_LIMIT + MIB
