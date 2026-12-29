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

    Fast reads inside one large piece may all be cache hits. Only bytes delivered
    on the adjacent span can prove recovery. The short path is bounded by
    both time and bytes. Only an explicit choice can buy more protection.
    """

    def __init__(self, demand, start, prefix, slow_since=None, minimum=0):
        self.demand, self.start, self.prefix = demand, start, prefix
        self.minimum = minimum
        self.samples = deque([(start, 0)])
        self.rate = 0
        self.underfed = False
        self.paused_at = None
        self.slow_since = start if slow_since is None else slow_since
        self.target = SHORT_LIMIT

    @classmethod
    def for_file(cls, demand, head, tail, piece_bytes=0):
        if not demand and not piece_bytes:
            return None
        demand = demand or 0
        # An EOF seek is disjoint. Cross at least one piece boundary from
        # the file start, even if the file begins midway through a piece.
        minimum = 0
        if piece_bytes:
            minimum = min(SHORT_LIMIT, piece_bytes + max(piece_bytes // 2, int(WINDOW * demand)))
        rates = head.delivery_rate(), tail.delivery_rate()
        if head.received >= minimum and _at_least(min(rates), 1.15 * demand):
            return None
        # A lone slow seek is not proof of a slow stream.
        # Only credit the earlier reads up to the point that still leaves
        # a complete adjacent window. Startup/seek latency often dominates.
        slow = None
        if not _at_least(max(rates), .70 * demand):
            slow = max(head.start, tail.finished - (SLOW_WAIT - WINDOW))
        return cls(demand, tail.finished, head.received, slow, minimum)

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

    def resume(self, now):
        """Exclude time stopped by our own cap or the viewer's decision."""
        if self.paused_at is not None:
            pause = now - self.paused_at
            self.samples = deque((at + pause, size) for at, size in self.samples)
            self.start += pause
            self.paused_at = None

    def observe(self, now, count, consent):
        """One policy for incoming bytes and idle timer ticks."""
        elapsed = now - self.start
        buffered = self.prefix + count
        covered = buffered >= self.minimum
        full = buffered >= SHORT_LIMIT
        if self.paused_at is None or consent:
            self.rate = self._recent(now, count)
            if full and not consent:
                self.paused_at = now
        if now < self.start + WINDOW:
            if not full:
                if self.minimum and covered and _at_least(self.rate, 1.15 * self.demand):
                    return 'ready'
                return 'probe'
            # Hitting the request cap cannot spend a cold seek as a sample.
            if _at_least(self.rate, .70 * self.demand):
                return 'ready'
            return 'probe'
        # Once a large-piece stream has starved, a single unblocked piece
        # can make the last five seconds fast while the stream still falls
        # behind overall. Charge the gaps between pieces to the source.
        recovery = self.underfed and consent
        sustainable = min(self.rate, count / elapsed)
        rate = sustainable if recovery and self.minimum else self.rate
        if _at_least(rate, 1.15 * self.demand):
            self.slow_since = None
            return 'ready' if covered else 'probe'

        if not recovery:
            if _at_least(self.rate, .70 * self.demand):
                self.slow_since = None
                return 'ready' if covered and (elapsed >= SHORT_WAIT or full) else 'probe'
            if self.slow_since is None:
                # A late gap at a piece boundary has its own slow interval.
                self.slow_since = now if self.minimum else max(self.start, now - WINDOW)
            if (self.minimum or elapsed < SHORT_WAIT) and now < self.slow_since + SLOW_WAIT:
                return 'probe'
            if not count:
                return 'probe'  # an idle socket has a separate timeout
            self.underfed = True
            if not consent:
                if self.paused_at is None:
                    self.paused_at = now
                return 'slow'

        # Explicit continuation covers a 150 s supply deficit plus a
        # partial-piece margin. Never treat a disjoint EOF read as cover.
        deficit = max(0, 1.35 * self.demand - sustainable)
        self.target = min(80 * MIB, self.minimum + int(deficit * 150))
        return 'ready' if buffered >= self.target else 'probe'
