"""Profile-bound storage for the two optional TMDb enrichment queues."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os

from bobbi_core.rail_properties import RailProperties
from bobbi_platform.instance_lock import InstanceLock


def _scope(binding, home):
    return sha256(os.fsencode(binding.root_name('plugin.video.bobbi')) + bytes([home])).hexdigest()


def refresh_scope(window, binding=None):
    """Bind RunPlugin to its profile without exposing a path or requiring a resident."""
    if binding is None:
        from lib.db.cached import request_profile
        binding = request_profile()
    # Successful sibling jobs rotate the public snapshot, so compare only
    # whether the Home owner is still present, never the snapshot revision.
    return _scope(binding, bool(window.getProperty(RailProperties.PUBLIC_VISIT)))


def refresh_cancelled(binding, params):
    """Register once on the invoker thread, before starting any pool workers."""
    import xbmc
    import xbmcgui
    scope = (params or {}).get('scope')
    # Kodi only signals monitors registered at abort time. A wake already
    # posted by the previous profile or a closed Home can arrive later.
    try:
        monitor = xbmc.Monitor()
        if monitor.abortRequested() is True:
            return lambda: True
        window = xbmcgui.Window(10000)
        home = bool(window.getProperty(RailProperties.PUBLIC_VISIT))
    except RuntimeError:
        return lambda: True
    revoked = scope is not None and scope != _scope(binding, home)

    def cancelled():
        nonlocal revoked
        if not revoked:
            try:
                if (monitor.abortRequested() is True or not binding.is_current()
                        or (home and not window.getProperty(RailProperties.PUBLIC_VISIT))):
                    revoked = True
            except RuntimeError:
                revoked = True  # Kodi may already have released the window.
        return revoked
    return cancelled


class MetadataQueue:
    def __init__(self, name, binding=None):
        if name not in ('frontend-metadata', 'season-cards'):
            raise ValueError('Unknown metadata queue')
        if binding is None:
            from lib.db.cached import request_profile
            binding = request_profile()
        self.binding = binding
        self.root = binding.root('plugin.video.bobbi') / name
        self.path = self.root / 'pending.json'

    @contextmanager
    def lock(self, name):
        if not self.binding.is_current():
            yield False
            return
        lease = InstanceLock(self.root / (name + '.lock'))
        try:
            lease.acquire()
        except (BlockingIOError, PermissionError):
            yield False
            return
        try:
            yield self.binding.is_current()
        finally:
            lease.close()

    def read(self, limit):
        try:
            if not self.path.is_symlink() and self.path.stat().st_size <= limit:
                return json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError, RecursionError):
            pass
        return None

    def replace(self, value):
        # Optional work may be dropped on a profile change. Neither the
        # destination nor its lock may be looked up again via special://.
        import tempfile
        fd, temporary = tempfile.mkstemp(prefix='.queue-', dir=self.root)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(value, stream, separators=(',', ':'))
            if not self.binding.is_current():
                return False
            os.replace(temporary, self.path)
            return True
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
