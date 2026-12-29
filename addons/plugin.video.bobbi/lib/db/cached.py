import atexit
import sys
import os
import pickle
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import xbmc
import xbmcaddon
import xbmcgui
from xbmcvfs import translatePath

from bobbi_core.ui_properties import SettingsProperties
from lib.utils.kodi.logging import kodilog

_DEFAULT_ADDON_ID = "plugin.video.bobbi"


def _resolve_addon_id():
    try:
        addon_id = xbmcaddon.Addon().getAddonInfo("id")
        if isinstance(addon_id, str) and addon_id:
            return addon_id
    except Exception:
        pass
    return _DEFAULT_ADDON_ID


def _resolve_addon_data(*, create=False):
    addon_data = translatePath(xbmcaddon.Addon(_DEFAULT_ADDON_ID).getAddonInfo("profile"))
    if create and addon_data:
        # Independent home widgets initialize this cache concurrently on first launch.
        os.makedirs(addon_data, exist_ok=True)
    return addon_data


def _default_sqlite_path(*, create_dir=True):
    addon_data = _resolve_addon_data(create=create_dir)
    addon_id = _resolve_addon_id()
    return os.path.join(addon_data, addon_id + ".cached.sqlite")


def __getattr__(name):
    """Lazily resolve legacy module constants so importing cached.py does zero IO."""
    if name == "ADDON_DATA":
        return _resolve_addon_data(create=False)
    if name == "ADDON_ID":
        return _resolve_addon_id()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

SQLITE_SETTINGS = {
    "journal_mode": "wal",
    "auto_vacuum": "full",
    # A positive cache_size is pages, not KiB. Keep each independently opened
    # profile database within 2 MiB and avoid a per-connection 64 MiB mapping.
    "cache_size": -2048,
    "mmap_size": 0,
    "synchronous": "normal",
}

PERSISTENT_SOURCE_CONFIG_KEYS = (
    "stremio_user_addons",
    "stremio_addons",
    "stremio_catalog_addons",
    "stremio_tv_addons",
    "stremio_subtitle_addons",
    "stremio_bypass_addons",
    "stremio_bypass_addon_list",
    "stremio_addon_aliases",
    "stremio_catalog_aliases",
    "torrentio.providers",
    "nuvio_user_addons",
    "nuvio_addons",
)


def utc_now():
    """Return the current UTC time in the cache's legacy naive format."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def read_playback_detail(profile, key, deadline):
    """Optional, bounded metadata read. Never open the normal cleaning/migrating cache."""
    import time
    from contextlib import closing
    from bobbi_core.runtime_paths import ProfilePath

    if not profile or time.monotonic() >= deadline:
        return None
    try:
        path = Path(ProfilePath('plugin.video.bobbi.cached.sqlite', profile=profile))
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as connection:
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            row = connection.execute(
                'SELECT data, CAST(expires AS TEXT) FROM cached WHERE key=? AND length(data)<=524288',
                (key,)).fetchone()
        if row and datetime.fromisoformat(row[1]) > utc_now() and time.monotonic() < deadline:
            return _BaseCache._load_func(row[0])
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, ImportError,
            EOFError, pickle.UnpicklingError, RecursionError):
        return None


def pickle_hash(obj):
    data = pickle.dumps(obj)
    h = sha256()
    h.update(data)
    return h.hexdigest()


class _BaseCache:
    __instance = None

    _load_func = staticmethod(pickle.loads)
    _dump_func = staticmethod(pickle.dumps)
    _hash_func = staticmethod(pickle_hash)

    def _live(self):
        if not self._revoked:
            try:
                if self._current() is not True:
                    self._revoked = True
            except Exception:
                self._revoked = True
        return not self._revoked

    def _require_current(self):
        if not self._live():
            raise RuntimeError('CACHE_PROFILE_REVOKED')

    @classmethod
    def get_instance(cls):
        if cls.__instance is None:
            cls.__instance = cls()
        return cls.__instance

    def _get(self, key, default=None, hashed_key=False, identifier=""):
        result = self.get(self._generate_key(key, hashed_key, identifier))
        return result if result is not None else default

    def _set(self, key, data, expiry_time, hashed_key=False, identifier=""):
        if expiry_time == timedelta(0):
            return  # Do nothing, as it will expire immediately

        self.set(
            self._generate_key(key, hashed_key, identifier),
            data,
            expiry_time,
        )

    def add_to_list(self, key, item, expires):
        existing_data = self.get_list(key)
        if item in existing_data:
            existing_data.remove(item)
        existing_data.append(item)
        self.set(key, existing_data, expires)

    def get_list(self, key):
        result = self.get(key)
        if result:
            seen = set()
            deduped = []
            for item in reversed(result):
                t = tuple(item)
                if t not in seen:
                    seen.add(t)
                    deduped.append(t)
            deduped.reverse()
            return deduped
        return []

    def close(self):
        pass

    def _generate_key(self, key, hashed_key=False, identifier=""):
        if not hashed_key:
            key = self._hash_func(key)
        if identifier:
            key += identifier
        return key

    def _process(self, obj):
        return obj

    def _prepare(self, s):
        return s


class RuntimeCache:
    _store = {}

    @classmethod
    def set(cls, key, value):
        cls._store[key] = value

    @classmethod
    def get(cls, key):
        return cls._store.get(key)

    @classmethod
    def delete(cls, key):
        if key in cls._store:
            del cls._store[key]

    @classmethod
    def clear(cls):
        cls._store.clear()


class MemoryCache(_BaseCache):
    # Fixed property names bound Kodi Window storage even when writers lose an
    # index update or are stopped between individual atomic property calls.
    _SLOTS = 1024

    def __init__(self, database=None, *, current=lambda: True):
        self._current, self._revoked = current, False
        self._window = xbmcgui.Window(10000)
        resolved = _resolve_addon_id() if database is None else database
        self._database = resolved + "."

    def _property_key(self, key):
        slot = int(sha256(key.encode("utf-8")).hexdigest(), 16) % self._SLOTS
        return SettingsProperties.cache_l1_slot_key(self._database, slot)

    def _generation(self):
        return self._window.getProperty(SettingsProperties.cache_l1_gen_key(self._database))

    def get(self, key, revision=None):
        if not self._live():
            return None
        generation = self._generation()
        data = self._window.getProperty(self._property_key(key))
        if data:
            try:
                stored_key, stored_generation, stored_revision, val, expires = self._load_func(b64decode(data))
                if (stored_key == key and stored_generation == generation
                        and stored_revision == revision and isinstance(expires, datetime)
                        and expires > utc_now()):
                    return val if self._live() else None
            except Exception:
                return None

    def set(self, key, data, expires=timedelta(hours=24)):
        self._set_until(key, data, utc_now() + expires)

    def _set_until(self, key, data, expiry_dt, revision=None):
        """Store an absolute expiry without extending a promoted disk entry."""
        if not self._live():
            return
        generation = self._generation()
        self._add_key_to_index(key)
        try:
            val_to_store = (key, generation, revision, data, expiry_dt)

            blob = self._dump_func(val_to_store)
            if not self._live():
                return
            self._window.setProperty(self._property_key(key), b64encode(blob).decode())
        except Exception as e:
            if not self._live():
                return
            self.delete(key)  # A failed overwrite must not leave the old L1 value.
            kodilog(f"[MemoryCache] Store failed: {type(e).__name__}", level=xbmc.LOGERROR)

    def delete(self, key):
        if not self._live():
            return
        self._remove_key_from_index(key)
        self._window.clearProperty(self._property_key(key))
        # One-release migration: never read legacy unversioned properties.
        self._window.clearProperty(self._database + key)

    def delete_like(self, pattern):
        # Use SQLite itself, including ASCII-only folding, Unicode codepoint
        # wildcards and NUL handling. Bounded local scan, no disk payload reads.
        matcher = sqlite3.connect(":memory:")
        try:
            for key in self._slot_keys():
                if matcher.execute("SELECT ? LIKE ?", (key, pattern)).fetchone()[0]:
                    self.delete(key)
        finally:
            matcher.close()

    def clean_all(self):
        if not self._live():
            return
        self._window.setProperty(SettingsProperties.cache_l1_gen_key(self._database), os.urandom(16).hex())
        for slot in range(self._SLOTS):
            self._window.clearProperty(SettingsProperties.cache_l1_slot_key(self._database, slot))
        keys = self._get_key_index()
        for k in keys:
            self._window.clearProperty(self._database + k)
        self._window.clearProperty(SettingsProperties.cache_l1_index_key(self._database))

    def _slot_keys(self):
        keys = []
        for slot in range(self._SLOTS):
            try:
                raw = self._window.getProperty(SettingsProperties.cache_l1_slot_key(self._database, slot))
                if raw:
                    keys.append(self._load_func(b64decode(raw))[0])
            except Exception:
                pass
        return keys

    def _get_key_index(self):
        try:
            data = self._window.getProperty(SettingsProperties.cache_l1_index_key(self._database))
            if data:
                index = self._load_func(b64decode(data))
                if isinstance(index, (set, list, tuple)):
                    return {key for key in index if isinstance(key, str)}
        except Exception:
            pass
        return set()

    def _save_key_index(self, index):
        try:
            blob = self._dump_func(index)
            self._window.setProperty(SettingsProperties.cache_l1_index_key(self._database), b64encode(blob).decode())
        except Exception:
            pass

    def _add_key_to_index(self, key):
        # Compatibility hook; the bounded slot scan is authoritative. Keeping
        # an unbounded best-effort set would reintroduce a storage leak.
        self._get_key_index()

    def _remove_key_from_index(self, key):
        pass


class HybridCache(_BaseCache):
    def __init__(self, database=None, *, current=lambda: True, strict_reads=False):
        self._current, self._revoked = current, False
        self._strict_reads = strict_reads
        self._db_path = database
        self._require_current()
        # Legacy callers keep their existing default. Search supplies one
        # captured absolute database, including a profile-specific L1 namespace.
        if database is not None:
            path = Path(database)
            if not path.is_absolute() or any(part.is_symlink() for part in (path, *path.parents)):
                raise ValueError('CACHE_PRIVATE_DATABASE_REQUIRED')
        addon_id = _resolve_addon_id()
        namespace = addon_id if database is None else addon_id + '.' + sha256(os.fsencode(database)).hexdigest()
        # Children must observe revocation without retaining their parent.
        owner = weakref.ref(self)
        def current_owner():
            parent = owner()
            return parent is not None and parent._live()
        self.memory = MemoryCache(namespace, current=current_owner)
        self.db = SQLiteCache(current=current_owner, **({} if database is None else {'database': database}))
        self._close_database = weakref.finalize(self, self.db.close)

    def snapshot_lanes(self, keys):
        """Read a discovery bucket without treating uncommitted values as shared hits."""
        if not self._strict_reads:
            for key in keys:
                yield key, self.get(key)
            return
        try:
            yield from self.db._snapshot_lanes(keys, self.get)
        except sqlite3.Error as error:
            raise RuntimeError('CACHE_READ_UNAVAILABLE') from error

    def get(self, key):
        if not self._live():
            return None
        # One indexed singleton SELECT, never a payload read on a healthy L1
        # hit. SQLite commits are the cross-interpreter invalidation authority.
        revision = self.db._revision()
        if self._strict_reads and (revision is None or key in self.db._object_store):
            raise RuntimeError('CACHE_AUTHORITY_UNAVAILABLE')
        if key in self.db._object_store:
            return self.db.get(key)  # failed writes are explicitly local only
        # L1: Memory
        data = self.memory.get(key, revision) if revision is not None else None
        if data is not None:
            return data if self._live() else None

        # L2: Database
        entry = self.db._get_with_expiry(key, strict=self._strict_reads)
        if entry is not None:
            data, expires = entry
            if revision is not None and entry.shared:
                self.memory._set_until(key, data, min(expires, utc_now() + timedelta(minutes=30)), revision)
            return data if self._live() else None
        return None

    def set(self, key, data, expires=timedelta(hours=24)):
        if not self._live():
            return
        # One deadline covers both writes, including time spent serializing L1.
        expiry_dt = utc_now() + expires
        revision = self.db._set_until(key, data, expiry_dt)
        self.memory.delete(key)
        # The token was captured in the same SQLite write transaction.
        if revision is not None:
            self.memory._set_until(key, data, expiry_dt, revision)

    def delete(self, key):
        self.memory.delete(key)
        self.db.delete(key)

    def clear_list(self, key):
        self.set(key, [], expires=timedelta(seconds=1))

    def clean_all(self):
        self.db.clean_all()
        self.memory.clean_all()

    def delete_like(self, pattern):
        self.memory.delete_like(pattern)
        self.db.delete_like(pattern)

    def close(self):
        self._revoked = True
        self._close_database()


class SQLiteCache(_BaseCache):
    class _Entry(tuple):
        def __new__(cls, data, expires, shared=True):
            entry = tuple.__new__(cls, (data, expires))
            entry.shared = shared
            return entry

    def __init__(
        self,
        database=None,
        cleanup_interval=timedelta(minutes=15),
        *, current=lambda: True,
    ):
        self._current, self._revoked = current, False
        self._require_current()
        if database is None:
            database = _default_sqlite_path(create_dir=True)
        self._conn = sqlite3.connect(
            database,
            detect_types=sqlite3.PARSE_DECLTYPES,
            isolation_level=None,
            check_same_thread=False,
        )
        self._cleanup_interval = cleanup_interval
        self._last_cleanup = utc_now()
        self._object_store = {}
        self._lock = threading.Lock()
        try:
            self._initialize_connection()
        except BaseException:
            self._conn.close()
            raise

    def _initialize_connection(self):
        for k, v in SQLITE_SETTINGS.items():
            self._require_current()
            # WAL and auto_vacuum are persistent. Reassigning them can compete
            # with a writer even when a widget only wants to read.
            if k == 'journal_mode' and self._conn.execute('PRAGMA journal_mode').fetchone()[0] == v:
                continue
            if k == 'auto_vacuum' and self._conn.execute('PRAGMA page_count').fetchone()[0]:
                continue  # Changing an existing database would require VACUUM.
            self._conn.execute(f"PRAGMA {k}={v}")
        self._require_current()
        names = ('cached', 'cache_revision', 'cached_revision_insert',
                 'cached_revision_update', 'cached_revision_delete',
                 'idx_cached_expires')
        if (self._conn.execute("SELECT count(*) FROM sqlite_master WHERE name IN (?,?,?,?,?,?)", names).fetchone()[0] == len(names)
                and self._conn.execute("SELECT 1 FROM cache_revision WHERE singleton=1").fetchone()):
            return
        # Only first installation / migration needs a writer. DDL is idempotent
        # when two fresh widgets both observe the missing schema.
        self._conn.execute('BEGIN IMMEDIATE')
        self._require_current()
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS `cached` ("
            "key TEXT PRIMARY KEY NOT NULL, "
            "data BLOB NOT NULL, "
            "expires TIMESTAMP NOT NULL"
            ")"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_cached_expires ON `cached`(expires)")
        self._conn.execute("CREATE TABLE IF NOT EXISTS cache_revision ("
                           "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                           "identity TEXT NOT NULL, revision INTEGER NOT NULL)")
        if not self._conn.execute("SELECT 1 FROM cache_revision WHERE singleton=1").fetchone():
            self._conn.execute("INSERT OR IGNORE INTO cache_revision VALUES(1, lower(hex(randomblob(16))), 0)")
        for operation in ("INSERT", "UPDATE", "DELETE"):
            self._conn.execute("CREATE TRIGGER IF NOT EXISTS cached_revision_" + operation.lower()
                               + " AFTER " + operation + " ON cached BEGIN "
                               "UPDATE cache_revision SET revision=revision+1 WHERE singleton=1; END")
        self._require_current()
        self._conn.commit()
        # Every widget/service imports this cache. Do not compete for a delete
        # transaction at startup; reads independently enforce expiry below.

    def _mutate(self, sql, parameters=()):
        """Fence maintenance/invalidation as well as normal cache publication."""
        try:
            self._require_current()
            self._conn.execute('BEGIN IMMEDIATE')
            self._require_current()
            self._conn.execute(sql, parameters)
            self._require_current()
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _revision(self):
        with self._lock:
            if not self._live():
                return None
            try:
                return self._conn.execute("SELECT identity, revision FROM cache_revision WHERE singleton=1").fetchone()
            except Exception:
                return None  # unavailable authority must never accept shared L1

    def _process(self, obj):
        return self._load_func(obj)

    def _prepare(self, s):
        return self._dump_func(s)

    def get(self, key):
        entry = self._get_with_expiry(key)
        return entry[0] if entry is not None else None

    def _snapshot_lanes(self, keys, read_large):
        # Observe the current revision and the four colliding entries in
        # one statement. Never hold the connection lock across a yield.
        with self._lock:
            self._require_current()
            self.check_clean_up()
            marks = ','.join('?' for _ in keys)
            # Bound the batch at 4 x 256 KiB. Larger records follow the
            # ordinary single-key path, including its revision and L1 checks.
            rows = self._conn.execute(
                'SELECT identity, revision, key, CASE WHEN length(data) <= 262144 THEN data END, '
                'CAST(expires AS TEXT) FROM cache_revision '
                f'LEFT JOIN cached ON key IN ({marks}) WHERE singleton=1', tuple(keys)).fetchall()
            if not rows:
                raise RuntimeError('CACHE_AUTHORITY_UNAVAILABLE')
            local = self._object_store.keys() & keys
            self._require_current()
        # Keep the same lane order and stop decoding after the first match.
        # A failed overwrite, even an expired one, masks the old disk row.
        records = {key: (data, expiry) for _, _, key, data, expiry in rows}
        for key in keys:
            if key in local:
                raise RuntimeError('CACHE_AUTHORITY_UNAVAILABLE')
            value = None
            if key in records:
                self._require_current()
                data, raw = records[key]
                if data is None:
                    yield key, read_large(key)
                    continue
                try:
                    if datetime.fromisoformat(raw) > utc_now():
                        value = self._process(data)
                except Exception as error:
                    raise RuntimeError('CACHE_VALUE_UNAVAILABLE') from error
                self._require_current()
            yield key, value

    def display_values(self, keys):
        """Read a short-lived page of optional presentation records in one snapshot.

        Missing, expired, or malformed rows are misses. Local failed overwrites
        (including expired tombstones) still mask older database values.
        """
        values = dict.fromkeys(keys)
        if not values:
            return values
        with self._lock:
            self._require_current()
            marks = ','.join('?' for _ in values)
            rows = self._conn.execute(
                f"SELECT key, data, CAST(expires AS TEXT) FROM cached WHERE key IN ({marks})",
                tuple(values)).fetchall()
            now = utc_now()
            for key, data, expiry in rows:
                try:
                    if key not in self._object_store and datetime.fromisoformat(expiry) > now:
                        values[key] = self._process(data)
                except Exception as error:
                    kodilog("Invalid display record: " + type(error).__name__, level=xbmc.LOGWARNING)
            for key in values.keys() & self._object_store.keys():
                data, expires = self._object_store[key]
                values[key] = data if expires > now else None
            self._require_current()
        return values

    def public_titles(self, identities=None):
        """Bounded TMDb work records for an offline scan or one directory page.

        Do not read unrelated objects, episode payloads, or stale tombstones.
        Refuse partial alias dictionaries rather than picking a false unique ID.
        """
        import re
        prefix = 'bobbi_frontend_v1:'
        valid = re.compile(r'(movie|tv):([1-9]\d{0,8})')
        if identities is not None:
            keys = [prefix + key[5:] for key in dict.fromkeys(identities)
                    if isinstance(key, str) and key.startswith('tmdb:') and valid.fullmatch(key[5:])]
            if not keys or len(keys) > 32:
                return {}
            where, args = 'key IN (' + ','.join('?' for _ in keys) + ')', keys
        else:
            where = "(key GLOB ? OR key GLOB ?) AND key NOT GLOB ?"
            args = [prefix + 'movie:*', prefix + 'tv:*', prefix + '*:season:*']
        with self._lock:
            self._require_current()
            sizes = self._conn.execute('SELECT key,length(data) FROM cached WHERE ' + where +
                ' AND expires>? LIMIT 2049', [*args, utc_now().isoformat(' ')]).fetchall()
            if (len(sizes) > 2048 or sum(size for _, size in sizes) > 12 * 1024**2
                    or any(size > 512 * 1024 for _, size in sizes)):
                return {}
        result = {}
        for start in range(0, len(sizes), 32):
            keys = [key for key, _ in sizes[start:start + 32]]
            for key, record in self.display_values(keys).items():
                match = valid.fullmatch(key[len(prefix):])
                data = record.get('data') if isinstance(record, dict) else None
                if not match or not isinstance(data, dict) or data.get('id') != int(match[2]):
                    continue
                kind = match[1]
                date = data.get('first_air_date' if kind == 'tv' else 'release_date')
                names = ('name', 'original_name') if kind == 'tv' else ('title', 'original_title')
                names = tuple(data[field] for field in names if isinstance(data.get(field), str)
                              and 1 <= len(data[field]) <= 240)
                poster = data.get('poster_path')
                result['tmdb:' + match[0]] = dict(
                    kind=kind, tmdb_id=int(match[2]), aliases=names,
                    year=int(date[:4]) if isinstance(date, str) and re.fullmatch(r'[12]\d{3}-\d\d-\d\d', date) else None,
                    poster_path=poster if isinstance(poster, str) and re.fullmatch(r'/[A-Za-z0-9_-]{1,128}\.(?:jpg|png|webp)', poster) else None)
        return result

    def _get_with_expiry(self, key, *, strict=False):
        """Read value and absolute expiry together for bounded L1 promotion."""
        with self._lock:
            if not self._live():
                return None
            if key in self._object_store:
                data, expires = self._object_store[key]
                if expires > utc_now():
                    return self._Entry(data, expires, shared=False)
                else:
                    # A failed overwrite may have left a longer-lived old disk
                    # row. Retain a small tombstone until a successful mutation
                    # removes it, so a later read cannot revive that old value.
                    self._object_store[key] = (None, expires)
                    return None
            self.check_clean_up()
            try:
                result = self._conn.execute(
                    "SELECT data, CAST(expires AS TEXT) FROM `cached` WHERE key = ?", (key,)
                ).fetchone()
            except Exception as e:
                if strict:
                    raise RuntimeError('CACHE_READ_UNAVAILABLE') from e
                kodilog(f"Cache read failed: {type(e).__name__}", level=xbmc.LOGERROR)
                return None
            if result:
                try:
                    data, raw_expiry = result
                    expires = datetime.fromisoformat(raw_expiry)
                    if expires > utc_now():
                        value = self._process(data)
                        return self._Entry(value, expires) if self._live() else None
                except Exception as error:
                    if strict:
                        raise RuntimeError('CACHE_VALUE_UNAVAILABLE') from error
                    # No key, payload, exception text or traceback: unpickling
                    # errors can contain user/provider data. Only this row dies.
                    kodilog("Invalid cache row: " + type(error).__name__, level=xbmc.LOGWARNING)
                    try:
                        self._require_current()
                        self._mutate("DELETE FROM cached WHERE key=? AND data=? AND CAST(expires AS TEXT)=?",
                                     (key, data, raw_expiry))
                    except Exception:
                        pass
            return None

    def set(self, key, data, expires):
        self._set_until(key, data, utc_now() + expires)

    def _set_until(self, key, data, expiry_dt):
        """Store the caller's absolute deadline, including a Hybrid L1 write."""
        with self._lock:
            try:
                self._require_current()
                self.check_clean_up()
                blob = sqlite3.Binary(self._prepare(data))
                self._require_current()
                self._conn.execute("BEGIN IMMEDIATE")
                self._require_current()
                self._conn.execute(
                    "INSERT OR REPLACE INTO `cached` (key, data, expires) VALUES(?, ?, ?)",
                    (
                        key,
                        blob,
                        expiry_dt.isoformat(' '),
                    ),
                )
                revision = self._conn.execute("SELECT identity, revision FROM cache_revision WHERE singleton=1").fetchone()
                self._require_current()
                self._conn.commit()
                self._object_store.pop(key, None)
                kodilog(
                    f"Set cache for key '{key}' until {expiry_dt}",
                    level=xbmc.LOGDEBUG,
                )
                return revision
            except Exception as e:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                if not self._live():
                    return None
                # Serialization can fail while SQLite is still writable. In
                # that case invalidate the old persistent value for other
                # connections too. A database that rejects writes may also
                # reject this deletion; only this instance's fallback is then
                # protected from stale disk values, not another interpreter.
                try:
                    self._require_current()
                    self._mutate("DELETE FROM `cached` WHERE key = ?", (key,))
                except Exception:
                    kodilog('Failed cache overwrite could not invalidate disk value', level=xbmc.LOGWARNING)
                kodilog(
                    f"Failed to set cache for key '{key}': {e!s}",
                    level=xbmc.LOGERROR,
                )
                # fallback to raw in‑memory store
                if self._live():
                    self._object_store[key] = (data, expiry_dt)

    def clear_list(self, key):
        """Clear the list stored under the given key."""
        self.set(key, [], timedelta(0))

    def delete(self, key):
        """Remove a single key from the SQLite store."""
        with self._lock:
            if not self._live():
                return
            self._mutate("DELETE FROM `cached` WHERE key = ?", (key,))
            self._object_store.pop(key, None)

    def delete_like(self, pattern):
        """Remove keys matching a pattern from the SQLite store."""
        with self._lock:
            if not self._live():
                return
            # Let SQLite apply exactly the same LIKE rules to fallback keys.
            keys = [key for key in self._object_store
                    if self._conn.execute("SELECT ? LIKE ?", (key, pattern)).fetchone()[0]]
            self._mutate("DELETE FROM `cached` WHERE key LIKE ?", (pattern,))
            for key in keys:
                self._object_store.pop(key, None)

    def _set_version(self, version):
        self._conn.execute(f"PRAGMA user_version={version}")

    @property
    def version(self):
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    @property
    def needs_cleanup(self):
        return self._last_cleanup + self._cleanup_interval < utc_now()

    def clean_up(self):
        if not self._live():
            return False
        try:
            self._mutate(
                "DELETE FROM `cached` WHERE expires <= STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')"
            )
        except RuntimeError:
            if self._live():
                raise
            return False
        except sqlite3.OperationalError as error:
            code = getattr(error, 'sqlite_errorcode', 0) & 255
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            self._last_cleanup = utc_now()
            kodilog('Cache maintenance deferred: database busy', level=xbmc.LOGWARNING)
            return False
        self._last_cleanup = utc_now()
        return True

    def clean_all(self):
        preserved = (
            "stremio_user_addons",
            "stremio_addons",
            "stremio_catalog_addons",
            "stremio_tv_addons",
            "stremio_subtitle_addons",
            "stremio_bypass_addons",
            "stremio_bypass_addon_list",
            "stremio_addon_aliases",
            "stremio_catalog_aliases",
            "torrentio.providers",
            "nuvio_user_addons",
            "nuvio_addons",
        )
        quoted = ", ".join(f"'{k}'" for k in preserved)
        with self._lock:
            if not self._live():
                return
            self._mutate(f"DELETE FROM cached WHERE key NOT IN ({quoted})")
            for key in list(self._object_store):
                if key not in preserved:
                    self._object_store.pop(key, None)

    def check_clean_up(self):
        clean_up = self.needs_cleanup
        if clean_up:
            self.clean_up()
        return clean_up

    def close(self):
        with self._lock:
            self._revoked = True
            self._conn.close()


_request_profile = ContextVar("bobbi_cache_profile", default=None)


def request_profile():
    """Use the caller's original profile, even if a refresh was queued later."""
    from bobbi_platform.paths import ProfileBinding
    return _request_profile.get() or ProfileBinding()


@contextmanager
def cache_profile(binding):
    """A directory and its nested cache users stay with the initiating Kodi profile."""
    token = _request_profile.set(binding)
    try:
        yield
    finally:
        _request_profile.reset(token)


class ProfileBoundCacheProxy(_BaseCache):
    """Zero-IO lazy proxy that binds HybridCache to the active Kodi profile.

    Importing lib.db.cached never calls translatePath, os.makedirs, or
    sqlite3.connect. On first use, the proxy resolves the active profile path,
    creates the directory idempotently, and opens a profile-scoped HybridCache.
    If the active Kodi profile changes later in a reused interpreter, the stale
    backend is closed automatically before binding to the new profile.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._backend = None
        self._bound_key = None
        self._bound_path = None
        self._binding = None

    @property
    def is_initialized(self):
        return self._backend is not None

    @property
    def bound_path(self):
        return self._bound_path

    def _ensure_backend(self):
        with self._lock:
            binding = _request_profile.get()
            if binding is not None:
                if self._backend is not None and binding is self._binding:
                    return self._backend  # The backend itself enforces revocation.
                binding.require_current()
                profile_dir = os.fspath(binding.root(_DEFAULT_ADDON_ID))
                addon_id = _DEFAULT_ADDON_ID
            else:
                profile_dir = _resolve_addon_data(create=False)
                addon_id = _resolve_addon_id()
            target_path = os.path.join(profile_dir, addon_id + ".cached.sqlite")
            norm_key = os.path.normcase(os.path.normpath(target_path))
            if (self._backend is not None and self._binding is binding
                    and self._bound_key == norm_key and self._backend._live()):
                return self._backend
            stale = self._backend
            self._backend = None
            self._bound_key = None
            self._bound_path = None
            if stale is not None:
                try:
                    stale.close()
                except Exception:
                    pass
            if profile_dir:
                os.makedirs(profile_dir, exist_ok=True)
            target_obj = Path(target_path)
            can_isolate = target_obj.is_absolute() and not any(
                part.is_symlink() for part in (target_obj, *target_obj.parents)
            )
            if binding is not None:
                backend = HybridCache(database=target_path, current=binding.is_current)
            else:
                backend = HybridCache(database=target_path) if can_isolate else HybridCache()
            self._binding = binding
            self._backend = backend
            self._bound_key = norm_key
            self._bound_path = target_path
            return backend

    @property
    def db(self):
        return self._ensure_backend().db

    @property
    def memory(self):
        return self._ensure_backend().memory

    def get(self, key):
        return self._ensure_backend().get(key)

    def set(self, key, data, expires=timedelta(hours=24)):
        return self._ensure_backend().set(key, data, expires)

    def delete(self, key):
        return self._ensure_backend().delete(key)

    def delete_like(self, pattern):
        return self._ensure_backend().delete_like(pattern)

    def clean_all(self):
        return self._ensure_backend().clean_all()

    def add_to_list(self, key, item, expires):
        return self._ensure_backend().add_to_list(key, item, expires)

    def get_list(self, key):
        return self._ensure_backend().get_list(key)

    def clear_list(self, key):
        return self._ensure_backend().clear_list(key)

    def close(self):
        with self._lock:
            backend = self._backend
            self._backend = None
            self._bound_key = None
            self._bound_path = None
            self._binding = None
        if backend is not None:
            backend.close()

    def __getattr__(self, name):
        return getattr(self._ensure_backend(), name)


cache = ProfileBoundCacheProxy()
# bobbi.py owns one close per invocation. A service closes at interpreter exit.
if not getattr(sys.modules.get('lib.boot_gate'), 'plugin_cleanup', False):
    atexit.register(cache.close)
