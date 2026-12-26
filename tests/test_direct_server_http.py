"""Loopback HTTP is direct, never loads TLS roots and never forwards a credential."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
from threading import Thread

import pytest

from bobbi_core import bounded_http
from bobbi_platform import runtime, server_http
from bobbi_platform.pan_accounts import PanError


def test_local_control_and_http_origin_never_load_tls_or_send_redirects(tmp_path, monkeypatch):
    seen = []

    class Wire(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.do_GET()

        def do_GET(self):
            seen.append((self.path, self.headers.get('Authorization'), self.headers.get('X-Emby-Token')))
            self.send_response(302)
            self.send_header('Location', '/trap')
            self.send_header('Content-Length', '0')
            self.end_headers()

    def forbidden(*args, **kwargs):
        pytest.fail('HTTP-only path created a TLS context')

    monkeypatch.setattr(ssl, 'create_default_context', forbidden)
    monkeypatch.setattr(bounded_http, 'default_tls_context', forbidden)
    monkeypatch.setenv('http_proxy', 'http://127.0.0.1:1')
    monkeypatch.setenv('no_proxy', '')
    wire = ThreadingHTTPServer(('127.0.0.1', 0), Wire)
    worker = Thread(target=wire.serve_forever, kwargs={'poll_interval': .02})
    worker.start()
    try:
        url = 'http://127.0.0.1:%d' % wire.server_port
        reg = tmp_path / 'runtime.json'
        token = 'a' * 64
        reg.write_text(json.dumps(dict(port=wire.server_port, token=token)), encoding='utf-8')
        with pytest.raises(ValueError, match='redirect rejected'):
            runtime.bind_call(reg)('status', {})
        server = server_http.Session('emby', url, 'fixture-secret')
        with pytest.raises(PanError, match='PAN_REDIRECT_REJECTED'):
            server.request('/Users/Me')
        assert seen == [('/control', 'Bearer ' + token, None), ('/Users/Me', None, 'fixture-secret')]
        assert not {'https', 'file', 'ftp', 'data'} & set(server.opener.handle_open)
    finally:
        wire.shutdown()
        wire.server_close()
        worker.join(2)
