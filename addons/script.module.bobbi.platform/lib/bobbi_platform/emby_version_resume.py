"""Profile-local progress for an observed Emby file, never parent-item UserData.

Strong ETags are resource-scoped validators, not release IDs. The transport
fingerprint also binds the observed resource and exact length. IDs or size
alone never authorize restoring a bookmark after a file replacement.
"""
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import time

from bobbi_core.server_ref import PROVIDERS, identifier
from .libraries import ProfileRegistryGate
from .server_progress import TICKS_PER_SECOND

MAX_RECORDS_PER_SOURCE = 256


def selection_key(meta):
    if (not isinstance(meta, dict) or meta.get('provider') not in PROVIDERS
            or not re.fullmatch('[0-9a-f]{32}', str(meta.get('source_id', '')))
            or not re.fullmatch('[0-9a-f]{64}', str(meta.get('source_generation', '')))):
        return None
    try:
        selection = [identifier(meta[name]) for name in
                     ('server_id', 'user_id', 'item_id', 'media_source_id')]
    except (KeyError, TypeError, ValueError):
        return None
    digest = sha256(json.dumps(selection, separators=(',', ':')).encode()).hexdigest()
    return 'emby_version_resume:' + meta['source_id'] + ':' + digest


def key(meta):
    if (not isinstance(meta, dict) or meta.get('identity_mode') != 'strong_etag'
            or not re.fullmatch('[0-9a-f]{64}', str(meta.get('content_fingerprint', '')))):
        return None
    return selection_key(meta)


def _record(db, record_key):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (record_key,)).fetchone()
    return _parse_record(row[0]) if row else None


def _parse_record(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) and len(raw) <= 1024 else None
    except (ValueError, TypeError):
        return None
    if (not isinstance(value, dict) or set(value) != {
            'fingerprint', 'request_id', 'ticks', 'duration', 'updated'}
            or type(value['ticks']) is not int or not 0 <= value['ticks'] < 2**63
            or type(value['duration']) is not int or not 0 <= value['duration'] < 2**63
            or type(value['updated']) is not int
            or type(value['request_id']) is not str or len(value['request_id']) > 128
            or not re.fullmatch('[0-9a-f]{64}', str(value['fingerprint']))):
        return None
    return value


def last_unfinished(store, meta, ids):
    """One local query for initial focus. Only load() can grant a resume offset."""
    choices = {selection_key(dict(meta, media_source_id=mid)): i for i, mid in enumerate(ids)}
    if None in choices or not 1 <= len(choices) <= MAX_RECORDS_PER_SOURCE:
        return []
    try:
        rows = store.db.execute('SELECT key,value FROM metadata WHERE key IN ('
                                + ','.join('?' for _ in choices) + ')', tuple(choices))
        last = max(((v['updated'], choices[k]) for k, raw in rows if (v := _parse_record(raw))
                    and 0 < v['ticks'] < v['duration']), default=None)
    except (AttributeError, sqlite3.Error):
        return []
    return [last[1]] if last else []


def _apply(root, meta, operation, *, write=False):
    store = ProfileRegistryGate(root).open(read_only=not write, timeout=0.1)
    try:
        return store.run_if_emby_session_current(meta, operation, write=write)
    finally:
        store.close()


def load(root, meta, *, duration_ticks=0, fallback=0.0):
    record_key = key(meta)
    if record_key is None:
        return fallback

    def read(db):
        value = _record(db, record_key)
        if value is None:
            return fallback
        if value['fingerprint'] != meta['content_fingerprint']:
            return 0.0
        ticks = value['ticks']
        durations = [n for n in (duration_ticks, value['duration']) if type(n) is int and n > 0]
        return ticks / TICKS_PER_SECOND if ticks > 0 and all(ticks < n for n in durations) else 0.0

    return _apply(root, meta, read)


def begin(root, meta, request_id):
    record_key = key(meta)
    if record_key is None:
        return False

    def write(db):
        value = _record(db, record_key)
        if value is None or value['fingerprint'] != meta['content_fingerprint']:
            value = dict(fingerprint=meta['content_fingerprint'], request_id='', ticks=0,
                         duration=0, updated=0)
        value.update(request_id=request_id, updated=time.time_ns())
        db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                   (record_key, json.dumps(value, separators=(',', ':'))))
        rows = db.execute('SELECT key,value FROM metadata WHERE key GLOB ?',
                          ('emby_version_resume:' + meta['source_id'] + ':*',)).fetchall()
        if len(rows) > MAX_RECORDS_PER_SOURCE:
            def age(row):
                try:
                    return int(json.loads(row[1]).get('updated', 0))
                except (ValueError, TypeError, AttributeError):
                    return 0
            for old_key, _ in sorted(rows, key=age)[:len(rows) - MAX_RECORDS_PER_SOURCE]:
                db.execute('DELETE FROM metadata WHERE key=?', (old_key,))
        return True

    return _apply(root, meta, write, write=True)


def finish(root, meta, request_id, ticks, duration_ticks, *, eof=False):
    record_key = key(meta)
    if record_key is None or type(ticks) is not int or not 0 <= ticks < 2**63:
        return False
    duration_ticks = duration_ticks if type(duration_ticks) is int and 0 <= duration_ticks < 2**63 else 0

    def write(db):
        value = _record(db, record_key)
        if (value is None or value['fingerprint'] != meta['content_fingerprint']
                or value['request_id'] != request_id):
            return False  # An older terminal cannot replace a later session's progress.
        value.update(ticks=0 if eof or duration_ticks and ticks >= duration_ticks else ticks,
                     duration=duration_ticks, updated=time.time_ns())
        db.execute('UPDATE metadata SET value=? WHERE key=?',
                   (json.dumps(value, separators=(',', ':')), record_key))
        return True

    return _apply(root, meta, write, write=True)
