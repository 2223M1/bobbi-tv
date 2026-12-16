"""Standalone TVBox HTTP adapter for trusted local Python and JavaScript Spiders."""
import argparse
import base64
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
from socket import timeout as SocketTimeout
import sys
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import parse_qsl, urlencode


MAX_BYTES = 2 * 1024 * 1024
MAX_REQUESTS = 4
_BUSY_TIMEOUT = 0.02
_BUSY_HEADER_LIMIT = 16 * 1024
_ADAPTER = re.compile(r'[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*:[a-zA-Z_]\w*')
_LAN = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def _text(value, limit, empty=False):
    if (not isinstance(value, str) or len(value) > limit or not empty and not value.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError()
    return value


class JavaScriptSpider:
    """Run a trusted, operator-installed ES module. No paths come from the TV."""
    def __init__(self, folder, spec):
        name = _text(spec['module'], 128)
        runtime = shutil.which('node')
        if (set(spec) - {'module', 'ext'} or not runtime
                or not re.fullmatch(r'[A-Za-z0-9_-]+\.mjs', name)):
            raise ValueError()
        module = (folder / name).resolve(strict=True)
        if module.parent != folder.resolve() or not module.is_file():
            raise ValueError()
        self.command = [runtime, '--max-old-space-size=96', str(Path(__file__).with_name('tvbox_module.mjs')), str(module)]
        self.ext = spec.get('ext', '')
        self.searchable = json.loads(self.invoke('check', []))['searchable']

    def invoke(self, method, args):
        data = json.dumps(dict(method=method, args=args, ext=self.ext), allow_nan=False).encode()
        proc = subprocess.run(self.command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=5, check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if len(proc.stdout) > MAX_BYTES:
            raise ValueError()
        return proc.stdout


def load_spiders(config, *, only=None):
    """Only the operator's local registry can name Python modules or supply init data."""
    with config.open('rb') as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError()
    registry = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(registry, dict) or set(registry) != {'sites'}:
        raise ValueError()
    sites = registry['sites']
    if not isinstance(sites, dict) or not 1 <= len(sites) <= 128:
        raise ValueError()
    result = {}
    for key, spec in sites.items():
        if only is not None and key != only:
            continue
        if _text(key, 128) != key.strip() or not isinstance(spec, dict):
            raise ValueError()
        if 'module' in spec:
            result[key] = JavaScriptSpider(config.parent, spec)
            continue
        if set(spec) - {'adapter', 'ext'} or not _ADAPTER.fullmatch(_text(spec.get('adapter'), 256)):
            raise ValueError()
        module, attr = spec['adapter'].split(':')
        target = getattr(importlib.import_module(module), attr)
        spider = target() if inspect.isclass(target) else target
        if any(spider is existing for existing in result.values()):
            # An object's init data must never accidentally move between site keys.
            raise ValueError()
        init = getattr(spider, 'init', None)
        if init is not None:
            ext = spec.get('ext', '')
            init(ext if isinstance(ext, str) else json.dumps(ext, ensure_ascii=False, separators=(',', ':')))
        elif 'ext' in spec:
            raise ValueError()
        if not all(callable(getattr(spider, method, None)) for method in
                   ('homeContent', 'categoryContent', 'detailContent', 'playerContent')):
            raise ValueError()
        result[key] = spider
    return result


def _operation(query):
    """Turn the client's fixed vocabulary into one of five Spider calls."""
    keys = set(query)
    if query == {'filter': 'true'}:
        return 'homeContent', (True,)
    if keys == {'ac', 'ids'} and query['ac'] == 'detail':
        return 'detailContent', ([_text(query['ids'], 4096)],)
    if keys == {'play', 'flag'}:
        return 'playerContent', (_text(query['flag'], 120), _text(query['play'], 8192), [])
    page = query.get('pg', '')
    if not re.fullmatch(r'[1-9][0-9]{0,4}', page) or int(page) > 10000:
        raise ValueError()
    if keys == {'wd', 'quick', 'pg'} and query['quick'] == 'false':
        return 'searchContent', (_text(query['wd'], 512), False, page)
    if keys == {'ac', 't', 'pg', 'ext'} and query['ac'] == 'detail':
        raw = base64.b64decode(query['ext'], altchars=b'-_', validate=True)
        filters = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if not isinstance(filters, dict) or len(filters) > 16:
            raise ValueError()
        for k, v in filters.items():
            _text(k, 64)
            _text(v, 256, empty=True)
        return 'categoryContent', (_text(query['t'], 512), page, True, filters)
    raise ValueError()


def _python_call(spider, method, args):
    action = getattr(spider, method)
    if method == 'searchContent':
        # Legacy Python providers take only (keyword, quick). Check arity
        # before calling so a provider's own TypeError never triggers a retry.
        try:
            inspect.signature(action).bind(*args)
        except TypeError:
            if args[-1] != '1':
                return {'list': [], 'pagecount': 1}
            args = args[:2]
    return action(*args)


def _invoke(spider, method, args):
    data = (spider.invoke(method, args) if isinstance(spider, JavaScriptSpider)
            else _python_call(spider, method, args))
    if isinstance(data, (str, bytes)):
        if len(data) > MAX_BYTES:
            raise ValueError()
        data = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError()
    if method == 'playerContent':
        if (type(data.get('parse')) not in (int, str) or data['parse'] not in (0, '0')
                or data.get('jx', 0) not in (0, '0')
                or not _text(data.get('url'), 8192).startswith(('https://', 'http://'))
                or any(data.get(k) for k in ('playUrl', 'proxy', 'audio', 'audioUrl'))):
            raise ValueError()
    elif not (isinstance(data.get('list'), list)
              or method == 'homeContent' and isinstance(data.get('class'), list)):
        raise ValueError()
    return data


class _Handler(BaseHTTPRequestHandler):
    timeout = 6

    def log_message(self, *args):
        pass  # Standard access logs include the secret path and query.

    def send_error(self, code, *args, **kwargs):
        self._reply(code, b'{}')

    def _reply(self, status, body):
        self.send_response(status)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, query_string = self.path.partition('?')
        if not path.isascii() or not secrets.compare_digest(path, self.server.route):
            return self.send_error(404)
        try:
            query = _unique(parse_qsl(query_string, keep_blank_values=True, strict_parsing=True,
                                      max_num_fields=6, errors='strict'))
            if not query:
                # A single paste in a TVBox client. Never construct links from Host.
                sites = [dict(key=key, type=4, api='?' + urlencode({'site': key}),
                              searchable=int(spider.searchable if isinstance(spider, JavaScriptSpider)
                                             else callable(getattr(spider, 'searchContent', None))))
                         for key, spider in self.server.spiders.items()]
                return self._reply(200, json.dumps({'sites': sites}).encode())
            if query == {'bobbi': 'sites'}:
                return self._reply(200, json.dumps({'sites': list(self.server.spiders)}).encode())
            spider = self.server.spiders.get(query.pop('site', ''))
            if spider is None:
                return self.send_error(404)
            operation = _operation(query)
        except (ValueError, RecursionError):
            return self.send_error(400)
        try:
            body = self.server.invoke(spider, operation)
        except Exception:
            return self.send_error(502)
        if body is None:
            return self.send_error(503)
        self._reply(200, body)


class SpiderServer(ThreadingHTTPServer):
    """Bound concurrency before starting a handler, and serialize each Spider instance."""
    request_queue_size = MAX_REQUESTS

    def __init__(self, address, spiders, route):
        host, port = address
        ip = ipaddress.IPv4Address(host)
        if not (ip.is_loopback or any(ip in network for network in _LAN)):
            raise ValueError()
        self.route = route
        self.spiders = spiders
        self._slots = BoundedSemaphore(MAX_REQUESTS)
        self._gates = {id(s): (BoundedSemaphore(2), Lock()) for s in spiders.values()}
        super().__init__((str(ip), port), _Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # No extra worker or unbounded application queue for excess connections.
            self._reject_busy(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def _reject_busy(self, request):
        # Closing a socket with unread GET headers can reset the connection on
        # Windows before the client reads the 503. Bound the entire drain, even
        # if a peer sends just one byte at a time on this accept thread.
        deadline = monotonic() + _BUSY_TIMEOUT
        remaining = _BUSY_HEADER_LIMIT
        tail = b''
        try:
            while remaining:
                budget = deadline - monotonic()
                if budget <= 0:
                    break
                request.settimeout(budget)
                try:
                    chunk = request.recv(min(4096, remaining))
                except SocketTimeout:
                    break
                if not chunk or b'\r\n\r\n' in tail + chunk:
                    break
                tail = (tail + chunk)[-3:]
                remaining -= len(chunk)
            request.settimeout(_BUSY_TIMEOUT)
            request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nCache-Control: no-store\r\n'
                            b'Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}')
        except OSError:
            pass  # Client disconnected while the server was at capacity.
        finally:
            self.shutdown_request(request)  # TCPServer half-closes writes first.

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def invoke(self, spider, operation):
        # One running and at most one waiting per instance. A busy site must
        # leave capacity for other sites and the discovery request.
        capacity, lock = self._gates[id(spider)]
        if not capacity.acquire(blocking=False):
            return None
        try:
            if not lock.acquire(timeout=2):
                return None
            try:
                result = _invoke(spider, *operation)
                body = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
                if len(body) > MAX_BYTES:
                    raise ValueError()
                return body
            finally:
                lock.release()
        finally:
            capacity.release()

    def handle_error(self, request, client_address):
        pass  # Never log request URLs or provider tracebacks.


def endpoint_file(config, host, port):
    """Keep the random path stable across restarts without writing it to stdout."""
    path = config.with_name(config.name + '.url.txt')
    prefix = f'http://{host}:{port}/t3/'
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with path.open(encoding='ascii') as f:
            url = f.read(512).strip()
        if not re.fullmatch(re.escape(prefix) + '[A-Za-z0-9_-]{43}', url):
            raise ValueError()
    else:
        url = prefix + secrets.token_urlsafe(32)
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            f.write(url + '\n')
    return '/t3/' + url.rsplit('/', 1)[1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True, help='Operator-owned local JSON registry')
    parser.add_argument('--bind', default='127.0.0.1', help='Loopback or a specific private IPv4 address')
    parser.add_argument('--port', type=int, default=8793)
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.port <= 65535:
            raise ValueError()
        # Installed providers may print initialization data and requested URLs.
        output = sys.stdout
        with open(os.devnull, 'w') as sink, redirect_stdout(sink), redirect_stderr(sink):
            spiders = load_spiders(args.config)
            with SpiderServer((args.bind, args.port), spiders, '') as server:
                server.route = endpoint_file(args.config, *server.server_address)
                print('Ready. Read the .url.txt file beside the registry.', file=output, flush=True)
                server.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        print('Startup failed. Check the registry, installed providers, bind address and .url.txt file.',
              file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
