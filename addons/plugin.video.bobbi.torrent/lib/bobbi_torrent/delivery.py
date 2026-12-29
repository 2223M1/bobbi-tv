"""Admission of one selected file. Never use swarm speed or seed counts."""
from collections import deque


MIB = 1024 * 1024
WINDOW = 5
SHORT_WAIT = 18
SLOW_WAIT = 15
SHORT_LIMIT = 24 * MIB


def _at_least(rate, threshold):
    # Monotonic clocks can be days old. Subtractions at exact 70/115%
    # boundaries lose a few nanoseconds.
    return rate >= threshold * (1 - 1e-8)


class Delivery:
    """Measure adjacent bytes in bounded memory, independent of the EOF seek.

    A fast mandatory read pair needs no probe. Otherwise only bytes delivered
    on the adjacent span can prove recovery. The short path is bounded by
    both time and bytes. Only an explicit choice can buy more protection.
    """

    def __init__(self, demand, start, prefix, slow_since=None):
        self.demand, self.start, self.prefix = demand, start, prefix
        self.samples = deque([(start, 0)])
        self.rate = 0
        self.underfed = False
        self.slow_since = start if slow_since is None else slow_since
        self.target = SHORT_LIMIT

    @classmethod
    def for_file(cls, demand, head, tail):
        if not demand:
            return None
        rates = head.delivery_rate(), tail.delivery_rate()
        if _at_least(min(rates), 1.15 * demand):
            return None
        # A lone slow seek is not proof of a slow stream.
        # Only credit the earlier reads up to the point that still leaves
        # a complete adjacent window. Startup/seek latency often dominates.
        slow = None
        if not _at_least(max(rates), .70 * demand):
            slow = max(head.start, tail.finished - (SLOW_WAIT - WINDOW))
        return cls(demand, tail.finished, head.received, slow)

    def _recent(self, now, count):
        # Keep the LAST byte count in each 200 ms bin. Do not smear a
        # burst over a preceding network outage when the window moves.
        q = self.samples
        if len(q) > 1 and int((now - self.start)*5) == int((q[-1][0] - self.start)*5):
            q.pop()
        q.append((now, count))
        edge = now - WINDOW
        while len(q) > 1 and q[1][0] <= edge:
            q.popleft()
        t, previous = q[0]
        if t < edge and len(q) > 1:
            end, value = q[1]
            if end - t <= .5:
                previous += (value - previous) * (edge - t) / (end - t)
        return (count - previous) / min(WINDOW, max(.001, now - self.start))

    def observe(self, now, count, consent):
        """One policy for incoming bytes and idle timer ticks."""
        elapsed = now - self.start
        buffered = self.prefix + count
        self.rate = self._recent(now, count)
        full = buffered >= SHORT_LIMIT
        if now < self.start + WINDOW:
            if not full:
                return 'probe'
            # Byte cap can release a healthy stream early. Underfeed still
            # needs the full window even when this HTTP span is exhausted.
            if _at_least(self.rate, .70 * self.demand):
                return 'ready'
            if not consent:
                return 'hold'
        else:
            if _at_least(self.rate, 1.15 * self.demand):
                return 'ready'
            if _at_least(self.rate, .70 * self.demand):
                self.slow_since = None
                self.target = SHORT_LIMIT
                return 'ready' if elapsed >= SHORT_WAIT or full else 'probe'
            if self.slow_since is None:
                self.slow_since = max(self.start, now - WINDOW)
        if elapsed < SHORT_WAIT and (self.slow_since is None or now < self.slow_since + SLOW_WAIT):
            if not full:
                return 'probe'
            if not consent:
                return 'hold'
        if not count:
            return 'probe'  # an idle socket has a separate timeout
        self.underfed = True
        if not consent:
            return 'slow'
        # Explicitly keeping a weak source: cover the next 150 seconds of
        # deficit with headroom for the more expensive opening scenes. Do
        # not use a single burst to extrapolate a long sustainable rate.
        sustainable = min(self.rate, count / max(.001, elapsed))
        self.target = min(80 * MIB, int((1.35 * self.demand - sustainable) * 150))
        return 'ready' if buffered >= self.target else 'probe'
