"""Position corroboration only; never creates EOF or player-control authority."""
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
