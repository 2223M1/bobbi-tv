"""Only the captured Kodi profile owns subtitle exports and lookup caches."""
import os
from pathlib import Path


def _no_links(path):
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError('RUNTIME_PATH_SYMLINK')


class ProfilePath(os.PathLike):
    """Resolve a single component once, checking again for symlinks at use."""

    def __init__(self, name, *, profile):
        if not isinstance(name, str) or not name or '/' in name or '\\' in name or name in ('.', '..'):
            raise ValueError('One profile component required')
        base = Path(profile)
        if not base.is_absolute():
            raise ValueError('ABSOLUTE_PROFILE_REQUIRED')
        _no_links(base)
        self.path = base.resolve() / name
        _no_links(self.path)

    def __fspath__(self):
        _no_links(self.path)
        return str(self.path)

    def __str__(self):
        return self.__fspath__()


def configure(profile, *, current=lambda: True):
    """Create a private export directory for this profile only."""
    directory = ProfilePath('subtitle-browser', profile=profile)
    if current() is not True:
        raise ValueError('PROFILE_CHANGED')
    Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    if current() is not True:
        raise ValueError('PROFILE_CHANGED')
    return str(directory)
