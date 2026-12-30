"""Registry-backed server authority. No extra credential/account persistence."""
from copy import deepcopy
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
import time
from threading import RLock, local
from uuid import uuid4

from bobbi_core.library_contract import Source, LibraryError, server_location, validate_source
from bobbi_core.server_ref import PROVIDERS
from .libraries import ProfileRegistryGate, RegistryBusy
from .paths import file_stamp
from .pan_accounts import PanError, SERVER_PROVIDERS, empty_scope, scope


class PlexBinding:
    """Startup-captured existing settings; an observed change never revives."""
    def __init__(self, read, current):
        self.read, self.profile_current, self.revoked = read, current, False
        self.saved = deepcopy(read())
        if not self.current():
            raise PanError('PAN_ACCOUNT_CHANGED')

    def __repr__(self):
        return '<Plex startup binding: credentials hidden>'

    def current(self):
        if not self.revoked:
            try:
                self.revoked = self.profile_current() is not True or self.read() != self.saved
            except (OSError, ValueError, RuntimeError):
                self.revoked = True
        return not self.revoked


class Accounts:
    def __init__(self, root, plex=None, current=lambda: True):
        self.registry = ProfileRegistryGate(root, current)
        self._publishing = local()
        self.path, self.plex, self.current = self.registry.path, plex, current
        self.lock, self.listeners, self.observed = RLock(), [], {}
        self.observation_serial, self.observed_versions = 0, {}
        self._poll_stamp = None
        self._poll_versions = None

    def _storage_stamp(self):
        def _stat_pair(target):
            try:
                return file_stamp(target)
            except FileNotFoundError:
                return None
            except OSError:
                return object()
        wal = Path(str(self.path) + '-wal')
        # Opening a WAL reader can create an empty sidecar. Only a
        # nonempty WAL can contain frames not reflected in the main file.
        journal = _stat_pair(wal)
        if isinstance(journal, tuple) and journal[2] == 0:
            journal = None
        return (_stat_pair(self.path), journal)

    def _registry(self, *, timeout=0, authorize=False):
        # Strong checks retain the actual SQLite CAS, but a busy Registry is
        # unavailable immediately, not a one-second wait on the playback actor.
        try:
            return self.registry.open(timeout=timeout, authorize=authorize)
        except LibraryError as error:
            if str(error) == 'STORAGE_UNAVAILABLE':
                raise OSError('Account storage temporarily unavailable') from None
            raise

    def _source(self, store, provider, bindings=None):
        try:
            selected = store.server_binding(provider) if bindings is None else bindings[provider]
            active, (_, _, revision) = selected
            if active and not revision:  # Initialize only a pre-revision registry.
                return store.source_snapshot(active.id)
            return active, revision
        except sqlite3.Error:
            raise OSError('Account storage temporarily unavailable') from None

    @staticmethod
    def _scope(source, revision):
        data = source.metadata
        subject = json.dumps([data['server_id'], data['user_id']], separators=(',', ':'))
        account = data['provider'] + ':' + hashlib.sha256(subject.encode('ascii')).hexdigest()
        return scope(dict(provider=data['provider'], account_id=account, authenticated=True, epoch=0,
                          source_id=source.id, generation=revision))

    def _credentials(self, source):
        if not self.current():
            raise PanError('PAN_ACCOUNT_CHANGED')
        from .server_online import connection
        if source.password:
            return connection(source)
        if (source.metadata.get('provider') != 'plex' or self.plex is None or not self.plex.current()
                or server_location(self.plex.saved.get('location', '')) != source.location):
            raise PanError('PAN_CREDENTIALS_CHANGED')
        return dict(provider='plex', location=source.location,
                    server_id=source.metadata['server_id'], user_id=source.metadata['user_id'],
                    token=self.plex.saved['token'], user_token=self.plex.saved['user_token'])

    def _notify(self, value):
        with self.lock:
            key = value['provider']
            previous = self.observed.get(key)
            self.observed[key] = value
            self.observation_serial += 1
            self.observed_versions[key] = self.observation_serial
            if previous is not None and previous != value:
                for listener in tuple(self.listeners):
                    try:
                        listener(dict(previous), dict(value))
                    except Exception:
                        pass  # Each consumer still checks its captured full scope.
        return value

    def snapshot(self, provider, *, registry_timeout=0, authorize=False):
        if provider not in dict(SERVER_PROVIDERS):
            raise PanError('PAN_PROVIDER_INVALID')
        store = self._registry(timeout=registry_timeout, authorize=authorize)
        try:
            value = self._snapshot(store, provider)
        finally:
            store.close()
        return self._notify(value)

    def display_scopes(self):
        """Listing accounts on a fresh profile must not create a server registry."""
        providers = tuple(key for key, _ in SERVER_PROVIDERS)
        with self.lock:
            if any(p.is_symlink() for p in (self.path, *self.path.parents)):
                raise LibraryError('STORAGE_UNSAFE')
            try:
                entry = self.path.stat()
            except FileNotFoundError:
                empty = True
            else:
                if not stat.S_ISREG(entry.st_mode):
                    raise LibraryError('STORAGE_UNSAFE')
                empty = entry.st_size == 0
            if empty:
                # A missing/empty file after a login is not proof of logout.
                if any(self.observed.get(k, {}).get('authenticated') for k in providers):
                    raise OSError('Account storage temporarily unavailable')
                return {k: self._notify(empty_scope(k)) for k in providers}
            versions = dict(self.observed_versions)
        # Read all providers at the same instant before publishing any one of
        # them. An unavailable registry is not evidence of three logouts.
        store = self._registry()
        try:
            values = self._snapshots(store, providers)
        finally:
            store.close()
        with self.lock:
            return {key: (self._notify(value) if self.observed_versions.get(key) == versions.get(key)
                          else dict(self.observed[key])) for key, value in zip(providers, values)}

    def _snapshots(self, store, providers):
        _, bindings = store._server_bindings()
        return [self._snapshot(store, provider, bindings) for provider in providers]

    def _snapshot(self, store, provider, bindings=None):
        try:
            source, revision = self._source(store, provider, bindings)
        except PanError:
            return empty_scope(provider)
        except LibraryError as exc:
            if str(exc) == 'SOURCE_NOT_FOUND':
                return empty_scope(provider)
            if str(exc) == 'STORAGE_UNAVAILABLE':
                raise OSError('Account storage temporarily unavailable') from None
            raise
        if source is None:
            return empty_scope(provider)
        try:
            self._credentials(source)
            return self._scope(source, revision)
        except (PanError, LibraryError):
            return empty_scope(provider)

    def require_current(self, expected, authenticated=True, *, registry_timeout=None):
        expected = scope(expected, authenticated=authenticated)
        transaction = getattr(self._publishing, 'transaction', None)
        if transaction is not None:
            # A nested check sees this writer's snapshot. Settings and the
            # current profile may still change independently of SQLite.
            store, changes = transaction
            current = self._snapshot(store, expected['provider'])
            if expected != current:
                changes[expected['provider']] = expected, current
        else:
            # Catalog readers recheck on delivery. Network and playback
            # admissions supply an explicit lock budget, including zero.
            current = self.snapshot(expected['provider'], registry_timeout=registry_timeout or 0,
                                    authorize=registry_timeout is not None and expected['authenticated'])
        if expected != current:
            raise PanError('PAN_ACCOUNT_CHANGED')
        return expected

    def is_current(self, expected):
        try:
            self.require_current(expected, False, registry_timeout=0)
            return True
        except (ValueError, OSError):
            return False

    def run_if_current(self, expected, operation, authenticated=True):
        return self.run_in_registry(expected, lambda _store: operation(), authenticated, read_only=True)

    def run_in_registry(self, expected, operation, authenticated=True, *, read_only=False, timeout=0):
        """Give a local write the same connection that fences the server generation."""
        expected = scope(expected, authenticated=authenticated)
        changes = {}
        # For a read-only publication take the reservation before reading the
        # source. There is no second open or gap between validation and use.
        store = self._registry(timeout=timeout, authorize=read_only)
        try:
            source, revision = self._source(store, expected['provider'])
            if source is None or self._scope(source, revision) != expected:
                changes[expected['provider']] = expected, self._snapshot(store, expected['provider'])
                raise PanError('PAN_ACCOUNT_CHANGED')
            def publish():
                self._credentials(source)
                self._publishing.transaction = store, changes
                try:
                    return operation(store)
                finally:
                    del self._publishing.transaction
            return publish() if read_only else store.run_if_current(source, revision, publish)
        except LibraryError as error:
            if str(error) == 'STORAGE_UNAVAILABLE':
                raise OSError('Account storage temporarily unavailable') from None
            raise PanError('PAN_ACCOUNT_CHANGED') from None
        finally:
            store.close()
            # Revoke even on failed publication. Listeners can re-enter the
            # registry and the stream lock. Never call them under the writer.
            for provider, (before, after) in changes.items():
                with self.lock:
                    if self.observed.get(provider) == before:
                        self._notify(after)

    def credentials(self, expected):
        self.require_current(expected)
        store = self._registry()
        try:
            source, revision = self._source(store, expected['provider'])
            if source is None or self._scope(source, revision) != expected:
                raise PanError('PAN_ACCOUNT_CHANGED')
            return self._credentials(source)
        finally:
            store.close()

    def _session_source(self, store, expected):
        if not self.current():
            raise PanError('PAN_ACCOUNT_CHANGED')
        if type(expected) is dict and expected.get('kind') == 'emby_source':
            if (set(expected) != {'kind', 'provider', 'server_id', 'user_id', 'source_id', 'generation'}
                    or expected.get('provider') not in PROVIDERS):
                raise PanError('PAN_SCOPE_INVALID')
            source, matched = store.source_session_snapshot(expected['source_id'], expected['generation'])
            if (not matched or source.kind != 'media_server'
                    or source.metadata.get('provider') != expected['provider']
                    or source.metadata.get('server_id') != expected.get('server_id')
                    or source.metadata.get('user_id') != expected.get('user_id')):
                raise PanError('PAN_ACCOUNT_CHANGED')
            return source
        checked = scope(expected, authenticated=True)
        if checked['provider'] not in PROVIDERS:
            raise PanError('PAN_SCOPE_INVALID')
        source, matched = store.source_session_snapshot(checked['source_id'], checked['generation'])
        if (not matched or source.kind != 'media_server'
                or source.metadata.get('provider') != expected['provider']
                or self._scope(source, checked['generation']) != checked):
            raise PanError('PAN_ACCOUNT_CHANGED')
        return source

    def check_retirement(self, expected):
        """Stopping a stream needs its owner, never a new grant to read bytes."""
        with closing(self.registry.open(read_only=True)) as store:
            self._credentials(self._session_source(store, expected))

    def session_revoked(self, expected):
        try:
            self.check_retirement(expected)
        except (RegistryBusy, OSError, sqlite3.Error):
            return False  # Unknown. The next Range check still needs a fresh grant.
        except (LibraryError, PanError):
            return True
        return False

    def _session(self, expected):
        """Range reads and resolver probes share only the short Registry check."""
        def verified(store):
            source = self._session_source(store, expected)
            return source, self._credentials(source)
        try:
            active = getattr(self._publishing, 'transaction', None)
            if active:
                return verified(active[0])
            return self.registry.sample(verified, authorize=True)
        except LibraryError:
            raise PanError('PAN_ACCOUNT_CHANGED') from None

    def is_session_current(self, expected):
        try:
            self._session(expected)
            return True
        except (OSError, ValueError, sqlite3.Error):
            return False

    def require_session_current(self, expected):
        self._session(expected)
        return dict(expected)

    def run_if_session_current(self, expected, operation):
        before, _ = self._session(expected)
        result = operation()
        after, _ = self._session(expected)
        if after != before:
            raise PanError('PAN_ACCOUNT_CHANGED')
        return result

    def session_credentials(self, expected):
        return self._session(expected)[1]

    def subscribe(self, listener):
        with self.lock:
            self.listeners.append(listener)
        def unsubscribe():
            with self.lock:
                if listener in self.listeners:
                    self.listeners.remove(listener)
                if not self.listeners:
                    self.registry.release_reader()
        return unsubscribe

    def poll(self, *, if_changed=False):
        with self.lock:
            versions = dict(self.observed_versions)
            providers = tuple(versions)
            prev_stamp = self._poll_stamp
            prev_versions = self._poll_versions
        if not providers:
            return
        stamp = self._storage_stamp()
        if (if_changed and prev_stamp is not None and stamp == prev_stamp
                and prev_versions == versions
                and (self.plex is None or self.plex.current())):
            return True
        # One nonblocking, read-only opening for this observation pass. Busy
        # storage is not logout; authoritative operations still recheck their
        # full source/revision through require_current/run_if_current.
        try:
            store = self.registry.open(read_only=True)
            try:
                values = self._snapshots(store, providers)
            finally:
                store.close()
        except (LibraryError, OSError, sqlite3.Error):
            # Observation failure is unknown, not an account-change event.
            # Do not spuriously revoke an unchanged live selection. Explicit
            # controls still fail closed under their fresh strong scope check.
            return False
        for value in values:
            with self.lock:
                provider = value['provider']
                if self.observed_versions.get(provider) == versions[provider]:
                    self._notify(value)
        with self.lock:
            self._poll_stamp = stamp
            self._poll_versions = dict(self.observed_versions)
        return True

    def _publish_edit(self, publish, current, write):
        # A home widget can still be reading when the user saves an account.
        # Release the service lock between attempts; never redo the server login.
        deadline = time.monotonic() + 1.0
        def apply():
            if not self.current() or not current():
                raise PanError('PAN_ACCOUNT_CHANGED')
            return write()
        while True:
            try:
                return publish(apply)
            except RegistryBusy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PanError('PAN_OPERATION_BUSY') from None
                time.sleep(min(.04, remaining))

    def register(self, provider, name, location='', secret='', expected_source=None, client_factory=None,
                 current=lambda: True, publish=lambda write: write(), username=None, password=None,
                 discovered_id=None):
        if discovered_id is not None and (provider not in ('jellyfin', 'emby')
                or not isinstance(discovered_id, str) or not 1 <= len(discovered_id) <= 128):
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        if not self.current() or not current():
            raise PanError('PAN_ACCOUNT_CHANGED')
        if provider not in dict(SERVER_PROVIDERS):
            raise PanError('PAN_PROVIDER_INVALID')
        from .server_online import protocol
        paired = protocol(provider).pairing
        store = self._registry(timeout=1)  # Interactive registration, outside the playback actor.
        try:
            _, binding = store.server_binding(provider)
            previous, revision = store.source_snapshot(expected_source) if expected_source else (None, None)
            if previous and (previous.kind != 'media_server' or previous.metadata['provider'] != provider):
                raise PanError('PAN_ACCOUNT_CHANGED')
            device = None
            if username is not None or password is not None:
                if paired or secret or not username or not isinstance(password, str):
                    raise PanError('PAN_CREDENTIALS_INVALID')
                device_key = provider + '_install_device'
                query = "SELECT value FROM metadata WHERE key=?"
                row = store.db.execute(query, (device_key,)).fetchone()
                if row is None:
                    with store.db:
                        store.db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES (?,?)',
                                         (device_key, uuid4().hex))
                        row = store.db.execute(query, (device_key,)).fetchone()
                device = row[0]
        finally:
            store.close()
        if paired:
            if self.plex is None or not self.plex.current() or location or secret:
                raise PanError('PAN_CREDENTIALS_INVALID')
            saved = dict(self.plex.saved, provider=provider)
        elif device:
            from .server_emby import authenticate
            sid, uid, secret = authenticate(server_location(location), username, password, device, provider=provider)
            saved = dict(provider=provider, location=server_location(location), token=secret,
                         server_id=sid, user_id=uid)
        else:
            saved = dict(provider=provider, location=server_location(location), token=secret)
        if client_factory is None:
            from .pan_providers import descriptor
            client_factory = lambda key, value: descriptor(key).client(value)
        client = client_factory(provider, saved)
        with client.session.budget(24):
            sid, uid = client.verify()
        if discovered_id is not None and sid != discovered_id:
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        if device and (sid, uid) != (saved['server_id'], saved['user_id']):
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        if previous is not None and (sid, uid) != (previous.metadata['server_id'], previous.metadata['user_id']):
            raise PanError('PAN_ACCOUNT_ID_INVALID')  # Explicit removal before a different account replaces it.
        source = validate_source(Source(previous.id if previous else uuid4().hex, name, 'media_server',
            server_location(saved['location']), password='' if paired else secret,
            metadata=dict(schema=1, provider=provider, server_id=sid, user_id=uid)))
        if not self.current() or not current() or paired and not self.plex.current():
            raise PanError('PAN_ACCOUNT_CHANGED')
        store = self._registry()
        try:
            if not self.current() or not current():
                raise PanError('PAN_ACCOUNT_CHANGED')
            self._publish_edit(publish, current, lambda: store.save(source,
                expected_snapshot=(previous, revision), activate_server=binding))
        finally:
            store.close()
        return self.snapshot(provider)

    def activate_emby(self, source_id, generation, expected, *, publish=lambda fn: fn()):
        return self.activate_server(source_id, generation, scope(expected, 'emby'), publish=publish)

    def activate_server(self, source_id, generation, expected, *, publish=lambda fn: fn()):
        """A switch compares both the displayed selection and destination inside the save."""
        expected = scope(expected)
        provider = expected['provider']
        if not self.current() or provider not in PROVIDERS:
            raise PanError('PAN_ACCOUNT_CHANGED')
        store = self._registry()
        try:
            _, binding = store.server_binding(provider)
            if self._snapshot(store, provider) != expected:
                raise PanError('PAN_ACCOUNT_CHANGED')
            target, revision = store.source_snapshot(source_id)
            if (revision != generation or target.kind != 'media_server' or target.metadata['provider'] != provider
                    or not self.current()):
                raise PanError('PAN_ACCOUNT_CHANGED')
            self._credentials(target)
            self._publish_edit(publish, self.current, lambda: store.save(target,
                expected_snapshot=(target, revision), activate_server=binding))
        finally:
            store.close()
        return self.snapshot(provider)

    def logout(self, expected):
        self.require_current(expected)
        store = self._registry()
        try:
            source, revision = self._source(store, expected['provider'])
            def remove():
                store.db.execute('DELETE FROM sources WHERE id=?', (source.id,))
                store.db.execute('DELETE FROM metadata WHERE key=?', ('source_revision:' + source.id,))
                store.db.execute('DELETE FROM metadata WHERE key=?', ('emby_credential_secret:' + source.id,))
                store.db.execute('DELETE FROM metadata WHERE key=?', ('emby_retained_revisions:' + source.id,))
                store.db.execute('DELETE FROM metadata WHERE key GLOB ?', ('emby_version_resume:' + source.id + ':*',))
            store.run_if_current(source, expected['generation'], remove)
        finally:
            store.close()
        return self.snapshot(expected['provider'])
