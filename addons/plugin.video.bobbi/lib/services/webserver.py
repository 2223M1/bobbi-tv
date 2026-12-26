"""On-demand, paired LAN transport for file drops and catalog review."""
import errno
import ipaddress
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

_WEB_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "resources",
    "web",
)


class PhoneRequestHandler(BaseHTTPRequestHandler):
    """Serves paired PhoneManagement routes only; legacy anonymous CRUD is retired."""

    def log_message(self, format, *args):
        return

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def handle_one_request(self):
        self._management_body_attempted = False
        self._management_body_deadline = time.monotonic() + 3
        return super().handle_one_request()

    def _management_body_length(self):
        from lib.services.phone_management import MAX_BODY
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            return None
        length = lengths[0]
        if not length.isascii() or not length.isdecimal() or len(length) > 10:
            return None
        length = int(length)
        return length if 0 < length <= MAX_BODY else None

    def _management_read_body(self, length):
        self._management_body_attempted = True
        chunks = []
        remaining = length
        previous_timeout = self.connection.gettimeout()
        try:
            while remaining:
                timeout = self._management_body_deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError("management request deadline")
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        finally:
            self.connection.settimeout(previous_timeout)

    def _management_discard_body(self):
        if self._management_body_attempted:
            return
        length = self._management_body_length()
        if length is not None:
            try:
                self._management_read_body(length)
            except OSError:
                pass

    def send_error(self, code, message=None, explain=None):
        if hasattr(self, "headers"):
            self._management_discard_body()
        return super().send_error(code, message, explain)

    def _management_reply(self, value, status=200, cookie=None, content_type="application/json; charset=utf-8"):
        from lib.services.phone_management import encode
        body = value if type(value) is bytes else encode(value)
        self._management_discard_body()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' https://image.tmdb.org; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _management(self, post=False):
        from lib.services.phone_management import PhoneError
        manager = getattr(self.server, "phone_management", None)
        if manager is None:
            self._management_reply(dict(error="PAIRING_REQUIRED"), 401)
            return
        try:
            manager.check_origin(self.headers, write=post)
            if not post:
                resource = {
                    "/manage": ("manage.html", "text/html; charset=utf-8"),
                    "/manage.js": ("manage.js", "application/javascript; charset=utf-8"),
                }.get(self.path)
                if resource is None:
                    raise PhoneError("NOT_FOUND", 404)
                with open(os.path.join(_WEB_DIR, resource[0]), "rb") as stream:
                    self._management_reply(stream.read(131072), content_type=resource[1])
                return
            if self.headers.get("Transfer-Encoding") is not None:
                raise PhoneError("INVALID_REQUEST", 400)
            if len(self.headers.get_all("Content-Length", [])) != 1:
                raise PhoneError("REQUEST_TOO_LARGE", 413)
            ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if self.path == "/manage/api/subtitle-multipart" and ctype == "multipart/form-data":
                handler = self

                class _BoundedMultipartStream:
                    def read(self, n=-1):
                        handler._management_body_attempted = True
                        return handler.rfile.read1(n) if hasattr(handler.rfile, "read1") else handler.rfile.read(n)

                result, cookie = manager.handle_subtitle_multipart(self.headers, _BoundedMultipartStream())
                self._management_reply(result, cookie=cookie)
                return
            if ctype != "application/json":
                raise PhoneError("INVALID_REQUEST", 400)
            length = self._management_body_length()
            if length is None:
                raise PhoneError("REQUEST_TOO_LARGE", 413)
            raw = self._management_read_body(length)
            if len(raw) != length:
                raise PhoneError("INVALID_REQUEST", 400)
            result, cookie = manager.handle(self.path, self.headers, raw)
            self._management_reply(result, cookie=cookie)
        except PhoneError as error:
            self._management_reply(dict(error=str(error)), error.status)
        except (OSError, ValueError, KeyError, TypeError):
            self._management_reply(dict(error="MANAGEMENT_UNAVAILABLE"), 503)

    def do_GET(self):
        if self.path.startswith("/manage"):
            self._management()
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path.startswith("/manage"):
            self._management(post=True)
        else:
            self.send_error(404)

    def do_DELETE(self):
        self.send_error(404)

    def do_PUT(self):
        self.send_error(404)

    def do_OPTIONS(self):
        self._management_reply(dict(error="ORIGIN_FORBIDDEN"), 403)


class _Server(HTTPServer):
    allow_reuse_address = False
    allow_reuse_port = False

    def handle_error(self, request, client_address):
        # No traceback from a disconnected client or a request containing private data.
        return


class PhoneServer:
    """Threaded HTTP server requiring an explicit PhoneManagement grant."""

    def __init__(self, port=8081, phone_management=None):
        if phone_management is None:
            raise ValueError("PHONE_MANAGEMENT_REQUIRED")
        self.port = port
        self._server = None
        self._thread = None
        self.phone_management = phone_management

    def start(self):
        if self._server:
            return
        try:
            grant = self.phone_management
            ip = grant.host.rsplit(":", 1)[0]
            try:
                self._server = _Server((ip, self.port), PhoneRequestHandler)
            except OSError as error:
                if (error.errno != errno.EADDRINUSE and getattr(error, 'winerror', None) != 10048
                        or grant.local_scope != 'subtitle_upload'):
                    raise
                # Keep a concurrent library session open. Bind first, then advertise
                # that exact port before any challenge or request can leave this thread.
                self._server = _Server((ip, 0), PhoneRequestHandler)
            self.port = self._server.server_port
            grant.host = f"{ip}:{self.port}"
            grant.origin = "http://" + grant.host
            self._server.phone_management = self.phone_management
            self._thread = threading.Thread(target=self._server.serve_forever, args=(.15,), daemon=True)
            self._thread.start()
        except (OSError, RuntimeError):
            if self._server:
                self._server.server_close()
            self._server = self._thread = None
            self.phone_management.revoke()

    def stop(self):
        if self.phone_management is not None:
            self.phone_management.revoke()
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
            self._server = None
            self._thread = None

    @property
    def is_running(self):
        return self._server is not None


def get_local_ip():
    """Prefer Kodi's LAN adapter. Never advertise a loopback or public listener."""
    def private(value):
        ip = ipaddress.IPv4Address(value)
        return str(ip) if ip.is_private and not (ip.is_loopback or ip.is_unspecified or ip.is_link_local) else None

    try:
        import xbmc
        ip = private(xbmc.getIPAddress())
        if ip:
            return ip
    except (ImportError, AttributeError, ValueError, RuntimeError, OSError):
        pass
    try:
        # UDP connect asks the local routing table for its preferred interface.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            return private(sock.getsockname()[0])
    except (OSError, ValueError):
        return None
