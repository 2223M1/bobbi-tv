"""HTTP control semantics only. Playback acceptance requires the AM6B+."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
from threading import Event, Thread
from urllib.parse import urlsplit

import pytest

from bobbi_platform.kodi import apply_registration
from test_standard_product import product


@contextmanager
def endpoint(product, monkeypatch, mode='normal'):
    from lib.services import torrent_seek
    monkeypatch.setattr(torrent_seek, 'SEEK_BYTES', 8)
    waiting, release = Event(), Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers['Range'], self.headers.get('Authorization')))
            if mode == 'partial':
                self.connection.sendall(b'HTTP/1.1 20')
                waiting.set()
                release.wait(4)
                return
            if mode == 'headers':
                waiting.set()
                release.wait(4)
                return
            self.send_response(206)
            self.send_header('Content-Range', 'bytes 22-29/100' if mode == 'wrong' else 'bytes 21-28/100')
            self.send_header('Content-Length', '8')
            self.end_headers()
            if mode == 'wrong':
                return
            self.wfile.write(b'1234')
            waiting.set()
            release.wait(4)
            if mode != 'short':
                self.wfile.write(b'5678')

    with HTTPServer(('127.0.0.1', 0), Handler) as origin:
        worker = Thread(target=origin.serve_forever, args=(.05,))
        worker.start()
        path = '/stream/test.mkv?link=' + 'a' * 40 + '&index=1&play'
        url = f'http://127.0.0.1:{origin.server_port}' + path
        data = dict(resolved_backend='local_torrserver', url=url, _torrent=dict(
            info_hash='a' * 40, file=dict(path='test.mkv', id=1, length=100)))
        row = dict(state='submitted', cancel=Event(), data=dict(data))
        receipt = {}
        gate = torrent_seek.SeekGate.attach(row, receipt)
        row['gate'] = gate
        try:
            apply_registration(data, receipt)
            assert row['data']['url'] == data['url'] != url
            assert urlsplit(data['url']).port == gate.server_port
            with closing(HTTPConnection('127.0.0.1', gate.server_port, timeout=3)) as client:
                yield row, client, path, requests, waiting, release
        finally:
            row['cancel'].set()
            if gate:
                gate.stop()
            release.set()
            origin.shutdown()
            worker.join(2)
            if gate:
                gate.worker.join(2)
                assert not gate.worker.is_alive()


def test_existing_file_only_and_no_warmup_during_open(product, monkeypatch):
    with endpoint(product, monkeypatch) as (row, client, path, requests, _, _):
        for target, headers, status in (
            (path, {'Range': 'bytes=21-'}, 307),
            (path, {'Range': 'bytes=100-'}, 416),
            (path, {'Range': 'bytes=1-3,6-9'}, 416),
            (path.replace('index=1', 'index=2'), {}, 404),
            (path, {'Host': 'other.invalid'}, 404),
        ):
            client.request('GET', target, headers=headers)
            with client.getresponse() as reply:
                assert reply.status == status
                if status == 307:
                    assert reply.getheader('Location') == row['torrent_origin']
                    assert reply.getheader('Cache-Control') == 'no-store'
                    assert not reply.read()
        assert not requests


@pytest.mark.parametrize('mode', ['normal', 'short', 'wrong'])
def test_redirect_waits_for_complete_matching_range(product, monkeypatch, mode):
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, waiting, release):
        row['state'] = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-', 'Authorization': 'private'})
        if mode != 'wrong':
            from select import select
            assert waiting.wait(1)
            assert not select([client.sock], [], [], .04)[0]
            release.set()
        with client.getresponse() as reply:
            assert reply.status == (307 if mode == 'normal' else 502)
            assert requests == [(path, 'bytes=21-28', None)]


@pytest.mark.parametrize('mode', ['normal', 'headers'])
def test_stop_releases_a_blocked_seek_without_waiting_for_backend(product, monkeypatch, mode):
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, waiting, release):
        row['state'] = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        client.sock.shutdown(socket.SHUT_RDWR)
        client.close()
        client.request('GET', path, headers={'Range': 'bytes=0-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and len(requests) == 1


def test_cancelled_selection_never_receives_a_redirect(product, monkeypatch):
    with endpoint(product, monkeypatch, 'headers') as (row, client, path, _, waiting, _):
        row['state'] = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        row['cancel'].set()
        assert client.sock.recv(1) == b''


def test_wait_budget_hands_back_to_native_input_once(product, monkeypatch):
    from lib.services import torrent_seek
    monkeypatch.setattr(torrent_seek, 'MAX_WAIT', .25)
    with endpoint(product, monkeypatch, 'headers') as (row, client, path, requests, _, _):
        row['state'] = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row['torrent_origin']
            assert len(requests) == 1


@pytest.mark.parametrize('port', [True, 0, 443, 65536, '9000', '9000/other'])
def test_invalid_port_rejected_without_rewriting_target(port):
    from bobbi_platform.kodi import seek_url
    with pytest.raises(ValueError):
        seek_url('http://127.0.0.1:18762/stream/test.mkv', port)


def test_service_close_interrupts_partial_response_headers(product, monkeypatch):
    with endpoint(product, monkeypatch, 'partial') as (row, client, path, _, waiting, _):
        row['state'] = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        gate = row['gate']
        gate.stop()
        gate.worker.join(.8)
        assert not gate.worker.is_alive()


def test_post_stop_probes_do_not_reopen_stream_but_seek_to_zero_still_works(product, monkeypatch):
    with endpoint(product, monkeypatch) as (row, client, path, requests, _, _):
        row['state'] = 'playing'
        client.request('HEAD', path)
        with client.getresponse() as reply:
            assert reply.status == 200 and reply.getheader('Content-Length') == '100'
        client.request('GET', path)
        with client.getresponse() as reply:
            assert reply.status == 204 and reply.getheader('Location') is None
        client.request('GET', path, headers={'Range': 'bytes=0-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row['torrent_origin']
        assert not requests
