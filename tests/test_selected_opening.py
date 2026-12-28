"""Selected-file timing and waiting decisions under a deterministic local clock."""
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from test_bobbi_torrent_adapter import (Clock, FakeOwner, Session, Response, HASH, FILE,
                                       RID, config, status, _mkv_duration_header)
from bobbi_torrent.backend import Backend, BackendError
from bobbi_torrent.opening import MIB
from bobbi_torrent.owner import Owner
from bobbi_torrent.resolver import Resolver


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
