"""Return unused heap pages after large playback bursts on CoreELEC."""
from pathlib import Path

from .environment import coreelec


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
    """Checked by the existing Home worker, never by the player or GUI thread."""
    # AM6B+ settled around 110 MiB anonymous after a release. Leave room for
    # another full playback buffer before considering the next one.
    HIGH_KIB = 176 * 1024
    GROWTH_KIB = 48 * 1024

    def __init__(self):
        self.threshold = self.HIGH_KIB if coreelec() else None

    def check(self, idle):
        if self.threshold is None:
            return
        try:
            if _anonymous_kib() < self.threshold or not idle():
                return
            _release_pages()
            # A large live library can legitimately remain above the floor.
            self.threshold = max(self.HIGH_KIB, _anonymous_kib() + self.GROWTH_KIB)
        except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
            self.threshold = None  # Optional on hosts without procfs or this allocator.
