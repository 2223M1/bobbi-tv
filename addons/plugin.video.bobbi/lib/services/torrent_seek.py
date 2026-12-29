"""Hold a cold seek before Kodi starts its timed demux read. Never relay the movie."""
from http.client import HTTPException, HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
import re
from select import select
import socket
from threading import Thread
from time import monotonic

from bobbi_platform.kodi import seek_url, torrent_input


# An arbitrary byte position can be at the last byte of a torrent piece.
# Check the bytes after it as well. Overall swarm speed cannot prove continuity.
SEEK_BYTES = 2 * 1024 * 1024
MAX_WAIT = 45


class _Redirect(BaseHTTPRequestHandler):
    timeout = .5

    def log_message(self, *args):
        pass  # The path contains the torrent identity.

    def do_HEAD(self):
        self.serve(metadata=True)

    def do_GET(self):
        self.serve(metadata=False)

    def serve(self, metadata):
        gate = self.server
        if (self.path != gate.path or self.headers.get('Host') != gate.host
                or not gate.current()):
            self.send_error(404)
            return
        if metadata:
            self.send_response(200)
            self.send_header('Content-Length', str(gate.size))
            self.send_header('Accept-Ranges', 'bytes')
            self.end_headers()
            return
        ranges = self.headers.get_all('Range', [])
        # VideoPlayer closes its Range on Stop, then Kodi probes the URL again
        # without a Range. Never restart a full transfer during that cleanup.
        # FFmpeg seeks to the start with an explicit bytes=0-.
        if not ranges and gate.row['state'] == 'playing':
            self.send_response(204)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return
        if len(ranges) > 1:
            self.send_error(416)
            return
        requested = ranges[0] if ranges else 'bytes=0-'
        match = re.fullmatch(r'bytes=([0-9]{1,16})-([0-9]{0,16})', requested)
        if not match or int(match[1]) >= gate.size:
            self.send_error(416)
            return
        start = int(match[1])
        end = min(gate.size - 1, int(match[2]) if match[2] else gate.size - 1)
        if end < start:
            self.send_error(416)
            return
        # Leave opening, container probes and the initial resume entirely to Kodi.
        if start and gate.row['state'] == 'playing':
            try:
                if not self.wait_for_range(start, min(end, start + SEEK_BYTES - 1)):
                    return
            except (HTTPException, OSError):
                self.send_error(502)
                return
        if gate.current():
            # Temporary redirects let FFmpeg return here for its next Range.
            self.send_response(307)
            self.send_header('Location', gate.origin)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()

    def wait_for_range(self, start, end):
        # A 206 alone doesn't prove the body is ready. Stop or another seek
        # closes the client socket even when the upstream has sent no headers.
        gate = self.server
        deadline = monotonic() + MAX_WAIT
        request = (f'GET {gate.path} HTTP/1.1\r\nHost: {gate.backend}\r\n'
                   f'Range: bytes={start}-{end}\r\nConnection: close\r\n\r\n')
        with socket.create_connection(('127.0.0.1', gate.port), timeout=1) as upstream:
            upstream.settimeout(.5)  # Also bound partial headers if shutdown cannot wake recv.
            gate.source = upstream
            if not gate.current():
                return False
            upstream.sendall(request.encode('ascii'))
            remaining = end - start + 1
            with HTTPResponse(upstream) as response:
                headers = False
                while gate.current():
                    if monotonic() >= deadline:
                        return True  # Give native playback the final attempt, never reopen it.
                    ready, _, _ = select([self.connection, upstream], [], [], .2)
                    if self.connection in ready:
                        return False
                    if upstream not in ready:
                        continue
                    if not headers:
                        response.begin()
                        headers = True
                        if (response.status != 206 or response.length != remaining
                                or response.getheader('Content-Range') != f'bytes {start}-{end}/{gate.size}'):
                            raise HTTPException('Invalid seek range')
                    else:
                        chunk = response.read1(min(65536, remaining))
                        if not chunk:
                            raise HTTPException('Incomplete seek range')
                        remaining -= len(chunk)
                        if remaining == 0:
                            return True
        return False


class SeekGate(HTTPServer):
    """One serial, loopback-only redirector per registered selection."""
    allow_reuse_address = False
    timeout = .5

    def __init__(self, row, parts):
        self.row = row
        self.stopped = False
        self.viewer = self.source = None
        self.origin = parts.geturl()
        self.backend, self.port = parts.netloc, parts.port
        self.path = parts.path + '?' + parts.query
        self.size = row['data']['_torrent']['file']['length']
        super().__init__(('127.0.0.1', 0), _Redirect)
        self.host = f'127.0.0.1:{self.server_port}'
        self.worker = Thread(target=self.run, name='bobbi-bt-seek')

    def current(self):
        return (not self.stopped and not self.row['cancel'].is_set()
                and self.row['state'] in ('submitted', 'playing'))

    def finish_request(self, request, client_address):
        self.viewer = request
        try:
            if self.current():
                super().finish_request(request, client_address)
        finally:
            self.viewer = self.source = None

    def stop(self):
        # Interrupt even partial request/response headers on a profile switch.
        self.stopped = True
        for peer in (self.viewer, self.source):
            if peer is not None:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def run(self):
        with self:
            while self.current():
                self.handle_request()

    def handle_error(self, *args):
        pass  # Client cancellation is normal. Never print media URLs.

    @classmethod
    def attach(cls, row, receipt):
        data = row['data']
        if data.get('resolved_backend') != 'local_torrserver' or data.get('prepared_resource_id'):
            return None
        parts = torrent_input(data['url'], data.get('_torrent'))
        if not parts or parts.netloc != f'127.0.0.1:{parts.port}':
            return None
        try:
            gate = cls(row, parts)
        except OSError:
            return None
        try:
            url = seek_url(data['url'], gate.server_port)
            gate.worker.start()
        except (RuntimeError, ValueError):
            gate.server_close()
            return None
        row['torrent_origin'], data['url'] = data['url'], url
        receipt['seek_port'] = gate.server_port
        return gate
