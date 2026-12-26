"""Small local profile files owned by the device menus. Never follow redirected targets."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import tempfile


_LIMIT = 32768


def read_plain(path):
    try:
        expected = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(expected.st_mode) or expected.st_size > _LIMIT or expected.st_nlink != 1:
        raise ValueError('UNSAFE_PROFILE_FILE')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags | getattr(os, 'O_BINARY', 0)), 'rb') as stream:
        if not os.path.samestat(expected, os.fstat(stream.fileno())):
            raise ValueError('PROFILE_FILE_CHANGED')
        raw = stream.read(_LIMIT + 1)
    if len(raw) != expected.st_size:
        raise ValueError('PROFILE_FILE_CHANGED')
    return raw


@contextmanager
def _lock(directory):
    # Multiple Kodi script interpreters share neither Python locks nor globals.
    if os.name != 'posix':
        yield
        return
    import fcntl
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        os.fsync(fd)
    finally:
        os.close(fd)


class ProfileFile:
    def __init__(self, profile, name):
        self.path = Path(profile) / name
        if not self.path.is_absolute() or profile not in self.path.parents or '..' in self.path.parts:
            raise ValueError('UNSAFE_PROFILE_PATH')

    def read(self):
        # Also reject symlinked ancestors, including a redirected keymaps folder.
        if self.path.parent.resolve() != self.path.parent:
            raise ValueError('UNSAFE_PROFILE_PATH')
        return read_plain(self.path)

    def replace(self, expected, data, writable):
        """Compare with the exact preview before creating, replacing or removing."""
        if data is not None and (not isinstance(data, bytes) or not 0 < len(data) <= _LIMIT):
            raise ValueError('INVALID_PROFILE_DATA')

        def check():
            if not writable() or self.read() != expected or not writable():
                raise ValueError('PROFILE_FILE_CHANGED')

        check()
        directory = self.path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _lock(directory):
            check()
            if data is None:
                self.path.unlink()
                return
            fd, name = tempfile.mkstemp(dir=directory, prefix='.bobbi-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                check()
                if expected is None:
                    # An unowned file appearing after confirmation wins.
                    os.link(name, self.path)
                else:
                    os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
        if self.read() != data:
            raise OSError('PROFILE_WRITE_UNCONFIRMED')
