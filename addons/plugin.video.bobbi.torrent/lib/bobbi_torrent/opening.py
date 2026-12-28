"""Prepare the exact byte ranges Kodi needs from the selected BT video."""
import math
import time
from threading import Event, Lock, Thread

from .backend import BackendError
from .http_io import RequestIO

MIB = 1024 * 1024
GIB = 1024 * MIB
SMALL_FILE = 2 * MIB
PREFIX = 12 * MIB
STALL_MS = 15000
EXTRA_SECONDS = 6


def current_span(detail):
    spans = detail.get('ranges', {})
    return spans.get('extra') or spans.get('tail') or spans.get('head') or {}


def ranges(length, chunk):
    # Kodi FileCache::Seek clamps a near-EOF seek to fileSize - chunkSize.
    tail = max(MIB, chunk) if type(chunk) is int and 0 < chunk <= 4 * MIB else 2 * MIB
    # Warm the container first. One FileCache chunk at EOF covers the
    # demuxer's index seek without buffering a second large video segment.
    prefix = MIB if length <= GIB else min(PREFIX, (length // GIB + 1) * MIB)
    if length <= prefix + tail:
        return ((0, length - 1),)
    return ((0, prefix - 1), (length - tail, length - 1))


def duration_hint(prefix):
    """Optional Matroska Segment/Info from bytes already received; no extra IO."""
    from bobbi_core.matroska_qualification import (
        EBML, SEGMENT, INFO, UnsupportedLayout, vint, floating, uint)
    if not prefix.startswith(b'\x1a\x45\xdf\xa3'):
        return None

    def header(at):
        ident, iw, _ = vint(prefix, at, 4, True)
        size, sw, unknown = vint(prefix, at + iw, 8)
        start = at + iw + sw
        return ident, start, start + size, unknown

    try:
        ident, _, pos, unknown = header(0)
        if ident != EBML or unknown:
            return None
        ident, pos, segment_end, unknown = header(pos)
        if ident != SEGMENT:
            return None
        bound = len(prefix) if unknown else min(len(prefix), segment_end)
        for _ in range(32):
            if pos >= bound:
                break
            ident, start, pos, unknown = header(pos)
            if unknown or pos > bound:
                break
            if ident != INFO:
                continue
            scale, duration, seen = 1_000_000, None, set()
            for _ in range(48):
                if start == pos:
                    seconds = duration * scale / 1e9 if duration else 0
                    return seconds if 1 <= seconds <= 7 * 86400 else None
                field, value, end, unknown = header(start)
                if unknown or end > pos:
                    break
                if field in (0x2ad7b1, 0x4489):
                    if field in seen:
                        return None
                    seen.add(field)
                    if field == 0x4489:
                        duration = floating(prefix[value:end])
                    else:
                        scale = uint(prefix[value:end])
                        if not 0 < scale <= 1_000_000_000:
                            return None
                start = end
            return None
    except (UnsupportedLayout, OverflowError):
        pass
    return None


def extra_prefix(length, duration, rate, remaining, tail_start, prefix=PREFIX):
    """Cover an observed shortfall within the existing bounded buffer stages.

    Limit the optional read by measured selected-file delivery and the time
    left. No swarm count, filename, container extension or unknown duration
    can authorize an open or make a fast file wait.
    """
    if length <= SMALL_FILE or not duration or rate <= 0 or remaining <= 20:
        return 0
    bitrate = length / duration
    if rate >= bitrate:
        return 0
    if length <= GIB:
        # Only bridge an affordable first-minute shortfall, with one second
        # for variable frame sizes. A partial bridge can just delay a stall.
        desired = (bitrate - rate) * min(duration, 60) + bitrate
        extra = math.ceil((desired - prefix) / 65536) * 65536
        limit = min(2 * MIB, rate * EXTRA_SECONDS, tail_start - prefix)
        return extra if 0 < extra <= limit else 0
    desired = min(64 * MIB, (bitrate - rate) * 90 + bitrate * 4, tail_start)
    affordable = rate * (remaining - 15) * .75
    return max(0, int(min(desired - prefix, affordable)) // MIB * MIB)


class RangeRead:
    """Bounded measurements of one selected-file HTTP response, never its URL."""
    def __init__(self, clock):
        self.clock, self.start = clock, clock()
        self.first = self.last = self.finished = None
        self.received = self.initial = 0

    def record(self, size):
        self.last = self.clock()
        if self.first is None:
            self.first, self.initial = self.last, size
        self.received += size

    def delivery_rate(self):
        if self.first is not None and self.last > self.first:
            return (self.received - self.initial) / (self.last - self.first)
        return 0

    def detail(self, now):
        end = now if self.finished is None else self.finished
        last = self.start if self.last is None else self.last
        result = dict(bytes=self.received, elapsed_ms=round((end - self.start) * 1000),
                      idle_ms=round((end - last) * 1000))
        if self.first is not None:
            result['first_byte_ms'] = round((self.first - self.start) * 1000)
            if self.last > self.first:
                result['delivery_bps'] = int(self.delivery_rate())
        return result


def _blocks(response):
    # Requests normally waits for a full 64 KiB block. Timestamp one actual
    # body byte first, then return to bulk reads on this same identity stream.
    read = getattr(getattr(response, 'raw', None), 'read', None)
    if read:
        first = read(1)
        if first:
            yield first
    yield from response.iter_content(65536)


def read_range(session, url, length, start, end, timeout, check, record, capture=False):
    span = '{}-{}'.format(start, end)
    check()
    with session.get(url, headers={'Range': 'bytes=' + span, 'Accept-Encoding': 'identity'},
                     timeout=timeout, allow_redirects=False, stream=True) as response:
        if (response.status_code != 206 or response.headers.get('Content-Range') !=
                'bytes {}/{}'.format(span, length) or
                response.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
            raise BackendError('TORRENT_OPENING_RANGE_INVALID', 'preload_error')
        count, prefix = 0, bytearray()
        for block in _blocks(response):
            check()
            count += len(block)
            if count > end - start + 1:
                raise BackendError('TORRENT_OPENING_RANGE_INVALID', 'preload_error')
            if capture and len(prefix) < 65536:
                prefix.extend(block[:65536-len(prefix)])
            if block:
                record(len(block))
        if count != end - start + 1:
            raise BackendError('TORRENT_OPENING_INCOMPLETE', 'preload_error')
        return bytes(prefix)


class SelectedOpening:
    """One media request per disjoint span, with independent control IO."""
    def __init__(self, url, length, chunk, deadline, session_factory, clock=time.monotonic):
        from bobbi_core.torrent_startup import continued_buffer_seconds
        self.url, self.length, self.spans = url, length, ranges(length, chunk)
        self.target = sum(end - start + 1 for start, end in self.spans)
        self.deadline, self.session_factory, self.clock = deadline, session_factory, clock
        self.stop, self.done, self.lock = Event(), Event(), Lock()
        self.received, self.error = 0, None
        self.extra_exit = None
        self.queued, self.reads = clock(), {}
        # Socket idle ceiling only. A prompt must not force a replay.
        self.socket_deadline = deadline + 30 + continued_buffer_seconds(max(0, deadline - self.queued))
        self.decision, self.base_ready = Event(), False
        self.thread = Thread(target=self._run, name='bobbi-selected-file-opening')

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, kind, *_):
        self.stop.set()
        self.decision.set()
        self.thread.join()
        if kind is None and self.error and self.error.code != 'TORRENT_CANCELLED':
            raise self.error

    def wait(self, seconds):
        self.done.wait(seconds)

    def continued(self, deadline):
        with self.lock:
            self.deadline = deadline
            self.decision.set()

    def _active(self):
        if self.stop.is_set():
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        # Also called by the socket watchdog, including while waiting for
        # headers or a trickling body. Optional reads never ask for more time.
        extra = self.reads.get('extra')
        if extra and extra.finished is None:
            now = self.clock()
            since = extra.start if self.length <= GIB or extra.last is None else extra.last
            if now >= self.deadline or now - since >= EXTRA_SECONDS:
                raise BackendError('TORRENT_EXTRA_TIMEOUT', 'preload_error')

    def _check_read(self):
        self._active()
        if self.clock() >= self.deadline:
            if self.base_ready:
                raise BackendError('TORRENT_EXTRA_TIMEOUT', 'preload_error')
            # Only the owner can extend the deadline. Pause here, keeping the
            # existing response open and the socket watchdog free to cancel.
            self.decision.wait()
            self._active()
            if self.clock() >= self.deadline:
                raise BackendError('TORRENT_BUFFER_TIMEOUT', 'buffer_timeout')

    def _read(self, session, name, start, end):
        self._check_read()
        with self.lock:
            stats = self.reads[name] = RangeRead(self.clock)
            idle_limit = max(.001, self.socket_deadline - stats.start)

        def record(size):
            with self.lock:
                stats.record(size)
                self.received += size

        try:
            return read_range(session, self.url, self.length, start, end, (3.05, idle_limit),
                              self._check_read, record, capture=name == 'head')
        finally:
            with self.lock:
                stats.finished = self.clock()

    def detail(self):
        with self.lock:
            now = self.clock()
            started = self.reads['head'].start if self.reads else now
            return dict(selected_opening_bytes=self.received, selected_opening_target=self.target,
                        selected_file_bytes=self.length, extra_exit=self.extra_exit,
                        opening_queue_ms=round((started - self.queued) * 1000),
                        ranges={name: read.detail(now) for name, read in self.reads.items()})

    def _run(self):
        try:
            session = self.session_factory()
            try:
                session.trust_env = False
                with RequestIO(session, self._active):
                    head = self._read(session, 'head', *self.spans[0])
                    size = self.spans[0][1] + 1
                    rate = self.reads['head'].delivery_rate()
                    if len(self.spans) == 2:
                        self._read(session, 'tail', *self.spans[1])
                    with self.lock:
                        deadline = self.deadline
                    extra = 0
                    if len(self.spans) == 2:
                        now = self.clock()
                        extra = extra_prefix(self.length, duration_hint(head), rate,
                                             deadline - now, self.spans[1][0], size)
                    with self.lock:
                        self.base_ready = True
                        self.target += extra
                    if extra:
                        import requests
                        from urllib3.exceptions import HTTPError
                        try:
                            self._read(session, 'extra', size, size + extra - 1)
                            self.extra_exit = 'complete'
                        except (requests.RequestException, HTTPError, OSError):
                            self._active()  # Back wins over an optional network failure.
                            self.extra_exit = 'unavailable'
                            # Both required ranges were already received in full.
                            # Identity and range-contract errors remain terminal.
            finally:
                session.close()
        except BackendError as error:
            if self.base_ready and error.code == 'TORRENT_EXTRA_TIMEOUT':
                self.extra_exit = 'timeout'
            else:
                self.error = error
        except Exception:
            self.error = BackendError('TORRENT_OPENING_UNAVAILABLE', 'preload_error')
        finally:
            self.done.set()

    def snapshot(self):
        finished = self.done.is_set()
        if finished and self.error:
            raise self.error
        with self.lock:
            return finished, self.received, self.target, self.base_ready
