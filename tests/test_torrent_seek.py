"""HTTP control semantics only. Playback acceptance requires the AM6B+."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from select import select
import socket
import sys
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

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
            if mode == 'disconnect':
                return
            if isinstance(mode, int):
                self.send_response(mode)
                self.send_header('Location', 'https://other.invalid/')
                self.end_headers()
                return
            if mode == 'combined':
                self.connection.sendall(b'HTTP/1.1 206 Partial Content\r\nContent-Length: 8\r\n'
                                        b'Content-Range: bytes 21-28/100\r\n\r\n1234')
                waiting.set()
                release.wait(4)
                self.wfile.write(b'5678')
                return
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
            if mode == 'duplicate':
                self.send_header('Content-Length', '9')
            self.end_headers()
            if mode in ('wrong', 'duplicate', 'empty'):
                return
            if mode == 'no_body_yet':
                waiting.set()
                release.wait(4)
                return
            self.wfile.write(b'1234')
            waiting.set()
            release.wait(4)
            if mode != 'short':
                self.wfile.write(b'5678')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as origin:
        origin.daemon_threads = False
        worker = Thread(target=origin.serve_forever, args=(.05,))
        worker.start()
        path = '/stream/test.mkv?link=' + 'a' * 40 + '&index=1&play'
        url = f'http://127.0.0.1:{origin.server_port}' + path
        data = dict(resolved_backend='local_torrserver', url=url, _torrent=dict(
            info_hash='a' * 40, file=dict(path='test.mkv', id=1, length=100)))
        row = SimpleNamespace(state='submitted', cancel=Event(), data=dict(data), source=SimpleNamespace())
        receipt = {}
        gate = torrent_seek.SeekGate.attach(row, receipt)
        row.gate = gate
        try:
            apply_registration(data, receipt)
            assert row.data['url'] == data['url'] != url
            assert urlsplit(data['url']).port == gate.server_port
            with closing(HTTPConnection('127.0.0.1', gate.server_port, timeout=3)) as client:
                yield row, client, path, requests, waiting, release
        finally:
            row.cancel.set()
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
                    assert reply.getheader('Location') == row.source.origin
                    assert reply.getheader('Cache-Control') == 'no-store'
                    assert not reply.read()
        assert not requests


@pytest.mark.parametrize('mode', ['normal', 'short', 'wrong', 'empty', 'duplicate'])
def test_redirect_waits_for_complete_matching_range(product, monkeypatch, mode):
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, waiting, release):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-', 'Authorization': 'private'})
        if mode in ('normal', 'short'):
            assert waiting.wait(1)
            assert not select([client.sock], [], [], .04)[0]
            release.set()
        with client.getresponse() as reply:
            assert reply.status == (307 if mode == 'normal' else 502)
            assert requests == [(path, 'bytes=21-28', None)]


@pytest.mark.parametrize('mode', ['normal', 'headers'])
def test_stop_releases_a_blocked_seek_without_waiting_for_backend(product, monkeypatch, mode):
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, waiting, release):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        client.sock.shutdown(socket.SHUT_RDWR)
        client.close()
        client.request('GET', path, headers={'Range': 'bytes=0-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and len(requests) == 1


def test_cancelled_selection_never_receives_a_redirect(product, monkeypatch):
    with endpoint(product, monkeypatch, 'headers') as (row, client, path, _, waiting, _):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        row.cancel.set()
        assert client.sock.recv(1) == b''


@pytest.mark.parametrize('mode', ['headers', 'normal'])
def test_wait_budget_hands_back_to_native_input_once(product, monkeypatch, mode):
    from lib.services import torrent_seek
    monkeypatch.setattr(torrent_seek, 'MAX_WAIT', .25)
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, _, _):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row.source.origin
            assert len(requests) == 1


@pytest.mark.parametrize('mode', ['headers', 'partial', 'no_body_yet'])
def test_first_body_byte_budget_includes_headers(product, monkeypatch, mode):
    from lib.services import torrent_seek
    assert 0 < torrent_seek.FIRST_BYTE_WAIT < 18
    monkeypatch.setattr(torrent_seek, 'FIRST_BYTE_WAIT', .15)
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, waiting, _):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        assert select([client.sock], [], [], 1)[0]
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row.source.origin
        assert len(requests) == 1


def test_partial_body_keeps_cold_piece_protection_past_first_byte_budget(product, monkeypatch):
    from lib.services import torrent_seek
    assert torrent_seek.MAX_WAIT > 31.44  # CE2273, including 28 s suspended after partial data.
    monkeypatch.setattr(torrent_seek, 'FIRST_BYTE_WAIT', .15)
    with endpoint(product, monkeypatch, 'combined') as (row, client, path, requests, waiting, release):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        assert not select([client.sock], [], [], .3)[0]
        release.set()
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row.source.origin
        assert len(requests) == 1


@pytest.mark.parametrize('mode', ['disconnect', 408, 429, 500, 502, 503, 504, 200, 302, 403, 404, 416])
def test_only_transient_probe_failure_hands_back_to_registered_origin(product, monkeypatch, mode):
    with endpoint(product, monkeypatch, mode) as (row, client, path, requests, _, _):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        with client.getresponse() as reply:
            if mode in (200, 302, 403, 404, 416):
                assert reply.status == 502 and not reply.getheader('Location')
            else:
                assert reply.status == 307 and reply.getheader('Location') == row.source.origin
        assert requests == [(path, 'bytes=21-28', None)]


def test_backend_connect_failure_can_only_redirect_to_the_same_file(product, monkeypatch):
    with endpoint(product, monkeypatch) as (row, client, path, requests, _, _):
        row.state = 'playing'
        connect = socket.create_connection

        def refuse(address, *args, **kwargs):
            if address == ('127.0.0.1', row.gate.port):
                raise ConnectionRefusedError()
            return connect(address, *args, **kwargs)

        monkeypatch.setattr(socket, 'create_connection', refuse)
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row.source.origin
        assert not requests


def test_parallel_probes_are_bounded_and_do_not_block_stop_or_cleanup(product, monkeypatch):
    with endpoint(product, monkeypatch, 'headers') as (row, first, path, requests, waiting, _):
        row.state = 'playing'
        gate = row.gate
        first.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        waiting.clear()
        with closing(HTTPConnection('127.0.0.1', gate.server_port, timeout=1)) as second:
            second.request('GET', path, headers={'Range': 'bytes=31-'})
            assert waiting.wait(1) and len(requests) == 2
            with closing(HTTPConnection('127.0.0.1', gate.server_port, timeout=1)) as control:
                for method, headers, status in (
                    ('GET', {'Range': 'bytes=41-'}, 307),
                    ('HEAD', {}, 200),
                    ('GET', {}, 204),
                    ('GET', {'Range': 'bytes=0-'}, 307),
                ):
                    control.request(method, path, headers=headers)
                    with control.getresponse() as reply:
                        assert reply.status == status
                        if status == 307:
                            assert reply.getheader('Location') == row.source.origin
            assert len(requests) == 2
            gate.stop()
            gate.worker.join(1)
            assert not gate.worker.is_alive() and not gate.peers
            assert first.sock.recv(1) == second.sock.recv(1) == b''


@pytest.mark.parametrize('port', [True, 0, 443, 65536, '9000', '9000/other'])
def test_invalid_port_rejected_without_rewriting_target(port):
    from bobbi_platform.kodi import seek_url
    with pytest.raises(ValueError):
        seek_url('http://127.0.0.1:18762/stream/test.mkv', port)


def test_service_close_interrupts_partial_response_headers(product, monkeypatch):
    with endpoint(product, monkeypatch, 'partial') as (row, client, path, _, waiting, _):
        row.state = 'playing'
        client.request('GET', path, headers={'Range': 'bytes=21-'})
        assert waiting.wait(1)
        gate = row.gate
        gate.stop()
        gate.worker.join(.8)
        assert not gate.worker.is_alive()


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='CoreELEC listener shutdown')
def test_replacement_stops_accepting_stat_even_before_the_worker_gets_another_tick(product):
    from lib.services.torrent_seek import SeekGate
    # Model the UI entering native Player.Stop before the interpreter can
    # service a new request. No gate worker participates in this assertion.
    row = SimpleNamespace(state='playing', cancel=Event(), data={'_torrent': {'file': {'length': 100}}})
    with SeekGate(row, urlsplit('http://127.0.0.1:8090/stream/file.mkv?play')) as gate:
        assert gate.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        row.cancel.set()
        gate.stop()
        assert not gate.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        with socket.socket() as client:
            client.settimeout(.5)
            with pytest.raises(ConnectionRefusedError):
                client.connect(gate.server_address)


def test_post_stop_probes_do_not_reopen_stream_but_seek_to_zero_still_works(product, monkeypatch):
    with endpoint(product, monkeypatch) as (row, client, path, requests, _, _):
        row.state = 'playing'
        client.request('HEAD', path)
        with client.getresponse() as reply:
            assert reply.status == 200 and reply.getheader('Content-Length') == '100'
        client.request('GET', path)
        with client.getresponse() as reply:
            assert reply.status == 204 and reply.getheader('Location') is None
        client.request('GET', path, headers={'Range': 'bytes=0-'})
        with client.getresponse() as reply:
            assert reply.status == 307 and reply.getheader('Location') == row.source.origin
        assert not requests


def _next_file(product):
    from bobbi_core.video_context import video_identity
    from lib.utils.player.bt_continuity import resolve_standard
    btih = '1' * 40
    selected = dict(source_info_hash=btih, torrent_file_id=7,
                    torrent_path='Series/S01E02.mkv', torrent_file_bytes=100)
    data = dict(request_id='c' * 32, _account=product.account, selection_policy='exact',
                info_hash=btih, size=100,
                ids={'tmdb_id': 1}, tv_data={'season': 1, 'episode': 2}, mode='tv',
                video_context=video_identity('tmdb:tv:1:s1:e2', 'f' * 64, selected),
                magnet='magnet:?xt=urn:btih:' + btih)

    def resolve(info_hash, **kwargs):
        file = kwargs['choose_file']([SimpleNamespace(id=7, path='Series/S01E02.mkv', size=100)])
        return dict(info_hash=info_hash, file_id=file.id, file_path=file.path, size=file.size,
                    url=f'http://127.0.0.1:18762/stream/{file.path}?link={info_hash}&index=7&play')

    proof = EpisodeProof('bt', selected=selected)
    return resolve_standard(data, lambda: False, SimpleNamespace(select_source=resolve),proof=proof), proof


def test_verified_next_bt_uses_gate_for_handoff_but_original_for_history(product):
    data, proof = _next_file(product)
    actor = product.actor
    actor.open_next(data, proof=proof)
    row = actor.session.current
    (url, item), = product.state.opened
    gate, = actor.seek_gates
    assert url == item.path == row.data['url'] != data['url']
    assert urlsplit(url).port == gate.server_port
    assert row.source.origin == gate.origin == data['url']
    assert item.getProperty('inputstream') == 'inputstream.ffmpeg'
    assert not actor.session.observe(data['request_id'], url, 150, 1200)
    assert not product.state.saved
    actor.player.onAVStarted()
    assert actor.session.observe(data['request_id'], url, 150, 1200, av_started_at=actor.av_started_at,
                                 av_generation=actor.av_generation)
    actor.session.retire('STOP')
    assert product.state.saved[-1]['url'] == data['url']
    gate.worker.join(1)
    assert not gate.worker.is_alive()


@pytest.mark.parametrize('change', ['proof', 'context', 'file_id', 'length', 'size', 'url', 'cloud', 'unproved', 'policy'])
def test_next_gate_never_infers_a_selection_from_localhost_alone(product, change):
    data, proof = _next_file(product)
    if change == 'proof':
        proof.selected['torrent_path'] = 'other.mkv'
    elif change == 'context':
        data['video_context']['key'] = 'e' * 64
    elif change == 'file_id':
        data['file_id'] += 1
    elif change == 'length':
        data['_torrent']['file']['length'] += 1
    elif change == 'size':
        data['size'] += 1
    elif change == 'url':
        data['url'] = data['url'].replace('index=7', 'index=8')
    elif change == 'cloud':
        data['prepared_resource_id'] = 'cloud'
    elif change == 'unproved':
        proof = None
    else:
        data['selection_policy'] = 'auto'
    product.actor.open_next(data, proof=proof)
    assert not product.actor.seek_gates
    assert product.actor.session.current.source.origin is None
