"""Optional, TV-approved browser session over the existing local Host APIs.

This owns no sources, cloud credentials, media files, jobs or playback. Only a
short-lived single-browser permission is retained in memory.
"""
import base64
import hmac
from hashlib import sha256
from http.cookies import SimpleCookie
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
from threading import Event, RLock
import time
from urllib.parse import urlsplit

MAX_BODY = 8192
MAX_REPLY = 16384
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_CHUNK = 4096
UPLOAD_IDLE_SECONDS = 60
UPLOAD_TOTAL_SECONDS = 300
SESSION_SECONDS = 900
COOKIE = 'bobbi_management'
SCOPES = frozenset(('catalog_read', 'catalog_review', 'catalog_tasks'))
SOURCE_IMPORT_SCOPES = frozenset(('source_import',))
SUBTITLE_UPLOAD_SCOPES = frozenset(('subtitle_upload',))
LOCAL_SCOPES = SOURCE_IMPORT_SCOPES | SUBTITLE_UPLOAD_SCOPES
ACTION_SCOPE = {
    'catalog_sources': 'catalog_read', 'catalog_items': 'catalog_read', 'catalog_jobs': 'catalog_read',
    'catalog_history': 'catalog_read',
    'catalog_query': 'catalog_read', 'catalog_item': 'catalog_read', 'catalog_receipt': 'catalog_review',
    'catalog_candidates': 'catalog_read', 'catalog_group': 'catalog_read',
    'catalog_preview': 'catalog_review', 'catalog_apply': 'catalog_review',
    'catalog_cancel': 'catalog_tasks', 'catalog_scan': 'catalog_tasks',
    'source_import_status': 'source_import',
    'source_import_begin': 'source_import',
    'source_import_chunk': 'source_import',
    'source_import_commit': 'source_import',
    'source_import_cancel': 'source_import',
    'subtitle_upload_status': 'subtitle_upload',
    'subtitle_upload_begin': 'subtitle_upload',
    'subtitle_upload_chunk': 'subtitle_upload',
    'subtitle_upload_commit': 'subtitle_upload',
    'subtitle_upload_cancel': 'subtitle_upload',
}
class PhoneError(ValueError):
    def __init__(self, code, status=403):
        super().__init__(code)
        self.status = status


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _id(value, length=32):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{%d}' % length, value):
        raise PhoneError('INVALID_REQUEST', 400)
    return value


def _page(args):
    offset, limit = args.get('offset', 0), args.get('limit', 5)
    if type(offset) is not int or not 0 <= offset <= 100000 or type(limit) is not int or not 1 <= limit <= 5:
        raise PhoneError('INVALID_REQUEST', 400)
    return offset, limit


def _import_addresses(args):
    """Optional TV-side connection hints. Validate locally without looking up hosts."""
    from bobbi_core import t4
    addresses = {}
    for field in ('alist_url', 'bridge_url'):
        value = args.get(field, '')
        if type(value) is not str or len(value) > 2048 or any(ord(c) < 32 for c in value):
            raise PhoneError('INVALID_IMPORT_ADDRESS', 400)
        value = value.strip()
        if not value:
            continue
        if re.match(r'^\d{1,3}(?:\.\d{1,3}){3}(?:[:/]|$)', value):
            value = 'http://' + value
        try:
            address = t4.endpoint(value)
            if field == 'alist_url' and urlsplit(address).query:
                raise ValueError()
        except ValueError:
            raise PhoneError('INVALID_IMPORT_ADDRESS', 400) from None
        addresses[field] = address
    return addresses


def _upload_parameters(action, args):
    subtitle = action.startswith('subtitle_upload_')
    limit = MAX_IMPORT_BYTES
    if subtitle:
        from lib.services.subtitle_server import MAX_SUBTITLE_BYTES, sanitize_subtitle_filename
        limit = MAX_SUBTITLE_BYTES
    verb = action.rsplit('_', 1)[-1]
    if verb == 'status' and not args:
        return {}
    uid = _id(args.get('upload_id'))
    if verb in ('commit', 'cancel') and set(args) == {'upload_id'}:
        return {'upload_id': uid}
    if verb == 'chunk' and set(args) == {'upload_id', 'offset', 'data_b64'}:
        offset, data = args['offset'], args['data_b64']
        if type(offset) is not int or not 0 <= offset < limit or type(data) is not str or len(data) > 6000:
            raise PhoneError('INVALID_REQUEST', 400)
        try:
            chunk = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            raise PhoneError('INVALID_REQUEST', 400) from None
        if not 1 <= len(chunk) <= MAX_IMPORT_CHUNK:
            raise PhoneError('INVALID_REQUEST', 400)
        return dict(upload_id=uid, offset=offset, chunk=chunk)
    required = {'upload_id', 'file_name', 'total_bytes', 'sha256'}
    optional = {'target_id'} if subtitle else {'base_url', 'alist_url', 'bridge_url'}
    if verb != 'begin' or not required <= set(args) <= required | optional:
        raise PhoneError('INVALID_REQUEST', 400)
    total, name = args['total_bytes'], args['file_name']
    if type(total) is not int or not 1 <= total <= limit:
        raise PhoneError('INVALID_REQUEST', 400)
    result = dict(upload_id=uid, total_bytes=total, sha256=_id(args['sha256'], 64))
    if subtitle:
        try:
            name = sanitize_subtitle_filename(name)
        except ValueError as exc:
            raise PhoneError(str(exc), 400) from None
        target = args.get('target_id')
        return dict(result, file_name=name, target_id=_id(target) if target is not None else None)
    base = args.get('base_url', '')
    if (type(name) is not str or not 1 <= len(name.strip()) <= 128
            or not name.strip().lower().endswith(('.json', '.xlsx', '.txt', '.png'))
            or any(ord(c) < 32 or c in '/\\' for c in name)
            or type(base) is not str or len(base) > 2048 or any(ord(c) < 32 for c in base)):
        raise PhoneError('INVALID_REQUEST', 400)
    return dict(result, file_name=name.strip(), base_url=base.strip(), addresses=_import_addresses(args))


def parameters(action, args):
    if type(args) is not dict or len(encode(args)) > MAX_BODY:
        raise PhoneError('INVALID_REQUEST', 400)
    if action.startswith(('source_import_', 'subtitle_upload_')):
        return _upload_parameters(action, args)
    allowed = {
        'catalog_sources': {'offset', 'limit'}, 'catalog_items': {'source', 'state', 'offset', 'limit'},
        'catalog_jobs': {'task', 'offset', 'limit'}, 'catalog_preview': {'commands'},
        'catalog_history': {'offset', 'limit'},
        'catalog_query': {'query', 'cursor', 'limit'}, 'catalog_item': {'file_id'}, 'catalog_receipt': {'request_id'},
        'catalog_candidates': {'query', 'media_kind', 'year'},
        'catalog_group': {'file_id', 'source_id', 'offset', 'limit', 'projection_revision'},
        'catalog_apply': {'commands', 'request_id'}, 'catalog_cancel': {'task_id'}, 'catalog_scan': {'source_id'},
    }
    if action not in allowed or not set(args) <= allowed[action]:
        raise PhoneError('ACTION_FORBIDDEN')
    args = dict(args)
    if action in ('catalog_sources', 'catalog_items', 'catalog_jobs', 'catalog_history'):
        args['offset'], args['limit'] = _page(args)
        for key in ('source', 'task'):
            if args.get(key) is not None:
                _id(args[key])
        if args.get('state') not in (None, 'unmatched', 'ambiguous', 'proposed', 'auto_matched', 'confirmed', 'ignored'):
            raise PhoneError('INVALID_REQUEST', 400)
    elif action == 'catalog_candidates':
        from lib.clients.tmdb.catalog_candidates import parameters as candidate_parameters
        try:
            args = candidate_parameters(args)
        except (ValueError, TypeError):
            raise PhoneError('INVALID_REQUEST', 400) from None
    elif action == 'catalog_group':
        _id(args.get('file_id'), 64)
        args['offset'], args['limit'] = _page(args)
        if args.get('source_id') is not None:
            _id(args['source_id'])
        if args.get('projection_revision') is not None and (type(args['projection_revision']) is not int or args['projection_revision'] < 0):
            raise PhoneError('INVALID_REQUEST', 400)
    elif action == 'catalog_query':
        from bobbi_core.catalog_query import parameters as query_parameters
        try:
            args['query'] = query_parameters(args.get('query', {}))
        except (ValueError, TypeError):
            raise PhoneError('INVALID_REQUEST', 400) from None
        args['limit'] = args.get('limit', 20)
        if type(args['limit']) is not int or not 1 <= args['limit'] <= 32:
            raise PhoneError('INVALID_REQUEST', 400)
        if args.get('cursor') is not None:
            _id(args['cursor'])
    elif action in ('catalog_preview', 'catalog_apply'):
        if (set(args) != allowed[action] or type(args['commands']) is not list
                or not 1 <= len(args['commands']) <= 5):
            raise PhoneError('INVALID_REQUEST', 400)
        from bobbi_core.catalog_review import command
        try:
            args['commands'] = [command(value) for value in args['commands']]
        except (ValueError, TypeError, KeyError):
            raise PhoneError('INVALID_REQUEST', 400) from None
        if action == 'catalog_apply':
            _id(args['request_id'])
    else:
        if set(args) != allowed[action]:
            raise PhoneError('INVALID_REQUEST', 400)
        _id(next(iter(args.values())), 64 if action == 'catalog_item' else 32)
    return args


# Recursive field projection is a second, browser-specific egress boundary.
# Never pass a future Host result field through merely because the RPC is local.
PUBLIC_FIELDS = frozenset(('items', 'next_offset', 'id', 'name', 'parent', 'truncated', 'file',
    'state', 'reason', 'candidates', 'revision', 'mapping', 'provenance', 'origin', 'season',
    'episode', 'year', 'kind', 'title', 'tmdb_id', 'version', 'status', 'before', 'after', 'action',
    'schema', 'task_id', 'stage', 'counts', 'pages', 'scanned', 'discovered', 'updated_at',
    'cancel_requested', 'result_summary', 'available', 'before_state', 'after_state', 'position', 'duration', 'completion_reason', 'index',
    'observation', 'coverage', 'availability', 'recheck_required', 'indexed_count', 'latest_state',
    'work_title', 'version_label', 'description', 'navigation', 'view', 'parent_entity_id',
    'supplement', 'before_supplement', 'after_supplement', 'metadata_key', 'parent_file_id',
    'parent_revision', 'parent_evidence', 'observation_key', 'needs_review', 'automatic', 'disc', 'disc_title'))
AUTOMATIC_FIELDS = frozenset(('kind', 'title', 'tmdb_id', 'season', 'episode', 'version'))

# Query summaries have their own read budget; this never enlarges review batches.
QUERY_FIELDS = frozenset(('schema', 'items', 'next_cursor', 'projection_revision', 'truncated',
    'entity_id', 'entity_kind', 'display_title', 'media_kind', 'season', 'episode', 'review_state',
    'availability', 'variant_count', 'available_count', 'source_count', 'metadata_key', 'year', 'art', 'poster', 'thumb', 'fanart',
    'file_name', 'file_size', 'disc', 'disc_title', 'version_label', 'sources', 'source_total', 'id', 'name',
    'review_revision', 'observation_key', 'supplement', 'kind', 'title', 'parent_file_id',
    'parent_revision', 'parent_evidence', 'state'))
PREVIEW_FIELDS = PUBLIC_FIELDS | frozenset(('before_segments','after_segments','duration_ms','observed_at','start_ms','end_ms'))
CANDIDATE_FIELDS = frozenset(('items', 'media_kind', 'tmdb_id', 'title', 'original_title',
                            'year', 'poster_path', 'basis', 'mismatch'))
GROUP_FIELDS = PUBLIC_FIELDS | frozenset(('group_id', 'anchor_id', 'source_id', 'projection_revision'))
SUBTITLE_UPLOAD_FIELDS = frozenset((
    'state', 'target_id', 'title', 'upload_id', 'offset', 'total_bytes',
    'cancelled', 'committed', 'file_name', 'byte_length', 'sha256',
))


def public_subtitle_upload(value, depth=0):
    if depth > 4:
        raise PhoneError('INVALID_REPLY', 502)
    if type(value) is dict:
        return {k: public_subtitle_upload(v, depth + 1) for k, v in value.items() if k in SUBTITLE_UPLOAD_FIELDS}
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str and len(value) <= 512 and '://' not in value and '\x00' not in value:
        return value
    raise PhoneError('INVALID_REPLY', 502)
SOURCE_IMPORT_FIELDS = frozenset((
    'state', 'upload_id', 'offset', 'total_bytes', 'cancelled', 'committed', 'awaiting_tv_confirm',
    'diagnosis', 'ok', 'error_code', 'sha256', 'byte_length', 'can_save_t4', 'personal_catalog', 'titles', 'counts',
    'type4', 'type3', 'unsupported_type', 'unsupported_headers', 'invalid', 'lives',
    'can_save', 'ready_count', 'pending_count', 'missing_base_count', 'alist_needs_server',
    'protocols', 't4', 'alist', 'cms', 'app', 'xbpq', 'spider', 'collection_count',
))


def public_source_import(value, depth=0):
    if depth > 6:
        raise PhoneError('INVALID_REPLY', 502)
    if type(value) is dict:
        return {k: public_source_import(v, depth + 1) for k, v in value.items() if k in SOURCE_IMPORT_FIELDS}
    if type(value) is list:
        if len(value) > 64:
            raise PhoneError('INVALID_REPLY', 502)
        return [public_source_import(v, depth + 1) for v in value]
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str and len(value) <= 1024 and '://' not in value and '\x00' not in value:
        return value
    raise PhoneError('INVALID_REPLY', 502)


def public(value, depth=0, fields=PUBLIC_FIELDS, max_items=5):
    if depth > 6:
        raise PhoneError('INVALID_REPLY', 502)
    if type(value) is dict:
        result = {}
        for key, item in value.items():
            if key not in fields:
                continue
            if key == 'disc' and item not in ('BDMV', 'DVD', 'ISO'):
                continue
            if key == 'disc_title' and (value.get('disc') not in ('BDMV', 'DVD')
                    or type(item) is not str or not 1 <= len(item) <= 160
                    or re.search(r'[/\\\x00-\x1f\x7f]', item)):
                continue
            allowed = AUTOMATIC_FIELDS if key == 'automatic' else fields
            result[key] = public(item, depth + 1, allowed, max_items)
        return result
    if type(value) is list:
        if len(value) > max_items:
            raise PhoneError('INVALID_REPLY', 502)
        return [public(item, depth + 1, fields, max_items) for item in value]
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str and len(value) <= 1024 and '://' not in value:
        return value
    raise PhoneError('INVALID_REPLY', 502)


class PhoneManagement:
    def __init__(
        self,
        expected,
        origin,
        rpc=None,
        clock=time.monotonic,
        scopes=SCOPES,
        profile_binding=None,
        target_current=None,
    ):
        from bobbi_platform.paths import ProfileBinding
        scopes = frozenset(scopes)
        if (type(expected) is not dict or not scopes
                or 'local_scope' in expected and (type(expected['local_scope']) is not str
                                                  or expected['local_scope'] not in LOCAL_SCOPES)):
            raise PhoneError('ACTION_FORBIDDEN')
        self._target_current = target_current
        self.local_scope = expected.get('local_scope')
        if ((self.local_scope is None and not scopes <= SCOPES)
                or (self.local_scope is not None and scopes != {self.local_scope})):
            raise PhoneError('ACTION_FORBIDDEN')
        self.profile_binding = profile_binding or (ProfileBinding() if rpc is None else None)
        if self.profile_binding is not None:
            self.profile_binding.require_current()
        if self.local_scope is not None:
            if self.local_scope == 'subtitle_upload':
                if not ({'local_scope', 'target_id'} <= set(expected) <= {
                    'local_scope', 'target_id', 'source_key', 'title',
                }):
                    raise PhoneError('INVALID_REQUEST', 400)
                target_id = _id(expected.get('target_id'), 32)
                source_key = str(expected.get('source_key') or '')[:512]
                title = str(expected.get('title') or '')[:240]
                if '\x00' in source_key or '\x00' in title:
                    raise PhoneError('INVALID_REQUEST', 400)
                local_expected = {
                    'local_scope': 'subtitle_upload',
                    'target_id': target_id,
                    'source_key': source_key,
                    'title': title,
                }
            else:
                if set(expected) != {'local_scope'}:
                    raise PhoneError('INVALID_REQUEST', 400)
                local_expected = dict(local_scope=self.local_scope)
            self.reference_kind = None
            self.path_source = False
            self.catalog_prefix = None
            self.expected = local_expected
        else:
            # An injected transport may supply its own binding in fixtures. The
            # production path always captures both Kodi roots and this exact Host.
            if rpc is None:
                from bobbi_platform.runtime import bind_call
                rpc = bind_call(self.profile_binding.root('script.module.bobbi.platform') / 'runtime.json')
                self.profile_binding.require_current()
            self.reference_kind = expected.get('reference_kind')
            from bobbi_core.typed_ref import KINDS, action_prefix
            self.path_source = self.reference_kind in KINDS
            self.catalog_prefix = action_prefix(self.reference_kind) if self.path_source else None
            if self.path_source:
                if set(expected) - {'reference_kind', 'source_id', 'namespace', 'generation'}:
                    raise PhoneError('INVALID_REQUEST', 400)
                self.expected = dict(reference_kind=self.reference_kind, source_id=_id(expected.get('source_id')),
                                     namespace=_id(expected.get('namespace'), 64), generation='')
                if self.reference_kind == 'network_path':
                    self.expected['generation'] = _id(expected.get('generation'), 64)
            else:
                from bobbi_platform.pan_accounts import scope
                self.expected = scope(expected, authenticated=True)
        parts = urlsplit(origin)
        try:
            address = ipaddress.ip_address(parts.hostname)
        except ValueError:
            raise PhoneError('ORIGIN_FORBIDDEN') from None
        if (parts.scheme != 'http' or not (address.is_private or address.is_loopback)
                or parts.path or parts.query or parts.fragment or parts.username or parts.password
                or not parts.port or not 1 <= parts.port <= 65535
                or '@' in parts.netloc):
            raise PhoneError('ORIGIN_FORBIDDEN')
        self.origin, self.host, self.rpc, self.clock = origin, parts.netloc, rpc, clock
        self.scopes, self.lock = scopes, RLock()
        self.revoked = Event()
        self.previews = {}
        self._staged = None
        self._committed_import = None
        self._import_review = None
        self._finished_uploads = set()
        self.committed_subtitle = None
        self._staging_dir = (
            Path(self.profile_binding.root('script.module.bobbi.platform')) / 'source-import-staging'
            if self.profile_binding is not None
            else None
        )
        self._subtitle_dir = (
            Path(self.profile_binding.root('plugin.video.bobbi')) / 'Subtitles' / 'uploads'
            if self.profile_binding is not None
            else None
        )
        if self.local_scope:
            self._sweep_orphan_parts(self._staging_dir if self.local_scope == 'source_import' else self._subtitle_dir)
        self._challenge, self._session, self._csrf = secrets.token_urlsafe(32), None, None
        self.expires, self.closed = clock() + SESSION_SECONDS, False

    def __repr__(self):
        return '<Phone management: session hidden>'

    @property
    def pairing_url(self):
        with self.lock:
            self._live()
            if self._challenge is None:
                raise PhoneError('SESSION_EXPIRED', 401)
            return self.origin + '/manage#' + self._challenge

    def check_origin(self, headers, write=True):
        if headers.get('Host') != self.host or write and headers.get('Origin') != self.origin:
            raise PhoneError('ORIGIN_FORBIDDEN')
        if headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
            raise PhoneError('ORIGIN_FORBIDDEN')

    def active(self):
        """The TV watcher only checks local ownership. Never poll remote accounts."""
        try:
            self._live()
            if self.local_scope:
                self._account()
        except PhoneError:
            return False
        return True

    def _live(self):
        self._profile()
        if self.revoked.is_set() or self.closed or self.clock() >= self.expires:
            if self.clock() >= self.expires:
                self._committed_import = None
                self.discard_committed_subtitle()
            self.revoke()
            raise PhoneError('SESSION_EXPIRED', 401)

    def _profile(self):
        try:
            if self.profile_binding is not None:
                self.profile_binding.require_current()
        except (OSError, ValueError, RuntimeError):
            self._committed_import = None
            self.discard_committed_subtitle()
            self.revoke()
            raise PhoneError('ACCOUNT_OR_SERVICE_CHANGED', 401) from None

    def _rpc(self, action, args, timeout):
        self._profile()
        result = self.rpc(action, args, timeout=timeout)
        self._profile()
        return result

    def _account(self):
        if self.local_scope is not None:
            if self.local_scope == 'subtitle_upload' and self._target_current is not None:
                try:
                    still_current = bool(self._target_current())
                except Exception:
                    still_current = False
                if not still_current:
                    self.discard_committed_subtitle()
                    self.revoke()
                    raise PhoneError('SUBTITLE_TARGET_CHANGED', 409)
            return
        try:
            if self.path_source:
                current = self._rpc(self.catalog_prefix + 'scope', {'source_id': self.expected['source_id']}, timeout=2)
                if type(current) is not dict:
                    raise ValueError
                current = current.get('scope', current)
                if type(current) is not dict:
                    raise ValueError
                if any(current.get(key) != self.expected[key] for key in ('reference_kind', 'source_id', 'namespace')):
                    raise ValueError
                if self.reference_kind == 'network_path' and current.get('generation') != self.expected['generation']:
                    raise ValueError
            else:
                rows = self._rpc('pan_status', {}, timeout=2)['providers']
                current = next(row['account'] for row in rows if row['provider'] == self.expected['provider'])
                if current != self.expected:
                    raise ValueError
        except (ValueError, OSError, KeyError, TypeError, StopIteration, RuntimeError):
            self.revoke()
            raise PhoneError('ACCOUNT_OR_SERVICE_CHANGED', 401) from None

    def _host(self, action, args):
        self._profile()
        if not self.path_source:
            return self._rpc(action, dict(args, expected=self.expected), timeout=3)
        if action == 'catalog_history':
            raise PhoneError('ACTION_FORBIDDEN')
        for value in (args.get('source'), args.get('source_id'), (args.get('query') or {}).get('source_id')):
            if value is not None and value != self.expected['source_id']:
                raise PhoneError('ACTION_FORBIDDEN')
        if action == 'catalog_sources':
            listed = self._rpc(self.catalog_prefix + 'sources', {}, timeout=3)
            # The browser grant covers exactly one registered namespace. Keep
            # other source names and observations out of its public response.
            return dict(items=[row for row in listed['items'] if row['id'] == self.expected['source_id']])
        params = dict(args, source_id=self.expected['source_id'], namespace=self.expected['namespace'])
        if self.reference_kind == 'network_path':
            params['generation'] = self.expected['generation']
        return self._rpc(action.replace('catalog_', self.catalog_prefix, 1), params, timeout=3)

    def _session_description(self):
        return dict(csrf=self._csrf, expires_in=int(self.expires - self.clock()),
                    scopes=sorted(self.scopes),
                    catalog_kind=self.local_scope or (
                                  'local' if self.reference_kind == 'local_path' else
                                  'network' if self.reference_kind == 'network_path' else
                                  'mounted' if self.path_source else 'native'),
                    source_id=self.expected['source_id'] if self.path_source else None, **_phone_locale_payload(self.scopes))

    def _authorize(self, headers, csrf=True):
        self._live()
        try:
            cookie = SimpleCookie()
            cookie.load(headers.get('Cookie', ''))
            token = cookie[COOKIE].value
        except (KeyError, TypeError, ValueError):
            raise PhoneError('PAIRING_REQUIRED', 401) from None
        if (self._session is None or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token)
                or not hmac.compare_digest(token, self._session)):
            raise PhoneError('PAIRING_REQUIRED', 401)
        receipt = headers.get('X-Bobbi-CSRF', '')
        if csrf and (not re.fullmatch(r'[A-Za-z0-9_-]{43}', receipt)
                     or not hmac.compare_digest(receipt, self._csrf)):
            raise PhoneError('CSRF_REJECTED')

    def handle(self, path, headers, raw):
        """Return result + optional cookie; all writes happen after this gate."""
        with self.lock:
            self.check_origin(headers)
            self._live()
            if len(raw) > MAX_BODY:
                raise PhoneError('REQUEST_TOO_LARGE', 413)
            try:
                body = json.loads(raw)
                if type(body) is not dict:
                    raise ValueError
            except (ValueError, TypeError):
                raise PhoneError('INVALID_REQUEST', 400) from None
            if path == '/manage/api/pair':
                code = body.get('code')
                if (set(body) != {'code'} or type(code) is not str or len(code) != 43
                        or not code.isascii() or self._challenge is None or not hmac.compare_digest(code, self._challenge)):
                    raise PhoneError('PAIRING_REJECTED', 401)
                self._account()
                self._live()
                self._challenge = None
                self._session, self._csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                return self._session_description(), (
                    COOKIE + '=' + self._session + '; HttpOnly; SameSite=Strict; Path=/manage/api; Max-Age=900')
            self._authorize(headers, csrf=path != '/manage/api/session')
            self._account()
            self._live()
            if path == '/manage/api/session' and not body:
                return self._session_description(), None
            if path == '/manage/api/revoke' and not body:
                self.reject_committed_import()
                self.discard_committed_subtitle()
                self.revoke()
                return dict(revoked=True), COOKIE + '=; HttpOnly; SameSite=Strict; Path=/manage/api; Max-Age=0'
            if path != '/manage/api' or set(body) != {'action', 'params'}:
                raise PhoneError('ACTION_FORBIDDEN')
            action = body['action']
            if type(action) is not str or ACTION_SCOPE.get(action) not in self.scopes:
                raise PhoneError('ACTION_FORBIDDEN')
            args = parameters(action, body['params'])
            if self.local_scope:
                self._live()  # Recheck the originating profile before touching a staged file.
            if action.startswith('source_import_'):
                return self._handle_source_import(action, args)
            if action.startswith('subtitle_upload_'):
                return self._handle_subtitle_upload(action, args)
            digest = sha256(encode(args.get('commands', []))).hexdigest()
            if action == 'catalog_apply' and self.clock() - self.previews.get(digest, float('-inf')) > 120:
                raise PhoneError('PREVIEW_REQUIRED', 409)
            self._live()
            host_args = {} if action == 'catalog_sources' else args
            try:
                if action == 'catalog_candidates':
                    from lib.clients.tmdb.catalog_candidates import search
                    try:
                        result = search(**args, cancelled=self.revoked.is_set)
                    except (ValueError, OSError, RuntimeError):
                        self._live()
                        raise PhoneError('CATALOG_CANDIDATE_UNAVAILABLE', 502) from None
                else:
                    result = self._host(action, host_args)
            except PhoneError:
                raise
            except (ValueError, OSError, RuntimeError) as error:
                from bobbi_platform.runtime import CATALOG_ERRORS
                code = str(error)
                if code in CATALOG_ERRORS and code not in ('CATALOG_ACCOUNT_MISMATCH', 'CATALOG_SERVICE_CLOSED',
                        'CATALOG_SCHEMA_UNSUPPORTED', 'CATALOG_STORAGE_UNSAFE', 'CATALOG_PROFILE_CHANGED'):
                    raise PhoneError(code, 409 if code == 'CATALOG_SCAN_BUSY' else 400) from None
                self.revoke()
                raise PhoneError('MANAGEMENT_UNAVAILABLE', 503) from None
            self._account()
            self._live()
            if action == 'catalog_sources':
                rows, offset, limit = result['items'], args['offset'], args['limit']
                result = dict(items=rows[offset:offset+limit], next_offset=(offset+limit if len(rows) > offset+limit else None))
            if action == 'catalog_query':
                result = public(result, fields=QUERY_FIELDS, max_items=32)
            else:
                fields = {'catalog_candidates': CANDIDATE_FIELDS, 'catalog_group': GROUP_FIELDS,
                          'catalog_preview': PREVIEW_FIELDS}.get(action, PUBLIC_FIELDS)
                result = public(result, fields=fields)
            if len(encode(result)) > MAX_REPLY:
                raise PhoneError('REPLY_TOO_LARGE', 502)
            if action == 'catalog_preview':
                rows = result.get('items')
                if (type(rows) is list and len(rows) == len(args['commands']) and
                        all(type(row) is dict and row.get('status') == 'ready' for row in rows)):
                    self.previews[digest] = self.clock()
                else:
                    self.previews.pop(digest, None)
                while len(self.previews) > 8:
                    del self.previews[next(iter(self.previews))]
            return result, None

    @property
    def committed_import(self):
        with self.lock:
            ci = getattr(self, '_committed_import', None)
            if self.clock() >= self.expires:
                self._committed_import = None
                return None
            if ci is None:
                return None
            if self.profile_binding is not None:
                try:
                    if not self.profile_binding.is_current():
                        self._committed_import = None
                        return None
                except Exception:
                    self._committed_import = None
                    return None
            return ci

    @committed_import.setter
    def committed_import(self, value):
        with self.lock:
            self._committed_import = value

    def consume_committed_import(self) -> dict | None:
        """Atomically hand off and clear the verified committed import for the current profile."""
        with self.lock:
            ci = self.committed_import
            self._committed_import = None
            return ci

    def reject_committed_import(self) -> None:
        """Destroy a pending committed import handoff when TV confirmation is declined."""
        with self.lock:
            self._committed_import = None

    def review_personal_import(self):
        return self.review_import(personal_only=True)

    def review_import(self, *, personal_only=False):
        """Only the TV claims the preview. Keep its result in this pairing session."""
        with self.lock:
            self._live()
            self._account()
            ci = self.committed_import
            if not ci or (personal_only and not ci['diagnosis'].get('personal_catalog')):
                return None
            self._committed_import = None
            self._import_review = (ci['upload_id'], 'reviewing')
            return ci

    def finish_import_review(self, uid, outcome, save=None):
        with self.lock:
            if self._import_review != (uid, 'reviewing'):
                return 'withdrawn'
            self._live()
            self._account()
            if outcome not in ('saved', 'unchanged', 'declined', 'failed') or (outcome == 'saved') != (save is not None):
                raise ValueError('INVALID_IMPORT_REVIEW')
            if save is not None:
                save()  # The phone can withdraw up to the TV's actual commit.
            self._import_review = (uid, outcome)
            return outcome

    @staticmethod
    def _sweep_orphan_parts(sdir):
        if sdir is None or not sdir.is_dir():
            return
        try:
            for child in list(sdir.iterdir()):
                # A second window must not delete a live browser's transfer.
                if (child.is_file() and re.fullmatch('[0-9a-f]{32}[.]part', child.name)
                        and time.time() - child.stat().st_mtime > UPLOAD_TOTAL_SECONDS):
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
            if sdir.name == 'source-import-staging' and not any(sdir.iterdir()):
                sdir.rmdir()
        except OSError:
            pass

    def _can_begin(self, args):
        if args['upload_id'] in self._finished_uploads or len(self._finished_uploads) >= 128:
            raise PhoneError('UPLOAD_ALREADY_USED', 409)

    def _begin_upload(self, args, folder):
        now = self.clock()
        path = folder / (args['upload_id'] + '.part')
        try:
            folder.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except OSError:
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503) from None
        self._staged = dict(args, path=path, offset=0, started_at=now, updated_at=now)
        return dict(state='receiving', upload_id=args['upload_id'], total_bytes=args['total_bytes'], offset=0)

    def _require_upload(self, args):
        if not self._staged or self._staged['upload_id'] != args['upload_id']:
            raise PhoneError('UPLOAD_NOT_FOUND', 404)
        return self._staged

    def _append_upload(self, args):
        staged = self._require_upload(args)
        offset, chunk = args['offset'], args['chunk']
        end = offset + len(chunk)
        try:
            with staged['path'].open('r+b') as fh:
                fh.seek(offset)
                if offset == staged['offset'] and end <= staged['total_bytes']:
                    fh.write(chunk)
                    staged['offset'] = end
                elif end > staged['offset'] or not hmac.compare_digest(fh.read(len(chunk)), chunk):
                    raise PhoneError('CHUNK_OFFSET_MISMATCH', 409)
        except PhoneError:
            self._cleanup_staged()
            raise
        except OSError:
            self._cleanup_staged()
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503) from None
        staged['updated_at'] = self.clock()
        return dict(state='receiving', upload_id=staged['upload_id'],
                    offset=staged['offset'], total_bytes=staged['total_bytes'])

    def _complete_upload(self, args):
        staged = self._require_upload(args)
        if staged['offset'] != staged['total_bytes']:
            raise PhoneError('UPLOAD_INCOMPLETE', 409)
        try:
            with staged['path'].open('rb') as fh:
                raw = fh.read(staged['total_bytes'] + 1)
        except OSError:
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503) from None
        finally:
            self._cleanup_staged()
        if len(raw) != staged['total_bytes'] or not hmac.compare_digest(sha256(raw).hexdigest(), staged['sha256']):
            raise PhoneError('UPLOAD_HASH_MISMATCH', 400)
        self._live()
        self._account()
        return staged, raw

    def _check_staged_timeouts(self):
        staged = getattr(self, '_staged', None)
        if staged is None:
            return
        now = self.clock()
        if (
            now - staged['updated_at'] > UPLOAD_IDLE_SECONDS
            or now - staged['started_at'] > UPLOAD_TOTAL_SECONDS
        ):
            self._cleanup_staged()
            raise PhoneError('UPLOAD_TIMEOUT', 408)

    def _cleanup_staged(self):
        staged = getattr(self, '_staged', None)
        self._staged = None
        if staged and staged.get('path') is not None:
            self._finished_uploads.add(staged['upload_id'])
            try:
                Path(staged['path']).unlink(missing_ok=True)
            except OSError:
                pass
        sdir = getattr(self, '_staging_dir', None)
        if self.local_scope == 'source_import' and sdir is not None and sdir.is_dir():
            try:
                if not any(sdir.iterdir()):
                    sdir.rmdir()
            except OSError:
                pass

    @staticmethod
    def _project_diagnosis(diag: dict) -> dict:
        if diag.get('personal_catalog'):
            return {k:diag[k] for k in ('personal_catalog','ok','error_code','sha256','byte_length','titles')}
        # Keys, names and even diagnostic text can contain credentials or URLs.
        # Only fixed protocol labels and aggregate counts cross the pairing boundary.
        ready = diag.get('importable_sites') or ()
        protocols = [s.get('protocol', 't4') for s in ready]
        counts = diag.get('counts') or {}
        return {
            'ok': bool(diag.get('ok')),
            'error_code': diag.get('error_code'),
            'sha256': diag.get('sha256', ''),
            'byte_length': int(diag.get('byte_length') or 0),
            'can_save_t4': bool(diag.get('can_save_t4')),
            'can_save': bool(diag.get('can_save')),
            'counts': {k: int(counts.get(k) or 0) for k in
                       ('type4', 'type3', 'unsupported_type', 'unsupported_headers', 'invalid', 'lives')},
            'ready_count': len(ready),
            'collection_count': int(diag.get('collection_count') or 0),
            'pending_count': len(diag.get('pending_spiders') or ()),
            'missing_base_count': int(diag.get('missing_base_count') or 0),
            'alist_needs_server': int(diag.get('alist_needs_server') or 0),
            'protocols': {
                't4': protocols.count('t4'), 'alist': protocols.count('alist'),
                'cms': protocols.count('cms0') + protocols.count('cms1'), 'app': protocols.count('app'),
                'xbpq': protocols.count('xbpq'), 'spider': protocols.count('spider'),
            },
        }

    def _handle_source_import(self, action, args):
        from bobbi_core import t4
        if self._staging_dir is None:
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503)

        if action in ('source_import_status', 'source_import_chunk', 'source_import_commit', 'source_import_begin'):
            self._check_staged_timeouts()

        if action == 'source_import_status':
            if self._staged is not None:
                st = self._staged
                res = {
                    'state': 'receiving',
                    'upload_id': st['upload_id'],
                    'offset': st['offset'],
                    'total_bytes': st['total_bytes'],
                }
            elif self.committed_import is not None:
                ci = self.committed_import
                res = {
                    'state': 'committed',
                    'committed': True,
                    'upload_id': ci.get('upload_id'),
                    'awaiting_tv_confirm': ci['awaiting_tv_confirm'],
                    'diagnosis': self._project_diagnosis(ci['diagnosis']),
                }
            elif self._import_review:
                uid, state = self._import_review
                res = {'state': state, 'upload_id': uid}
            else:
                res = {'state': 'idle'}
            return public_source_import(res), None

        if action == 'source_import_begin':
            self._can_begin(args)
            if self._import_review and self._import_review[1] == 'reviewing':
                raise PhoneError('IMPORT_REVIEW_IN_PROGRESS', 409)
            self._import_review = None
            old = self._staged
            if old and all(old[k] == args[k] for k in ('file_name', 'total_bytes', 'sha256', 'base_url', 'addresses')):
                return dict(state='receiving', upload_id=old['upload_id'], offset=old['offset'],
                            total_bytes=old['total_bytes']), None
            if old and old['upload_id'] == args['upload_id']:
                raise PhoneError('UPLOAD_ALREADY_USED', 409)
            self._cleanup_staged()
            self.committed_import = None
            return self._begin_upload(args, self._staging_dir), None

        if action == 'source_import_cancel':
            if self._import_review and self._import_review[0] == args['upload_id']:
                if self._import_review[1] not in ('reviewing', 'withdrawn'):
                    raise PhoneError('IMPORT_ALREADY_REVIEWED', 409)
                self._import_review = (args['upload_id'], 'withdrawn')
                return {'state': 'withdrawn', 'cancelled': True}, None
            if self._staged and self._staged['upload_id'] == args['upload_id']:
                self._cleanup_staged()
            elif self.committed_import and self.committed_import.get('upload_id') == args['upload_id']:
                self.reject_committed_import()
            else:
                raise PhoneError('UPLOAD_NOT_FOUND',404)
            return public_source_import({'state': 'idle', 'cancelled': True}), None

        if action == 'source_import_chunk':
            return self._append_upload(args), None
        staged, raw_bytes = self._complete_upload(args)
        actual_sha = staged['sha256']
        from bobbi_core.catalog_exchange import from_file
        from bobbi_core.library_contract import LibraryError
        from bobbi_core import source_intake
        if source_intake.personal(raw_bytes, staged['file_name']):
            try:
                count=len(from_file(raw_bytes,staged['file_name']).items)
                error=None
            except LibraryError as e:
                count=0;error=e.code
            can_save=error is None
            diag=dict(personal_catalog=True,ok=can_save,error_code=error,sha256=actual_sha,
                      byte_length=len(raw_bytes),titles=count)
        else:
            diag = t4.diagnose_config(raw_bytes, base_url=staged['base_url'])
            can_save = bool(diag.get('can_save'))
        # A file with relative paths or a pending extension can still be completed on TV.
        can_complete = diag.get('ok') and (
            diag.get('missing_base_count') or diag.get('alist_needs_server') or diag.get('pending_spiders')
            or diag.get('collection_count')
        )
        self._live()
        self.committed_import = {
            'upload_id':staged['upload_id'],
            'file_name': staged['file_name'],
            'base_url': staged['base_url'],
            'addresses': staged['addresses'] if can_complete else {},
            'raw_bytes': raw_bytes if can_save or can_complete else None,
            'awaiting_tv_confirm': can_save,
            'diagnosis': diag,
        }
        res = {
            'state': 'committed',
            'committed': True,
            'awaiting_tv_confirm': can_save,
            'diagnosis': self._project_diagnosis(diag),
        }
        projected = public_source_import(res)
        if len(encode(projected)) > MAX_REPLY:
            raise PhoneError('REPLY_TOO_LARGE', 502)
        return projected, None

    def discard_committed_subtitle(self):
        with self.lock:
            self._cleanup_staged()
            committed = self.committed_subtitle
            self.committed_subtitle = None
        if committed and committed.get('path'):
            try:
                Path(committed['path']).unlink(missing_ok=True)
            except OSError:
                pass

    def consume_committed_subtitle(self, expected_target_id: str, expected_source_key: str | None = None) -> dict | None:
        """Atomically consume an uploaded subtitle strictly bound to profile, target_id, and source_key."""
        with self.lock:
            committed = self.committed_subtitle
            self.committed_subtitle = None
        if not committed:
            return None
        ok = self.clock() < self.expires
        try:
            if self.profile_binding is not None and not self.profile_binding.is_current():
                ok = False
            if self._target_current is not None and not self._target_current():
                ok = False
        except Exception:
            ok = False
        if (
            not ok
            or committed.get('target_id') != expected_target_id
            or (expected_source_key is not None and committed.get('source_key') != expected_source_key)
        ):
            try:
                Path(committed['path']).unlink(missing_ok=True)
            except OSError:
                pass
            return None
        return committed

    def _require_subtitle_slot(self):
        # Both upload transports share a single TV handoff under self.lock.
        # Only the TV can consume or discard an acknowledged file.
        if self.committed_subtitle is not None:
            raise PhoneError('SUBTITLE_PENDING', 409)

    def _handle_subtitle_upload(self, action, args):
        if self._subtitle_dir is None:
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503)
        target_id = self.expected['target_id']
        title = self.expected.get('title', '')
        if action != 'subtitle_upload_cancel':
            self._check_staged_timeouts()

        if action == 'subtitle_upload_status':
            if self._staged is not None:
                st = self._staged
                res = {
                    'state': 'receiving',
                    'target_id': target_id,
                    'title': title,
                    'upload_id': st['upload_id'],
                    'offset': st['offset'],
                    'total_bytes': st['total_bytes'],
                }
            elif self.committed_subtitle is not None:
                cs = self.committed_subtitle
                res = {
                    'state': 'committed',
                    'target_id': target_id,
                    'title': title,
                    'committed': True,
                    'file_name': cs['file_name'],
                    'byte_length': cs['byte_length'],
                    'sha256': cs['sha256'],
                }
            else:
                res = {'state': 'idle', 'target_id': target_id, 'title': title}
            return public_subtitle_upload(res), None

        if action == 'subtitle_upload_begin':
            if args.get('target_id') is not None and args['target_id'] != target_id:
                raise PhoneError('SUBTITLE_TARGET_CHANGED', 409)
            self._require_subtitle_slot()
            self._can_begin(args)
            old = self._staged
            if old and old['upload_id'] == args['upload_id']:
                if any(old[key] != value for key, value in args.items()):
                    raise PhoneError('UPLOAD_ALREADY_USED', 409)
                return dict(state='receiving', target_id=target_id, upload_id=old['upload_id'],
                            offset=old['offset'], total_bytes=old['total_bytes']), None
            self._cleanup_staged()
            return dict(self._begin_upload(args, self._subtitle_dir), target_id=target_id), None
        if action == 'subtitle_upload_cancel':
            self._require_upload(args)
            self._cleanup_staged()
            return {'state': 'idle', 'target_id': target_id, 'cancelled': True}, None
        if action == 'subtitle_upload_chunk':
            return dict(self._append_upload(args), target_id=target_id), None
        staged, raw = self._complete_upload(args)
        return self._commit_subtitle(staged['file_name'], raw)

    def _commit_subtitle(self, filename, raw_bytes):
        from lib.services.subtitle_server import store_validated_subtitle
        self._live()
        self._account()
        self._require_subtitle_slot()
        target_id = self.expected['target_id']
        try:
            stored = store_validated_subtitle(self._subtitle_dir, filename, raw_bytes)
        except ValueError as exc:
            raise PhoneError(str(exc), 400) from None
        except OSError:
            raise PhoneError('MANAGEMENT_UNAVAILABLE', 503) from None
        self._cleanup_staged()
        try:
            self._live()
            self._account()
        except PhoneError:
            Path(stored['path']).unlink(missing_ok=True)
            raise
        self.committed_subtitle = {
            **stored,
            'target_id': target_id,
            'source_key': self.expected.get('source_key', ''),
        }
        return public_subtitle_upload({
            'state': 'committed',
            'target_id': target_id,
            'committed': True,
            'file_name': stored['file_name'],
            'byte_length': stored['byte_length'],
            'sha256': stored['sha256'],
        }), None

    def handle_subtitle_multipart(self, headers, rfile):
        """Bounded paired multipart subtitle upload endpoint requiring session Cookie + Origin + CSRF."""
        from lib.services.subtitle_server import parse_bounded_multipart
        with self.lock:
            self.check_origin(headers)
            self._authorize(headers, csrf=True)
            self._account()
            if 'subtitle_upload' not in self.scopes or self._subtitle_dir is None:
                raise PhoneError('ACTION_FORBIDDEN')
        filename, content_or_err = parse_bounded_multipart(headers, rfile)
        if filename is None:
            raise PhoneError('INVALID_SUBTITLE_MULTIPART', 400)
        with self.lock:
            return self._commit_subtitle(filename, content_or_err)

    def revoke(self):
        # Immediate logical revocation, even while an already-admitted domain
        # call is in flight. This does not undo a committed mapping mutation.
        self.revoked.set()
        self.closed = True
        self._session = self._csrf = self._challenge = None
        self._cleanup_staged()


def _phone_locale_payload(scopes):
    try:
        from lib.services.phone_l10n import session_locale_payload
    except ImportError:
        import importlib.util
        import sys
        mod = sys.modules.get('bobbi_phone_l10n')
        if mod is None:
            spec = importlib.util.spec_from_file_location(
                'bobbi_phone_l10n', Path(__file__).with_name('phone_l10n.py'))
            mod = importlib.util.module_from_spec(spec)
            sys.modules['bobbi_phone_l10n'] = mod
            spec.loader.exec_module(mod)
        session_locale_payload = mod.session_locale_payload
    return session_locale_payload(scopes)
