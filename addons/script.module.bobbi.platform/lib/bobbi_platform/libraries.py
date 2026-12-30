"""User-owned Registry storage; pure source contracts live in core."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import secrets
from contextlib import contextmanager

# Compatibility imports are the same objects, not parallel validators/models.
from bobbi_core.server_ref import PROVIDERS as SERVER_PROVIDERS
from bobbi_core.library_contract import (
    MAX_CATALOG_BYTES, MAX_ITEMS, MAX_SOURCES, MAX_DIRECTORY_ITEMS,
    SCHEMES, VIDEO_EXTENSIONS, LibraryError, Item, Source,
    _text, _json, split_location, direct_url, validate_file_metadata,
    vfs_source, import_catalog, validate_source, relative_path,
    joined_path, directory_items,
)


# Allow a worker to overlap a WAL reopen or short edit. Owner-loop probes
# still use zero, and no callback or remote request is ever replayed.
WORKER_WAIT = .08


class RegistryBusy(LibraryError):
    """A different SQLite connection prevented the read or edit."""


class ProfileRegistryGate:
    """One captured profile directory. Writers never share a connection.

    The optional snapshot reader is for short, serialized metadata checks
    on a single Host. No cursor, credential or transaction survives a read.
    """
    def __init__(self, root, current=None):
        self.path = Path(root) / 'libraries.sqlite3'
        self.current = current
        self._reader = self._identity = None
        self._lock = Lock()
        self._closed = False

    @classmethod
    def for_binding(cls, binding):
        return cls(binding.root(), binding.is_current)

    def _check(self):
        if self._closed or self.current and not self.current():
            self._closed = True
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')

    def open(self, *, read_only=False, timeout=None, authorize=False):
        self._check()
        store = Registry(self.path, read_only=read_only or authorize, timeout=timeout, authorize=authorize)
        try:
            self._check()
        except BaseException:
            store.close()
            raise
        return store

    def _file(self):
        Registry.check_path(self.path)
        info = self.path.stat()
        return info.st_dev, info.st_ino

    def sample(self, read, *, authorize=False):
        """Reuse a connection, never a transaction or a previous grant."""
        with self._lock:
            self._check()
            identity = self._file(), authorize
            if identity != self._identity:
                self._release()
                self._reader = Registry(self.path, read_only=True, shared=True,
                                        authorize=authorize, timeout=WORKER_WAIT if authorize else 0)
                self._identity = identity
            elif authorize:
                self._reader._authorize()
            try:
                value = read(self._reader)
            finally:
                if authorize:
                    self._reader.db.rollback()
            self._check()
            if identity[0] != self._file():
                self._release()
                raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            return value

    def release_reader(self):
        with self._lock:
            self._release()

    def _release(self):
        if self._reader is not None:
            self._reader.close()
            self._reader = self._identity = None

    def close(self):
        with self._lock:
            self._closed = True
            self._release()


class Registry:
    """SQLite serializes local UI edits; removal never contacts the source."""
    @staticmethod
    def _storage_error(error):
        # Older Kodi Python builds lack sqlite_errorcode. Only an actual
        # SQLite lock can be retried; corrupt or missing storage stays invalid.
        if isinstance(error, sqlite3.OperationalError):
            code = getattr(error, 'sqlite_errorcode', None)
            if code is not None:
                busy = (code & 0xff) in (5, 6)
            else:
                busy = str(error).partition(':')[0].lower() in (
                    'database is locked', 'database table is locked', 'database schema is locked')
            if busy:
                return RegistryBusy('STORAGE_UNAVAILABLE')
        return LibraryError('STORAGE_UNAVAILABLE')

    @staticmethod
    def check_path(path):
        if any(p.is_symlink() for p in (path, *path.parents)) or any(
                Path(str(path) + suffix).is_symlink() for suffix in ('-wal', '-shm', '-journal')):
            raise LibraryError('STORAGE_UNSAFE')

    def __init__(self, path, *, read_only=False, timeout=None, shared=False, authorize=False):
        self.path = Path(path)
        self.read_only = read_only
        self._wal = False
        self.check_path(self.path)
        self.db = None
        eff_timeout = (0 if read_only else 1) if timeout is None else timeout
        try:
            if read_only:
                # Owner-loop observation cannot initialize/migrate storage or
                # wait behind a writer unless caller passes an explicit small timeout.
                mode = 'rw' if authorize else 'ro'
                options = {'check_same_thread': False} if shared else {}
                self.db = sqlite3.connect(self.path.absolute().as_uri() + '?mode=' + mode,
                                          uri=True, timeout=eff_timeout, **options)
                if authorize:
                    self._authorize()
                    return
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if not self.path.exists():
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                self.db = sqlite3.connect(str(self.path), timeout=eff_timeout)
                self.db.execute('PRAGMA secure_delete=ON')
            version, missing = self._schema()
            if version == 0 or missing:
                if read_only:
                    raise LibraryError('STORAGE_UNAVAILABLE')
                with self.db:
                    self._begin()
                    # Another opener may have initialized it while we waited.
                    version, missing = self._schema()
                    for name, key, value in missing:
                        self.db.execute('CREATE TABLE {} ({} TEXT PRIMARY KEY, {} TEXT NOT NULL)'.format(
                            name, key, value))
                    if version == 0:
                        self.db.execute('PRAGMA user_version=1')
        except LibraryError:
            if self.db is not None:
                self.db.close()
            raise
        except (OSError, sqlite3.Error) as error:
            if self.db is not None:
                self.db.close()
            raise self._storage_error(error) from None

    def _authorize(self):
        # A WAL snapshot alone can hide a pending logout. Take the writer
        # reservation before every check, then expose only a read-only handle.
        try:
            self.db.execute('PRAGMA query_only=OFF')
            try:
                self.db.execute('BEGIN IMMEDIATE')
            finally:
                self.db.execute('PRAGMA query_only=ON')
            # A new writer can migrate the same inode. Check the format on
            # each grant and only inspect columns again after a schema edit.
            if self.db.execute('PRAGMA user_version').fetchone() != (1,):
                raise LibraryError('UNKNOWN_STORAGE_VERSION')
            revision = self.db.execute('PRAGMA schema_version').fetchone()[0]
            if revision != getattr(self, '_checked_schema', None):
                if self._schema()[1]:
                    raise LibraryError('STORAGE_UNAVAILABLE')
                self._checked_schema = revision
        except LibraryError:
            self.db.rollback()
            raise
        except sqlite3.Error as error:
            self.db.rollback()
            raise self._storage_error(error) from None

    def _begin(self, write=True):
        # A read of a pre-WAL v1 profile, even through a writable handle,
        # must not mutate the database header or request a writer lock.
        if write and not self._wal:
            if self.read_only or self.db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                raise LibraryError('STORAGE_UNAVAILABLE')
            self._wal = True
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')

    def _schema(self):
        """Validate locally without turning every scope/job read into a writer."""
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1):
            raise LibraryError('UNKNOWN_STORAGE_VERSION')
        tables = dict(self.db.execute("SELECT name,type FROM sqlite_master WHERE name IN "
            "('sources','metadata','pan_directories')").fetchall())
        missing = []
        for name, key, value in (('sources', 'id', 'record'), ('metadata', 'key', 'value'),
                                 ('pan_directories', 'id', 'record')):
            if name not in tables:
                # The directory extension may be absent in an older v1 file;
                # missing core tables are not an empty registry to recreate.
                if version == 1 and name != 'pan_directories':
                    raise LibraryError('STORAGE_UNAVAILABLE')
                missing.append((name, key, value))
            elif (tables[name] != 'table' or
                  self.db.execute('PRAGMA table_info('+name+')').fetchall() != [
                      (0, key, 'TEXT', 0, None, 1), (1, value, 'TEXT', 1, None, 0)]):
                raise LibraryError('STORAGE_UNAVAILABLE')
        return version, missing

    def close(self):
        self.db.close()

    @staticmethod
    def _read(raw):
        if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_CATALOG_BYTES * 2:
            raise LibraryError('INVALID_SOURCE')
        value = _json(raw)
        try:
            if (not isinstance(value, dict)
                    or not {'id', 'name', 'kind', 'location', 'username', 'password', 'items'} <= set(value)
                    or set(value) - {'id', 'name', 'kind', 'location', 'username', 'password', 'items', 'metadata'}
                    or not isinstance(value['items'], list) or len(value['items']) > MAX_ITEMS):
                raise LibraryError('INVALID_SOURCE')
            value['items'] = tuple(Item(**item) for item in value['items'])
            return validate_source(Source(**value))
        except (TypeError, KeyError):
            raise LibraryError('INVALID_SOURCE') from None

    def sources(self, *, kind=None):
        """Keep large, unrelated catalog payloads out of server and VFS lookups."""
        field = 'record' if kind is None else "CASE WHEN json_extract(record, '$.kind')=? THEN record END"
        args = () if kind is None else (kind,)
        try:
            rows = self.db.execute(f'SELECT id, {field} FROM sources ORDER BY rowid LIMIT ?',
                                   (*args, MAX_SOURCES + 1)).fetchall()
        except sqlite3.Error as error:
            # Older Kodi SQLite builds without JSON1 can still read the same v1 store.
            if kind is not None and 'no such function: json_extract' in str(error):
                return tuple(source for source in self.sources() if source.kind == kind)
            raise self._storage_error(error) from None
        if len(rows) > MAX_SOURCES:
            raise LibraryError('TOO_MANY_SOURCES')
        sources = []
        for source_id, raw in rows:
            if raw is None and kind is not None:
                continue
            source = self._read(raw)
            if source.id != source_id or (kind is not None and source.kind != kind):
                raise LibraryError('INVALID_SOURCE')
            sources.append(source)
        return tuple(sources)

    def catalog_cards(self):
        """Presentation on this device is independent of portable content and playback revisions."""
        try:
            values = self.db.execute("SELECT key,value FROM metadata WHERE key GLOB 'catalog_card:*'")
            return {k.split(':', 1)[1]: self._card(*json.loads(v)) for k,v in values}
        except (sqlite3.Error, TypeError, ValueError):
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    @staticmethod
    def _card(favourite, poster):
        if type(favourite) is not bool or not isinstance(poster, str) or len(poster) > 2048:
            raise LibraryError('INVALID_VALUE')
        if poster:
            path = Path(poster)
            if (not path.is_absolute() or poster.replace(chr(92), '/').startswith('//') or '://' in poster
                    or not poster.isprintable() or path.suffix.lower() not in ('.jpg', '.jpeg', '.png', '.webp')):
                raise LibraryError('INVALID_LOCATION')
        return favourite, poster

    def set_catalog_card(self, expected, before, favourite, poster):
        card = self._card(favourite, poster)
        source, rev = expected
        if source.kind != 'catalog' or self.read_only:
            raise LibraryError('INVALID_SOURCE')
        key = 'catalog_card:' + source.id
        try:
            with self.db:
                self._begin()
                stamp = self.db.execute('SELECT value FROM metadata WHERE key=?', ('source_revision:' + source.id,)).fetchone()
                old = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
                if stamp != (rev,) or self.get(source.id) != source or (tuple(json.loads(old[0])) if old else (False, '')) != before:
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                if card == (False, ''):
                    self.db.execute('DELETE FROM metadata WHERE key=?', (key,))
                else:
                    self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, json.dumps(card)))
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def get(self, source_id):
        if not isinstance(source_id, str) or not re.fullmatch('[0-9a-f]{32}', source_id):
            raise LibraryError('SOURCE_NOT_FOUND')
        # Use the caller's transaction. Snapshot checks must not decode unrelated catalogs.
        try:
            row = self.db.execute('SELECT id, record FROM sources WHERE id=?', (source_id,)).fetchone()
        except sqlite3.Error as error:
            raise self._storage_error(error) from None
        if row is None:
            raise LibraryError('SOURCE_NOT_FOUND')
        source = self._read(row[1])
        if row[0] != source_id or source.id != source_id:
            raise LibraryError('INVALID_SOURCE')
        return source

    def emby_binding(self):
        return self.server_binding('emby')

    def _directory_snapshot(self, kind=None):
        """One read pins the source, its revision and every active selection.

        Preserve removed markers even with an empty registry. Do not open a
        transaction on the playback thread or decode unrelated catalogs.
        """
        def read(filter_kind):
            record = "CASE WHEN json_extract(s.record, '$.kind')=? THEN s.record END" if filter_kind else 's.record'
            args = (kind,) if filter_kind else ()
            return self.db.execute(
                f'SELECT s.id, {record}, r.value FROM '
                '(SELECT id,record FROM sources ORDER BY rowid LIMIT ?) s '
                "LEFT JOIN metadata r ON r.key='source_revision:' || s.id "
                'UNION ALL SELECT NULL, key, value FROM metadata '
                "WHERE key IN ('emby_active_source','jellyfin_active_source','plex_active_source')",
                (*args, MAX_SOURCES + 1)).fetchall()

        try:
            rows = read(kind is not None)
        except sqlite3.Error as error:
            if kind is None or 'no such function: json_extract' not in str(error):
                raise self._storage_error(error) from None
            try:
                rows = read(False)
            except sqlite3.Error as fallback:
                raise self._storage_error(fallback) from None
        entries, markers = [], {}
        if sum(row[0] is not None for row in rows) > MAX_SOURCES:
            raise LibraryError('TOO_MANY_SOURCES')
        for key, raw, revision in rows:
            if key is None:
                markers[raw] = revision
            elif raw is not None:
                source = self._read(raw)
                if source.id != key or (revision is not None and (
                        type(revision) is not str or not re.fullmatch('[0-9a-f]{64}', revision))):
                    raise LibraryError('INVALID_SOURCE')
                if kind is None or source.kind == kind:
                    entries.append((source, revision))
        return entries, markers

    @staticmethod
    def _selected_servers(entries, markers):
        bindings = {}
        for provider in SERVER_PROVIDERS:
            rows = [(s, rev) for s, rev in entries if s.kind == 'media_server' and s.metadata['provider'] == provider]
            marker = markers.get(provider + '_active_source')
            # A removed selection remains inactive, even with one sibling left.
            if marker is None:
                active, rev = rows[0] if len(rows) == 1 else (None, None)
            else:
                active, rev = next((row for row in rows if row[0].id == marker), (None, None))
            bindings[provider] = active, (marker, active.id if active else None, rev)
        return bindings

    def _server_bindings(self):
        entries, markers = self._directory_snapshot('media_server')
        return tuple(source for source, _ in entries), self._selected_servers(entries, markers)

    def directory_rows(self, *, servers_only=False):
        entries, markers = self._directory_snapshot('media_server' if servers_only else None)
        bindings = self._selected_servers(entries, markers) if servers_only else {}
        return [(s, rev, servers_only and bindings[s.metadata['provider']][0] is s) for s, rev in entries]

    def server_binding(self, provider):
        if provider not in SERVER_PROVIDERS:
            raise LibraryError('INVALID_SOURCE')
        return self._server_bindings()[1][provider]

    def server_directory(self):
        sources, bindings = self._server_bindings()
        return tuple((source, bindings[source.metadata['provider']][0] is source) for source in sources)

    def server_selections(self):
        """Small, credential-free home fence. Avoid decoding the registry on every card."""
        try:
            rows = self.db.execute(
                "SELECT m.key, m.value, r.value FROM metadata m "
                "LEFT JOIN metadata r ON r.key='source_revision:' || m.value "
                "WHERE m.key IN ('emby_active_source','jellyfin_active_source','plex_active_source') "
                "ORDER BY m.key")
            return tuple(rows)
        except sqlite3.Error as error:
            raise self._storage_error(error) from None

    def emby_art_key(self):
        """Profile-private signing key. Only the first page with artwork creates it."""
        key = 'emby_art_signing_v1'
        try:
            def read():
                return self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
            row = read()
            if row is None and not self.read_only:
                with self.db:
                    self._begin()
                    self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', (key, secrets.token_hex(32)))
                    row = read()
            if row is None or type(row[0]) is not str or not re.fullmatch('[a-f0-9]{64}', row[0]):
                raise LibraryError('STORAGE_UNAVAILABLE')
            return row[0]
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def plex_settings_match(self, source_id, tag):
        row = self.db.execute('SELECT value FROM metadata WHERE key=?', ('plex_settings:' + source_id,)).fetchone()
        return bool(row and isinstance(row[0], str) and row[0].isascii() and hmac.compare_digest(row[0], tag))

    def save(self, source, expected_snapshot=None, *, activate_server=None, activate_emby=None, plex_tag=None):
        source = validate_source(source)
        server = source.kind == 'media_server'
        provider = source.metadata['provider'] if server else None
        if plex_tag is not None and (provider != 'plex' or source.password or not re.fullmatch('[0-9a-f]{64}', plex_tag)):
            raise LibraryError('INVALID_SOURCE')
        if activate_emby is not None:  # v1 Emby clients use the same compare-and-swap.
            if provider != 'emby' or activate_server is not None:
                raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            activate_server = activate_emby
        if activate_server is not None and not server:
            raise LibraryError('CATALOG_AUTHORITY_CHANGED')
        record = dict(source.__dict__, items=[item.__dict__ for item in source.items])
        raw = json.dumps(record, ensure_ascii=False)
        if len(raw.encode('utf-8')) > MAX_CATALOG_BYTES * 2:
            raise LibraryError('CATALOG_TOO_LARGE')
        try:
            with self.db:
                self._begin()
                current = self.db.execute('SELECT id FROM sources').fetchall()
                if len(current) + len(self.directories()) >= MAX_SOURCES and source.id not in {row[0] for row in current}:
                    raise LibraryError('TOO_MANY_SOURCES')
                previous = self.db.execute('SELECT record FROM sources WHERE id=?', (source.id,)).fetchone()
                saved = self._read(previous[0]) if previous else None
                if expected_snapshot is not None:
                    revision = self.db.execute('SELECT value FROM metadata WHERE key=?',
                        ('source_revision:' + source.id,)).fetchone()
                    actual = (saved, revision[0] if revision else None)
                    if actual != expected_snapshot:
                        raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                content_changed = saved != source
                if plex_tag is not None and not self.plex_settings_match(source.id, plex_tag):
                    # Explicit verification replaced a login or upgraded an unbound
                    # legacy record. Rotate the old session in this same transaction.
                    self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                                    ('plex_settings:' + source.id, plex_tag))
                    content_changed = True
                elif saved and saved.metadata.get('provider') == 'plex' and (
                        saved.metadata != source.metadata or saved.location != source.location):
                    self.db.execute('DELETE FROM metadata WHERE key=?', ('plex_settings:' + source.id,))
                if content_changed:
                    self.db.execute('DELETE FROM metadata WHERE key GLOB ?',
                                    ('emby_version_resume:' + source.id + ':*',))
                    self.db.execute('DELETE FROM metadata WHERE key=?',
                                    ('emby_retained_revisions:' + source.id,))
                    if server:
                        self._ensure_emby_secret(source.id, rotate=True)
                    else:
                        self.db.execute('DELETE FROM metadata WHERE key=?',
                                        ('emby_credential_secret:' + source.id,))
                switched = False
                if server:
                    siblings = [row for row in self.sources(kind='media_server')
                                if row.id != source.id and row.metadata['provider'] == provider]
                    if siblings and (not previous and activate_server is None or any(
                            all(row.metadata[k] == source.metadata[k] for k in ('server_id', 'user_id'))
                            for row in siblings)):
                        raise LibraryError('INVALID_SOURCE')
                if activate_server is not None:
                    active, binding = self.server_binding(provider)
                    if binding != activate_server:
                        raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                    switched = active is None or active.id != source.id
                    if active and switched:
                        active_secret = self._ensure_emby_secret(active.id, rotate=False)
                        self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                                        ('source_revision:' + active.id,
                                         self._mint_emby_revision(active_secret, active.id)))
                    if switched and not content_changed and previous is not None:
                        self._ensure_emby_secret(source.id, rotate=False)
                    self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                                    (provider + '_active_source', source.id))
                if content_changed or switched:
                    if server:
                        secret = self._ensure_emby_secret(source.id, rotate=False)
                        next_rev = self._mint_emby_revision(secret, source.id)
                    else:
                        next_rev = secrets.token_hex(32)
                    self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                        ('source_revision:' + source.id, next_rev))
                # sources() orders by rowid. Editing or activating an existing
                # source must not move it to the end of the saved list.
                self.db.execute('INSERT INTO sources(id, record) VALUES (?,?) '
                                'ON CONFLICT(id) DO UPDATE SET record=excluded.record', (source.id, raw))
        except sqlite3.Error as error:
            raise self._storage_error(error) from None

    @staticmethod
    def _mint_emby_revision(secret_hex, source_id):
        nonce = secrets.token_hex(16)
        tag = hmac.new(bytes.fromhex(secret_hex),
                       (source_id + ':' + nonce).encode('ascii'),
                       hashlib.sha256).hexdigest()[:32]
        return nonce + tag

    @staticmethod
    def _verify_emby_revision(secret_hex, source_id, generation):
        if (type(secret_hex) is not str or not re.fullmatch('[0-9a-f]{64}', secret_hex)
                or type(generation) is not str or not re.fullmatch('[0-9a-f]{64}', generation)):
            return False
        expected_tag = hmac.new(bytes.fromhex(secret_hex),
                                (source_id + ':' + generation[:32]).encode('ascii'),
                                hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(generation[32:], expected_tag)

    def _ensure_emby_secret(self, source_id, *, rotate=False):
        key = 'emby_credential_secret:' + source_id
        if rotate:
            secret = secrets.token_hex(32)
            self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, secret))
            return secret
        row = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
        if row is not None and type(row[0]) is str and re.fullmatch('[0-9a-f]{64}', row[0]):
            return row[0]
        # Upgrade path for pre-existing v1 DBs whose initial revision was plain random hex.
        self._retain_emby_revision(source_id)
        secret = secrets.token_hex(32)
        self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, secret))
        return secret

    def emby_file_stamp(self, source_id, guid, fingerprint):
        """Called inside the active source read fence. No credential or locator leaves it."""
        if not re.fullmatch('[0-9a-f]{64}', fingerprint):
            return ''
        row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                              ('emby_credential_secret:' + source_id,)).fetchone()
        if not row or not re.fullmatch('[0-9a-f]{64}', row[0]):
            return ''
        message = ('personal-file-v1:' + source_id + ':' + guid + ':' + fingerprint).encode('ascii')
        return hmac.new(bytes.fromhex(row[0]), message, hashlib.sha256).hexdigest()

    def _retain_emby_revision(self, source_id):
        cur = self.db.execute('SELECT value FROM metadata WHERE key=?',
                              ('source_revision:' + source_id,)).fetchone()
        if cur is None or type(cur[0]) is not str or not re.fullmatch('[0-9a-f]{64}', cur[0]):
            return
        key = 'emby_retained_revisions:' + source_id
        existing = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
        history = []
        if existing is not None and isinstance(existing[0], str):
            try:
                parsed = json.loads(existing[0])
                if isinstance(parsed, list):
                    history = [x for x in parsed if type(x) is str and re.fullmatch('[0-9a-f]{64}', x)]
            except ValueError:
                history = []
        if cur[0] not in history:
            history.append(cur[0])
        self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',
                        (key, json.dumps(history, separators=(',', ':'))))

    def source_session_snapshot(self, source_id, generation):
        """Verify source snapshot, accepting credential-epoch revisions across browse-only switches."""
        source, rev = self.source_snapshot(source_id)
        return source, self._session_generation_matches(source, rev, generation)

    def _session_generation_matches(self, source, rev, generation):
        if rev == generation:
            return True
        if (source.kind != 'media_server' or source.metadata.get('provider') not in SERVER_PROVIDERS
                or type(generation) is not str or not re.fullmatch('[0-9a-f]{64}', generation)):
            return False
        try:
            secret_row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                                         ('emby_credential_secret:' + source.id,)).fetchone()
            if secret_row is not None and self._verify_emby_revision(secret_row[0], source.id, generation):
                return True
            row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                                  ('emby_retained_revisions:' + source.id,)).fetchone()
        except sqlite3.Error as error:
            raise self._storage_error(error) from None
        if row is None or not isinstance(row[0], str):
            return False
        try:
            parsed = json.loads(row[0])
        except ValueError:
            return False
        valid = isinstance(parsed, list) and any(
            type(x) is str and re.fullmatch('[0-9a-f]{64}', x) and x == generation
            for x in parsed
        )
        return valid

    def run_if_emby_session_current(self, meta, operation, *, write=False):
        """Guard local version progress in the same transaction as its account check."""
        if write and self.read_only:
            raise LibraryError('STORAGE_UNAVAILABLE')
        try:
            with self.db:
                self._begin(write)
                source = self.get(meta['source_id'])
                row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                                      ('source_revision:' + source.id,)).fetchone()
                if (source.kind != 'media_server' or source.metadata.get('provider') != meta.get('provider')
                        or not source.password or row is None
                        or not self._session_generation_matches(source, row[0], meta['source_generation'])
                        or source.metadata.get('server_id') != meta['server_id']
                        or source.metadata.get('user_id') != meta['user_id']):
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                return operation(self.db)
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def source_snapshot(self, source_id):
        """Private configuration plus an opaque, non-secret configuration epoch.

        Older v1 registries acquire a token once. Equal saves preserve it;
        removal/recreation never revives it. No credential digest is public.
        """
        try:
            return self._source_snapshot(source_id)
        except sqlite3.Error as error:
            raise self._storage_error(error) from None

    def _source_snapshot(self, source_id):
        if not isinstance(source_id, str) or not re.fullmatch('[0-9a-f]{32}', source_id):
            raise LibraryError('SOURCE_NOT_FOUND')
        key = 'source_revision:' + source_id
        # One SQLite statement pins record and revision to the same snapshot.
        row = self.db.execute(
            'SELECT s.record, m.value FROM sources s LEFT JOIN metadata m ON m.key=? WHERE s.id=?',
            (key, source_id)).fetchone()
        if row is None:
            raise LibraryError('SOURCE_NOT_FOUND')
        if row[1] is not None:
            source = self._read(row[0])
            if source.id != source_id or type(row[1]) is not str or not re.fullmatch('[0-9a-f]{64}', row[1]):
                raise LibraryError('INVALID_SOURCE')
            return source, row[1]
        if self.read_only:
            raise LibraryError('STORAGE_UNAVAILABLE')
        # Only a legacy source missing its epoch needs the writer lock.
        with self.db:
            self._begin()
            source = self.get(source_id)
            revision = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
            if revision is not None:
                token = revision[0]
            else:
                if source.kind == 'media_server':
                    secret = self._ensure_emby_secret(source.id, rotate=False)
                    token = self._mint_emby_revision(secret, source.id)
                else:
                    token = secrets.token_hex(32)
                self.db.execute('INSERT INTO metadata VALUES (?,?)', (key, token))
            if type(token) is not str or not re.fullmatch('[0-9a-f]{64}', token):
                raise LibraryError('INVALID_SOURCE')
            return source, token

    def run_if_current(self, source, revision, write, *, read_only=False):
        """CAS publication only; callers must finish network I/O beforehand."""
        try:
            with self.db:
                # Under WAL a plain read transaction can be overtaken by
                # credential rotation. Serialize only the local publication.
                if read_only:
                    self.db.execute('BEGIN IMMEDIATE')
                else:
                    self._begin()
                current = self.get(source.id)
                row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                    ('source_revision:' + source.id,)).fetchone()
                if current != source or row is None or row[0] != revision:
                    raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                return write()
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def migrate_legacy(self, location):
        """One-time non-destructive import. Removed connections stay removed."""
        if not location:
            return False
        source = vfs_source('原有视频目录', location,
            source_id=hashlib.sha256(('legacy\n' + location).encode('utf-8')).hexdigest()[:32])
        try:
            with self.db:
                self._begin()
                if self.db.execute("SELECT 1 FROM metadata WHERE key='legacy_imported'").fetchone():
                    return False
                current = self.sources()
                already = any(s.kind == 'vfs' and s.location == source.location for s in current)
                if not already:
                    if len(current) + len(self.directories()) >= MAX_SOURCES:
                        raise LibraryError('TOO_MANY_SOURCES')
                    raw = json.dumps(dict(source.__dict__, items=[]), ensure_ascii=False)
                    self.db.execute('INSERT INTO sources(id, record) VALUES (?,?)', (source.id, raw))
                self.db.execute("INSERT INTO metadata VALUES ('legacy_imported', '1')")
                return not already
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def remove(self, source_id, expected_snapshot=None):
        try:
            with self.db:
                self._begin()
                current = self.get(source_id)
                if expected_snapshot is not None:
                    row = self.db.execute('SELECT value FROM metadata WHERE key=?',
                                          ('source_revision:' + source_id,)).fetchone()
                    if row is None or (current,row[0])!=expected_snapshot:
                        raise LibraryError('CATALOG_AUTHORITY_CHANGED')
                self.db.execute('DELETE FROM sources WHERE id=?', (source_id,))
                self.db.execute('DELETE FROM metadata WHERE key=?', ('source_revision:' + source_id,))
                self.db.execute('DELETE FROM metadata WHERE key=?', ('catalog_card:' + source_id,))
                self.db.execute('DELETE FROM metadata WHERE key=?', ('emby_credential_secret:' + source_id,))
                self.db.execute('DELETE FROM metadata WHERE key=?', ('emby_retained_revisions:' + source_id,))
                self.db.execute('DELETE FROM metadata WHERE key=?', ('plex_settings:' + source_id,))
                self.db.execute('DELETE FROM metadata WHERE key GLOB ?',
                                ('emby_version_resume:' + source_id + ':*',))
        except sqlite3.Error:
            raise LibraryError('STORAGE_UNAVAILABLE') from None

    def directories(self):
        rows = self.db.execute('SELECT record FROM pan_directories ORDER BY id LIMIT ?', (MAX_SOURCES + 1,)).fetchall()
        if len(rows) > MAX_SOURCES:
            raise LibraryError('TOO_MANY_SOURCES')
        return tuple(_pan_directory(_json(row[0])) for row in rows)

    def directory(self, source_id):
        for row in self.directories():
            if row['id'] == source_id:
                return row
        raise LibraryError('SOURCE_NOT_FOUND')

    @contextmanager
    def _directory_write(self):
        # A server account may already hold this connection's write transaction
        # to atomically guard its generation. Only the outer owner may commit.
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self._begin()
                yield

    def save_directory(self, name, expected, parent):
        # Store only a stable account identifier and explicit user-selected
        # directory. Epochs and credentials remain owned by PanService.
        key = hashlib.sha256(json.dumps([expected['provider'], expected['account_id'], parent],
            ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()[:32]
        row = _pan_directory(dict(id=key, name=name, provider=expected['provider'],
            account_id=expected['account_id'], parent=parent))
        with self._directory_write():
            current = self.directories()
            if len(current) + len(self.sources()) >= MAX_SOURCES and not any(r['id'] == key for r in current):
                raise LibraryError('TOO_MANY_SOURCES')
            self.db.execute('INSERT OR REPLACE INTO pan_directories VALUES(?,?)', (key, json.dumps(row, ensure_ascii=False)))
        return row

    def remove_directory(self, source_id):
        with self._directory_write():
            self.directory(source_id)
            self.db.execute('DELETE FROM pan_directories WHERE id=?', (source_id,))

    def title_choices(self):
        """Only registered folders can override the legacy profile-wide setting."""
        return {source: value == 'on' for source, value in self.db.execute(
            "SELECT d.id,m.value FROM pan_directories d JOIN metadata m ON m.key='title_match:' || d.id LIMIT ?",
            (MAX_SOURCES,))}

    def set_title_choice(self, expected, source_id, enabled):
        with self._directory_write():
            row = self.directory(source_id)
            if (type(enabled) is not bool or row['provider'] != '115' or expected['provider'] != '115'
                    or row['account_id'] != expected['account_id']):
                raise LibraryError('INVALID_SOURCE')
            # Re-adding the same folder reuses its ID. A rollback may delete
            # that registration through an older client unaware of this key.
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS forget_title_match
                AFTER DELETE ON pan_directories BEGIN
                DELETE FROM metadata WHERE key='title_match:' || OLD.id; END""")
            self.db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)',
                            ('title_match:' + source_id, 'on' if enabled else 'off'))
            return self.title_choices()

    def download_directory(self, expected, parent=None, check=None):
        """Bind the configured account once. Removing the source opts out across restarts."""
        if expected['provider'] != '115' or expected['authenticated'] is not True:
            raise LibraryError('INVALID_SOURCE')
        key = 'download_directory:' + expected['account_id']
        def bound():
            value = self.db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
            if value is None:
                return None
            row = self.directory(value[0])  # Never recreate a removed registration.
            if (row['provider'] != '115' or row['account_id'] != expected['account_id']
                    or parent is not None and row['parent'] != parent):
                raise LibraryError('INVALID_SOURCE')
            return row
        if parent is None:
            return bound()
        with self._directory_write():
            if check:
                check()
            row = bound()
            if row is not None:
                return row
            row = next((item for item in self.directories() if item['provider'] == '115'
                        and item['account_id'] == expected['account_id'] and item['parent'] == parent), None)
            if row is None:
                row = self.save_directory('115 · 云下载', expected, parent)
            self.db.execute('INSERT INTO metadata VALUES(?,?)', (key, row['id']))
            if check:
                check()
            return row


def _pan_directory(row):
    from bobbi_core.file_ref import PROVIDERS
    if (type(row) is not dict or set(row) != {'id', 'name', 'provider', 'account_id', 'parent'}
            or row['provider'] not in PROVIDERS or not re.fullmatch('[0-9a-f]{32}', str(row['id']))):
        raise LibraryError('INVALID_SOURCE')
    for key, maximum in (('name', 80), ('account_id', 256), ('parent', 4096)):
        _text(row[key], maximum)
        if '://' in row[key]:
            raise LibraryError('INVALID_SOURCE')
    return dict(row)
