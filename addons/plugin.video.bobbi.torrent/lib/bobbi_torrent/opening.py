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
EXTRA_SECONDS = 6  # maximum idle time, not the budget for a moving read
SMALL_RESERVE_SECONDS = 30
SMALL_RESERVE_BYTES = 16 * MIB


def current_span(detail):
    spans = detail.get('ranges', {})
    return spans.get('reserve') or spans.get('extra') or spans.get('tail') or spans.get('head') or {}


def progress_percent(detail, received, target):
    """Monotonic phase progress even if a slow file needs another range."""
    spans = detail.get('ranges', {})
    for stage, start, width in (('reserve', 75, 25), ('extra', 50, 25)):
        if stage in spans:
            done = spans[stage]['bytes']
            size = target - received + done
            return start + min(width - 1, width * done // max(1, size))
    return min(50, 50 * received // max(1, target))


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
        # A cold swarm often accelerates after the first few pieces. When
        # the whole first-minute deficit won't fit, keep the affordable
        # contiguous portion. Never spend tail/identity time on this read.
        deficit = (bitrate - rate) * min(duration, 60) + bitrate - prefix
        block = 65536
        # Leave room for speed to fall during the probe. Planning the
        # entire wall-clock limit at the initial burst rate can time out
        # a moving read just before the underflow decision.
        budget = min(SMALL_RESERVE_SECONDS / 3, remaining - 15)
        limit = min(SMALL_RESERVE_BYTES, rate * budget, tail_start - prefix)
        return max(0, min(math.ceil(deficit / block), int(limit // block))) * block
    desired = min(64 * MIB, (bitrate - rate) * 90 + bitrate * 4, tail_start)
    affordable = rate * (remaining - 15) * .75
    return max(0, int(min(desired - prefix, affordable)) // MIB * MIB)


def slow_opening(length, duration, reads):
    """Do not rely on one slow handshake or one isolated EOF seek."""
    if not duration or 'head' not in reads or 'tail' not in reads:
        return False
    required = (reads['head'], reads['tail'])
    return (sum(r.finished - r.start for r in required) >= STALL_MS / 1000
            and all(0 < r.delivery_rate() < length / duration for r in required))


def reserve_end(length, duration, reads, tail_start, seconds):
    """Exclusive end of a bounded reserve after three slow measurements."""
    if not slow_opening(length, duration, reads) or 'extra' not in reads:
        return 0
    rate = length / duration
    if not 0 < reads['extra'].delivery_rate() < rate:
        return 0
    probes = [reads[k] for k in ('head', 'tail', 'extra')]
    elapsed = sum(r.finished - r.start for r in probes)
    supply = sum(r.received for r in probes) / elapsed
    if supply >= .8 * rate:
        return 0
    deficit = (rate - supply) * min(300, duration)
    # A short high-bitrate opening can consume more than the file mean.
    # A cold file must still fit the single available extension, even if
    # its throughput never improves. The read itself pauses for consent.
    contiguous = reads['head'].received + reads['extra'].received
    # Metadata and seek latency no longer apply to this adjacent range.
    # Prefer the last sustained read when the swarm is gathering peers.
    last = reads['extra']
    recent = last.received / max(.001, last.finished - last.start)
    affordable = int(max(supply, recent) * max(0, seconds - 15) * .90) // MIB * MIB
    return min(96 * MIB, tail_start, contiguous + affordable,
               math.ceil((deficit + rate * 45) / MIB) * MIB)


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
                    if block:
                        record(len(block))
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
        self.extra_exit = None
        self.queued, self.reads = clock(), {}
        # Socket idle ceiling only. A prompt must not force a replay.
        self.latest = deadline + continued_buffer_seconds(max(0, deadline - self.queued), reserve=True)
        self.socket_deadline = self.latest + 30
        self.decision, self.base_ready = Event(), False
        self.resume = Event()
        self.resume.set()
        self.thread = Thread(target=self._run, name='bobbi-selected-file-opening')

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, kind, *_):
        self.stop.set()
        self.decision.set()
        with self.lock:
            self.resume.set()
        self.thread.join()
        if kind is None and self.error and self.error.code != 'TORRENT_CANCELLED':
            raise self.error

    def wait(self, seconds):
        self.done.wait(seconds)

    def continued(self, deadline):
        with self.lock:
            self.deadline = deadline
            # After one explicit extension an incomplete safety reserve
            # cannot discard the already verified prefix and seek interval.
            if 'reserve' in self.reads:
                self.base_ready = True
            self.decision.set()

    def _active(self):
        if self.stop.is_set():
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        # Also called by the socket watchdog, including while waiting for
        # headers or a trickling body. Optional reads never ask for more time.
        extra = self.reads.get('extra')
        if self.base_ready and extra and extra.finished is None:
            now = self.clock()
            since = extra.start if extra.last is None else extra.last
            exhausted = self.length <= GIB and now - extra.start >= SMALL_RESERVE_SECONDS
            if exhausted or now >= self.deadline or now - since >= EXTRA_SECONDS:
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
                if self.base_ready:
                    raise BackendError('TORRENT_EXTRA_TIMEOUT', 'preload_error')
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
        with self.lock:
            stats = self.reads[name] = RangeRead(self.clock)
            if name == 'reserve':
                self.base_ready = self.decision.is_set()
            idle_limit = max(.001, self.socket_deadline - stats.start)

        def record(size):
            with self.lock:
                stats.record(size)
                self.received += size

        try:
            return read_range(session, self.url, self.length, start, end, (3.05, idle_limit),
                              self._check_read, record, capture=name == 'head' or capture_at is not None,
                              capture_offset=0 if capture_at is None else capture_at - start,
                              recheck=(lambda: self._request_recheck(stats)) if name in ('head', 'tail') else None)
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

    def _prime(self, session):
        """Read mandatory ranges first. Probe and extend only a slow file."""
        head = self._read(session, 'head', *self.spans[0])
        if len(self.spans) == 1:
            with self.lock:
                self.base_ready = True
            return
        prefix = self.spans[0][1] + 1
        tail = self.spans[1][0]
        duration = duration_hint(head)
        capture_at = None
        if head[4:8] == b'ftyp':
            from .mp4 import movie_header
            duration, offset = movie_header(head, self.length)
            if offset is not None and offset >= tail:
                capture_at = offset
        sample = self._read(session, 'tail', *self.spans[1], capture_at=capture_at)
        if capture_at is not None:
            duration, _ = movie_header(sample, self.length, capture_at)
        rate = self.reads['head'].delivery_rate()
        with self.lock:
            extra = extra_prefix(self.length, duration, rate, self.deadline - self.clock(), tail, prefix)
            # When both mandatory reads already show a sustained shortfall,
            # a stalled probe cannot make the file ready for Kodi. Keep the
            # resolver's normal cancellation, deadline and consent checks.
            self.base_ready = not extra or not slow_opening(self.length, duration, self.reads)
            self.target += extra
        if not extra:
            return

        import requests
        from urllib3.exceptions import HTTPError
        try:
            self._read(session, 'extra', prefix, prefix + extra - 1)
        except (requests.RequestException, HTTPError, OSError):
            # Both mandatory ranges succeeded. Only a network failure on
            # the optional probe can be ignored; identity checks still apply.
            self._active()
            if not self.base_ready:
                raise
            self.extra_exit = 'unavailable'
            return
        self.extra_exit = 'complete'

        with self.lock:
            limit = self.deadline if self.decision.is_set() else self.latest
            start = prefix + extra
            end = reserve_end(self.length, duration, self.reads, tail, limit - self.clock())
            if end <= start:
                self.base_ready = True
                return
            # Keep the regular deadline, cancellation and explicit extension.
            self.target += end - start
            self.base_ready = False
        self._read(session, 'reserve', start, end - 1)
        with self.lock:
            self.base_ready = True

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
