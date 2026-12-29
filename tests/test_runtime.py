import json
from concurrent.futures import ThreadPoolExecutor
from socket import SHUT_WR, create_connection
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import pytest
from bobbi_platform import runtime


def test_lifecycle_and_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / 'runtime.json'
    monkeypatch.setattr(runtime, 'profile', lambda **kw: path)
    server = runtime.Runtime(lambda action, body: {'action': action, 'body': body}, path)
    server.start()
    try:
        assert runtime.call('status', {}) == {'action': 'status', 'body': {}}
        with pytest.raises(HTTPError):
            urlopen(Request('http://127.0.0.1:%d/control' % server.server.server_port, data=b'{}'), timeout=2)
        with pytest.raises(ValueError):
            runtime.call('status', {'large': 'x' * 20000})
    finally:
        server.close()
        server.close()
    assert not path.exists()


def test_close_without_start_and_new_owner(tmp_path):
    path = tmp_path / 'runtime.json'
    server = runtime.Runtime(lambda *_: None, path)
    path.write_text(json.dumps({'token': 'new-owner'}))
    server.close()
    assert path.exists()
    with pytest.raises(RuntimeError):
        server.start()


def test_bounded_response(tmp_path, monkeypatch):
    path = tmp_path / 'runtime.json'
    monkeypatch.setattr(runtime, 'profile', lambda **kw: path)
    server = runtime.Runtime(lambda *_: 'x' * 20000, path)
    server.start()
    try:
        with pytest.raises(ValueError):
            runtime.call('large', {})
    finally:
        server.close()


def test_preparation_rejection_has_a_fixed_category(tmp_path, monkeypatch):
    path = tmp_path / 'runtime.json'
    monkeypatch.setattr(runtime, 'profile', lambda **kw: path)
    def dispatch(*args):
        raise ValueError('PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED')
    server = runtime.Runtime(dispatch, path)
    server.start()
    try:
        with pytest.raises(runtime.ServiceRejected) as caught:
            runtime.call('preparation', {})
        assert caught.value.code == 'SELECTION_UNVERIFIED'
    finally:
        server.close()


def test_only_framed_owner_commands_get_past_busy_directory_workers(tmp_path):
    started, release, calls = [Event() for _ in range(4)], Event(), []
    def dispatch(action, body):
        if action == 'library_directory':
            started[body['offset']].set()
            assert release.wait(6)
            return {}
        calls.append(body)
        return body

    server = runtime.Runtime(dispatch, tmp_path / 'runtime.json')
    server.start()
    call = runtime.bind_call(server.path)
    action, rid = 'standard_playback', 'a' * 32
    current = dict(operation='current', request_id=rid)
    account = dict(account_id='', authenticated=False, epoch=0)
    data = dict(request_id=rid, _account=account, url='/fixture.mkv')
    torrent = dict(current, operation='torrent_current', selection_identity='bt:' + 'b' * 40)
    commands = [current, torrent, dict(torrent, operation='torrent_reserve', selection_identity='transport:' + 'f' * 64),
                dict(current, operation='select', account=account), dict(current, operation='register', data=data),
                dict(current, operation='cancel')]
    with ThreadPoolExecutor(4) as pool:
        try:
            busy = [pool.submit(call, 'library_directory', dict(offset=i), timeout=7) for i in range(4)]
            assert all(event.wait(2) for event in started)
            # A stalled header must not block the accept loop or take a dispatch slot.
            with create_connection(server.server.server_address, timeout=1) as partial:
                partial.sendall(b'POST /control HTTP/1.0\r\n')
                for command in commands:
                    assert call(action, command, timeout=1) == command
                # Even parseable JSON cannot claim the reserve in a truncated POST.
                raw = runtime.encode_message(dict(action=action, body=current))
                headers = 'Authorization: Bearer %s\r\nContent-Length: %d\r\n\r\n' % (
                    server.server.token, len(raw) + 1)
                partial.sendall(headers.encode() + raw)
                partial.shutdown(SHUT_WR)
                with partial.makefile('rb') as response:
                    assert json.loads(response.read().partition(b'\r\n\r\n')[2]) == {'ok': False}
                with pytest.raises(HTTPError) as denied:
                    urlopen(Request('http://127.0.0.1:%d/control' % server.server.server_port,
                                    method='POST'), timeout=1)
                assert denied.value.code == 403
                for name, body in [('playback', current), ('status', {}), (action, dict(operation='snapshot')),
                        (action, dict(current, operation='subtitle_start')), (action, dict(current, operation=[])),
                        (action, dict(current, request_id='bad')), (action, dict(current, extra=True)),
                        (action, dict(torrent, selection_identity='bt:bad')), (action, dict(torrent, data=data)),
                        (action, dict(current, operation='select', account='bad')),
                        (action, dict(current, operation='register', data=dict(data, request_id='b' * 32)))]:
                    with pytest.raises(OSError, match='temporarily unavailable'):
                        call(name, body, timeout=1)
                assert calls == commands
            release.set()
            assert all(job.result(2) == {} for job in busy)
            assert call('status', {}) == {}
        finally:
            release.set()
            server.close()


def test_runtime_bounds_playback_overflow_and_drains_it_before_releasing_lease(tmp_path, monkeypatch):
    from bobbi_platform.instance_lock import InstanceLock
    entered, release, drain = [Event() for _ in range(6)], [Event(), Event()], Event()
    def dispatch(action, body):
        owner = action == 'standard_playback'
        entered[int(body['request_id'][0])].set()
        assert release[owner].wait(7)
        return True
    path = tmp_path / 'runtime.json'
    monkeypatch.setattr(runtime, 'profile', lambda **kw: path)
    server = runtime.Runtime(dispatch, path)
    server.report = lambda code: drain.set() if code == 'RUNTIME_CLOSE_REQUEST_DRAIN_BEGIN' else None
    server.start()
    claimant = InstanceLock(str(path) + '.lock')
    def invoke(i):
        return runtime.call('status' if i < 4 else 'standard_playback',
                            dict(operation='current', request_id=str(i) * 32), timeout=8)
    with ThreadPoolExecutor(7) as pool:
        closing = None
        try:
            jobs = [pool.submit(invoke, i) for i in range(6)]
            assert all(event.wait(2) for event in entered)
            with pytest.raises(OSError, match='temporarily unavailable'):
                invoke(6)
            closing = pool.submit(server.close)
            assert drain.wait(2)
            release[0].set()
            assert all(job.result(2) for job in jobs[:4])
            assert not closing.done() and path.exists()
            with pytest.raises(OSError):
                claimant.acquire()
            release[1].set()
            assert all(job.result(2) for job in jobs[4:])
            closing.result(2)
            assert not path.exists()
            claimant.acquire()
        finally:
            for event in release:
                event.set()
            claimant.close()
            if closing is None:
                server.close()
