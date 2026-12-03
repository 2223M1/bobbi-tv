"""Preflight for entering credentials in Kodi's native keyboard."""

import os
import re
import stat
from time import monotonic, sleep
from uuid import uuid4


_LOG_PATH = 'special://logpath/kodi.log'
_WAIT_SECONDS = 0.45
_POLL_SECONDS = 0.015
_MAX_BYTES = 64 * 1024
_HEADER = rb'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} T:\d+ +'
_DEBUG_RECORD = re.compile(rb'(?:^|\n)' + _HEADER + rb'(?:debug|trace) <[^>\r\n]+>: ')
_INFO_RECORD = re.compile(rb'(?:^|\n)' + _HEADER + rb'info <general>: ')


def _log_path(vfs):
    path = vfs.translatePath(_LOG_PATH)
    if (not isinstance(path, str) or '\x00' in path or '://' in path
            or path.startswith(('//', '\\\\')) or not os.path.isabs(path)
            or os.path.basename(path).lower() != 'kodi.log'):
        raise ValueError('Kodi log is not a local file')
    # On Windows, `\foo` is rooted but has no drive; disallow it as well.
    if os.name == 'nt' and not re.match(r'^[A-Za-z]:[\\/]', path):
        raise ValueError('Kodi log has no local drive')
    return os.path.normcase(os.path.normpath(path))


def _regular_identity(info):
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise ValueError('Kodi log identity unavailable')
    return info.st_dev, info.st_ino


def _readback(fd, path, identity, minimum):
    named = os.lstat(path)
    opened = os.fstat(fd)
    if (_regular_identity(named) != identity or _regular_identity(opened) != identity
            or min(named.st_size, opened.st_size) < minimum):
        raise ValueError('Kodi log changed during preflight')
    return opened.st_size


def keyboard_input_allowed():
    """Check actual logging just before showing a credential input, without caching.

    The INFO marker proves readback from the active log, even when DEBUG is
    suppressed. Kodi writes and flushes these records in order. The result is
    a point-in-time check; it cannot guard against a later logging change.
    """
    try:
        import xbmc
        import xbmcvfs

        deadline = monotonic() + _WAIT_SECONDS
        path = _log_path(xbmcvfs)
        identity = _regular_identity(os.lstat(path))  # refuse links and devices
        flags = (os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                 | getattr(os, 'O_NONBLOCK', 0))
        fd = os.open(path, flags)
        try:
            offset = os.lseek(fd, 0, os.SEEK_END)
            _readback(fd, path, identity, offset)
            if monotonic() >= deadline:
                return False
            nonce = 'BobbiInputCheck-' + uuid4().hex
            debug, barrier = nonce + '-debug', nonce + '-info'
            xbmc.log(debug, xbmc.LOGDEBUG)
            xbmc.log(barrier, xbmc.LOGINFO)
            debug_bytes, barrier_bytes = debug.encode('ascii'), barrier.encode('ascii')
            barrier_lines = (barrier_bytes + b'\n', barrier_bytes + b'\r\n')
            recent = bytearray()
            size = offset
            while monotonic() < deadline:
                observed = _readback(fd, path, identity, size)
                if observed - offset > _MAX_BYTES:
                    return False
                pending = observed - offset - len(recent)
                chunk = os.read(fd, pending) if pending else b''
                if len(chunk) != pending:
                    return False
                recent.extend(chunk)
                size = observed
                if debug_bytes in recent or _DEBUG_RECORD.search(recent):
                    return False
                if any(recent.startswith(barrier_lines, m.end()) for m in _INFO_RECORD.finditer(recent)):
                    return (_log_path(xbmcvfs) == path
                            and _readback(fd, path, identity, size) - offset <= _MAX_BYTES
                            and monotonic() < deadline)
                remaining = deadline - monotonic()
                if remaining > 0:
                    sleep(min(_POLL_SECONDS, remaining))
        finally:
            os.close(fd)
    except Exception:
        # Missing or unreadable host state may never fall back to GUI settings.
        # Do not disclose the reason, path, or any part of the log.
        return False
    return False
