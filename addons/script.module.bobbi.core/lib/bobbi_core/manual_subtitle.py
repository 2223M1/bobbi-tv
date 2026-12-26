"""One user-selected subtitle, bound to its request, source account and exact file."""
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time

EXTENSIONS = frozenset({'.srt', '.ass', '.ssa', '.sub', '.vtt', '.txt'})
ORIGINS = frozenset({'local', 'phone_upload'})
MAX_BYTES = 8 * 1024 * 1024
MAX_AGE_SECONDS = 600.0
MAX_QUERY_BYTES = 4096
_FIELDS = frozenset({'schema', 'request_id', 'origin', 'path', 'sha256', 'bytes', 'issued_at', 'account_scope'})
_READ_CHUNK = 65536


def _valid_request_id(value):
    return type(value) is str and bool(re.fullmatch('[0-9a-f]{32}', value))


def _valid_sha256(value):
    return type(value) is str and bool(re.fullmatch('[0-9a-f]{64}', value))


def _valid_account_scope(value):
    if value is None:
        return None
    from bobbi_core.account_scope import validate_snapshot
    return validate_snapshot(value)


def validated_path(path):
    """Validate a local filesystem path for an explicit manual subtitle file."""
    if (type(path) is not str or not 1 <= len(path) <= 4096
            or '://' in path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)):
        return None
    if not Path(path).is_absolute():
        return None
    suffix = Path(path).suffix.lower()
    if suffix not in EXTENSIONS:
        return None
    return path


def _inspect_file(path):
    clean = validated_path(path)
    if clean is None:
        return None
    try:
        info = os.lstat(clean)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
            return None
        digest = hashlib.sha256()
        total = 0
        with open(clean, 'rb') as handle:
            while True:
                chunk = handle.read(_READ_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    return None
                digest.update(chunk)
        if not 0 < total <= MAX_BYTES:
            return None
        return total, digest.hexdigest()
    except OSError:
        return None


def matches(path, record):
    """Check content immediately before presenting an inspected file to Kodi."""
    return (isinstance(record, dict) and _valid_sha256(record.get('sha256'))
            and type(record.get('bytes')) is int
            and _inspect_file(path) == (record['bytes'], record['sha256']))


def create(path, request_id, *, origin='local', now=None, account_scope=None):
    """Bind an existing local/uploaded subtitle file to one exact playback request."""
    if not _valid_request_id(request_id) or not isinstance(origin, str) or origin not in ORIGINS:
        return None
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now):
        return None
    try:
        scope = _valid_account_scope(account_scope)
    except (ValueError, TypeError, RuntimeError):
        return None
    inspected = _inspect_file(path)
    if inspected is None:
        return None
    size, digest = inspected
    return dict(
        schema=1,
        request_id=request_id,
        origin=origin,
        path=path,
        sha256=digest,
        bytes=size,
        issued_at=float(now),
        account_scope=deepcopy(scope),
    )


def checked(value, request_id, now=None, *, verify_file=True, account_current=None):
    """Validate a manual subtitle envelope against request, age, account, and file digest."""
    if type(value) is str:
        if not 1 <= len(value.encode('utf-8')) <= MAX_QUERY_BYTES:
            return None
        try:
            value = json.loads(value)
        except (ValueError, TypeError, RuntimeError):
            return None
    now = time.time() if now is None else now
    if (type(value) is not dict or set(value) != _FIELDS
            or type(value['schema']) is not int or value['schema'] != 1
            or not _valid_request_id(request_id) or value['request_id'] != request_id
            or not isinstance(value['origin'], str) or value['origin'] not in ORIGINS
            or validated_path(value['path']) != value['path']
            or not _valid_sha256(value['sha256'])
            or type(value['bytes']) is not int or not 0 < value['bytes'] <= MAX_BYTES
            or type(value['issued_at']) not in (int, float)
            or not math.isfinite(value['issued_at'])
            or type(now) not in (int, float) or not math.isfinite(now)
            or not -5.0 <= now - value['issued_at'] <= MAX_AGE_SECONDS):
        return None
    try:
        scope = _valid_account_scope(value['account_scope'])
    except (ValueError, TypeError, RuntimeError):
        return None
    if scope is not None:
        if account_current is not None:
            try:
                if account_current(scope) is not True:
                    return None
            except Exception:
                return None
        elif verify_file:
            # Account-scoped manual subtitle cannot be consumed without current-account proof.
            return None
    if verify_file:
        inspected = _inspect_file(value['path'])
        if inspected is None or inspected != (value['bytes'], value['sha256']):
            return None
    return dict(
        schema=1,
        request_id=value['request_id'],
        origin=value['origin'],
        path=value['path'],
        sha256=value['sha256'],
        bytes=value['bytes'],
        issued_at=float(value['issued_at']),
        account_scope=deepcopy(scope),
    )
