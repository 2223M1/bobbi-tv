"""Resolve per-device profile paths; never assume CE /storage on Android."""
import os
from pathlib import Path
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
    root = Path(xbmcvfs.translatePath('special://profile/addon_data/' + addon_id))
    if not root.is_absolute():
        raise ValueError('Absolute profile path required')
    return root


def installation_root():
    """Kodi shares installed add-ons and their recovery journal across profiles."""
    import xbmcvfs
    work = Path(xbmcvfs.translatePath('special://masterprofile/addon_data/script.bobbi.start'))
    if not work.is_absolute():
        raise ValueError('Absolute installation path required')
    return work


def profile_root(addon_id='script.module.bobbi.platform'):
    """Read the current Kodi ownership boundary without creating directories."""
    return _translated_profile_root(addon_id).resolve()


def profile(addon_id='script.module.bobbi.platform', name=''):
    root = profile_root(addon_id)
    target = (root / name).resolve()
    if target != root and root not in target.parents:
        raise ValueError('Profile path escaped')
    root.mkdir(parents=True, exist_ok=True)
    return target


class ProfileBinding:
    """One instance's captured roots; a switch requires closing that instance.

    This observes Kodi's actual path mapping, not a guessed notification. It
    neither switches profiles nor moves credentials/state to another root.
    """
    ADDONS = ('script.module.bobbi.platform', 'plugin.video.bobbi')

    def __init__(self, resolver=None):
        # _read canonicalizes both default and injected roots exactly once.
        self._resolver = resolver or _translated_profile_root
        self._components = ()
        self._roots = self._read()
        # Refuse a capture spanning a profile change between the two roots.
        if self._roots != self._read():
            raise ValueError('PROFILE_CHANGED')
        self._revoked = False
        if resolver is None and os.name == 'posix':
            # Keep names only. Never cache lstat results or profile validity.
            self._components = tuple(dict.fromkeys(
                str(part) for root in self._roots for part in (*reversed(root.parents), root)
                if part.parent != part))

    def _no_symlinks(self):
        for part in self._components:
            try:
                if S_ISLNK(os.lstat(part).st_mode):
                    return False
            except FileNotFoundError:
                continue  # A profile may not have created both addon directories yet.
        return True

    def _read(self):
        roots = tuple(Path(self._resolver(addon_id)) for addon_id in self.ADDONS)
        # Kodi normally returns canonical siblings. Recheck both translations
        # and every path component, sharing the common prefix once per call.
        if self._components and roots == self._roots and self._no_symlinks():
            return self._roots
        if any(not root.is_absolute() for root in roots):
            raise ValueError('Absolute profile path required')
        return tuple(root.resolve() for root in roots)

    def root(self, addon_id='script.module.bobbi.platform'):
        try:
            return self._roots[self.ADDONS.index(addon_id)]
        except ValueError:
            raise ValueError('Profile root not captured') from None

    def is_current(self):
        # Once observed revoked, A -> B -> A cannot revive A's old leases,
        # UI continuations or phone permissions.
        if self._revoked:
            return False
        # Kodi can change profiles while constructing a ListItem, servicing a
        # callback or waiting on IO, all within a single resident iteration.
        try:
            if self._read() != self._roots:
                self._revoked = True
        except (OSError, ValueError, RuntimeError):
            self._revoked = True
        return not self._revoked

    def require_current(self):
        if not self.is_current():
            raise ValueError('PROFILE_CHANGED')
