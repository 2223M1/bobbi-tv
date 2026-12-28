"""No CLI-Python Android/Windows fallback, not on-device certification."""
from io import BytesIO
from pathlib import Path
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.core/lib'))
from bobbi_core import subtitle_io as io, subtitle_io_worker as worker


@pytest.fixture(autouse=True)
def no_cli(monkeypatch):
    def absent():
        raise io.SubtitleIOStopped('SUBTITLE_IO_PYTHON_UNAVAILABLE')
    monkeypatch.setattr(io, '_interpreter', absent)
    monkeypatch.setattr(io, '_EMBEDDED', None)


def read():
    return io.read_http('https://api.assrt.net/v1/sub/search', time.monotonic() + .5,
                        lambda: False, 1024)


def test_embedded_returns_only_bounded_worker_result(monkeypatch):
    seen = []
    def fetch(command):
        seen.append(command)
        return b'fixture'
    monkeypatch.setattr(worker, 'fetch', fetch)
    assert read() == b'fixture'
    assert callable(seen[0]['_cancelled'])
    assert seen[0]['_deadline'] > time.monotonic() - 1


def test_single_stuck_dns_worker_does_not_accumulate_or_publish_late(monkeypatch):
    release, entered = Event(), Event()
    def fetch(command):
        entered.set()
        release.wait(2)
        return b'late'
    monkeypatch.setattr(worker, 'fetch', fetch)
    try:
        with pytest.raises(io.SubtitleIOStopped, match='DEADLINE'):
            io.read_http('https://api.assrt.net/v1/sub/search', time.monotonic() + .04,
                         lambda: False, 1024)
        assert entered.is_set()
        with pytest.raises(io.SubtitleIOStopped, match='BUSY'):
            read()
    finally:
        release.set()
        io._EMBEDDED.join(2)
    monkeypatch.setattr(worker, 'fetch', lambda _: b'new')
    assert read() == b'new'


def test_embedded_error_cannot_export_url_or_credentials(monkeypatch):
    def fail(_):
        raise ValueError('ASSRT_HTTP_401 https://secret.example/?token=fixture')
    monkeypatch.setattr(worker, 'fetch', fail)
    with pytest.raises(io.SubtitleIOStopped, match='^SUBTITLE_IO_FAILED$'):
        read()


def test_embedded_opensubtitles_read_is_cooperatively_cancelled():
    stopped = Event()
    class Response:
        def read1(self, _):
            stopped.set()
            return b'first'
        def read(self, _):
            pytest.fail('Embedded mode must not use an unlimited drip read')
    with pytest.raises(ValueError, match='DEADLINE'):
        worker.read_body(Response(), {'_deadline': time.monotonic()+1,
                                     '_cancelled': stopped.is_set}, 1024)


def test_embedded_limit_during_read():
    class Response:
        def read1(self, amount):
            return b'x' * amount
    with pytest.raises(ValueError, match='SIZE'):
        worker.read_body(Response(), {'_deadline': time.monotonic()+1}, 3)


@pytest.mark.parametrize('embedded', [True, False])
@pytest.mark.parametrize('mode, method, remaining, expected', [
    ('torrent', 'GET', 6.5, 6.5),
    ('torrent', 'GET', 1.5, 1.5),
    ('torrent', 'GET', 0, None),
    ('torrent', 'POST', 6.5, 3),
    ('share_cdn', 'GET', 6.5, 3),
])
def test_only_torrent_get_waits_for_first_piece_within_original_budget(
        monkeypatch, embedded, mode, method, remaining, expected):
    now, calls = [10.0], []
    class Response(BytesIO):
        code, headers = 200, {}
    def open_request(request, timeout):
        calls.append((request.get_method(), timeout))
        if timeout < 4:
            raise TimeoutError()
        now[0] += 4
        return Response(b'first piece')
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(worker, 'build_opener', lambda *_: SimpleNamespace(open=open_request))
    expires = now[0] + remaining
    budget = dict(_deadline=expires) if embedded else dict(lifetime=dict(expires=expires))
    url = 'https://fixture.115cdn.com/file' if mode == 'share_cdn' else 'http://127.0.0.1/file'
    command = dict(url=url, mode=mode, method=method, headers={}, limit=128, **budget)
    if expected is None:
        with pytest.raises(ValueError, match='SUBTITLE_IO_DEADLINE'):
            worker.fetch(command)
        assert not calls
        return
    if expected > 4:
        assert worker.fetch(command) == b'first piece'
    else:
        with pytest.raises(TimeoutError):
            worker.fetch(command)
    assert calls == [(method, expected)]


@pytest.mark.parametrize('cancel', [True, False])
def test_embedded_torrent_rechecks_cancel_and_deadline_before_reading(monkeypatch, cancel):
    now, stopped = [10.0], Event()
    class Response(BytesIO):
        code, headers = 200, {}
        def read1(self, amount):
            pytest.fail('stale response must not be read')
    def open_request(request, timeout):
        if cancel:
            stopped.set()
        else:
            now[0] += timeout
        return Response(b'late')
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(worker, 'build_opener', lambda *_: SimpleNamespace(open=open_request))
    with pytest.raises(ValueError, match='SUBTITLE_IO_DEADLINE'):
        worker.fetch(dict(url='http://127.0.0.1/file', mode='torrent', method='GET',
                          headers={}, limit=128, _deadline=16.5, _cancelled=stopped.is_set))
