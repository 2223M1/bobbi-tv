"""TMDb-only direct HTTPS with bounded, TLS-preserving RFC8484 DNS fallback.

No global DNS/proxy mutation, image relay, borrowed application key or endpoint
discovery. Blocking platform DNS/connect remains subject to OS timeouts; this
is cooperative I/O, not a claim of forcibly interruptible libc getaddrinfo.
"""
import http.client
import ipaddress
import re
import secrets
import socket
import ssl
import struct
import time
from threading import Lock
from urllib.parse import urlsplit, urlencode

HOSTS = frozenset(('api.themoviedb.org', 'image.tmdb.org'))
RESOLVERS = (('dns.alidns.com', '223.5.5.5'), ('doh.pub', '1.12.12.12'))
MAX_BYTES = 8 * 1024 * 1024
_DNS_CACHE, _DNS_LOCK = {}, Lock()
_SUCCESS_ROUTE = {}
_API_HINT_FIRST = {}  # Ordering only. Never dial without a fresh alias answer.
_API_HINT_LIMIT = 4


class _HandshakeEOF(ssl.SSLEOFError):
    """Peer closed before verified TLS was established or HTTP data was sent."""


class MetadataError(RuntimeError):
    def __init__(self, stage):
        known = {'CANCELLED', 'TIMEOUT', 'LENGTH', 'LIMIT', 'SHORT_READ', 'ORIGIN',
                 'DNS_REPLY', 'DNS_EMPTY', 'DNS', 'CONNECT', 'HEADERS', 'BODY',
                 'TLS', 'REDIRECT', 'PROXY_DISABLED', 'IMAGE_FORMAT', 'IMAGE_COOLDOWN',
                 'IMAGE_UNAVAILABLE', 'JSON', 'UNKNOWN'}
        self.stage = stage if stage in known or re.fullmatch(r'HTTP_[1-5][0-9]{2}', str(stage)) else 'UNKNOWN'
        super().__init__('METADATA_' + self.stage)


class HTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip=None, timeout=5):
        self.address = ip
        self.api_budget = None
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())

    def connect(self):
        timeout = self.timeout
        if self.api_budget:
            timeout = min(timeout, _guard(*self.api_budget))
        if self.api_budget and self.address is None:
            raw = _system_api_socket(self.host, timeout, *self.api_budget)
        else:
            raw = socket.create_connection((self.address or self.host, 443), timeout)
        try:
            if self.api_budget:
                # The shorter TCP allowance does not apply to TLS.
                raw.settimeout(min(3, _guard(*self.api_budget)))
            # Verify the ORIGINAL DNS hostname, never the substituted address.
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            if self.api_budget:
                self.sock.settimeout(min(3, _guard(*self.api_budget)))
        except ssl.SSLEOFError as error:
            raw.close()
            raise _HandshakeEOF() from error
        except (socket.timeout, TimeoutError):
            raw.close()
            if self.api_budget:
                raise MetadataError('TLS') from None
            raise
        except BaseException:
            raw.close()
            raise


def _guard(deadline, cancelled):
    if cancelled():
        raise MetadataError('CANCELLED')
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MetadataError('TIMEOUT')
    return remaining


def _system_api_socket(host, timeout, deadline, cancelled):
    """Share one TCP allowance across the entire system answer, not per IP."""
    rows = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    remaining = _guard(deadline, cancelled)
    until = time.monotonic() + min(timeout, remaining / 2)
    last = socket.gaierror()
    for _, _, _, _, peer in rows:
        _guard(deadline, cancelled)
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise socket.timeout()
        try:
            return socket.create_connection((peer[0], 443), remaining)
        except (socket.timeout, TimeoutError):
            raise
        except OSError as error:
            last = error
    raise last


def receive(response, connection, deadline, cancelled, limit=MAX_BYTES):
    declared = response.getheader('Content-Length')
    if declared is not None and (not isinstance(declared, str) or not re.fullmatch(r'[0-9]{1,10}', declared)
                                 or int(declared) > limit):
        raise MetadataError('LENGTH')
    chunks, size = [], 0
    while True:
        _guard(deadline, cancelled)
        if connection.sock:
            connection.sock.settimeout(min(2, max(.05, deadline - time.monotonic())))
        chunk = response.read1(min(65536, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            raise MetadataError('LIMIT')
    if declared is not None and size != int(declared):
        raise MetadataError('SHORT_READ')
    _guard(deadline, cancelled)
    return b''.join(chunks)


def dns_query(host, identifier):
    if host not in HOSTS:
        raise MetadataError('ORIGIN')
    question = b''.join(bytes([len(label)]) + label.encode('ascii') for label in host.split('.'))
    return struct.pack('!HHHHHH', identifier, 0x100, 1, 0, 0, 0) + question + b'\0\0\1\0\1'


def dns_answers(raw, question, with_ttl=False):
    if len(raw) < len(question) or len(raw) > 4096:
        raise MetadataError('DNS_REPLY')
    identifier, flags, qd, an, _, _ = struct.unpack('!HHHHHH', raw[:12])
    if (identifier != struct.unpack('!H', question[:2])[0] or flags & 0xF or
            not flags & 0x8000 or flags & 0x200 or qd != 1 or an > 64 or
            raw[12:len(question)] != question[12:]):
        raise MetadataError('DNS_REPLY')
    def name_end(offset):
        for _ in range(128):
            if offset >= len(raw):
                break
            length = raw[offset]
            if length == 0:
                return offset + 1
            if length & 0xC0 == 0xC0 and offset + 1 < len(raw):
                if ((length & 63) << 8 | raw[offset + 1]) >= len(raw):
                    break
                return offset + 2
            if length > 63:
                break
            offset += length + 1
        raise MetadataError('DNS_REPLY')
    offset, result, lifetimes = len(question), [], []
    for _ in range(an):
        offset = name_end(offset)
        if offset + 10 > len(raw):
            raise MetadataError('DNS_REPLY')
        kind, klass, ttl, length = struct.unpack('!HHIH', raw[offset:offset + 10])
        offset += 10
        end = offset + length
        if end > len(raw):
            raise MetadataError('DNS_REPLY')
        if kind == 1 and klass == 1 and length == 4:
            ip = ipaddress.ip_address(raw[offset:end])
            if ip.is_global:
                result.append(str(ip))
                lifetimes.append(ttl)
        offset = end
    if not result:
        raise MetadataError('DNS_EMPTY')
    result = list(dict.fromkeys(result))[:4]
    return (result, min(300, min(lifetimes))) if with_ttl else result


def resolve(host, deadline, cancelled, connect=HTTPS):
    question = dns_query(host, secrets.randbelow(65536))
    _guard(deadline, cancelled)
    with _DNS_LOCK:
        cached = _DNS_CACHE.get(host)
        if cached and cached[0] > time.monotonic():
            return list(cached[1])
    for resolver, bootstrap in RESOLVERS:
        _guard(deadline, cancelled)
        connection = connect(resolver, ip=bootstrap, timeout=min(2, deadline - time.monotonic()))
        try:
            connection.request('POST', '/dns-query', body=question,
                headers={'Content-Type': 'application/dns-message', 'Accept': 'application/dns-message'})
            response = connection.getresponse()
            if response.status != 200:
                continue
            addresses, ttl = dns_answers(receive(response, connection, deadline, cancelled, 4096), question, with_ttl=True)
            if ttl > 0:
                with _DNS_LOCK:
                    _DNS_CACHE[host] = (time.monotonic() + ttl, tuple(addresses))
            return addresses
        except (OSError, http.client.HTTPException, MetadataError):
            _guard(deadline, cancelled)
        finally:
            connection.close()
    raise MetadataError('DNS')


def _forget_success(host, address, hints):
    if address is not None:
        with _DNS_LOCK:
            current = _SUCCESS_ROUTE.get(host)
            if current and current[0] == address:
                _SUCCESS_ROUTE.pop(host, None)
            # Rotate once per failed batch, even when all four dials time out.
            if hints and address == hints[0] and _API_HINT_FIRST.get(host, address) == address:
                if len(hints) > 1:
                    _API_HINT_FIRST[host] = hints[1]
                else:
                    _API_HINT_FIRST.pop(host, None)


def _api_address_candidates(deadline, cancelled):
    """TMDb's other API name is only an address hint, never an HTTP/TLS origin."""
    _guard(deadline, cancelled)
    try:
        rows = socket.getaddrinfo('api.tmdb.org', 443, type=socket.SOCK_STREAM)
    except OSError:
        rows = ()
    _guard(deadline, cancelled)
    addresses = {}
    for _, _, _, _, address in sorted(rows, key=lambda row: row[0] != socket.AF_INET):
        try:
            ip = ipaddress.ip_address(address[0])
        except ValueError:
            continue
        if ip.is_global and not ip.is_multicast:
            addresses[str(ip)] = None
    return list(addresses)


def fetch(url, deadline, cancelled=lambda: False, method='GET', body=None, headers=None,
          connect=HTTPS, resolver=resolve, api_addresses=_api_address_candidates):
    try:
        parts = urlsplit(url)
        allowed = (isinstance(url, str) and parts.scheme == 'https' and parts.hostname in HOSTS and parts.port in (None, 443)
            and not parts.username and not parts.password and not parts.fragment and len(url) <= 8192
            and not any(ord(c) < 33 or ord(c) == 127 for c in url))
    except (TypeError, ValueError):
        allowed = False
    if not allowed:
        raise MetadataError('ORIGIN')
    path = parts.path or '/'
    if parts.query:
        path += '?' + parts.query
    # Successful normal HTTPS does not pay a second lookup. Certificate and
    # protocol failures are terminal; never follow redirects to another origin.
    with _DNS_LOCK:
        route = _SUCCESS_ROUTE.get(parts.hostname)
        if route and route[1] <= time.monotonic():
            _SUCCESS_ROUTE.pop(parts.hostname, None)
            route = None
    # A TLS-verified successful official address may be reused only inside its
    # DNS TTL. Don't pay the same known-bad system route for every poster.
    addresses, resolved, attempted = ([route[0], None] if route else [None]), False, set()
    alternate = []
    dial_timeout = 3.
    api_get = parts.hostname == 'api.themoviedb.org' and method == 'GET' and body is None

    def official_hints():
        nonlocal dial_timeout
        _guard(deadline, cancelled)
        fresh = api_addresses(deadline, cancelled)
        remaining = _guard(deadline, cancelled)
        choices = [a for a in fresh if a not in attempted]
        with _DNS_LOCK:
            first = _API_HINT_FIRST.get(parts.hostname)
            if first in choices:
                start = choices.index(first)
                choices = choices[start:] + choices[:start]
            else:
                _API_HINT_FIRST.pop(parts.hostname, None)
        choices = choices[:_API_HINT_LIMIT]
        if len(choices) > 2:
            # Share the old two 3s TCP allowances. TLS keeps its own timeout.
            dial_timeout = min(6., remaining) / len(choices)
        alternate.extend(choices)
        return choices

    last = 'CONNECT'
    while addresses:
        address = addresses.pop(0)
        attempted.add(address)
        remaining = _guard(deadline, cancelled)
        timeout = min(1., remaining / 2) if api_get and address is None else min(dial_timeout, remaining)
        connection = connect(parts.hostname, ip=address, timeout=timeout)
        if api_get and connect is HTTPS:
            connection.api_budget = deadline, cancelled
        stage = 'CONNECT'
        try:
            _guard(deadline, cancelled)
            connection.request(method, path, body=body, headers=dict(headers or {}, **{'Accept-Encoding': 'identity'}))
            stage = 'HEADERS'
            response = connection.getresponse()
            stage = 'BODY'
            raw = receive(response, connection, deadline, cancelled)
            if 300 <= response.status < 400:
                raise MetadataError('REDIRECT')
            if address is not None and 200 <= response.status < 300:
                with _DNS_LOCK:
                    cached = _DNS_CACHE.get(parts.hostname)
                    if address in alternate:
                        _API_HINT_FIRST[parts.hostname] = address
                    elif cached and cached[0] > time.monotonic() and address in cached[1]:
                        _SUCCESS_ROUTE[parts.hostname] = (address, cached[0])
            return dict(status=response.status, headers=dict(response.getheaders()), body=raw,
                        route=('api-address-direct' if address in alternate else
                               'doh-direct' if address is not None else 'system-direct'))
        except _HandshakeEOF:
            _forget_success(parts.hostname, address, alternate)
            _guard(deadline, cancelled)
            if api_get:
                if not alternate:
                    addresses = official_hints()
                    # Only one alias lookup. Do not add another DNS wave.
                    resolved = True
                if addresses:
                    continue
            raise MetadataError('TLS') from None
        except ssl.SSLError:
            _forget_success(parts.hostname, address, alternate)
            raise MetadataError('TLS') from None
        except MetadataError as error:
            if error.stage != 'CANCELLED':
                _forget_success(parts.hostname, address, alternate)
            raise
        except (socket.gaierror, OSError, http.client.HTTPException) as error:
            _guard(deadline, cancelled)
            last = 'DNS' if isinstance(error, socket.gaierror) else stage
            # Only idempotent GET can be retried after a possibly sent request.
            if method != 'GET':
                raise MetadataError(last) from None
            _forget_success(parts.hostname, address, alternate)
            if (api_get and address is None and stage == 'CONNECT' and not alternate
                    and isinstance(error, (socket.timeout, TimeoutError, ConnectionRefusedError))
                    and getattr(connection, 'sock', None) is None):
                addresses = official_hints()
                if addresses:
                    resolved = True
                    continue
            if not addresses and not resolved:
                addresses = [value for value in resolver(parts.hostname, deadline, cancelled)[:2]
                             if value not in attempted]
                resolved = True
        finally:
            connection.close()
    if resolved:
        with _DNS_LOCK:
            _DNS_CACHE.pop(parts.hostname, None)
            _SUCCESS_ROUTE.pop(parts.hostname, None)
    raise MetadataError(last)


from contextlib import contextmanager
from contextvars import ContextVar

_request_scope = ContextVar('bobbi_metadata_request_scope', default=None)


@contextmanager
def request_budget(deadline, cancelled=lambda: False, quiet=False):
    """Per-task budget; never mutate global timeouts or another worker's locale."""
    previous = _request_scope.get()
    if previous:
        prior_deadline, prior_cancel, prior_quiet = previous
        deadline, cancel = min(deadline, prior_deadline), cancelled
        cancelled = lambda: cancel() or prior_cancel()
        quiet = quiet or prior_quiet
    predicate, stopped = cancelled, [False]
    def sticky_cancelled():
        if not stopped[0] and predicate():
            stopped[0] = True
        return stopped[0]
    token = _request_scope.set((deadline, sticky_cancelled, quiet))
    try:
        yield
    finally:
        _request_scope.reset(token)


def request_remaining(default):
    scope = _request_scope.get()
    if scope:
        deadline, cancelled, _ = scope
        if cancelled():
            return 0.0
        return max(0.0, min(default, deadline - time.monotonic()))
    return default


def request_silent():
    scope = _request_scope.get()
    return bool(scope and scope[2])


def request(method, url, data=None, json=None, proxies=None, timeout=None):
    """Requests-compatible edge for bundled TMDb API; diagnostic messages are safe."""
    import requests
    headers, body = {}, data
    if json is not None:
        import json as codec
        body, headers['Content-Type'] = codec.dumps(json).encode(), 'application/json'
    elif isinstance(data, dict):
        body, headers['Content-Type'] = urlencode(data).encode(), 'application/x-www-form-urlencoded'
    try:
        if proxies:
            raise MetadataError('PROXY_DISABLED')
        deadline, cancelled, _ = _request_scope.get() or (time.monotonic() + 12, lambda: False, False)
        result = fetch(url, min(deadline, time.monotonic() + 12), cancelled=cancelled,
                       method=str(method).upper(), body=body, headers=headers)
    except MetadataError as error:
        wrapped = requests.ConnectionError(str(error))
        wrapped.metadata_stage = error.stage
        raise wrapped from None
    response = requests.Response()
    response.status_code, response._content = result['status'], result['body']
    response.headers.update(result['headers'])
    response.headers['X-Bobbi-Network-Route'] = result['route']
    response.encoding = 'utf-8'
    # Never retain the API-key-bearing URL on a Response or error message.
    response.url = 'https://' + urlsplit(url).hostname
    return response
