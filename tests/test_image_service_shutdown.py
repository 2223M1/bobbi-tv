"""Real loopback clients must not outlive, or be cancelled by, another listener."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPResponse
import socket
from threading import Event, current_thread
import time
from unittest.mock import Mock

import pytest
from bobbi_core import image_cache as images
from test_image_cache import PNG


def _request(service):
    path = '/art/' + service.server.token + '/w342/image.png'
    return f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{service.server.server_port}\r\n'.encode()


def test_close_drains_full_listener_and_leaves_replacement_socket_alone(tmp_path, monkeypatch):
    calls, workers, ready = [], [], Event()
    old = images.ImageService(tmp_path, transport=lambda *a: calls.append('old'))
    setup = images._Handler.setup

    def admitted(handler):
        setup(handler)
        if handler.server is old.server:
            workers.append(current_thread())
            if len(workers) == 32:
                ready.set()

    monkeypatch.setattr(images._Handler, 'setup', admitted)
    with ExitStack() as stack:
        stack.callback(old.close)
        old.start()
        for n in range(32):
            peer = stack.enter_context(socket.create_connection(old.server.server_address, timeout=2))
            if n % 2:
                peer.sendall(_request(old))  # Incomplete header block.
        assert ready.wait(3) and all(not worker.daemon for worker in workers)
        assert not old.server.slots.acquire(False)
        new = stack.enter_context(closing(images.ImageService(tmp_path, transport=lambda *a:
                                  (calls.append('new'), dict(status=200, body=PNG))[1])))
        new.start()
        assert new.server.token == old.server.token
        replacement = stack.enter_context(socket.create_connection(new.server.server_address, timeout=3))
        replacement.sendall(_request(new))
        started = time.monotonic()
        old.close()
        assert time.monotonic() - started < 2
        assert old.closed and not old.thread.is_alive() and not old.server._clients
        assert all(not worker.is_alive() for worker in workers)
        for _ in workers:
            assert old.server.slots.acquire(False)
        replacement.sendall(b'\r\n')
        with HTTPResponse(replacement) as response:
            response.begin()
            assert response.status == 200 and response.read() == PNG
        assert calls == ['new']


def test_close_unblocks_a_client_that_never_reads_the_body(tmp_path, monkeypatch):
    setup = images._Handler.setup
    def small_window(handler):
        handler.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        setup(handler)
    monkeypatch.setattr(images._Handler, 'setup', small_window)
    service = images.ImageService(tmp_path)
    monkeypatch.setattr(service.cache, 'get', lambda *a: (bytes(images.MAX_BYTES), 'image/png'))
    with closing(service), socket.socket() as peer:
        service.start()
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        peer.settimeout(2)
        peer.connect(service.server.server_address)
        peer.sendall(_request(service) + b'\r\n')
        assert peer.recv(1) == b'H'
        started = time.monotonic()
        service.close()
        assert time.monotonic() - started < 2
        assert not service.server._clients and not service.thread.is_alive()


def test_close_waits_for_late_worker_without_starting_a_header_read(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    service = images.ImageService(tmp_path)
    worker = service.server.process_request_thread
    def delayed(*args):
        entered.set()
        release.wait(3)
        worker(*args)
    monkeypatch.setattr(service.server, 'process_request_thread', delayed)
    with closing(service), ThreadPoolExecutor(max_workers=1) as pool:
        service.start()
        with socket.create_connection(service.server.server_address, timeout=1):
            assert entered.wait(1)
            closing_service = pool.submit(service.close)
            assert service.stop.wait(1)
            release.set()
            closing_service.result(timeout=2)
        assert service.closed and not service.server._clients


def test_concurrent_close_never_releases_private_reader_before_the_worker(tmp_path, monkeypatch):
    entered, release, joining, reader_closed = Event(), Event(), Event(), Event()
    def reader(*args):
        entered.set()
        release.wait(4)
        return PNG, 'image/png'
    reader.close = reader_closed.set
    service = images.ImageService(tmp_path, private_art=reader)
    close_server = service.server.server_close
    def before_join():
        joining.set()
        close_server()
    monkeypatch.setattr(service.server, 'server_close', before_join)
    with closing(service), ThreadPoolExecutor(max_workers=2) as pool:
        service.start()
        with socket.create_connection(service.server.server_address, timeout=2) as peer:
            peer.sendall(f'GET /emby-art/test HTTP/1.1\r\nHost: 127.0.0.1:{service.server.server_port}\r\n\r\n'.encode())
            try:
                assert entered.wait(1)
                first = pool.submit(service.close)
                assert joining.wait(2)
                second = pool.submit(service.close)
                assert not reader_closed.wait(.1)
                assert not service.closed and not first.done() and not second.done()
            finally:
                release.set()
            first.result(timeout=2)
            second.result(timeout=2)
        assert reader_closed.is_set() and service.closed and not service.server._clients


def test_windows_partial_write_never_replays_bytes_or_resets_the_deadline(monkeypatch):
    now = [10.]
    monkeypatch.setattr(images, 'time', Mock(monotonic=lambda: now[0]))
    client, sent = Mock(), []
    def send(data):
        sent.append(bytes(data))
        now[0] += .4 if len(sent) < 3 else .2
        if len(sent) == 2:
            raise socket.timeout()
        return 2
    client.send = send
    stream = images._WindowsClient(client, Event(), 1.)
    assert stream.write(b'abcd') == 4
    assert sent == [b'abcd', b'cd', b'cd']
    sent.clear()
    with pytest.raises(socket.timeout):
        stream.write(b'abcdef')
    assert sent == [b'abcdef', b'cdef', b'cdef']


def test_skin_exit_keeps_listener_but_profile_change_drains_it(tmp_path):
    from bobbi_platform.host import Host
    active = [True]
    with closing(Host(tmp_path, profile_current=lambda: active[0])) as host:
        host.start()
        service = host.images
        service.cache.transport = lambda *args: dict(status=200, body=PNG)
        with socket.create_connection(service.server.server_address, timeout=3) as client:
            client.sendall(_request(service))
            host.leave_home()
            assert not service.stop.is_set()
            client.sendall(b'\r\n')
            with HTTPResponse(client) as response:
                response.begin()
                assert response.status == 200 and response.read() == PNG
        with socket.create_connection(service.server.server_address, timeout=3) as stalled:
            stalled.sendall(b'GET /')
            active[0] = False
            assert not host.check_profile()
            active[0] = True
            assert not host.check_profile()
            started = time.monotonic()
            host.close()
            assert time.monotonic() - started < 2
            assert service.closed and not service.server._clients


@pytest.mark.parametrize('retry', [False, True])
def test_reader_cleanup_cannot_remove_the_next_listener_at_the_same_address(tmp_path, retry):
    with ExitStack() as stack:
        reader = Mock()
        old = stack.enter_context(closing(images.ImageService(tmp_path, private_art=reader)))
        old.start()
        replacements = []
        def replace():
            if replacements:
                return
            new = stack.enter_context(closing(images.ImageService(tmp_path)))
            new.start()
            replacements.append(new)
            if retry:
                raise OSError('reader close failed')
        reader.close.side_effect = replace
        if retry:
            with pytest.raises(OSError, match='reader close failed'):
                old.close()
            assert not old.closed
        old.close()
        new, = replacements
        assert (new.server.server_port, new.server.token) == (old.server.server_port, old.server.token)
        config = images._configuration(new.path)
        assert config is not None and config['port'] == new.server.server_port
