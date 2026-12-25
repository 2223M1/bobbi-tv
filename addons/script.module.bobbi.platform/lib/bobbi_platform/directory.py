"""Cooperative cancellation and single submission for Kodi directory listings."""
import time


def directory_cancelled(probe_handle, stopped, clock=time.monotonic, *, cancel_read=None):
    """Sticky, 50ms-throttled directory cancellation probe.

    On Back, Kodi can mark the directory cancelled long before Monitor signals
    shutdown. Probing via an empty batch reads that flag without creating rows.
    Only probe before real rows are posted, never after endOfDirectory.
    """
    next_check = 0.0
    cancelled = False

    def check(*, boundary=False):
        nonlocal next_check, cancelled
        if cancelled or stopped():
            return True
        now = clock()
        if boundary or now >= next_check:
            next_check = now + 0.05
            try:
                cancelled = bool(
                    (cancel_read is not None and cancel_read())
                    or probe_handle() is False
                )
            except RuntimeError:
                cancelled = True  # the listing handle has gone away
        return cancelled

    return check


def publish_rows(submit_items, rows, aborted) -> bool:
    """Submit directory rows once; never probe the handle again after submission."""
    if aborted():
        return False
    try:
        accepted = submit_items(rows)
    except RuntimeError:
        return False
    return accepted is not False and not aborted()


class DirectoryDelivery:
    """One Kodi directory. Never probe after posting rows or repeat a lost completion."""

    def __init__(self, submit, end, stopped, current, *, probe=None):
        self._submit, self._end = submit, end
        self._stopped, self._current = stopped, current
        self._cancelled = directory_cancelled(
            lambda: current() and (probe is None or probe() is not False), stopped)
        self.closed = self.accepted = False

    def cancelled(self, *, boundary=False):
        return self.closed or self._cancelled(boundary=boundary)

    def active(self):
        """Check the owner without touching a Kodi directory handle."""
        return not self._stopped() and self._current()

    def finish(self, succeeded=False, *, completion=None):
        if self.closed:
            return self.accepted
        self.closed = True
        try:
            result = completion() if succeeded and completion else self._end(succeeded)
            self.accepted = succeeded and result is not False
        except RuntimeError:
            # Kodi can destroy the directory while acknowledging completion.
            # Its result is unknown. Do not replay or schedule optional work.
            self.accepted = False
        return self.accepted

    def publish(self, rows, *, completion=None):
        if self.cancelled(boundary=True):
            return self.finish()
        ok = publish_rows(self._submit, rows, lambda: not self.active())
        return self.finish(ok, completion=completion)
