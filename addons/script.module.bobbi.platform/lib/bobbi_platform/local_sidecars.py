"""Read a bounded, regular sibling inside an already checked local directory."""
import os
import stat

from bobbi_core.catalog_match import NFO_BYTES, parse_nfo


def read_nfo(path):
    try:
        before = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= NFO_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags | getattr(os, 'O_BINARY', 0)), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                return None
            return parse_nfo(stream.read(NFO_BYTES + 1))
    except (OSError, ValueError):
        return None
