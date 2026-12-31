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
    origin: float
    exact: bool
    landing: tuple | None = None
    held_at: float | None = None
    origin_ms: int | None = None
    slider: bool = False

    def held(self, now):
        # Bound one outstanding gesture. Never renew it from the endpoint
        # itself: even a failed demuxer seek can display 100% on stock Kodi.
        return (self.exact and self.held_at is not None and self.at <= now < self.at + 45
                and 0 <= now - self.held_at <= 3)

    def observe_hold(self, now, position, duration, valid):
        if self.held_at is None:
            return
        if not valid or not self.held(now):
            self.held_at = None
        elif self.landing is not None:
            if position != self.landing[1]:
                self.held_at = None
        elif abs(round(position * 1000) - round(duration * 1000)) <= 1 and position > self.origin:
            self.landing = now, position
        elif position > 0 and self.origin_ms is not None and abs(round(position * 1000) - self.origin_ms) <= 1:
            # Kodi computes the offset at the command, up to a decoded
            # frame after our last sample. Align once, then require a hold.
            self.origin, self.origin_ms, self.held_at = position, None, now
        elif position == self.origin and position > 0 and self.origin_ms is None:
            self.held_at = now
        else:
            self.held_at = None

    def accepts(self, now, position, duration):
        # Keep normal bookmarks while the demuxer still shows the old file
        # clock. They cannot prove a later, out-of-order end sample was played.
        if duration - position > min(3, duration * .1):
            self.landing = None
            if position == 0 and self.target >= duration - .001:
                return False  # A paused stock end seek can wrap to zero.
            if abs(position - self.origin) >= 1:
                self.exact = False
                # The player kept going instead of taking this end seek.
                # Future tail motion is measured from its real landing.
                self.target = min(self.target, position)
            return True
        if self.exact:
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
    resume_target: float | None = None
    rolling: bool = False
    trace: bool = False
    position: float = 0.
    duration: float = 0.
    paused: bool = False
    av_started: bool = False
    confirmed: bool = False
    revision: tuple | None = None
    _progress_at: float | None = None
    live: bool = False
    _last_emit: float = 0.
    _moving_since: float | None = None
    _moving_from: float = 0.
    _last_motion: float = 0.
    _advanced: bool = False
    checkpoint: FileProgressCheckpoint | None = None
    _seek: _TailSeek | None = None

    @property
    def has_progress(self):
        return self._progress_at is not None and self.resume_target is None

    def match_av(self, started_at, generation):
        if (not self.av_started and started_at is not None and self.submitted_at <= started_at
                and generation >= self.expected_av):
            self.av_started = True
            return True
        return False

    def gap(self):
        self.live = False
        if self._seek:
            self._seek.held_at = None

    def seek(self, at, revision, target_ms, offset_ms):
        """A native request, not a position sample. Supersede any older intent."""
        matched = self.live and self.revision and self.revision[0] == revision[0]
        self.gap()
        self._seek = None
        if self._progress_at is None:
            return
        elapsed = at - self._progress_at
        # SeekPercentage multiplies the native duration by a float and
        # truncates to whole milliseconds. Do not accept a rounded UI percent.
        total = self.duration * 1000
        exact = (matched and self.av_started and type(target_ms) is int and type(offset_ms) is int
                 and offset_ms > 0 and 0 <= elapsed <= 3
                 and abs(target_ms - total) <= max(1, total * 2**-23)
                 and abs((target_ms - offset_ms) / 1000 - self.position) <= elapsed * 2 + 1)
        target = target_ms / 1000 if type(target_ms) is int else 0.
        if (self.resume_target is not None and self.av_started and type(target_ms) is int
                and type(offset_ms) is int and offset_ms and 0 <= target < self.duration and not exact):
            self.resume_target = target  # A new seek still needs a matching clock, even for a rewind to zero.
        self._seek = _TailSeek(revision, at, target, self.position, exact, held_at=at if exact else None,
                               origin_ms=target_ms - offset_ms if exact else None)

    def pause(self):
        self.gap()
        if self._seek:
            self._seek.exact = False

    def skipped_tail(self, now, revision):
        jump = self._seek
        return bool(jump and jump.exact and jump.revision == revision
                    and (0 <= now - jump.at <= 3 or jump.slider and jump.held(now)))

    def tail_current(self, revision):
        """A newly selected stream cannot consume an earlier seek decision."""
        return self._seek is None or self._seek.revision == revision

    def awaiting_idle(self, now, revision):
        """Keep an early end for one terminal decision, including a possible offer."""
        jump = self._seek
        return (self.finishing(now, revision) or self.skipped_tail(now, revision)
                or bool(jump and jump.revision == revision and jump.held(now)))

    def accept_slider(self, now, revision):
        """The user requested the end in this visit, independent of a future EOF."""
        jump = self._seek
        if jump and jump.revision == revision and jump.held(now) and 0 <= now - jump.at <= 3:
            jump.slider = True

    def confirm_tail(self, now, revision):
        """A recent tail gesture can justify an offer, never playback by itself."""
        jump = self._seek
        return bool(self.av_started and jump and jump.revision == revision
                    and (jump.held(now) or observed_end(jump.target, self.duration, jump.at, now)))

    def at_end(self, now, revision):
        return (self.has_progress and self.live and (revision is None or self.revision is None or self.revision == revision)
                and observed_end(self.position, self.duration, self._last_motion, now))

    def finishing(self, now, revision):
        """An early Ended needs stronger evidence than an already idle player."""
        return self.av_started and self._advanced and self.at_end(now, revision)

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
            self._seek.observe_hold(now, position, duration, observed)
            observed = observed and self._seek.accepts(now, position, duration)
            if observed and self._seek.landing:
                self._seek = None
        if (not observed or paused or self.paused or revision != self.revision
                or duration != self.duration or not self.has_progress):
            self._advanced = False
        elif position != self.position:
            elapsed = now - self._progress_at
            moved = .05 < position - self.position <= elapsed * 2 + .1
            self._advanced = moved and 0 < elapsed <= 3
        self.revision = revision
        self.live = observed and not paused
        if (self.rolling or self.trace or self.resume_target is not None) and not self.confirmed:
            self._track_motion(now, position)
        sample = observed
        if self.resume_target is not None and observed:
            # A matched AV can precede Kodi applying StartOffset. Accept a nearby
            # keyframe or sustained playback, never a lone zero or distant EOF.
            nearby = (position > 0 or self.resume_target == 0) and abs(position - self.resume_target) <= 3
            if nearby or self.confirmed:
                self.resume_target = self._progress_at = None
            else:
                observed = False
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
        if sample:
            # Re-reading a stalled clock keeps the bookmark current but
            # cannot extend the time in which Ended proves completion.
            if self._progress_at is None or position != self.position:
                self._last_motion = now
            self.position, self.duration, self._progress_at = float(position), float(duration), now
            if self.checkpoint and observed:
                checkpoint = self.checkpoint.due(now, position, duration, paused=paused) and not first
        return observed, trigger, checkpoint

    def _track_motion(self, now, position):
        # A Kodi clock may repeat for two or three owner ticks. Measure both
        # elapsed time and progress, resetting on a seek or a longer stall.
        if not self.live:
            self._moving_since = None
        elif (self._moving_since is None or self.paused or self._progress_at is None
              or self.rolling and not self.av_started
              or not 0 <= position - self.position <= now - self._progress_at + 1
              or position == self.position and now - self._last_motion >= .5):
            self._moving_since, self._moving_from = now, position
        elif position > self.position:
            self.confirmed = now - self._moving_since >= 1 and position - self._moving_from >= 1
