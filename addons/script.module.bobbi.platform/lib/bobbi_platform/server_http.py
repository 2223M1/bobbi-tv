"""Bounded explicit-origin server requests. No redirects, URL credentials or cookies."""
from contextlib import contextmanager
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, unquote
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from bobbi_core.bounded_http import AttemptCancelled, AttemptHandle, BoundedHTTPHandler, BoundedHTTPSHandler
from bobbi_core.library_contract import server_location
from .pan_accounts import PanError

USER_AGENT = 'Bobbi-MediaServer/1'
MAX_REPLY = 2 * 1024 * 1024
PLEX_ACCOUNT = 'https://plex.tv'
PLEX_PART = re.compile(r'/library/parts/([A-Za-z0-9_-]{1,128})/[0-9]{1,20}/[A-Za-z0-9._~-]{1,255}')


class ReplyTooLarge(PanError):
    """Same public error; a display reader can retry once without optional fields."""


def token(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9._~+/=-]{1,4096}', value):
        raise PanError('PAN_CREDENTIALS_INVALID')
    return value


def address(base, path):
    base = server_location(base)
    if (type(path) is not str or not path.startswith('/') or path.startswith('//')
            or re.search(r'[\x00-\x20\x7f|\\]', path) or '?' in path or '#' in path
            or any(p in ('.', '..') for p in unquote(path).split('/'))):
        raise PanError('PAN_ROUTE_REJECTED')
    return base + path


def at_origin(base, url):
    try:
        configured, actual = urlsplit(server_location(base)), urlsplit(url)
        return (actual.scheme, actual.netloc) == (configured.scheme, configured.netloc) and (
            not actual.username and not actual.password and not actual.fragment
            and actual.path.startswith(configured.path.rstrip('/') + '/')
            and not re.search(r'[\x00-\x20\x7f|\\]', url)
            and not any(p in ('.', '..') for p in unquote(actual.path).split('/'))
            and not any(word in unquote(actual.query).lower() for word in ('token', 'api_key', 'apikey', 'authorization')))
    except (ValueError, TypeError):
        return False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise PanError('PAN_REDIRECT_REJECTED')


class Session:
    def __init__(self, provider, base, secret, opener=None, clock=time.monotonic, *, device_id=None, ssl_context=None):
        if provider not in ('plex', 'jellyfin', 'emby'):
            raise PanError('PAN_PROVIDER_INVALID')
        if device_id is not None and (type(device_id) is not str or not re.fullmatch(r'[a-f0-9]{32}', device_id)):
            raise PanError('PAN_CREDENTIALS_INVALID')
        self.device_id = device_id
        self.provider, self.base = provider, server_location(base)
        self.secret = None if device_id and secret is None else token(secret)
        self.clock, self.deadline, self.operation = clock, None, None
        self.cancelled = None
        self._active_attempt = None
        def _current_attempt(req):
            if self._active_attempt is not None:
                return self._active_attempt
            t = req.timeout if isinstance(req.timeout, (int, float)) else 8.0
            return AttemptHandle(deadline=self.clock() + t, clock=self.clock)
        if opener is not None:
            self.opener = opener
        elif self.base.startswith('http://'):
            from . import direct_http
            self.opener = direct_http.build_opener(BoundedHTTPHandler(_current_attempt), NoRedirect())
        else:
            self.opener = build_opener(
                ProxyHandler({}),
                NoRedirect(),
                BoundedHTTPHandler(_current_attempt),
                BoundedHTTPSHandler(_current_attempt, ssl_context=ssl_context),
            )

    def _check_budget(self):
        if self.operation:
            self.operation.check()
        if self.deadline is not None and self.clock() >= self.deadline:
            raise PanError('PAN_BUDGET_EXHAUSTED')

    def __repr__(self):
        return '<Server HTTP: credentials hidden>'

    def headers(self):
        if self.provider == 'plex':
            headers = {'User-Agent': USER_AGENT}
            if self.device_id:
                headers.update({'X-Plex-Product': 'Bobbi TV', 'X-Plex-Platform': 'Kodi',
                                'X-Plex-Client-Identifier': self.device_id, 'X-Plex-Version': '1'})
            if self.secret is not None:
                headers['X-Plex-Token'] = self.secret
            return headers
        if self.secret is None:
            auth = 'Authorization' if self.provider == 'jellyfin' else 'X-Emby-Authorization'
            return {'User-Agent': USER_AGENT, auth:
                'MediaBrowser Client="BobbiTV", Device="Kodi", DeviceId="' + self.device_id + '", Version="1"'}
        if self.provider == 'jellyfin':
            # Modern Jellyfin does not accept the legacy X-Emby-Token by
            # default. Token was validated at construction and is never put in
            # a URL. Requests and exact-original Range use the same origin.
            return {'User-Agent': USER_AGENT, 'Authorization': 'MediaBrowser Token="' + self.secret + '"'}
        return {'User-Agent': USER_AGENT, 'X-Emby-Token': self.secret}

    def probe_media(self, url, *, authenticated=False, with_identity=False):
        """One byte from a finite original; authentication is allowed only for the static API."""
        from bobbi_core.library_contract import LibraryError
        from .source_media_http import Response, probe_evidence, content_fingerprint
        if not at_origin(self.base, url):
            raise PanError('PAN_DOWNLOAD_ORIGIN_REJECTED')
        path = url[len(self.base):]
        static = (PLEX_PART.fullmatch(path) if self.provider == 'plex' else
                  re.fullmatch(r'/Videos/[a-zA-Z0-9_-]{1,128}/stream\?Static=true&MediaSourceId=[a-zA-Z0-9_-]{1,128}', path))
        if type(authenticated) is not bool or authenticated and (self.secret is None or not static):
            raise PanError('PAN_ROUTE_REJECTED')
        timeout = 5
        if self.operation:
            self.operation.consume_request()
            timeout = min(timeout, self.operation.deadline - self.operation.clock())
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - self.clock())
        if timeout <= 0:
            raise PanError('PAN_BUDGET_EXHAUSTED')
        attempt_deadline = self.clock() + timeout
        headers = self.headers() if authenticated else {}
        headers.update({'Range': 'bytes=0-0', 'Accept-Encoding': 'identity', 'Connection': 'close'})
        request = Request(url, headers=headers)
        prev_attempt = self._active_attempt
        try:
            with AttemptHandle(deadline=attempt_deadline, clock=self.clock, check=self._check_budget,
                               cancelled=self.cancelled) as attempt:
                self._active_attempt = attempt
                with self.opener.open(request, timeout=timeout) as raw:
                    if raw.geturl() != url:
                        raise PanError('PAN_REDIRECT_REJECTED')
                    reply = Response(raw)
                    size, tag = probe_evidence(reply, require_etag=False)
                    mime = reply.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                    if mime in ('video/vnd.mpeg.dash.mpd', 'audio/mpegurl', 'audio/x-mpegurl'):
                        raise PanError('PAN_MEDIA_UNSUPPORTED')
                    attempt.finish()
                    if with_identity:
                        fingerprint = content_fingerprint(url, size, tag)
                        return size, mime, dict(
                            identity_mode='strong_etag' if fingerprint else 'weak_session',
                            content_fingerprint=fingerprint,
                            if_match=tag if fingerprint else '')
                    return size, mime
        except PanError:
            raise
        except HTTPError as error:
            error.close()
            if authenticated and error.code in (401, 403):
                raise PanError('PAN_SERVER_UNAUTHORIZED' if error.code == 401 else 'PAN_SERVER_FORBIDDEN') from None
            if 300 <= error.code < 400:
                raise PanError('PAN_REDIRECT_REJECTED') from None
            raise PanError('PAN_EMBY_DIRECT_AUTH_REQUIRED' if error.code in (401, 403)
                           else 'PAN_MEDIA_UNSUPPORTED') from None
        except LibraryError as exc:
            if not str(exc).startswith('MEDIA_'):
                raise PanError('PAN_ACCOUNT_CHANGED') from None
            raise PanError('PAN_MEDIA_UNSUPPORTED') from None
        except (OSError, URLError):
            self._check_budget()
            raise PanError('PAN_NETWORK_ERROR') from None
        finally:
            self._active_attempt = prev_attempt

    @contextmanager
    def budget(self, seconds):
        previous, self.deadline = self.deadline, self.clock() + seconds
        try:
            yield
        finally:
            self.deadline = previous

    def request(self, path, query=None, data=None, *, method=None, success_statuses=(200,), empty_response=False,
                play_session_id=''):
        """One bounded attempt with an explicit response contract.

        Existing JSON reads retain their exact defaults. An empty response
        yields None only when requested; it is not proof of remote progress
        semantics or an invitation to replay an uncertain write.
        """
        method = ('GET' if data is None else 'POST') if method is None else method
        if self.secret is None:
            if self.provider == 'plex':
                public = (path == '/identity' and method == 'GET' or self.base == PLEX_ACCOUNT and
                          (path == '/api/v2/pins' and method == 'POST' or
                           re.fullmatch(r'/api/v2/pins/[0-9]{1,20}', path) and method == 'GET'))
                if not public or data is not None or query is not None:
                    raise PanError('PAN_ROUTE_REJECTED')
            elif path != '/Users/AuthenticateByName' or method != 'POST' or query is not None:
                raise PanError('PAN_ROUTE_REJECTED')
        if (type(method) is not str or method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE')
                or method == 'GET' and data is not None
                or type(success_statuses) is not tuple or not 1 <= len(success_statuses) <= 4
                or any(type(code) is not int or code not in (200, 201, 202, 204) for code in success_statuses)
                or len(set(success_statuses)) != len(success_statuses) or type(empty_response) is not bool
                or 204 in success_statuses and not empty_response):
            raise PanError('PAN_ROUTE_REJECTED')
        url = address(self.base, path)
        if query:
            if any(re.search('token|api.?key|authorization|^pin$|^password$', str(k), re.I) for k in query):
                raise PanError('PAN_ROUTE_REJECTED')
            url += '?' + urlencode(query)
        if not at_origin(self.base, url):
            raise PanError('PAN_ROUTE_REJECTED')
        if self.operation:
            self.operation.consume_request()
        timeout = min(8, self.deadline - self.clock()) if self.deadline is not None else 8
        if self.operation:
            timeout = min(timeout, self.operation.deadline - self.operation.clock())
        if timeout <= 0:
            raise PanError('PAN_BUDGET_EXHAUSTED')
        attempt_deadline = self.clock() + timeout
        headers = dict(self.headers(), Accept='application/json', **{'Cache-Control': 'no-store'})
        if self.provider == 'plex' and self.device_id and path == '/identity':
            # The endpoint is public. Validate the expected machine before
            # presenting a paired credential to an address that may have moved.
            headers.pop('X-Plex-Token', None)
        if play_session_id:
            if (self.provider != 'plex' or path != '/:/timeline' or type(play_session_id) is not str
                    or not re.fullmatch('[a-f0-9]{32}', play_session_id)):
                raise PanError('PAN_ROUTE_REJECTED')
            headers['X-Plex-Session-Identifier'] = play_session_id
        payload = None if data is None else json.dumps(data, allow_nan=False).encode('utf-8')
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        prev_attempt = self._active_attempt
        try:
            with AttemptHandle(deadline=attempt_deadline, clock=self.clock, check=self._check_budget,
                               cancelled=self.cancelled) as attempt:
                self._active_attempt = attempt
                attempt.check()
                with self.opener.open(Request(url, data=payload, headers=headers, method=method), timeout=timeout) as reply:
                    if reply.status not in success_statuses or not at_origin(self.base, reply.geturl()):
                        raise PanError('PAN_HTTP_REJECTED')
                    raw = bytearray()
                    reader = getattr(reply, 'read1', reply.read)
                    while True:
                        attempt.check()
                        chunk = reader(min(16384, MAX_REPLY + 1 - len(raw)))
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if len(raw) > MAX_REPLY:
                            raise ReplyTooLarge('PAN_REPLY_INVALID')
                    attempt.finish()
            self._check_budget()
            if not raw and empty_response:
                return None
            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise PanError('PAN_REPLY_INVALID')
                    value[key] = item
                return value
            def invalid_constant(value):
                raise PanError('PAN_REPLY_INVALID')
            value = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
            pending, nodes = [(value, 0)], 0
            while pending:
                node, depth = pending.pop()
                nodes += 1
                if depth > 32 or nodes > 100000:
                    raise PanError('PAN_REPLY_INVALID')
                if type(node) is dict:
                    pending.extend((child, depth + 1) for child in node.values())
                elif type(node) is list:
                    pending.extend((child, depth + 1) for child in node)
            if (self.provider == 'plex' and query and 'X-Plex-Container-Size' in query
                    and type(value) is dict and type(value.get('MediaContainer')) is dict):
                # PMS may send only the pagination headers. If both forms
                # exist they must describe the same window of the library.
                container = value['MediaContainer']
                for suffix, field in (('Start', 'offset'), ('Total-Size', 'totalSize')):
                    fields = reply.headers.get_all('X-Plex-Container-' + suffix, [])
                    if not fields:
                        continue
                    if len(fields) != 1 or not re.fullmatch('[0-9]{1,18}', fields[0]):
                        raise PanError('PAN_REPLY_INVALID')
                    if container.setdefault(field, int(fields[0])) != int(fields[0]):
                        raise PanError('PAN_REPLY_INVALID')
            return value
        except PanError:
            raise
        except HTTPError as error:
            error.close()
            code = {401: 'PAN_SERVER_UNAUTHORIZED', 403: 'PAN_SERVER_FORBIDDEN',
                    404: 'PAN_SERVER_NOT_FOUND', 429: 'PAN_RATE_LIMITED'}.get(error.code)
            raise PanError(code or 'PAN_HTTP_REJECTED') from None
        except (URLError, OSError) as error:
            # urllib can wrap an interrupted connect in URLError.
            if isinstance(getattr(error, 'reason', error), AttemptCancelled):
                raise PanError('PAN_OPERATION_CANCELLED') from None
            self._check_budget()
            raise PanError('PAN_NETWORK_ERROR') from None
        except (ValueError, UnicodeError, RecursionError) as error:
            if isinstance(error, PanError):
                raise
            raise PanError('PAN_REPLY_INVALID') from None
        finally:
            self._active_attempt = prev_attempt
