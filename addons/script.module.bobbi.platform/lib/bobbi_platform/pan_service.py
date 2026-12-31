"""Host-owned native cloud control. No Kodi, network work under account locks,
credentials in status, implicit file transfers, or automatic source selection.
"""
from collections import OrderedDict
from copy import deepcopy
from contextlib import contextmanager, nullcontext
import re
from threading import Event, Lock, RLock
import time
from uuid import uuid4

from bobbi_core.server_ref import PROVIDERS as SERVERS
from .pan_accounts import PROVIDERS, SERVER_PROVIDERS, PanAccounts, PanError, scope, scope_key
from .pan_115_accounts import Accounts
from .pan_providers import DESCRIPTORS, descriptor
from .pan_request_policy import Operation, Cooldowns
from .runtime import encode_message, MAX_MESSAGE_BYTES, LOGIN_ERROR_PHASES

DIRECTORY_REPLY_BYTES = MAX_MESSAGE_BYTES - 512
DIRECTORY_CACHE_BYTES = 2 * 1024 * 1024
DIRECTORY_TTL = 20
_QR = object()


def _client(provider, saved):
    return descriptor(provider).client(saved)


def _attempt_id(value):
    if type(value) is not str or not re.fullmatch(r'[0-9a-f]{32}', value):
        raise PanError('PAN_ATTEMPT_INVALID')
    return value


def _budget(client, seconds):
    budget = getattr(getattr(client, 'session', None), 'budget', None)
    return budget(seconds) if callable(budget) else nullcontext()


def _capture_login_phase(error, flow):
    phase = getattr(flow, 'phase', None)
    if isinstance(error, PanError) and type(phase) is str and phase in LOGIN_ERROR_PHASES:
        error.login_phase = phase  # Capture before cancel() clears the live stage.


class Attempt:
    def __init__(self, attempt_id, expected, flow, now, *, manual=False):
        self.id, self.expected, self.flow, self.created = attempt_id, dict(expected), flow, now
        self.manual = manual
        self.lock, self.cancelled = Lock(), Event()
        self.state, self.qr, self.saved, self.result = 'starting', None, None, None

    def view(self):
        value = dict(attempt=self.id, state=self.state)
        if self.state == 'waiting':
            if type(self.qr) is str:
                value['qr'] = self.qr
            else:
                value['qr_png'] = self.qr['png']
        if self.result is not None:
            value['account'] = dict(self.result)
        return value


class _StreamAccounts:
    """Playback-stream account adapter: pins admitted Emby streams to their credential epoch."""

    def __init__(self, accounts, servers):
        self.accounts = accounts
        self.servers = servers

    @staticmethod
    def _is_emby_stream(expected):
        return type(expected) is dict and expected.get('kind') == 'emby_source'

    def require_current(self, expected, authenticated=True):
        if self._is_emby_stream(expected):
            return self.servers.require_session_current(expected)
        return self.accounts.require_current(expected, authenticated=authenticated)

    def is_current(self, expected):
        if self._is_emby_stream(expected):
            return self.servers.is_session_current(expected)
        return self.accounts.is_current(expected)

    def run_if_current(self, expected, operation, authenticated=True):
        if self._is_emby_stream(expected):
            return self.servers.run_if_session_current(expected, operation)
        return self.accounts.run_if_current(expected, operation, authenticated=authenticated)

    def credentials(self, expected):
        if self._is_emby_stream(expected):
            return self.servers.session_credentials(expected)
        return self.accounts.credentials(expected)

    def subscribe(self, listener):
        def _on_change(previous, current):
            if type(previous) is dict and previous.get('provider') in SERVERS:
                # Browse-only Emby switches do not revoke admitted Emby source streams;
                # real credential edits, source removal, or logout will fail is_session_current.
                if previous.get('authenticated') and self.servers.session_revoked(previous):
                    listener(previous, current)
                return
            listener(previous, current)
        return self.accounts.subscribe(_on_change)


class PanService:
    def __init__(self, root, legacy, accounts=None, login_factory=None, client_factory=_client,
                 clock=time.monotonic, servers=None, *, gateway=None):
        validators = {key: value.validator for key, value in DESCRIPTORS.items() if value.validator is not None}
        native = accounts if accounts is not None else PanAccounts(root / 'pan-accounts-v1.json', validators)
        if servers is None:
            from .server_accounts import Accounts as ServerAccounts
            servers = ServerAccounts(root)
        self.servers = servers
        self.accounts = Accounts(native, legacy, servers)
        self._stream_accounts = _StreamAccounts(self.accounts, self.servers)
        self.legacy, self.clock = legacy, clock
        self.offline_removed = None
        self.login_factory = login_factory if login_factory is not None else {
            key: value.login for key, value in DESCRIPTORS.items() if value.login is not None}
        self.client_factory, self.lock = client_factory, RLock()
        self.attempts, self.closed = {}, False
        self.plex_link = None
        # Serialize credential-bearing IO per provider, not across all drives.
        # Account switches/cancellation never wait for this network lock.
        self.client_locks = {key: Lock() for key, _ in PROVIDERS + SERVER_PROVIDERS}
        self.directory_cache = OrderedDict()
        self.folder_revisions = OrderedDict()
        self.streams, self.gateway = None, gateway
        self.cancelled_streams = OrderedDict()
        self.play_tickets = OrderedDict()
        self.offline_tickets = OrderedDict()
        self.cancelled_attempts = OrderedDict()
        self.directory_pages = OrderedDict()
        self.directory = None
        self.location_hints = OrderedDict()
        self.relocation_states = OrderedDict()
        self.history_play_receipts = OrderedDict()
        self.cancelled_relocations = OrderedDict()
        self.operations, self.operation_receipts = {}, OrderedDict()
        self.cooldowns = Cooldowns(self.clock)
        self.unsubscribe = self.accounts.subscribe(self._account_changed)

    def _account_changed(self, previous, current):
        # PanAccounts invokes listeners under its own lock. Never invert the
        # service->account lock order here; scope gates revoke cache publication.
        for operation in tuple(self.operations.values()):
            if operation.expected == previous:
                operation.cancelled.set()
        for state in tuple(self.relocation_states.values()):
            if state['expected'] == previous:
                state['cancelled_event'].set()
        if (type(previous) is dict and previous.get('provider') in SERVERS
                and previous.get('authenticated') and self.streams is not None
                and self.servers.session_revoked(previous)):
            with self.streams.lock:
                stale = [
                    (key, entry)
                    for key, entry in self.streams.records.items()
                    if type(entry.scope) is dict
                    and entry.scope.get('kind') == 'emby_source'
                    and entry.scope.get('source_id') == previous.get('source_id')
                    and self.servers.session_revoked(entry.scope)
                ]
                for key, _ in stale:
                    self.streams.records.pop(key, None)
            for _, entry in stale:
                entry.revoke()

    def _server_publish(self, write):
        # Registration has completed all server IO before this local fence.
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            return write()

    def _require_operation_current(self, expected):
        if self.closed:
            raise PanError('PAN_SERVICE_CLOSED')
        if expected['provider'] in dict(SERVER_PROVIDERS):
            # A network worker can briefly wait for a concurrent account edit to commit.
            # The playback actor still uses the nonblocking fence; never replay the request.
            return self.servers.require_current(expected, registry_timeout=0.08)
        return self.accounts.require_current(expected)

    def _prune(self):
        if self.plex_link is not None and self.clock() >= self.plex_link.expires:
            self.plex_link = None
        for cache in (self.cancelled_attempts, self.operation_receipts, self.offline_tickets,
                      self.history_play_receipts, self.cancelled_relocations):
            for key, value in tuple(cache.items()):
                if self.clock() - value[0] >= 240:
                    del cache[key]
            while len(cache) > 128:
                cache.popitem(last=False)
        for key, value in tuple(self.location_hints.items()):
            if self.clock() - value[0] >= 600:
                del self.location_hints[key]
        while len(self.location_hints) > 256:
            self.location_hints.popitem(last=False)
        for key, state in tuple(self.relocation_states.items()):
            if state['cancelled_event'].is_set() or self.clock() - state['updated_at'] >= 120:
                del self.relocation_states[key]
        while len(self.relocation_states) > 64:
            _, evicted = self.relocation_states.popitem(last=False)
            evicted['cancelled_event'].set()
        for key, value in tuple(self.directory_pages.items()):
            if self.clock() - value[0] >= DIRECTORY_TTL:
                del self.directory_pages[key]
        for provider, attempt in tuple(self.attempts.items()):
            if self.clock() - attempt.created >= 240:
                attempt.cancelled.set()
                attempt.saved = None
                del self.attempts[provider]

    def status(self):
        rows = []
        server_scopes = self.servers.display_scopes()
        for key, label in PROVIDERS + SERVER_PROVIDERS:
            account = server_scopes[key] if key in server_scopes else self.accounts.snapshot(key)
            # Capabilities describe wired operations, never inferred from
            # symbols, a mounted drive, saved cookies or an HTTP status alone.
            capabilities = (list(descriptor(key).capabilities) if key == '115' or key in dict(SERVER_PROVIDERS) else
                            ['qr_login', 'list_files', 'personal_play'] if key in self.login_factory else [])
            if key in self.login_factory and descriptor(key).manual_field:
                capabilities.append('manual_login')
            rows.append(dict(provider=key, label=label, account=account,
                **dict(descriptor(key).public(), capabilities=capabilities)))
        return dict(providers=rows)

    def _find(self, provider, attempt_id):
        attempt = self.attempts.get(provider)
        if attempt is None or attempt.id != _attempt_id(attempt_id):
            raise PanError('PAN_ATTEMPT_EXPIRED')
        return attempt

    def _live(self, attempt):
        if self.closed or attempt.cancelled.is_set() or self.clock() - attempt.created >= 180:
            attempt.saved, attempt.state = None, 'cancelled'
            return False
        if not self.accounts.is_current(attempt.expected):
            attempt.saved, attempt.state = None, 'account_changed'
            attempt.cancelled.set()
            return False
        return True

    def _login_operation(self, attempt, seconds):
        operation = Operation(attempt.expected, attempt.id, 'login', clock=self.clock, seconds=seconds,
            current=lambda value: self.accounts.require_current(value, authenticated=False), cooldowns=self.cooldowns)
        operation.cancelled = attempt.cancelled
        session = getattr(attempt.flow, 'session', None)
        if session is not None and hasattr(session, 'operation'):
            session.operation = operation
        return operation

    def begin(self, provider, attempt_id, expected, *, supplied=_QR):
        expected = scope(expected, provider)
        manual = supplied is not _QR
        if manual:
            if not descriptor(provider).manual_field:
                raise PanError('PAN_LOGIN_UNAVAILABLE')
            if type(supplied) is not str or not 1 <= len(supplied) <= 8192:
                raise PanError('PAN_CREDENTIALS_INVALID')
        _attempt_id(attempt_id)
        if provider not in self.login_factory:
            raise PanError('PAN_LOGIN_UNAVAILABLE')
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            self._prune()
            self.accounts.require_current(expected, authenticated=False)
            if (provider, attempt_id) in self.cancelled_attempts:
                return dict(attempt=attempt_id, state='cancelled')
            previous = self.attempts.get(provider)
            if previous is not None:
                if previous.id == attempt_id:
                    if previous.expected != expected or previous.manual != manual:
                        raise PanError('PAN_ATTEMPT_CONFLICT')
                    return previous.view()  # Lost reply does not mint another QR.
                if previous.state in ('starting', 'waiting', 'ready') and self._live(previous):
                    raise PanError('PAN_LOGIN_BUSY')
                previous.cancelled.set()
                previous.saved = None
            attempt = Attempt(attempt_id, expected, self.login_factory[provider](), self.clock(), manual=manual)
            self.attempts[provider] = attempt
        with attempt.lock:
            try:
                self._login_operation(attempt, 16).check()
                with _budget(attempt.flow, 16):
                    if manual:
                        saved = attempt.flow.verify_manual(supplied)
                    else:
                        qr = attempt.flow.begin()
                with self.lock:
                    if self._live(attempt):
                        if manual:
                            self.accounts._checked(provider, saved)
                            attempt.saved, attempt.state = saved, 'ready'
                        else:
                            attempt.qr, attempt.state = qr, 'waiting'
                    else:
                        attempt.flow.cancel()
                    return attempt.view()
            except Exception as error:
                _capture_login_phase(error, attempt.flow)
                with self.lock:
                    attempt.state, attempt.saved = ('cancelled' if attempt.cancelled.is_set() else 'failed'), None
                    attempt.flow.cancel()
                raise
            finally:
                if manual:
                    # The cookie jar/temporary exchange belong only to verification.
                    attempt.flow = None

    def poll(self, provider, attempt_id):
        with self.lock:
            self._prune()
            attempt = self._find(provider, attempt_id)
            if attempt.state in ('committed', 'cancelled', 'failed', 'account_changed'):
                return attempt.view()
            if not self._live(attempt) or attempt.state in ('starting', 'ready'):
                return attempt.view()
        if not attempt.lock.acquire(False):
            return dict(attempt=attempt.id, state='polling')
        try:
            with self.lock:
                if not self._live(attempt) or attempt.state != 'waiting':
                    return attempt.view()
            self._login_operation(attempt, 24).check()
            with _budget(attempt.flow, 24):
                state, saved = attempt.flow.poll()
            with self.lock:
                if not self._live(attempt):
                    attempt.flow.cancel()
                    return attempt.view()
                if state == 'ready':
                    # Validate before retaining, but do not persist until the
                    # live UI explicitly commits. Cancel during HTTP is safe.
                    self.accounts._checked(provider, saved)
                    attempt.saved, attempt.state = saved, 'ready'
                elif state != 'waiting':
                    raise PanError('PAN_QR_STATE_INVALID')
                return attempt.view()
        except PanError as error:
            _capture_login_phase(error, attempt.flow)
            if str(error) not in ('PAN_NETWORK_ERROR', 'PAN_QR_POLL_RETRY'):
                with self.lock:
                    attempt.state, attempt.saved = 'failed', None
                    attempt.flow.cancel()
            raise
        finally:
            attempt.lock.release()

    def commit(self, provider, attempt_id, *, original_account=None):
        with self.lock:
            self._prune()
            attempt = self._find(provider, attempt_id)
            if attempt.state == 'committed':
                if original_account is not None and attempt.result['account_id'] != original_account:
                    raise PanError('PAN_ACCOUNT_CHANGED')
                return attempt.view()
            if not self._live(attempt) or attempt.state != 'ready':
                raise PanError('PAN_LOGIN_NOT_READY')
            if original_account is not None and (attempt.expected['authenticated']
                    or self.accounts._checked(provider, attempt.saved)[0] != original_account):
                raise PanError('PAN_ACCOUNT_CHANGED')
            result = self.accounts.install(attempt.saved, attempt.expected)
            attempt.result, attempt.saved, attempt.state = result, None, 'committed'
            return attempt.view()

    def cancel(self, provider, attempt_id):
        with self.lock:
            descriptor(provider)
            _attempt_id(attempt_id)
            self._prune()
            attempt = self.attempts.get(provider)
            if attempt is None or attempt.id != attempt_id:
                self.cancelled_attempts[(provider, attempt_id)] = (self.clock(), None)
                self._prune()
                return dict(attempt=attempt_id, state='cancel_requested')
            if attempt.state != 'committed':
                attempt.cancelled.set()
                attempt.saved, attempt.state = None, 'cancelled'
            return attempt.view()  # Never claim unchanged if commit already won.

    def logout(self, expected):
        expected = scope(expected)
        with self.lock:
            result = self.accounts.logout(expected)
            attempt = self.attempts.get(expected['provider'])
            if attempt is not None:
                attempt.cancelled.set()
                attempt.saved = None
            return result

    @contextmanager
    def _using_client(self, expected, operation=None):
        expected = scope(expected, authenticated=True)
        provider = expected['provider']
        if operation is not None:
            operation.check()
        if not self.client_locks[provider].acquire(timeout=.1):
            if operation is not None:
                operation.check()
            raise PanError('PAN_OPERATION_BUSY')
        try:
            with self.lock:
                if self.closed:
                    raise PanError('PAN_SERVICE_CLOSED')
            saved = self.accounts.credentials(expected)
            client = self.client_factory(provider, saved)
            session = getattr(client, 'session', None)
            if session is not None and hasattr(session, 'operation'):
                session.operation = operation
            def publish(current, previous):
                with self.lock:
                    if self.closed:
                        raise PanError('PAN_SERVICE_CLOSED')
                    self.accounts.renew(current, expected, previous=previous)
            with _budget(client, 24):
                renew = getattr(client, 'renew_if_needed', None)
                if renew:
                    with operation.maintenance() if operation is not None else nullcontext():
                        renew(publish)
                if operation is not None:
                    operation.check()
                # Cookie rotation is persisted by the same owner/CAS as token
                # renewal; it may never restore a logged-out/switched account.
                try:
                    yield client
                finally:
                    if descriptor(provider).cookie_rotation:
                        export = getattr(session, 'export', None)
                        if callable(export):
                            current = export(subject=saved.get('subject'), session_key=saved.get('session_key'))
                            if current != saved:
                                publish(current, saved)
            # A scan's final check already includes a fresh server-account grant.
            if not (provider in SERVERS and isinstance(operation, Operation)
                    and operation.expected == expected and operation.current == self._require_operation_current):
                self.accounts.require_current(expected)
            if operation is not None:
                operation.check()
        finally:
            self.client_locks[provider].release()

    @contextmanager
    def scan_operation(self, expected, operation_id=None, *, max_pages=32, max_items=2000,
                       max_requests=96, seconds=90, kind='scan'):
        expected = scope(expected, authenticated=True)
        operation_id = operation_id or uuid4().hex
        operation = Operation(expected, operation_id, kind, clock=self.clock, seconds=seconds,
                              max_pages=max_pages, max_items=max_items, max_requests=max_requests,
                              current=self._require_operation_current, cooldowns=self.cooldowns)
        with self.lock:
            self._prune()
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            if operation_id in self.operations or operation_id in self.operation_receipts:
                raise PanError('PAN_OPERATION_EXPIRED')
            if len(self.operations) >= 32:
                raise PanError('PAN_OPERATION_BUSY')
            self.operations[operation_id] = operation
        try:
            operation.check()
            yield operation
        finally:
            with self.lock:
                self.operations.pop(operation_id, None)
                self.operation_receipts[operation_id] = (self.clock(), expected)
                self._prune()

    def cancel_operation(self, expected, operation_id):
        expected = scope(expected, authenticated=True)
        _attempt_id(operation_id)
        with self.lock:
            self.accounts.require_current(expected)
            operation = self.operations.get(operation_id)
            if operation is not None:
                if operation.expected != expected:
                    raise PanError('PAN_SCOPE_INVALID')
                operation.cancelled.set()
            else:
                self.operation_receipts[operation_id] = (self.clock(), expected)
            for active in tuple(self.operations.values()):
                if getattr(active, 'owner_request_id', None) == operation_id and active.expected == expected:
                    active.cancelled.set()
            for token_key, state in tuple(self.relocation_states.items()):
                if state['request_id'] == operation_id and state['expected'] == expected:
                    state['cancelled_event'].set()
                    del self.relocation_states[token_key]
            self.cancelled_relocations[operation_id] = (self.clock(), expected)
            self._prune()
        return dict(cancelled=True)

    def recent_server_ids(self, expected, parent, page, size, operation):
        if expected['provider'] not in SERVERS or operation.expected != expected:
            raise PanError('PAN_SCOPE_INVALID')
        with self._using_client(expected, operation) as client:
            items, total = client.recent_ids(parent, page, size)
        operation.consume_page(len(items))
        return items, total

    def list_for_scan(self, expected, parent, page=1, cursor=None, *, operation, size=20):
        expected = scope(expected, authenticated=True)
        if (operation.expected != expected or type(size) is not int or not 1 <= size <= 20
                or type(parent) is not str or len(parent) > 4096 or type(page) is not int
                or not 1 <= page <= 10000 or cursor is not None and
                (type(cursor) is not str or len(cursor) > 2048)):
            raise PanError('PAN_PAGE_INVALID')
        operation.check()
        # Do not make an additional remote call once the page budget is spent.
        if operation.pages >= operation.max_pages:
            raise PanError('PAN_BUDGET_EXHAUSTED')
        with self._using_client(expected, operation) as client:
            if descriptor(expected['provider']).pagination == 'cursor':
                result = client.list_files(parent, page, size=size, cursor=cursor or '')
            else:
                if cursor is not None:
                    raise PanError('PAN_PAGE_INVALID')
                result = client.list_files(parent, page, size=size)
        operation.consume_page(len(result['items']))
        return result

    def _slice_directory(self, result, key, revision, snapshot=None, offset=0):
        if len(encode_message(dict(ok=True, result=result))) <= DIRECTORY_REPLY_BYTES and not snapshot:
            return deepcopy(result)
        snapshot = snapshot or uuid4().hex
        items = result.get('items')
        if type(items) is not list:
            raise PanError('PAN_REPLY_INVALID')
        if len(encode_message(result)) > DIRECTORY_CACHE_BYTES:
            raise PanError('PAN_ITEM_TOO_LARGE')
        reply = dict(result, items=[], upstream_has_more=bool(result.get('has_more')))
        for index in range(offset, len(items)):
            candidate = dict(reply, items=reply['items'] + [items[index]])
            if index + 1 < len(items):
                candidate.update(has_more=True, continuation=snapshot + '.' + str(index + 1))
                candidate.pop('next_cursor', None)
            else:
                candidate.pop('continuation', None)
                candidate['has_more'] = bool(result.get('has_more'))
                if 'next_cursor' in result:
                    candidate['next_cursor'] = result['next_cursor']
            if len(encode_message(dict(ok=True, result=candidate))) > DIRECTORY_REPLY_BYTES:
                if not reply['items']:
                    raise PanError('PAN_ITEM_TOO_LARGE')
                break
            reply = candidate
        if not reply['items'] or len(encode_message(dict(ok=True, result=reply))) > DIRECTORY_REPLY_BYTES:
            raise PanError('PAN_ITEM_TOO_LARGE')
        created = self.directory_pages[snapshot][0] if snapshot in self.directory_pages else self.clock()
        self.directory_pages[snapshot] = (created, key, revision, deepcopy(result))
        while (len(self.directory_pages) > 64 or
               sum(len(encode_message(v[3])) for v in self.directory_pages.values()) > DIRECTORY_CACHE_BYTES):
            self.directory_pages.popitem(last=False)
        return reply

    def record_location_hint(self, expected, ref_id, parent, page, cursor=None, size=10):
        expected = scope(expected, authenticated=True)
        if type(page) is not int or not 1 <= page <= 10000 or type(size) is not int or not 1 <= size <= 20:
            return
        with self.lock:
            if self.closed or not self.accounts.is_current(expected):
                return
            key = (scope_key(expected), ref_id, parent)
            self.location_hints[key] = (self.clock(), dict(page=page, cursor=cursor, size=size))
            self.location_hints.move_to_end(key)
            while len(self.location_hints) > 256:
                self.location_hints.popitem(last=False)

    def get_location_hint(self, expected, ref_id, parent):
        expected = scope(expected, authenticated=True)
        with self.lock:
            self._prune()
            if self.closed or not self.accounts.is_current(expected):
                return None
            key = (scope_key(expected), ref_id, parent)
            value = self.location_hints.get(key)
            if value is None:
                return None
            self.location_hints.move_to_end(key)
            return dict(value[1])

    def clear_location_hint(self, expected, ref_id, parent):
        expected = scope(expected, authenticated=True)
        with self.lock:
            self.location_hints.pop((scope_key(expected), ref_id, parent), None)

    def directory_revision(self, expected, parent, *, refresh=False):
        """A refresh or eviction can retire only that account's folder chain."""
        with self.lock:
            key = scope_key(expected), parent
            if refresh or key not in self.folder_revisions:
                self.folder_revisions[key] = uuid4().hex
            self.folder_revisions.move_to_end(key)
            while len(self.folder_revisions) > 256:
                self.folder_revisions.popitem(last=False)
            return self.folder_revisions[key]

    def locate_file(self, expected, ref, *, operation):
        """Verified provider by-ID lookup; accelerates finding, never replaces prepare_play."""
        from bobbi_core.file_ref import from_selected, same_file, validate
        expected = scope(expected, authenticated=True)
        ref = validate(ref)
        if operation.expected != expected:
            raise PanError('PAN_SCOPE_INVALID')
        if (expected['provider'], expected['account_id']) != (ref['provider'], ref['account_id']):
            raise PanError('PAN_ACCOUNT_CHANGED')
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            self.accounts.require_current(expected)
            operation.check()
            revision = self.directory_revision(expected, ref['parent'])
        with self._using_client(expected, operation) as client:
            locate = getattr(client, 'locate_file', None)
            if not callable(locate):
                return None
            provider_fid = (ref['namespace'] + ':' + ref['file_id']) if expected['provider'] == 'aliyun' else ref['file_id']
            selected = locate(ref['parent'], provider_fid)
        if selected is None:
            return None
        if type(selected) is not dict or selected.get('directory') is not False:
            raise PanError('PAN_FILE_CHANGED')
        current = from_selected(expected, selected, ref['parent'])
        if current['id'] != ref['id'] or not same_file(ref, current):
            raise PanError('PAN_FILE_CHANGED')
        cache_key = (scope_key(expected), ref['parent'], 'locate', ref['id'], 1)
        result = dict(items=[deepcopy(selected)], page=1, has_more=False)
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            def publish_result():
                operation.check()
                if revision != self.directory_revision(expected, ref['parent']):
                    raise PanError('PAN_PAGE_EXPIRED')
                self.directory_cache[cache_key] = (self.clock(), deepcopy(result))
                self.directory_cache.move_to_end(cache_key)
                while (len(self.directory_cache) > 64 or
                       sum(len(encode_message(v[1])) for v in self.directory_cache.values()) > DIRECTORY_CACHE_BYTES):
                    self.directory_cache.popitem(last=False)
                return deepcopy(selected)
            return self.accounts.run_if_current(expected, publish_result)

    def list_files(self, expected, parent, page, cursor=None, refresh=False, continuation=None,
                   operation_id=None, operation=None, size=10):
        expected = scope(expected, authenticated=True)
        provider = expected['provider']
        if (type(parent) is not str or len(parent) > 4096 or type(page) is not int
                or not 1 <= page <= 10000 or type(refresh) is not bool
                or type(size) is not int or not 1 <= size <= 20
                or cursor is not None and (type(cursor) is not str or len(cursor) > 2048)):
            raise PanError('PAN_PAGE_INVALID')
        cache_key = (scope_key(expected), parent, page, cursor, size)
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            self.accounts.require_current(expected)
            self._prune()
            if operation is not None:
                if operation.expected != expected:
                    raise PanError('PAN_SCOPE_INVALID')
                operation.check()
            if operation_id is not None:
                _attempt_id(operation_id)
                if operation_id in self.operation_receipts:
                    raise PanError('PAN_OPERATION_EXPIRED')
            if continuation is not None:
                if refresh or type(continuation) is not str or not re.fullmatch(r'[0-9a-f]{32}\.[0-9]{1,5}', continuation):
                    raise PanError('PAN_PAGE_EXPIRED')
                snapshot, offset = continuation.split('.')
                value = self.directory_pages.get(snapshot)
                if (value is None or value[1] != cache_key or value[2] != self.directory_revision(expected, parent)
                        or not 0 < int(offset) < len(value[3]['items'])):
                    raise PanError('PAN_PAGE_EXPIRED')
                return self.accounts.run_if_current(expected, lambda:
                    self._slice_directory(value[3], cache_key, value[2], snapshot, int(offset)))
            if refresh:
                # A new first page invalidates the entire folder's previous
                # page/marker chain, not just the one page being requested.
                for token, snapshot in tuple(self.directory_pages.items()):
                    if snapshot[1][:2] == cache_key[:2]:
                        del self.directory_pages[token]
                for key in tuple(self.directory_cache):
                    if key[:2] == cache_key[:2]:
                        del self.directory_cache[key]
            revision = self.directory_revision(expected, parent, refresh=refresh)
            cached = self.directory_cache.get(cache_key)
            if not refresh and cached is not None and 0 <= self.clock() - cached[0] < DIRECTORY_TTL:
                self.directory_cache.move_to_end(cache_key)
                return self.accounts.run_if_current(expected, lambda:
                    self._slice_directory(cached[1], cache_key, revision))
        context = (nullcontext(operation) if operation is not None else
                   self.scan_operation(expected, operation_id, kind='directory', seconds=24,
                                       max_pages=1, max_items=100, max_requests=16))
        with context as active_operation:
            result = self.list_for_scan(expected, parent, page, cursor, operation=active_operation, size=size)
        # Check after all IO. Never publish a directory read for a logged-out
        # or switched account, even if the HTTP request itself succeeded.
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            def publish_result():
                active_operation.check()
                # A read already in flight when a refresh starts may finish,
                # but must not repopulate the freshly invalidated page cache.
                if revision != self.directory_revision(expected, parent):
                    raise PanError('PAN_PAGE_EXPIRED')
                reply = self._slice_directory(result, cache_key, revision)
                self.directory_cache[cache_key] = (self.clock(), deepcopy(result))
                self.directory_cache.move_to_end(cache_key)
                while (len(self.directory_cache) > 64 or
                       sum(len(encode_message(v[1])) for v in self.directory_cache.values()) > DIRECTORY_CACHE_BYTES):
                    self.directory_cache.popitem(last=False)
                return reply
            return self.accounts.run_if_current(expected, publish_result)

    @contextmanager
    def _using_stream_client(self, expected, operation):
        provider = expected['provider']
        operation.check()
        if not self.client_locks[provider].acquire(timeout=.1):
            operation.check()
            raise PanError('PAN_OPERATION_BUSY')
        try:
            with self.lock:
                if self.closed:
                    raise PanError('PAN_SERVICE_CLOSED')
            saved = self._stream_accounts.credentials(expected)
            client = self.client_factory(provider, saved)
            session = getattr(client, 'session', None)
            if session is not None and hasattr(session, 'operation'):
                session.operation = operation
            with _budget(client, 24):
                operation.check()
                yield client
            self._stream_accounts.require_current(expected)
            operation.check()
        finally:
            self.client_locks[provider].release()

    def _resolve_stream(self, body, expected):
        from .pan_stream import address
        if body['provider'] != expected['provider']:
            raise PanError('PAN_SCOPE_INVALID')
        if type(expected) is dict and expected.get('kind') == 'emby_source':
            import hashlib
            import json
            subject = json.dumps([expected['server_id'], expected['user_id']], separators=(',', ':'))
            op_scope = dict(
                provider=expected['provider'],
                account_id=expected['provider'] + ':' + hashlib.sha256(subject.encode('ascii')).hexdigest(),
                authenticated=True,
                epoch=0,
                source_id=expected['source_id'],
                generation=expected['generation'],
            )
            operation = Operation(
                op_scope,
                uuid4().hex,
                'resolve',
                clock=self.clock,
                seconds=24,
                max_requests=16,
                max_pages=1,
                max_items=1,
                current=lambda _: self._stream_accounts.require_current(expected),
                cooldowns=self.cooldowns,
            )
            operation.check()
            with self._using_stream_client(expected, operation) as client:
                resolved = client.resolve_original(body['selected'])
                # Some Emby servers ignore If-Match. Binding additionally checks
                # the response validator on every real Range before yielding bytes.
                try:
                    size, _, observed = client.session.probe_media(
                        resolved['url'], authenticated=True, with_identity=True)
                except PanError as error:
                    if str(error) != 'PAN_MEDIA_UNSUPPORTED':
                        raise
                    # An inconclusive optional probe mustn't remove a previously
                    # playable original. The normal exact Range checks still apply.
                else:
                    if size != body['size']:
                        raise PanError('PAN_FILE_CHANGED')
                    if observed.get('if_match'):
                        resolved = dict(resolved, headers=dict(resolved['headers'], **{'If-Match': observed['if_match']}))
                return address(
                    body,
                    resolved,
                    header_check=lambda value, url, headers: self._headers(value, url, headers, expected),
                )
        with self.scan_operation(expected, kind='resolve', seconds=24,
                                 max_requests=16, max_pages=1, max_items=1) as operation:
            with self._using_client(expected, operation) as client:
                resolved = client.resolve_original(body['selected'])
                result = (address(body, resolved,
                    header_check=lambda value, url, headers: self._headers(value, url, headers, expected))
                    if expected['provider'] in dict(SERVER_PROVIDERS) else address(body, resolved))
        return result

    def _headers(self, value, url, headers, expected=None):
        from . import pan_stream
        if value['provider'] not in dict(SERVER_PROVIDERS):
            return pan_stream.headers(value, url, headers)
        if expected is None:
            if self.streams is None:
                return False
            with self.streams.lock:
                entry = self.streams.records.get(value['request_id'])
                expected = entry.scope if entry is not None else None
        if expected is None:
            return False
        saved = self._stream_accounts.credentials(expected)
        from .server_http import Session, at_origin
        if 'If-Match' in headers:
            headers = dict(headers)
            if not re.fullmatch(r'"[!#-~]{1,128}"', headers.pop('If-Match')):
                return False
        return at_origin(saved['location'], url) and headers == Session(
            expected['provider'], saved['location'], saved['token'], device_id=saved.get('device_id')).headers()

    def prepare_play(self, expected, selected, request_id=None, *, directory_key=None):
        from .pan_stream import body
        expected = scope(expected, authenticated=True)
        ticket = _attempt_id(request_id) if request_id is not None else uuid4().hex
        checked = body(expected['provider'], selected, ticket)
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            self.accounts.require_current(expected)
            if ticket in self.cancelled_streams:
                raise PanError('PAN_SELECTION_CANCELLED')
            # The opaque ticket represents an item actually shown in this
            # account's directory, not an arbitrary locator supplied by a URL.
            prefix = scope_key(expected)
            matched_key = next((key for key, (_, value) in self.directory_cache.items()
                                if (directory_key is None or key == directory_key)
                                and key[0] == prefix and selected in value['items']), None)
            if matched_key is None:
                raise PanError('PAN_PLAY_EXPIRED')
            parent = matched_key[1]
            from bobbi_core.file_ref import from_selected
            file_ref = from_selected(expected, selected, parent)
            if len(matched_key) >= 5 and type(matched_key[2]) is int:
                hint_key = (prefix, file_ref['id'], parent)
                self.location_hints[hint_key] = (
                    self.clock(),
                    dict(page=matched_key[2], cursor=matched_key[3], size=matched_key[4]),
                )
                self.location_hints.move_to_end(hint_key)
                while len(self.location_hints) > 256:
                    self.location_hints.popitem(last=False)
            claim = dict(request_id=ticket, account=expected, selected=checked['selected'], file_ref=file_ref)
            if directory_key is not None:
                claim['from_directory'] = True
            self.play_tickets[ticket] = self.clock() + 120, claim
            while len(self.play_tickets) > 32:
                self.play_tickets.popitem(last=False)
        return dict(ticket=ticket)

    def claim_play(self, ticket):
        _attempt_id(ticket)
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            value = self.play_tickets.pop(ticket, None)
            if value is None or self.clock() >= value[0]:
                raise PanError('PAN_PLAY_EXPIRED')
            if ticket in self.cancelled_streams:
                raise PanError('PAN_SELECTION_CANCELLED')
            self.accounts.require_current(value[1]['account'])
            return value[1]

    def open_stream(self, expected, selected, request):
        from . import pan_stream
        from .owned_playback import emby_source_scope
        from bobbi_core.share_stream import ShareStream
        expected = scope(expected, authenticated=True)
        body = pan_stream.body(expected['provider'], selected, request)
        with self.lock:
            if self.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            self.accounts.require_current(expected)
            if request in self.cancelled_streams:
                raise PanError('PAN_SELECTION_CANCELLED')
            saved = self.servers.credentials(expected) if expected['provider'] in SERVERS else None
            if saved and 'user_token' not in saved:  # Legacy Plex is bound to the live settings.
                stream_scope = emby_source_scope(
                    provider=expected['provider'], source_id=expected['source_id'],
                    generation=expected['generation'],
                    server_id=saved['server_id'],
                    user_id=saved['user_id'],
                )
            else:
                stream_scope = expected
            if self.streams is None:
                self.streams = ShareStream(pan_stream.checked, self._resolve_stream, lambda url: True,
                    account=self._stream_accounts, body_check=pan_stream.checked, header_check=self._headers,
                    observer=lambda row: None, gateway=self.gateway)
            result = self.streams.register(body, account=stream_scope)
            with self.streams.lock:
                entry = self.streams.records[request]
        # Resolve exact metadata/original before publishing the local URL;
        # every later expired-address renewal repeats the same identity check.
        entry.grant()
        with self.lock:
            if self.closed or entry.cancelled() or request in self.cancelled_streams:
                raise PanError('PAN_SELECTION_CANCELLED')
            if stream_scope.get('kind') == 'emby_source':
                if entry.pinned_original:
                    from .source_media_http import content_fingerprint
                    url, tag = entry.pinned_original
                    fingerprint = content_fingerprint(url, body['size'], tag)
                else:
                    # A freshly resolved item/version/part, name and size can
                    # authorize its own history in this credential epoch, never
                    # a different edition or an old, unstamped reservation.
                    fingerprint = body['guid'].removeprefix('pan:')
                # Browse revisions change on A->B->A. Bind the file to the
                # credential epoch instead; edits/removal rotate its local key.
                stamp = self.servers.run_in_registry(expected, lambda db:
                    db.emby_file_stamp(expected['source_id'], body['guid'], fingerprint), read_only=True, timeout=.08)
                if stamp:
                    result = dict(result, resume_stamp=stamp)
            return self._stream_accounts.run_if_current(stream_scope, lambda: dict(result, account=expected))

    def close_stream(self, expected, request):
        expected = scope(expected, authenticated=True)
        _attempt_id(request)
        with self.lock:
            if expected['provider'] in SERVERS:
                self.servers.check_retirement(expected)
            else:
                self.accounts.require_current(expected)
            if self.streams is not None:
                with self.streams.lock:
                    entry = self.streams.records.get(request)
                    if entry is not None:
                        same_scope = entry.scope == expected or (
                            expected['provider'] in SERVERS
                            and type(entry.scope) is dict
                            and entry.scope.get('kind') == 'emby_source'
                            and entry.scope.get('provider') == expected['provider']
                            and entry.scope.get('source_id') == expected['source_id']
                            and entry.scope.get('generation') == expected['generation']
                        )
                        if not same_scope:
                            raise PanError('PAN_SCOPE_INVALID')
                        entry.revoke()
            self.cancelled_streams[request] = self.clock()
            while len(self.cancelled_streams) > 128:
                self.cancelled_streams.popitem(last=False)
            for token_key, state in tuple(self.relocation_states.items()):
                if state['request_id'] == request and state['expected'] == expected:
                    state['cancelled_event'].set()
                    del self.relocation_states[token_key]
            self.cancelled_relocations[request] = (self.clock(), expected)
            return dict(cancelled=True)

    def magnet_tasks(self, account):
        """Preparation only. No IPC route, tickets, or guest account lookup."""
        from .pan_115_accounts import projected
        expected = projected(account)
        with self.scan_operation(expected, kind='resolve', max_requests=1, seconds=2.5) as operation:
            with self._using_client(expected, operation) as client:
                return client.magnet_tasks()

    def _offline_tasks(self, expected, page, operation_id):
        expected = scope(expected, '115', authenticated=True)
        with self.scan_operation(expected, operation_id, kind='directory',
                                 max_requests=2, seconds=24) as operation:
            with self._using_client(expected, operation) as client:
                result = client.offline_tasks(page)
        # Keep remote identities inside the Host. An unidentifiable or
        # ambiguous task remains visible but cannot authorize a deletion.
        keys = [item.get('key') for item in result['items']]
        with self.lock:
            operation.check()
            for item in result['items']:
                revision = item.pop('revision', None)
                if revision and keys.count(item['key']) == 1:
                    ticket = item['delete_ticket'] = uuid4().hex
                    self.offline_tickets[ticket] = (self.clock(), expected, page, item['key'], revision)
            self._prune()
            return self.accounts.run_if_current(expected, lambda: result)

    def _delete_offline_task(self, expected, ticket, delete_files):
        expected = scope(expected, '115', authenticated=True)
        if type(delete_files) is not bool:
            raise PanError('PAN_SELECTION_INVALID')
        with self.lock:
            self._prune()
            self.accounts.require_current(expected)
            # Consume before network I/O, including ambiguous timeouts.
            selection = self.offline_tickets.pop(_attempt_id(ticket), None)
            if selection is None or selection[1] != expected:
                raise PanError('PAN_SELECTION_CANCELLED')
        _, _, page, key, revision = selection
        with self.scan_operation(expected, ticket, kind='offline_delete',
                                 max_requests=34, seconds=20) as operation:
            with self._using_client(expected, operation) as client:
                try:
                    removed = client.delete_offline_task(page, key, revision, delete_files, operation)
                finally:
                    if delete_files:
                        # The task can cover a whole torrent and the reply can
                        # be lost. Retire stale reads for this account only.
                        account = scope_key(expected)
                        with self.lock:
                            for cache in (self.directory_cache, self.folder_revisions):
                                for cache_key in tuple(cache):
                                    if cache_key[0] == account:
                                        del cache[cache_key]
        self.accounts.require_current(expected)
        if self.offline_removed is not None:
            self.offline_removed(expected, removed, delete_files)
        return dict(accepted=True)

    def dispatch(self, action, body):
        if self.closed or type(body) is not dict:
            raise PanError('PAN_SERVICE_CLOSED')
        fields = set(body)
        if action == 'pan_status' and not body:
            return self.status()
        if action == 'pan_plex_link':
            from .plex_pairing import dispatch
            return dispatch(self, _attempt_id(body.get('attempt')), body)
        if action == 'pan_server_activate' and fields == {'source_id', 'generation', 'expected'}:
            return self.servers.activate_server(**body, publish=self._server_publish)
        if action == 'pan_directory':
            with self.lock:
                if self.directory is None:
                    from .pan_directory import DriveDirectory
                    self.directory = DriveDirectory(self)
            return self.directory.dispatch(body)
        if action == 'pan_server_activate_emby' and fields == {'source_id', 'generation', 'expected'}:
            return self.servers.activate_emby(**body, publish=self._server_publish)
        if action == 'pan_emby_direct' and fields - {'authenticated', 'open_session'} in (
                {'expected', 'item_id', 'media_id'}, {'source_scope', 'item_id', 'media_id'}):
            authenticated = body.get('authenticated', False)
            open_session = body.get('open_session', False)
            if type(authenticated) is not bool or type(open_session) is not bool:
                raise PanError('PAN_ROUTE_REJECTED')
            if 'source_scope' in body:
                return self._direct_emby_source(
                    body['source_scope'],
                    body['item_id'],
                    body['media_id'],
                    authenticated=authenticated,
                    open_session=open_session,
                )
            expected = scope(body['expected'], authenticated=True)
            if expected['provider'] not in ('emby', 'jellyfin'):
                raise PanError('PAN_SCOPE_INVALID')
            with self.scan_operation(expected, kind='metadata', max_requests=7, seconds=24) as operation:
                with self._using_client(expected, operation) as client:
                    result = (
                        client.open_playback_session(body['item_id'], body['media_id'], authenticated=authenticated)
                        if open_session
                        else client.direct_original(body['item_id'], body['media_id'], authenticated=authenticated)
                    )
            return self.accounts.run_if_current(expected, lambda: result)
        if (action == 'pan_server_register' and {'provider', 'name', 'expected_source'} <= fields
                and fields - {'provider', 'name', 'expected_source', 'discovered_id'} in (
                    set(), {'location', 'secret'}, {'location', 'username', 'password'})):
            return self.servers.register(**body, current=lambda: not self.closed, publish=self._server_publish)
        if action == 'pan_login_manual' and fields == {'provider', 'attempt', 'expected', 'secret'}:
            return self.begin(body['provider'], body['attempt'], body['expected'], supplied=body['secret'])
        if action == 'pan_login_begin' and fields == {'provider', 'attempt', 'expected'}:
            return self.begin(body['provider'], body['attempt'], body['expected'])
        if action == 'pan_login_commit' and fields == {'provider', 'attempt', 'original_account'}:
            if type(body['original_account']) is not str or not body['original_account']:
                raise PanError('PAN_ACCOUNT_CHANGED')
            return self.commit(body['provider'], body['attempt'], original_account=body['original_account'])
        if fields == {'provider', 'attempt'}:
            method = {'pan_login_poll': self.poll, 'pan_login_commit': self.commit,
                      'pan_login_cancel': self.cancel}.get(action)
            if method:
                try:
                    return method(body['provider'], body['attempt'])
                except PanError as error:
                    if action != 'pan_login_poll' or str(error) not in ('PAN_NETWORK_ERROR', 'PAN_QR_POLL_RETRY'):
                        raise
                    with self.lock:
                        attempt = self._find(body['provider'], body['attempt'])
                        if not self._live(attempt):
                            return attempt.view()
                        # A bounded HTTP long-poll can time out before the
                        # user scans. Report a retry, never fake "waiting".
                        result = dict(attempt=attempt.id, state='retry', reason='network')
                        phase = getattr(attempt.flow, 'phase', None)
                        if phase in ('confirm', 'exchange', 'identity'):
                            result['phase'] = phase  # Fixed enum only, never ticket/exception text.
                        return result
        if action == 'pan_logout' and fields == {'expected'}:
            return self.logout(body['expected'])
        if action == 'pan_cancel_operation' and fields == {'expected', 'operation_id'}:
            return self.cancel_operation(body['expected'], body['operation_id'])
        if action == 'pan_open_stream' and fields == {'expected', 'selected', 'request_id'}:
            return self.open_stream(body['expected'], body['selected'], body['request_id'])
        if action == 'pan_close_stream' and fields == {'expected', 'request_id'}:
            return self.close_stream(body['expected'], body['request_id'])
        if action == 'pan_prepare_play' and fields == {'expected', 'selected'}:
            return self.prepare_play(body['expected'], body['selected'])
        if action == 'pan_claim_play' and fields == {'ticket'}:
            return self.claim_play(body['ticket'])
        if action == 'pan_offline_tasks' and fields == {'expected', 'page', 'operation_id'}:
            return self._offline_tasks(**body)
        if action == 'pan_delete_offline_task' and fields == {'expected', 'ticket', 'delete_files'}:
            return self._delete_offline_task(**body)
        if (action == 'pan_list_files' and {'expected', 'parent', 'page'} <= fields
                and fields <= {'expected', 'parent', 'page', 'cursor', 'refresh', 'continuation', 'operation_id'}):
            return self.list_files(body['expected'], body['parent'], body['page'],
                body.get('cursor'), body.get('refresh', False), body.get('continuation'), body.get('operation_id'))
        raise PanError('PAN_ACTION_INVALID')

    def _direct_emby_source(self, source_scope, item_id, media_id, *, authenticated=False, open_session=False):
        from bobbi_core.library_contract import LibraryError
        if (
            not isinstance(source_scope, dict)
            or source_scope.get('kind') != 'emby_source'
            or source_scope.get('provider') not in ('emby', 'jellyfin')
            or not isinstance(source_scope.get('source_id'), str)
            or not re.fullmatch(r'[0-9a-f]{32}', source_scope['source_id'])
            or not isinstance(source_scope.get('generation'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', source_scope['generation'])
            or not isinstance(source_scope.get('server_id'), str)
            or not source_scope['server_id']
            or not isinstance(source_scope.get('user_id'), str)
            or not source_scope['user_id']
        ):
            raise PanError('PAN_SCOPE_INVALID')
        sid = source_scope['source_id']
        gen = source_scope['generation']
        store = self.servers._registry(timeout=0.5)
        try:
            src, matched = store.source_session_snapshot(sid, gen)
        except LibraryError:
            raise PanError('PAN_ACCOUNT_CHANGED') from None
        finally:
            store.close()
        if (
            not matched
            or src.kind != 'media_server'
            or src.metadata.get('provider') != source_scope['provider']
            or src.metadata.get('server_id') != source_scope['server_id']
            or src.metadata.get('user_id') != source_scope['user_id']
            or not src.password
        ):
            raise PanError('PAN_ACCOUNT_CHANGED')
        saved = self.servers._credentials(src)
        client = self.client_factory(saved['provider'], saved)
        with _budget(client, 24):
            result = (
                client.open_playback_session(item_id, media_id, authenticated=authenticated)
                if open_session
                else client.direct_original(item_id, media_id, authenticated=authenticated)
            )
        store = self.servers._registry(timeout=0.5)
        try:
            current_src, current_matched = store.source_session_snapshot(sid, gen)
            if current_src != src or not current_matched or not self.servers.current():
                raise PanError('PAN_ACCOUNT_CHANGED')
            return result
        except LibraryError:
            raise PanError('PAN_ACCOUNT_CHANGED') from None
        finally:
            store.close()

    def close(self):
        with self.lock:
            self.closed = True
            self.plex_link = None
            self.directory_cache.clear()
            self.directory_pages.clear()
            self.folder_revisions.clear()
            if self.directory is not None:
                self.directory.close()
            self.location_hints.clear()
            for state in self.relocation_states.values():
                state['cancelled_event'].set()
            self.relocation_states.clear()
            self.history_play_receipts.clear()
            self.cancelled_relocations.clear()
            for operation in self.operations.values():
                operation.cancelled.set()
            self.play_tickets.clear()
            self.offline_tickets.clear()
            for attempt in self.attempts.values():
                attempt.cancelled.set()
                attempt.saved = None
            streams = self.streams
        if streams is not None:
            streams.close()
        self.unsubscribe()
