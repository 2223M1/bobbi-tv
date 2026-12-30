"""Device-local service control, authenticated and independent of native IPC."""
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
from socketserver import ThreadingMixIn
import tempfile
from threading import BoundedSemaphore, Thread
from urllib.request import HTTPHandler, HTTPRedirectHandler, Request
from .direct_http import build_opener
from .paths import profile, runtime_registration as _registration

MAX_MESSAGE_BYTES = 16384
_GENERAL_SLOTS = 4
_OWNERSHIP_SLOTS = 2
_PARSING_SLOTS = 4
LOGIN_ERROR_PHASES = frozenset(('qr', 'confirm', 'exchange', 'identity'))
LOGIN_ERROR_ACTIONS = frozenset(('pan_login_begin', 'pan_login_poll'))
CATALOG_ERRORS = frozenset(('CATALOG_ACCOUNT_MISMATCH', 'CATALOG_ACTION_INVALID', 'CATALOG_SCAN_BUSY',
    'CATALOG_SERVICE_CLOSED', 'CATALOG_PAGE_INVALID', 'CATALOG_REVIEW_STATE', 'CATALOG_TASK_NOT_FOUND',
    'CATALOG_FILE_NOT_FOUND', 'CATALOG_TASK_STATE', 'CATALOG_TASK_TERMINAL', 'CATALOG_BATCH_LIMIT',
    'CATALOG_ID_INVALID', 'CATALOG_MAPPING_INVALID', 'CATALOG_REVIEW_INVALID', 'CATALOG_METADATA_INVALID',
    'CATALOG_SCHEMA_UNSUPPORTED', 'CATALOG_STORAGE_UNSAFE', 'CATALOG_REPLY_LIMIT',
    'CATALOG_QUERY_INVALID', 'CATALOG_CURSOR_STALE', 'CATALOG_RECHECK_INCOMPLETE',
    'CATALOG_SOURCE_UNAVAILABLE', 'CATALOG_REQUEST_REUSED', 'CATALOG_GROUP_AMBIGUOUS',
    'CATALOG_REFERENCE_INVALID', 'CATALOG_SOURCE_UNSUPPORTED', 'CATALOG_AUTHORITY_CHANGED',
    'CATALOG_FILE_CHANGED', 'CATALOG_SELECTION_CANCELLED', 'CATALOG_PLAY_EXPIRED',
    'CATALOG_TRANSFER_SEGMENTS_UNSUPPORTED', 'CATALOG_NETWORK_INCOMPLETE', 'CATALOG_NETWORK_METADATA_REQUIRED',
    'CATALOG_PROFILE_CHANGED'))


def encode_message(value):
    """The wire budget counts UTF-8 bytes, not characters or ASCII escapes."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError('Local service redirect rejected')


class ServiceRejected(ValueError):
    """A fixed local category, never exception text from a remote service."""
    code = 'SELECTION_UNVERIFIED'


def bind_call(path):
    """Bind an existing session to one runtime, never to a later profile/host."""
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('Absolute runtime path required')
    token = _registration(path)['token']
    revoked = False
    def bound(action, body, timeout=3, *, cancelled=None):
        nonlocal revoked
        if revoked:
            raise OSError('RUNTIME_INSTANCE_CHANGED')
        try:
            if cancelled is None:
                return call(action, body, timeout=timeout, path=path, expected_token=token)
            return call(action, body, timeout=timeout, path=path, expected_token=token, cancelled=cancelled)
        except OSError as error:
            if str(error) == 'RUNTIME_INSTANCE_CHANGED':
                revoked = True
            raise
    return bound


def _bound_registration(path, token):
    try:
        data = _registration(path)
        if not hmac.compare_digest(data['token'].encode('utf-8'), token.encode('utf-8')):
            raise ValueError('changed')
        return data
    except (OSError, ValueError, TypeError, KeyError):
        raise OSError('RUNTIME_INSTANCE_CHANGED') from None


def _directory_reply(port, raw, headers, timeout, cancelled):
    """One loopback POST. Back releases the invoker, Host retains its request lease."""
    from http.client import HTTPConnection, HTTPException
    from select import select
    from time import monotonic
    deadline = monotonic() + timeout
    connection = HTTPConnection('127.0.0.1', port, timeout=min(timeout, .3))
    try:
        if cancelled():
            raise InterruptedError('Directory closed')
        connection.request('POST', '/control', body=raw, headers=headers)
        while not select([connection.sock], [], [], .05)[0]:
            if cancelled():
                raise InterruptedError('Directory closed')
            if monotonic() >= deadline:
                raise TimeoutError('Directory timed out')
        with connection.getresponse() as response:
            if response.status != 200:
                raise OSError('Directory unavailable')
            return response.read(MAX_MESSAGE_BYTES + 1)
    except HTTPException:
        raise OSError('Directory unavailable') from None
    finally:
        connection.close()


def call(action, body, timeout=3, *, path=None, expected_token=None, cancelled=None):
    if (path is None) != (expected_token is None):
        raise ValueError('Runtime binding requires path and token')
    if path is None:
        path = profile(name='runtime.json')
    elif (not Path(path).is_absolute() or type(expected_token) is not str
            or len(expected_token) != 64):
        raise ValueError('Invalid runtime binding')
    data = (_bound_registration(path, expected_token) if expected_token is not None
            else _registration(path))
    raw = encode_message({'action': action, 'body': body})
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ValueError('Local request too large')
    headers = {'Authorization': 'Bearer ' + data['token'], 'Content-Type': 'application/json'}
    if cancelled is not None:
        if expected_token is None or action not in ('pan_directory', 'library_directory'):
            raise ValueError('Bound directory read required')
        reply = _directory_reply(data['port'], raw, headers, timeout, cancelled)
    else:
        request = Request('http://127.0.0.1:%d/control' % data['port'], data=raw, headers=headers)
        with build_opener(HTTPHandler(), NoRedirect()).open(request, timeout=timeout) as response:
            reply = response.read(MAX_MESSAGE_BYTES + 1)
    if expected_token is not None:
        _bound_registration(path, expected_token)
    if len(reply) > MAX_MESSAGE_BYTES:
        raise ValueError('Local reply too large')
    result = json.loads(reply)
    if result.get('ok') is not True:
        if action == 'source_stream_open' and result.get('error') == 'source_media':
            from .source_media_http import MESSAGES
            from bobbi_core.library_contract import LibraryError
            code = result.get('code')
            if type(code) is str and code in MESSAGES:
                raise LibraryError(code)
        if result.get('error') == 'pan':
            from .pan_accounts import PanError, PUBLIC_ERRORS
            if (isinstance(action, str) and action.startswith(('pan_', 'catalog_'))
                    and type(result.get('code')) is str and result['code'] in PUBLIC_ERRORS):
                error = PanError(result['code'])
                phase = result.get('phase')
                if action in LOGIN_ERROR_ACTIONS and type(phase) is str and phase in LOGIN_ERROR_PHASES:
                    error.login_phase = phase
                raise error
        if (result.get('error') == 'catalog' and isinstance(action, str) and action.startswith('catalog_')
                and type(result.get('code')) is str and result['code'] in CATALOG_ERRORS):
            raise ValueError(result['code'])
        if result.get('error') == 'unavailable':
            raise OSError('Local service temporarily unavailable')
        if result.get('error') == 'selection_unverified':
            raise ServiceRejected('Selected file is not eligible for automatic preparation')
        raise ValueError('Local service rejected request')
    return result['result']


def _ownership_request(action, body):
    """Reserve capacity for the stock selection protocol. Only the owner grants it."""
    if action != 'standard_playback' or not isinstance(body, dict):
        return False
    request = body.get('request_id')
    if not isinstance(request, str) or not re.fullmatch('[0-9a-f]{32}', request):
        return False
    operation = body.get('operation')
    if operation in ('current', 'cancel'):
        return set(body) == {'operation', 'request_id'}
    if operation in ('torrent_reserve', 'torrent_current'):
        chosen = body.get('selection_identity')
        return (set(body) == {'operation', 'request_id', 'selection_identity'} and isinstance(chosen, str)
                and re.fullmatch('bt:[0-9a-f]{40}|transport:[0-9a-f]{64}', chosen) is not None)
    if operation == 'torrent_bind':
        from bobbi_core.public_torrent import valid_binding
        return valid_binding(body)
    if operation == 'select':
        fields = {'operation', 'request_id', 'account'}
        if 'retry_of' in body:
            prior = body['retry_of']
            return (set(body) == fields | {'retry_of'} and isinstance(body['account'], dict)
                    and isinstance(prior, str) and re.fullmatch('[0-9a-f]{32}', prior) is not None
                    and prior != request)
        if body.get('offline_115') is True:
            fields.add('offline_115')
            if 'offline_target' in body:
                from bobbi_core.public_torrent import valid_pick_target
                if not valid_pick_target(body['offline_target']):
                    return False
                fields.add('offline_target')
        elif body.get('local_bt') is True:
            fields.add('local_bt')
        previous = body.get('replace_request')
        if isinstance(previous, str) and re.fullmatch('[0-9a-f]{32}', previous) and previous != request:
            fields.add('replace_request')
        return set(body) == fields and isinstance(body.get('account'), dict)
    if operation == 'register':
        data = body.get('data')
        return (set(body) == {'operation', 'request_id', 'data'} and isinstance(data, dict)
                and data.get('request_id') == request and isinstance(data.get('_account'), dict)
                and isinstance(data.get('url'), str) and bool(data['url']))
    return False


class Server(ThreadingMixIn, HTTPServer):
    # A disabled addon is not quiescent until its admitted requests finish.
    # Socket reads and dispatch IO already have finite deadlines. The installer
    # keeps its own bounded wait and refuses replacement while this lease lives.
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = False
    request_queue_size = _GENERAL_SLOTS + _OWNERSHIP_SLOTS + _PARSING_SLOTS

    def __init__(self, address, handler):
        super().__init__(address, handler)
        # Socket reads stay on bounded workers. A partial POST cannot stall
        # accept, and slow directory calls cannot consume the playback reserve.
        self.connections = BoundedSemaphore(self.request_queue_size)
        self.slots = BoundedSemaphore(_GENERAL_SLOTS)
        self.ownership = BoundedSemaphore(_OWNERSHIP_SLOTS)

    def process_request(self, request, address):
        if not self.connections.acquire(False):
            request.close()
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.connections.release()

    def dispatch_request(self, action, body):
        if _ownership_request(action, body) and self.ownership.acquire(False):
            slots = self.ownership
        elif self.slots.acquire(False):
            slots = self.slots
        else:
            raise OSError('Local service temporarily unavailable')
        try:
            return self.dispatch(action, body)
        finally:
            slots.release()

    def handle_error(self, *args):
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def do_POST(self):
        if self.path != '/control' or not hmac.compare_digest(
                self.headers.get('Authorization', ''), 'Bearer ' + self.server.token):
            self.send_error(403)
            return
        request = None
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_MESSAGE_BYTES:
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            request = json.loads(raw)
            if not isinstance(request, dict) or set(request) != {'action', 'body'}:
                raise ValueError
            response = {'ok': True, 'result': self.server.dispatch_request(request['action'], request['body'])}
        except OSError:
            # Fixed category only. Preserve unavailable vs explicit rejection
            # so read-only callers may retry; never send exception text/URLs.
            response = {'ok': False, 'error': 'unavailable'}
        except Exception as error:
            response = {'ok': False}
            if type(request) is dict and request.get('action') == 'source_stream_open':
                from .source_media_http import MESSAGES
                code = getattr(error, 'code', None)
                if type(code) is str and code in MESSAGES:
                    response.update(error='source_media', code=code)
            from .pan_accounts import PanError, PUBLIC_ERRORS
            if (isinstance(error, PanError) and str(error) in PUBLIC_ERRORS
                    and type(request) is dict and isinstance(request.get('action'), str)
                    and request['action'].startswith(('pan_', 'catalog_'))):
                response.update(error='pan', code=str(error))
                phase = getattr(error, 'login_phase', None)
                if (request['action'] in LOGIN_ERROR_ACTIONS
                        and type(phase) is str and phase in LOGIN_ERROR_PHASES):
                    response['phase'] = phase
            if (isinstance(error, ValueError) and str(error) in CATALOG_ERRORS and type(request) is dict
                    and isinstance(request.get('action'), str) and request['action'].startswith('catalog_')):
                response.update(error='catalog', code=str(error))
            if isinstance(error, ValueError) and str(error) == 'PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED':
                response['error'] = 'selection_unverified'
        try:
            raw = encode_message(response)
            if len(raw) > MAX_MESSAGE_BYTES:
                raise ValueError('Reply too large')
        except (ValueError, TypeError):
            raw = b'{"ok":false,"error":"message_too_large"}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(raw)


class Runtime:
    def __init__(self, dispatch, path=None):
        from .instance_lock import InstanceLock
        self.path = Path(path) if path else profile(name='runtime.json')
        self.lease = InstanceLock(str(self.path) + '.lock')
        self.server = Server(('127.0.0.1', 0), Handler)
        self.server.token = secrets.token_hex(32)
        self.server.dispatch = dispatch
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .5}, daemon=True)
        self.started = False
        self.closed = False

    def start(self, prepare=None):
        if self.started or self.closed:
            raise RuntimeError('Runtime is not restartable')
        self.lease.acquire()
        name = None
        try:
            if prepare is not None:
                prepare()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=str(self.path.parent), prefix='.runtime-')
            with os.fdopen(fd, 'w') as stream:
                json.dump({'port': self.server.server_port, 'token': self.server.token}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            self.thread.start()
            self.started = True
            os.replace(name, self.path)
        except BaseException:
            self.close()
            raise
        finally:
            if name and os.path.exists(name):
                os.unlink(name)

    def close(self, release_lease=True):
        if self.closed:
            return
        def report(code):
            try:
                getattr(self, 'report', lambda value: None)(code)
            except Exception:
                pass  # Never skip a drain because optional logging failed.
        if self.started:
            report('RUNTIME_CLOSE_SHUTDOWN_BEGIN')
            self.server.shutdown()
            report('RUNTIME_CLOSE_SHUTDOWN_END')
        report('RUNTIME_CLOSE_REQUEST_DRAIN_BEGIN')
        self.server.server_close()
        report('RUNTIME_CLOSE_REQUEST_DRAIN_END')
        if self.started:
            self.thread.join()
        report('RUNTIME_CLOSE_LOOP_JOINED')
        # A newer service instance must not lose its own registration.
        try:
            if json.loads(self.path.read_text())['token'] == self.server.token:
                self.path.unlink()
        except (OSError, ValueError, KeyError):
            pass
        if release_lease:
            self.lease.close()
        self.closed = True
