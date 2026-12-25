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
