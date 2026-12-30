"""Return unused heap pages after large playback bursts on CoreELEC."""
from pathlib import Path
from threading import Lock

from .environment import coreelec

_checking = Lock()


def _anonymous_kib():
    # File-backed images and database pages are reclaimable separately.
    with Path('/proc/self/status').open('rb') as lines:
        for line in lines:
            if line.startswith(b'RssAnon:'):
                return int(line.split()[1])
    raise OSError('Missing RssAnon')


def _release_pages():
    # No allocator settings, replacement libraries or background poller.
    # CDLL releases the GIL while glibc visits the process's free pages.
    import ctypes
    release = ctypes.CDLL(None).malloc_trim
    release.argtypes = (ctypes.c_size_t,)
    release.restype = ctypes.c_int
    release(0)


class IdleHeap:
    """Check from a background worker, never on the player or GUI thread."""
    # On AM6B+ two short starts took a 70–110 MiB working set past 150 MiB.
    # Waiting for a third can miss the next idle window between plays.
    HIGH_KIB = 144 * 1024
    # A 148 MiB post-playback floor plus 184 MiB of file pages left
    # less than 48 MiB for growth between Home checks on the AM6B+.
    GROWTH_KIB = 32 * 1024

    def __init__(self):
        self.threshold = self.HIGH_KIB if coreelec() else None

    def check(self, idle):
        # A switch can briefly expose Home. Neither worker waits for the other.
        if self.threshold is None or not _checking.acquire(blocking=False):
            return
        try:
            current = _anonymous_kib()
            if current < self.threshold:
                # Some allocations outlive the first trim. Follow the low
                # point after they drain so a smaller later burst can qualify.
                self.threshold = max(self.HIGH_KIB, min(self.threshold, current + self.GROWTH_KIB))
                return
            if not idle():
                return
            _release_pages()
            # A large live library can legitimately remain above the floor.
            self.threshold = max(self.HIGH_KIB, _anonymous_kib() + self.GROWTH_KIB)
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
            self.threshold = None  # Optional on hosts without procfs or this allocator.
        finally:
            _checking.release()


class SwitchHeap(IdleHeap):
    # CE2279: 575–589 MiB RSS throughout a 24 s gap, ~165 MiB outside
    # anonymous memory during 4K playback. Reserve this earlier check for
    # large bursts, well above the ~140 MiB anonymous post-stop baseline.
    HIGH_KIB = 256 * 1024


class PlaybackHeap(IdleHeap):
    # One check per advancing playback, independent of a previous switch.
    # With 165–184 MiB of file pages, 224 MiB anonymous leaves 12–31 MiB
    # for further growth within a 420 MiB budget.
    HIGH_KIB = 224 * 1024
