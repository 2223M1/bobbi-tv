"""Profile-bound storage for the two optional TMDb enrichment queues."""
from contextlib import contextmanager
import json
import os

from bobbi_platform.instance_lock import InstanceLock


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
