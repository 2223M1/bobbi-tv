"""One bounded history writer for natural episode handoff.

The snapshot is independent of player lifetime. The worker is non-daemon so
normal interpreter exit waits for the existing atomic save. Failed database
operations remain pending on the retained private database; they are retried
by its next commit. No network, GUI, playback or SQLite operations here.
An in-flight personal-file job can retain its own latest complete snapshot;
other requests still have no queue or synchronous personal-file fallback.
"""
from copy import deepcopy
from collections import OrderedDict
from threading import Lock, Thread

_lane = Lock()
_admission = Lock()
_job = None
_databases = OrderedDict()
_MAX_PROFILES = 4


def _evictable():
    return next((root for root, database in _databases.items() if not database.has_pending()), None)


def defer_watched_file(data, *, profile_binding=None):
    """True means admitted, not persisted. Personal callers never fall back.

    Only a newer report for the exact in-flight personal context can replace
    its latest snapshot. Legacy/cross-request overload still returns False.
    """
    global _job
    try:
        from bobbi_platform.paths import profile_root
        # Resolve on the submitting owner's thread, before a switch can make
        # the worker interpret special://profile as a different user's root.
        if profile_binding is not None:
            profile_binding.require_current()
            root = profile_binding.root('plugin.video.bobbi')
        else:
            root = profile_root('plugin.video.bobbi')
        snapshot = deepcopy(data)
        if profile_binding is not None:
            profile_binding.require_current()
    except Exception:
        return False
    key, seq_field = coalescing_identity(snapshot, root, allow_legacy=True)
    with _admission:
        if profile_binding is not None:
            try:
                # Waiting for admission cannot extend a revoked profile lease.
                # Already admitted work still drains its captured root below.
                profile_binding.require_current()
            except Exception:
                return False
        if _job is not None:
            return try_coalesce_jobs((_job,), key, snapshot, seq_field=seq_field)
        if not _lane.acquire(blocking=False):
            return False
        job = dict(root=root, key=key, latest=snapshot, revision=1)
        _job = job
        try:
            if root not in _databases and len(_databases) >= _MAX_PROFILES and _evictable() is None:
                _finish(job)
                return False  # Never evict another profile's pending operations.
            # Publish/start atomically to admission. A failed start cannot
            # strand a later caller that was already told its update was kept.
            thread = Thread(target=_save, args=(job,), name='cinema-history-save', daemon=False)
            thread.start()
        except BaseException as error:
            _finish(job)
            if not isinstance(error, Exception):
                raise
            return False
        return True


def coalescing_identity(snapshot, root, *, allow_legacy=False):
    """Return (coalescing_key, sequence_field) for bounded history revision merging."""
    seq_field = '_file_history_sequence'
    if not isinstance(snapshot, dict):
        return None, seq_field
    key = None
    try:
        from lib.db.file_history import coalescing_key
        key = coalescing_key(snapshot, root)
    except ImportError:
        pass
    if allow_legacy and key is None and not snapshot.get('_pan_file'):
        req_id = snapshot.get('request_id')
        legacy_seq = snapshot.get('_legacy_history_sequence')
        if (isinstance(req_id, str) and len(req_id) == 32
                and type(legacy_seq) is int and legacy_seq > 0):
            key = ('legacy', str(root), req_id)
            seq_field = '_legacy_history_sequence'
    return key, seq_field


def try_coalesce_jobs(jobs, key, snapshot, *, seq_field='_file_history_sequence'):
    """Under caller's admission lock: replace latest snapshot on the matching highest-sequence job."""
    if key is None or not isinstance(snapshot, dict):
        return False
    matches = [item for item in jobs if item is not None and item['key'] == key]
    if not matches:
        return False
    latest = max(matches, key=lambda item: item['latest'].get(seq_field, 0) if isinstance(item.get('latest'), dict) else 0)
    latest_seq = latest['latest'].get(seq_field, 0) if isinstance(latest.get('latest'), dict) else 0
    if snapshot.get(seq_field, 0) <= latest_seq:
        return False
    # Replace the complete incoming observation, including absence of facts.
    # Missing facts revoke; never fill them from the old job.
    latest.update(latest=snapshot, revision=latest['revision'] + 1)
    return True


def prepare_history_snapshot(snapshot):
    """Strip internal coalescing sequence marker before generic persistence."""
    if isinstance(snapshot, dict) and '_legacy_history_sequence' in snapshot:
        snapshot = dict(snapshot)
        snapshot.pop('_legacy_history_sequence', None)
    return snapshot


def drain_coalescing_job(admission, job, persist, finish, *, on_attempt=None):
    """Execute one coalescing job until its latest admitted revision has been attempted."""
    accounted = 0
    try:
        while True:
            with admission:
                snapshot, revision = job['latest'], job['revision']
            try:
                keep_going = persist(prepare_history_snapshot(snapshot))
            finally:
                if on_attempt is not None:
                    with admission:
                        on_attempt(revision - accounted)
                        accounted = revision
            if keep_going is False:
                return
            with admission:
                if job['revision'] == revision:
                    finish(job)
                    return
    finally:
        with admission:
            finish(job)


def _finish(job):
    """Called under admission; never release a successor's lane twice."""
    global _job
    if _job is job:
        _job = None
        _lane.release()


def _diagnose(message):
    try:
        from lib.jacktook.utils import kodilog
        kodilog(message)
    except Exception:
        pass  # A broken diagnostic cannot discard an admitted newer report.


def _save(job):
    root = job['root']

    def persist(snapshot):
        try:
            # Only this worker accesses its private pending journal. IO is
            # outside admission and never re-resolves the active profile.
            from lib.db.pickle_db import PickleDatabase
            from lib.utils.general.utils import set_watched_file
            if root not in _databases:
                if len(_databases) >= _MAX_PROFILES:
                    old = _evictable()
                    if old is None:
                        raise RuntimeError('History profile writers busy')
                    del _databases[old]
                _databases[root] = PickleDatabase(profile_root=root)
            database = _databases[root]
            _databases.move_to_end(root)
            if set_watched_file(snapshot, database=database) is not True:
                _diagnose('[CINEMA-HISTORY] save deferred; original and pending operations preserved')
        except Exception as error:
            _diagnose('[CINEMA-HISTORY] save unavailable: ' + type(error).__name__)
        return True

    drain_coalescing_job(_admission, job, persist, _finish)
