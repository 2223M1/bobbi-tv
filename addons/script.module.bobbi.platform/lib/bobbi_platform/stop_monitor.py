"""Owner cancellation plus Kodi abort, without disabling an addon to stop IO."""
import time


class StopMonitor:
    def __init__(self, stopping, monitor, player=None):
        # Kodi registers both objects for callbacks on their creating thread.
        # Workers share the resident's handles and perform read-only probes.
        self.stopping, self.monitor, self.player = stopping, monitor, player

    def abortRequested(self):
        return self.stopping.is_set() or self.monitor.abortRequested()

    def waitForAbort(self, timeout):
        end = time.monotonic() + max(0, timeout)
        while not self.abortRequested():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return False
            # Resident callbacks are pumped by the owner loop. Event.wait wakes
            # on local shutdown immediately, with only a 1 Hz Kodi-abort check.
            if self.stopping.wait(min(1.0, remaining)):
                return True
        return True
