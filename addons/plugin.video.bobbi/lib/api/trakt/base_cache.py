import ast
import contextlib
from hashlib import sha256
import os
import sqlite3 as database
import time

from xbmcvfs import translatePath

from lib.utils.kodi import utils as _kodi_utils
from lib.utils.kodi.utils import (
    delete_file,
    dialog_ok,
    notification,
    translation,
)

database_timeout = 20

_DB_FILENAMES = {
    "trakt_db": "traktcache.db",
    "lists_db": "lists.db",
    "maincache_db": "maincache.db",
    "paginator_db": "paginator.db",
}


def _resolve_userdata_path():
    override = globals().get("userdata_path")
    if isinstance(override, str) and override:
        return override
    return _kodi_utils.ADDON_PROFILE_PATH


def _resolve_databases_path():
    override = globals().get("databases_path")
    if isinstance(override, str) and override:
        return override
    return os.path.join(_resolve_userdata_path(), "databases/")


def _resolve_database_path_raw():
    override = globals().get("database_path_raw")
    if isinstance(override, str) and override:
        return override
    return os.path.join(_resolve_userdata_path(), "databases")


def _resolve_database_locations():
    override = globals().get("database_locations")
    if isinstance(override, dict):
        return override
    raw_dir = _resolve_database_path_raw()
    return {
        db_name: translatePath(os.path.join(raw_dir, filename))
        for db_name, filename in _DB_FILENAMES.items()
    }


def _resolve_database_location(database_name):
    override = globals().get("database_locations")
    if isinstance(override, dict) and database_name in override:
        return override[database_name]
    filename = _DB_FILENAMES[database_name]
    return translatePath(os.path.join(_resolve_database_path_raw(), filename))


def __getattr__(name):
    """Lazily resolve profile-bound Trakt DB paths so importing base_cache does zero IO."""
    if name == "userdata_path":
        return _resolve_userdata_path()
    if name == "databases_path":
        return _resolve_databases_path()
    if name == "database_path_raw":
        return _resolve_database_path_raw()
    if name == "database_locations":
        return _resolve_database_locations()
    if name in _DB_FILENAMES:
        return _resolve_database_location(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

integrity_check = {
    "trakt_db": ("trakt_data", "watched_status", "progress"),
    "maincache_db": ("maincache",),
    "lists_db": ("lists",),
}

table_creators = {
    "trakt_db": (
        "CREATE TABLE IF NOT EXISTS trakt_data (id text unique, data text)",
        "CREATE TABLE IF NOT EXISTS watched \
(db_type text not null, media_id text not null, season integer, episode integer, last_played text, title text, unique (db_type, media_id, season, episode))",
        "CREATE TABLE IF NOT EXISTS progress \
(db_type text not null, media_id text not null, season integer, episode integer, resume_point text, curr_time text, \
last_played text, resume_id integer, title text, unique (db_type, media_id, season, episode))",
        "CREATE TABLE IF NOT EXISTS watched_status (db_type text not null, media_id text not null, status text, unique (db_type, media_id))",
    ),
    "lists_db": ("CREATE TABLE IF NOT EXISTS lists (id text unique, data text, expires integer)",),
    "maincache_db": (
        "CREATE TABLE IF NOT EXISTS maincache (id text unique, data text, expires integer)",
    ),
    "paginator_db": (
        "CREATE TABLE IF NOT EXISTS paginated_data (id text unique, page_number integer, data text, total_pages integer)",
    ),
}

BASE_GET = "SELECT expires, data FROM %s WHERE id = ?"
BASE_SET = "INSERT OR REPLACE INTO %s(id, data, expires) VALUES (?, ?, ?)"


def make_database(database_name):
    dbcon = database.connect(_resolve_database_location(database_name))
    for command in table_creators[database_name]:
        dbcon.execute(command)
    dbcon.close()


def setup_databases():
    os.makedirs(_resolve_databases_path(), exist_ok=True)
    for database_name, database_location in _resolve_database_locations().items():
        with contextlib.closing(database.connect(database_location)) as dbcon:
            for command in table_creators[database_name]:
                dbcon.execute(command)
            dbcon.commit()


def connect_database(database_name):
    location = _resolve_database_location(database_name)
    if not os.path.isfile(location):
        setup_databases()
    dbcon = database.connect(
        location,
        timeout=database_timeout,
        isolation_level=None,
        check_same_thread=False,
    )
    dbcon.execute("PRAGMA synchronous = OFF")
    dbcon.execute("PRAGMA journal_mode = OFF")
    return dbcon


def get_timestamp(offset=0):
    # Offset is in HOURS multiply by 3600 to get seconds
    return int(time.time()) + (offset * 3600)


def check_databases_integrity():
    def _process(database_name, tables):
        database_location = _resolve_database_location(database_name)
        dbcon = None
        try:
            dbcon = database.connect(database_location)
            for db_table in tables:
                dbcon.execute(command_base % db_table)
        except Exception:
            database_errors.append(database_name)
            if os.path.exists(database_location):
                with contextlib.suppress(BaseException):
                    dbcon.close()
                delete_file(database_location)

    command_base = "SELECT * FROM %s LIMIT 1"
    database_errors = []
    for database_name, tables in integrity_check.items():
        _process(database_name, tables)
    setup_databases()
    if database_errors:
        dialog_ok(
            heading=translation(90432),
            line1=translation(90433) % ", ".join(database_errors),
        )
    else:
        notification(translation(90426), time=3000)


class _ResponseCache:
    """Trakt's public charts and account-specific lists share one storage policy."""
    def __init__(self, dbfile, table):
        self.table = table
        self.dbfile = dbfile

    @staticmethod
    def _row_id(string):
        # Keep the prefix for sync invalidation. Home is shared by all Kodi
        # profiles and cannot be a second store for login-specific responses.
        from lib.api.trakt.trakt_cache import trakt_account_scope
        owner = sha256(repr(trakt_account_scope()).encode()).hexdigest()
        return f"{string}|{owner}"

    def _read(self, row_id):
        try:
            with contextlib.closing(connect_database(self.dbfile)) as db:
                row = db.execute(BASE_GET % self.table, (row_id,)).fetchone()
            if row and row[0] > get_timestamp():
                return ast.literal_eval(row[1])
        except (OSError, ValueError, TypeError, SyntaxError, RecursionError, database.Error):
            return None

    def cached(self, function, string, args, json, expiration):
        row_id = self._row_id(string)
        cached = self._read(row_id)
        if row_id != self._row_id(string):
            return None
        if cached is not None:
            return cached

        result = function(*(args if isinstance(args, list) else (args,)))
        if json:
            result = result.json()
        if result is None or row_id != self._row_id(string):
            return None
        try:
            with contextlib.closing(connect_database(self.dbfile)) as db:
                if row_id != self._row_id(string):
                    return None
                db.execute(BASE_SET % self.table, (row_id, repr(result), get_timestamp(expiration)))
        except (OSError, database.Error):
            pass  # Optional cache failure does not invalidate a live response.
        return result if row_id == self._row_id(string) else None

    def clear(self, prefix=""):
        try:
            with contextlib.closing(connect_database(self.dbfile)) as db:
                if prefix:
                    db.execute(f"DELETE FROM {self.table} WHERE substr(id, 1, ?) = ? OR expires <= ?",
                               (len(prefix), prefix, get_timestamp()))
                else:
                    db.execute(f"DELETE FROM {self.table}")
            return True
        except (OSError, database.Error):
            return False


lists_cache = _ResponseCache("lists_db", "lists")
main_cache = _ResponseCache("maincache_db", "maincache")


def lists_cache_object(function, string, args, json=False, expiration=48):
    return lists_cache.cached(function, string, args, json, expiration)


def cache_object(function, string, args, json=True, expiration=24):
    return main_cache.cached(function, string, args, json, expiration)
