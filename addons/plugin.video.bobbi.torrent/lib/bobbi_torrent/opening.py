"""Prepare the exact byte ranges Kodi needs from the selected BT video."""
import time
from threading import Event, Lock, Thread

from .backend import BackendError
from .delivery import Delivery, MIB, SHORT_LIMIT
from .http_io import RequestIO

GIB = 1024 * MIB
SMALL_FILE = 2 * MIB
PREFIX = 12 * MIB
STALL_MS = 15000

def current_span(detail):
    spans = detail.get('ranges', {})
    return spans.get('adjacent') or spans.get('tail') or spans.get('head') or {}


def progress_percent(detail, received, target):
    span = detail.get('ranges', {}).get('adjacent')
    if span is None:
        return min(50, 50 * received // max(1, target))
    size = target - received + span['bytes']
    return 50 + min(49, 50 * span['bytes'] // max(1, size))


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


class RangeRead:
    """Bounded measurements of one selected-file HTTP response, never its URL."""
    def __init__(self, clock):
        self.clock, self.start = clock, clock()
        self.first = self.last = self.finished = None
        self.resume_offset = None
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
        if self.resume_offset is not None:
            result['resume_offset'] = self.resume_offset
        if self.first is not None:
            result['first_byte_ms'] = round((self.first - self.start) * 1000)
            if self.last > self.first:
                result['delivery_bps'] = int(self.delivery_rate())
        return result


def _blocks(response, resumable):
    # Requests normally waits for a full 64 KiB block. Timestamp one actual
    # body byte first, then return to bulk reads on this same identity stream.
    read = getattr(getattr(response, 'raw', None), 'read', None)
    if read:
        first = read(1)
        if first:
            yield first
    read1 = getattr(getattr(response, 'raw', None), 'read1', None)
    if resumable and read1:
        # Count bytes as they arrive, including a partial final block if the
        # engine closes before delivering its advertised Content-Length.
        while True:
            block = read1(65536)
            if not block:
                return
            yield block
    yield from response.iter_content(65536)


def read_range(session, url, length, start, end, timeout, check, record, capture=False, recheck=None,
               capture_offset=0):
    from requests.exceptions import ChunkedEncodingError
    from urllib3.exceptions import ProtocolError
    wanted, count, prefix = end - start + 1, 0, bytearray()
    while True:
        span = '{}-{}'.format(start + count, end)
        check()
        with session.get(url, headers={'Range': 'bytes=' + span, 'Accept-Encoding': 'identity'},
                         timeout=timeout, allow_redirects=False, stream=True) as response:
            size = response.headers.get('Content-Length')
            if (response.status_code != 206
                    or response.headers.get('Content-Range') != 'bytes {}/{}'.format(span, length)
                    or size not in (None, str(wanted - count))
                    or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
                raise BackendError('TORRENT_OPENING_RANGE_INVALID', 'preload_error')
            resumable = recheck is not None and size is not None and 'Transfer-Encoding' not in response.headers
            try:
                for block in _blocks(response, resumable):
                    check()
                    count += len(block)
                    if count > wanted:
                        raise BackendError('TORRENT_OPENING_RANGE_INVALID', 'preload_error')
                    if capture and count > capture_offset and len(prefix) < 65536:
                        first = max(0, capture_offset - (count - len(block)))
                        prefix.extend(block[first:first+65536-len(prefix)])
                    if block and record(len(block)) is False:
                        # Only a rolling, optional span may stop early.
                        return bytes(prefix)
            except (ChunkedEncodingError, ProtocolError):
                if not resumable or not 0 < count < wanted:
                    raise
            if count == wanted:
                return bytes(prefix)
        # One suffix only, after a valid nonempty response. Never retry an
        # empty read, an invalid range or an optional extension.
        if not resumable or not count:
            raise BackendError('TORRENT_OPENING_INCOMPLETE', 'preload_error')
        recheck()
        recheck = None


class SelectedOpening:
    """One reader per disjoint span, with independent control IO."""
    def __init__(self, url, length, chunk, deadline, session_factory, clock=time.monotonic):
        from bobbi_core.torrent_startup import continued_buffer_seconds
        self.url, self.length, self.spans = url, length, ranges(length, chunk)
        self.target = sum(end - start + 1 for start, end in self.spans)
        self.deadline, self.session_factory, self.clock = deadline, session_factory, clock
        self.stop, self.done, self.lock = Event(), Event(), Lock()
        self.received, self.error = 0, None
        self.delivery = None
        self.piece_bytes, self.piece_ready, self.head_started = 0, Event(), Event()
        self.piece_ready.set()
        self.ask = Event()
        self.queued, self.reads = clock(), {}
        # Socket idle ceiling only. A prompt must not force a replay.
        self.socket_deadline = deadline + continued_buffer_seconds(
            max(0, deadline - self.queued), reserve=True) + 30
        self.decision, self.base_ready = Event(), False
        self.resume = Event()
        self.resume.set()
        self.thread = Thread(target=self._run, name='bobbi-selected-file-opening')

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, kind, *_):
        self.stop.set()
        self.piece_ready.set()
        self.decision.set()
        with self.lock:
            self.resume.set()
        self.thread.join()
        if kind is None and self.error and self.error.code != 'TORRENT_CANCELLED':
            raise self.error

    def wait(self, seconds):
        (self.done if self.piece_ready.is_set() else self.head_started).wait(seconds)

    def continued(self, deadline):
        with self.lock:
            self.deadline = deadline
            if self.delivery:
                self.delivery.resume(self.clock())
            self.decision.set()

    def _active(self):
        if self.stop.is_set():
            raise BackendError('TORRENT_CANCELLED', 'cancelled')

    def _check_read(self):
        self._active()
        if self.ask.is_set() or self.clock() >= self.deadline:
            # Keep the request open until the owner can decide. The socket
            # watchdog remains able to interrupt cancellation meanwhile.
            self.decision.wait()
            self._active()
            if self.clock() >= self.deadline:
                raise BackendError('TORRENT_BUFFER_TIMEOUT', 'buffer_timeout')

    def _request_recheck(self, stats):
        # Only the owner can verify the selected tuple on its control session.
        # The original deadline, prompt decision and cancellation still apply.
        with self.lock:
            self._active()
            self.resume.clear()
        self.resume.wait()
        with self.lock:
            self._active()
            stats.resume_offset = stats.received

    def _read(self, session, name, start, end, capture_at=None):
        self._check_read()
        probing = name == 'adjacent'
        with self.lock:
            if name not in self.reads:
                self.reads[name] = RangeRead(self.clock)
            stats = self.reads[name]
            stats.finished = None
            idle_limit = max(.001, self.socket_deadline - self.clock())

        def record(size):
            with self.lock:
                stats.record(size)
                self.received += size
                if name == 'head' and stats.received == size:
                    self.head_started.set()
                if not probing:
                    return True
                state = self.delivery.observe(stats.last, stats.received, self.decision.is_set())
                self.target = self.reads['tail'].received + self.delivery.target
                if state == 'ready':
                    self.base_ready = True
                    self.target = self.received
                    return False
            if state == 'slow':
                self.ask.set()
                self.decision.wait()
                self._check_read()
            return True

        try:
            return read_range(session, self.url, self.length, start, end, (3.05, idle_limit),
                              self._check_read, record, capture=name == 'head' or capture_at is not None,
                              capture_offset=0 if capture_at is None else capture_at - start,
                              recheck=None if probing else lambda: self._request_recheck(stats))
        finally:
            with self.lock:
                stats.finished = self.clock()

    def detail(self):
        with self.lock:
            now = self.clock()
            started = self.reads['head'].start if self.reads else now
            result = dict(selected_opening_bytes=self.received, selected_opening_target=self.target,
                          selected_file_bytes=self.length, opening_queue_ms=round((started - self.queued) * 1000),
                          ranges={name: read.detail(now) for name, read in self.reads.items()})
            if self.delivery:
                result['media_bps'] = int(self.delivery.demand)
                result['recent_bps'] = int(self.delivery.rate)
                result['underfed'] = self.delivery.underfed
                if self.piece_bytes:
                    result.update(piece_bytes=self.piece_bytes, minimum_prefix=self.delivery.minimum)
            if self.ask.is_set() and not self.decision.is_set():
                result['slow_source'] = True
            return result

    def _prime(self, session):
        head = self._read(session, 'head', *self.spans[0])
        if len(self.spans) == 2:
            tail, end = self.spans[1]
            offset = None
            if head[4:8] == b'ftyp':
                from .mp4 import movie_header
                duration, offset = movie_header(head, self.length)
            else:
                duration = duration_hint(head)
            capture_at = offset if offset is not None and offset >= tail else None
            sample = self._read(session, 'tail', tail, end, capture_at)
            if capture_at is not None:
                duration, _ = movie_header(sample, self.length, capture_at)
            # The owner can overlap its bounded cache lookup with both reads.
            self.piece_ready.wait()
            self._active()
            if duration or self.piece_bytes:
                self._measure(session, self.length / duration if duration else 0, tail)
        with self.lock:
            self.base_ready = True
            self.target = self.received

    def _measure(self, session, demand, tail):
        head = self.reads['head']
        delivery = Delivery.for_file(demand, head, self.reads['tail'], self.piece_bytes)
        if delivery is None or head.received >= tail:
            return
        with self.lock:
            self.delivery = delivery
            self.target += min(tail, SHORT_LIMIT) - head.received
        # Bound the first request too. Only an explicit continuation can
        # start another chunk. Never overlap the verified EOF interval.
        start = head.received
        while start < tail:
            end = min(tail, SHORT_LIMIT if start < SHORT_LIMIT else start + SHORT_LIMIT)
            self._read(session, 'adjacent', start, end - 1)
            if self.base_ready:
                break
            start = end
            if start < tail and not self.decision.is_set():
                # The bounded response has closed. Wait outside the read,
                # retaining its last measured rate for the decision timer.
                self.decision.wait()
                self._check_read()

    def _run(self):
        try:
            session = self.session_factory()
            try:
                session.trust_env = False
                with RequestIO(session, self._active):
                    self._prime(session)
            finally:
                session.close()
        except BackendError as error:
            self.error = error
        except Exception:
            self.error = BackendError('TORRENT_OPENING_UNAVAILABLE', 'preload_error')
        finally:
            self.done.set()
            self.head_started.set()

    def _tick(self):
        # Run even while the reader is blocked. A trickle must not reset
        # the slow-source decision on each individual byte.
        now = self.clock()
        adjacent = self.reads.get('adjacent')
        if adjacent:
            state = self.delivery.observe(now, adjacent.received, self.decision.is_set())
            if state == 'slow':
                self.ask.set()
            if state == 'ready' and adjacent.received:
                self.base_ready = True

    def snapshot(self):
        finished = self.done.is_set()
        if finished and self.error:
            raise self.error
        with self.lock:
            if not finished and not self.base_ready:
                self._tick()
            return finished or self.base_ready, self.received, self.target, self.base_ready
