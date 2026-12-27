"""Resolve per-device profile paths; never assume CE /storage on Android."""
from contextlib import contextmanager
import os
from threading import local
from stat import S_ISLNK


def file_stamp(path):
    """Cheap invalidation hint. An atomic rename can preserve byte count and timestamp."""
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _translated_profile_root(addon_id):
    """Read the live Kodi mapping; the caller owns canonicalization."""
    import xbmcvfs
    if (type(addon_id) is not str or not addon_id.startswith(('script.', 'plugin.'))
            or 'bobbi' not in addon_id.split('.') or '/' in addon_id or '\\' in addon_id):
        raise ValueError('bobbi addon profile required')
    root = xbmcvfs.translatePath('special://profile/addon_data/' + addon_id)
    if not isinstance(root, str) or not os.path.isabs(root):
        raise ValueError('Absolute profile path required')
    return root


def runtime_registration(path):
    """Read the profile's local endpoint without importing its HTTP client or listener."""
    import json
    from pathlib import Path
    path = Path(path)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 4096:
        raise OSError('bobbi runtime is not ready')
    with path.open('rb') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise OSError('bobbi runtime is not ready')
    data = json.loads(raw.decode('utf-8'))
    if (not isinstance(data, dict) or set(data) != {'port', 'token'}
            or type(data['port']) is not int or not 1024 <= data['port'] <= 65535
            or not isinstance(data['token'], str) or len(data['token']) != 64):
        raise ValueError('Invalid local runtime configuration')
    return data


def installation_root():
    """Kodi shares installed add-ons and their recovery journal across profiles."""
    import xbmcvfs
    from pathlib import Path
    work = Path(xbmcvfs.translatePath('special://masterprofile/addon_data/script.bobbi.start'))
    if not work.is_absolute():
        raise ValueError('Absolute installation path required')
    return work


def profile_root(addon_id='script.module.bobbi.platform'):
    """Read the current Kodi ownership boundary without creating directories."""
    from pathlib import Path
    root = Path(_translated_profile_root(addon_id))
    if not root.is_absolute():
        raise ValueError('Absolute profile path required')
    return root.resolve()


def profile(addon_id='script.module.bobbi.platform', name=''):
    root = profile_root(addon_id)
    target = (root / name).resolve()
    if target != root and root not in target.parents:
        raise ValueError('Profile path escaped')
    root.mkdir(parents=True, exist_ok=True)
    return target


def _ancestors(path):
    parent = os.path.dirname(path)
    if parent != path:
        yield from _ancestors(parent)
        yield path


class ProfileBinding:
    """One instance's captured roots; a switch requires closing that instance.

    This observes Kodi's actual path mapping, not a guessed notification. It
    neither switches profiles nor moves credentials/state to another root.
    """
    ADDONS = ('script.module.bobbi.platform', 'plugin.video.bobbi')

    def __init__(self, resolver=None):
        self._resolver = resolver or _translated_profile_root
        self._tick = local()
        self._components = ()
        names = self._names()
        if resolver is None and os.name == 'posix' and all(
                s == os.path.normpath(s) and not s.startswith('//') for s in names):
            # Kodi normally maps the two roots to absolute siblings. Inspect
            # every path component on *each* observation, shared parents once.
            self._components = tuple(dict.fromkeys(p for root in names for p in _ancestors(root)))
        self._names_at_capture = names
        self._roots = self._canonical(names)
        if self._roots != self._canonical(self._names()):
            raise ValueError('PROFILE_CHANGED')
        self._revoked = False

    def _names(self):
        return tuple(os.fspath(self._resolver(addon)) for addon in self.ADDONS)

    def _no_symlinks(self):
        for part in self._components:
            try:
                if S_ISLNK(os.lstat(part).st_mode):
                    return False
            except FileNotFoundError:
                continue  # A profile may not have created both addon directories yet.
        return True

    def _canonical(self, names):
        if self._components and names == self._names_at_capture and self._no_symlinks():
            return names
        # Noncanonical spellings and live aliases need full resolution,
        # including loop detection. Never compare a symlink by text alone.
        from pathlib import Path
        roots = tuple(map(Path, names))
        if any(not root.is_absolute() for root in roots):
            raise ValueError('Absolute profile path required')
        return tuple(str(root.resolve()) for root in roots)

    def root_name(self, addon_id='script.module.bobbi.platform'):
        try:
            return self._roots[self.ADDONS.index(addon_id)]
        except ValueError:
            raise ValueError('Profile root not captured') from None

    def root(self, addon_id='script.module.bobbi.platform'):
        from pathlib import Path
        return Path(self.root_name(addon_id))

    @contextmanager
    def tick_scope(self):
        """Share only the directory walk on this thread, never the live Kodi mapping."""
        self._tick.checked = False
        try:
            yield
        finally:
            self._tick.checked = None

    def is_current(self):
        # Once observed revoked, A -> B -> A cannot revive A's old leases,
        # UI continuations or phone permissions.
        if self._revoked:
            return False
        # Kodi can change profiles while constructing a ListItem, servicing a
        # callback or waiting on IO, all within a single resident iteration.
        try:
            names = self._names()
            scoped = getattr(self._tick, 'checked', None)
            if scoped and names == self._roots:
                return not self._revoked
            if self._canonical(names) != self._roots:
                self._revoked = True
            elif scoped is False and names == self._roots:
                self._tick.checked = True
        except (OSError, TypeError, ValueError, RuntimeError):
            self._revoked = True
        return not self._revoked

    def require_current(self):
        self._tick.checked = None  # Never reuse a read-side observation for a write.
        if not self.is_current():
            raise ValueError('PROFILE_CHANGED')
