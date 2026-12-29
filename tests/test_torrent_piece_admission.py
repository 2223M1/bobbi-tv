"""Numeric delivery traces and in-memory control responses only."""
from threading import Event
from types import SimpleNamespace

import pytest

from test_bobbi_torrent_adapter import Clock, FakeOwner, FILE, HASH, Response, Session, config, status
from bobbi_torrent.backend import Backend, BackendError
from bobbi_torrent.delivery import Delivery, MIB, SHORT_LIMIT
from bobbi_torrent.opening import RangeRead, SelectedOpening
from bobbi_torrent.resolver import Resolver


TOTAL = 661793136
DEMAND = 459571
GEOMETRY = dict(Hash=HASH, Capacity=128*MIB, PiecesLength=16*MIB, PiecesCount=40)


def span(rate, size=MIB):
    return SimpleNamespace(start=-2, finished=0, received=size, delivery_rate=lambda: rate)


@pytest.mark.parametrize('changes,expected', [
    ({}, 16*MIB), (dict(PiecesLength=8*MIB, PiecesCount=79), 8*MIB),
    (dict(PiecesLength=4*MIB, PiecesCount=158), 0), (dict(PiecesLength=True), 0),
    (dict(PiecesCount=41), 0), (dict(Hash='2'*40), 0), (dict(Capacity=16*MIB), 0),
    (dict(PiecesLength='16777216'), 0), (dict(Capacity=None), 0),
])
def test_only_verified_large_geometry_changes_the_prefix(changes, expected):
    data = dict(GEOMETRY, Pieces={'0': {'Completed': True}}, Filled=TOTAL, **changes)
    session = Session([Response(data)])
    backend = Backend(config(auth=dict(username='test', password='test')), session, Clock())
    assert backend.large_piece_bytes(HASH, TOTAL, 90, lambda: None) == expected
    (method, url, options), = session.calls
    assert (method, url) == ('POST', config()['endpoint'] + '/cache')
    assert options['json'] == {'action': 'get', 'hash': HASH}
    assert options['timeout'] == (.25, .25) and not options['allow_redirects']
    assert options['auth'] == ('test', 'test')


@pytest.mark.parametrize('reply', [Response(b'{'), Response([]), Response({}), Response(b'', 404),
                                   Response(dict(GEOMETRY, extra='x'*131072))])
def test_unsupported_or_oversized_cache_has_no_fallback_penalty(reply):
    session = Session([reply])
    backend = Backend(config(), session, Clock())
    assert not backend.large_piece_bytes(HASH, TOTAL, 90, lambda: None)
    assert len(session.calls) == 1 and reply.closed


def test_cache_does_not_swallow_cancellation():
    def cancelled():
        raise BackendError('TORRENT_CANCELLED', 'cancelled')
    backend = Backend(config(), Session([]), Clock())
    with pytest.raises(BackendError, match='TORRENT_CANCELLED'):
        backend.large_piece_bytes(HASH, TOTAL, 90, cancelled)


def test_hot_first_piece_and_distant_eof_cannot_satisfy_the_adjacent_read():
    flow = Delivery.for_file(DEMAND, span(180000), span(180000, 4*MIB), 16*MIB)
    assert flow.minimum == SHORT_LIMIT
    for second in range(1, 45):
        assert flow.observe(second, 537000*second, False) == 'probe'
    assert flow.rate >= 1.15*DEMAND
    assert flow.observe(45, SHORT_LIMIT - MIB, False) == 'ready'


def test_fast_pair_and_missing_duration_still_need_the_verified_boundary():
    fast = span(30*MIB)
    assert Delivery.for_file(DEMAND, fast, fast) is None
    for demand in (0, DEMAND):
        flow = Delivery.for_file(demand, fast, fast, 8*MIB)
        assert flow.minimum == 12*MIB
        assert flow.observe(.4, 10*MIB, False) == 'probe'
        assert flow.observe(.5, 11*MIB, False) == 'ready'
    assert Delivery.for_file(2*MIB, fast, fast, 8*MIB).minimum == 18*MIB
    assert Delivery.for_file(4*MIB, fast, fast, 16*MIB).minimum == SHORT_LIMIT


def test_cross_boundary_gap_is_not_an_instant_prompt_or_an_early_release():
    fast = span(MIB)
    flow = Delivery.for_file(DEMAND, fast, fast, 16*MIB)
    for second in range(1, 31):
        assert flow.observe(second, second*MIB//2, False) == 'probe'
    assert flow.observe(36, 15*MIB, False) == 'probe'
    assert flow.observe(51, 15*MIB, False) == 'slow'
    flow.resume(60)
    assert flow.observe(65, 19*MIB, True) == 'probe'
    # A gap crossing a large block is still charged after consent.
    assert flow.observe(70, 23*MIB, True) == 'probe'
    for second in range(71, 130):
        if flow.observe(second, 23*MIB + (second-70)*MIB, True) == 'ready':
            break
    assert 70 < second < 120


def test_polling_tick_cannot_bypass_the_piece_threshold():
    clock = Clock()
    opening = SelectedOpening('', TOTAL, MIB, 90, None, clock)
    opening.piece_bytes = 16*MIB
    opening.delivery = Delivery.for_file(DEMAND, span(MIB), span(MIB), opening.piece_bytes)
    for kind in ('head', 'tail', 'adjacent'):
        opening.reads[kind] = RangeRead(clock)
    clock.now = 5
    opening.reads['adjacent'].record(537000*5)
    assert not opening.snapshot()[0]
    assert opening.detail()['minimum_prefix'] == SHORT_LIMIT
    assert opening.detail()['piece_bytes'] == 16*MIB


@pytest.mark.parametrize('length,total,lookup', [(TOTAL,TOTAL,True), (TOTAL,None,False),
                                                 (TOTAL,TOTAL-1,False), (24*MIB,TOTAL,False)])
def test_control_lookup_overlaps_opening_and_final_identity_is_preserved(length, total, lookup):
    clock = Clock()
    row = dict(FILE, length=length)
    responses = [Response(GEOMETRY)] if lookup else []
    control = Session(responses + [Response(status(row))])
    backend = Backend(config(), control, clock)
    opening = SelectedOpening('', length, MIB, 90, lambda: Session([]), clock)

    def no_media(session):
        assert opening.piece_ready.is_set() is not lookup
        assert not control.calls
        with opening.lock:
            opening.received = 1
            opening.head_started.set()
        assert opening.piece_ready.wait(1)

    opening._prime = no_media
    backend.selected_opening = lambda *_: opening
    resolver = Resolver(backend, FakeOwner(clock), Session([]), clock)
    assert resolver._seekable_opening(HASH, row, 90, lambda *_: None, total)['file_stats'] == [row]
    assert opening.piece_bytes == (16*MIB if lookup else 0)
    assert len(control.calls) == 1 + int(lookup)
    assert control.calls[-1][1].endswith('/torrents')
    assert not opening.thread.is_alive()


@pytest.mark.parametrize('interruption', ['reader', 'owner', 'late'])
def test_optional_lookup_is_interruptible_without_retry_or_replaying_the_head(interruption):
    clock, started = Clock(), Event()
    owner = FakeOwner(clock)
    row = dict(FILE, length=TOTAL)
    opening = SelectedOpening('', TOTAL, MIB, 90, lambda: Session([]), clock)

    def first_byte(session):
        with opening.lock:
            opening.received = 1
            opening.head_started.set()
        if interruption == 'reader':
            assert started.wait(1)
            raise BackendError('TORRENT_OPENING_RANGE_INVALID', 'preload_error')
        assert opening.piece_ready.wait(1)

    class Control(Session):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            if url.endswith('/cache'):
                started.set()
                if interruption == 'reader':
                    assert opening.done.wait(1)
                elif interruption == 'owner':
                    owner.cancel = True
                else:
                    clock.now = .251
            return response

    opening._prime = first_byte
    control = Control([Response(GEOMETRY), Response(status(row))])
    backend = Backend(config(), control, clock)
    backend.selected_opening = lambda *_: opening
    resolver = Resolver(backend, owner, Session([]), clock)
    if interruption == 'late':
        assert resolver._seekable_opening(HASH, row, 90, lambda *_: None, TOTAL)['file_stats'] == [row]
    else:
        error = 'TORRENT_CANCELLED' if interruption == 'owner' else 'TORRENT_OPENING_RANGE_INVALID'
        with pytest.raises(BackendError, match=error):
            resolver._seekable_opening(HASH, row, 90, lambda *_: None, TOTAL)
    assert not opening.thread.is_alive() and not opening.piece_bytes
    assert sum(url.endswith('/cache') for _, url, _ in control.calls) == 1


def test_single_recovered_chunk_cannot_spend_a_large_streams_deficit():
    # CE2267 in the field: 16 MiB pieces, 38,273,025 bytes in 131 s,
    # R5 = 537395 B/s but 292183 B/s sustained. Waiting resumed at 80 s.
    flow = Delivery.for_file(459571, span(160000), span(260000), 16*MIB)
    for i in range(1,16):
        state = flow.observe(i, 2800000*i//15, False)
    assert state == 'slow'
    flow.resume(15)
    for n in range(16, 127):
        assert flow.observe(n, 2800000 + (n-15)*295350, True) == 'probe'
    end = 2800000 + 111*295350
    for n in range(1,6):
        assert flow.observe(126+n, end+n*537395, True) == 'probe'
    assert flow.rate > 1.15*459571 and flow.target > 60*MIB
    for n in range(1,90):
        if flow.observe(131+n, end+5*537395+n*MIB, True)=='ready':
            break
    assert n < 80
