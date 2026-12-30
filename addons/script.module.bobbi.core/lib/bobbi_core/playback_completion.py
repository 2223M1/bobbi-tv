"""Playback evidence for one file. Only the owner can act on Kodi's end event."""
from dataclasses import dataclass
import math


class FileProgressCheckpoint:
    """Rate-limit an existing file writer; a clock sample is never an EOF.

    Each playback owner keeps one in memory. Time is monotonic wall time,
    not media time. Entering pause can checkpoint early, staying paused does
    not repeat it. A backward seek is valid. No timer, threads or persistence.
    """
    def __init__(self):
        self.last_at = self.position = None
        self.paused = False

    def due(self, now, position, duration, *, paused=False):
        if (any(type(v) not in (int, float) or not math.isfinite(v)
                for v in (now, position, duration)) or not 0 <= position <= duration
                or not 0 < duration <= 864000):
            return False
        entering_pause = paused and not self.paused
        self.paused = paused
        if self.last_at is None:
            self.last_at, self.position = now, position
            return entering_pause and position >= 1
        if abs(position - self.position) < 1 or (not entering_pause and now - self.last_at < 30):
            return False
        self.last_at, self.position = now, position
        return True


def observed_end(position, duration, observed_at, now, max_age=3):
    values = (position, duration, observed_at, now, max_age)
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
        return False
    # Three seconds must not include the opening of a short clip.
    return (duration > 0 and 0 < position <= duration + 3
            and duration - position <= min(3, duration * .1)
            and 0 <= now - observed_at <= max_age)


@dataclass(slots=True)
class _TailSeek:
    """Keep the last trusted bookmark until playback advances after a seek."""

    revision: tuple
    at: float
    target: float
    exact: bool
    landing: tuple | None = None

    def settled(self, now, position, duration, before):
        # Kodi can keep reporting the old clock while the seek is in flight.
        # In particular a rewind can still show the *previous* end position.
        elapsed = now - self.at
        if not observed_end(position, duration, now, now):
            if position == 0 and self.target >= duration - .001:
                return False  # Stock Kodi can wrap a paused end seek to zero.
            # The pre-seek clock can keep advancing until Kodi swaps buffers.
            # Clear the guard only at the new target or once the request ages
            # out. A rejected seek must not freeze progress indefinitely.
            if abs(position - self.target) <= elapsed + 1 and (position != before or position == 0):
                return True
            movement = abs(position - before)
            if movement > elapsed * 2 + 1 or elapsed >= 1 and movement >= 1:
                self.exact = False
            return elapsed > 3
        if self.exact or abs(position - self.target) > elapsed + 1:
            return False
        if self.landing is None:
            self.landing = now, position
            return False
        start, initial = self.landing
        return now > start and .05 < position - max(initial, self.target) <= (now - start) * 2 + .1


@dataclass(slots=True, eq=False, kw_only=True)
class PlaybackClock:
    """Evidence for just one matched file. A gap preserves resume, never EOF."""

    submitted_at: float
    expected_av: int = 0
    rolling: bool = False
    trace: bool = False
    position: float = 0.
    duration: float = 0.
    paused: bool = False
    av_started: bool = False
    confirmed: bool = False
    revision: tuple | None = None
    _progress_at: float | None = None
    _end_at: float | None = None
    _last_emit: float = 0.
    _moving_since: float | None = None
    _moving_from: float = 0.
    _last_motion: float = 0.
    _advanced_at: float | None = None
    checkpoint: FileProgressCheckpoint | None = None
    _seek: _TailSeek | None = None

    @property
    def has_progress(self):
        return self._progress_at is not None

    @property
    def live(self):
        return self._end_at is not None

    def match_av(self, started_at, generation):
        if (not self.av_started and started_at is not None and self.submitted_at <= started_at
                and generation >= self.expected_av):
            self.av_started = True
            return True
        return False

    def gap(self):
        self._end_at = None

    def seek(self, at, revision, target_ms, offset_ms):
        """A native request, not a position sample. Supersede any older intent."""
        matched = self.live and self.revision and self.revision[0] == revision[0]
        self.gap()
        self._seek = None
        if not self.has_progress:
            return
        elapsed = at - self._progress_at
        # SeekPercentage multiplies the native duration by a float and
        # truncates to whole milliseconds. Do not accept a rounded UI percent.
        total = self.duration * 1000
        exact = (matched and self.av_started and type(target_ms) is int and type(offset_ms) is int
                 and offset_ms > 0 and 0 <= elapsed <= 3
                 and abs(target_ms - total) <= max(1, total * 2**-23)
                 and abs((target_ms - offset_ms) / 1000 - self.position) <= elapsed * 2 + 1)
        self._seek = _TailSeek(revision, at, target_ms / 1000 if type(target_ms) is int else 0., exact)

    def pause(self):
        self.gap()
        if self._seek:
            self._seek.exact = False

    def skipped_tail(self, now, revision):
        jump = self._seek
        return bool(jump and jump.exact and jump.revision == revision and 0 <= now - jump.at <= 3)

    def at_end(self, now, revision):
        return ((revision is None or self.revision is None or self.revision == revision)
                and observed_end(self.position, self.duration, self._end_at, now))

    def finishing(self, now, revision):
        """An early Ended needs stronger evidence than an already idle player."""
        return (self.av_started and self.at_end(now, revision)
                and observed_end(self.position, self.duration, self._advanced_at, now))

    @staticmethod
    def valid(position, duration):
        return (type(position) in (int, float) and type(duration) in (int, float)
                and 0 <= position <= duration and 0 < duration < 864000)

    def sample(self, now, position, duration, *, paused, revision, first):
        """Return validity, the observer trigger and whether a checkpoint is due."""
        observed = self.valid(position, duration)
        if self._seek:
            if paused or revision != self._seek.revision or observed and duration != self.duration:
                self._seek.exact = False
            if observed and self._seek.settled(now, position, duration, self.position):
                self._seek = None
            else:
                observed = False
        if (not observed or paused or self.paused or revision != self.revision
                or duration != self.duration or not self.has_progress):
            self._advanced_at = None
        elif position != self.position:
            elapsed = now - self._progress_at
            moved = .05 < position - self.position <= elapsed * 2 + .1
            self._advanced_at = now if moved and 0 < elapsed <= 3 else None
        self.revision = revision
        self._end_at = now if observed and not paused else None
        if (self.rolling or self.trace) and not self.confirmed:
            self._track_motion(now, position)
        trigger = None
        if first:
            self._last_emit = now
        elif observed and not self.has_progress:
            trigger = 'TimeUpdate'
        elif paused != self.paused:
            trigger = 'Pause' if paused else 'Unpause'
        elif observed:
            expected = 0. if self.paused else max(0., now - self._progress_at)
            if abs(position - (self.position + expected)) >= 4 or now - self._last_emit >= 10:
                trigger = 'TimeUpdate'
        if trigger:
            self._last_emit = now
        self.paused = paused
        checkpoint = False
        if observed:
            self.position, self.duration, self._progress_at = float(position), float(duration), now
            if self.checkpoint:
                checkpoint = self.checkpoint.due(now, position, duration, paused=paused) and not first
        return observed, trigger, checkpoint

    def _track_motion(self, now, position):
        # A Kodi clock may repeat for two or three owner ticks. Measure both
        # elapsed time and progress, resetting on a seek or a longer stall.
        if not self.live:
            self._moving_since = None
        elif (self._moving_since is None or self.paused or not self.has_progress
              or self.rolling and not self.av_started
              or not 0 <= position - self.position <= now - self._progress_at + 1
              or position == self.position and now - self._last_motion >= .5):
            self._moving_since, self._moving_from, self._last_motion = now, position, now
        elif position > self.position:
            self._last_motion = now
            self.confirmed = now - self._moving_since >= 1 and position - self._moving_from >= 1
