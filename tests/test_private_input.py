import os
import re
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import private_input


@pytest.fixture
def kodi_log(tmp_path, monkeypatch):
    directory = tmp_path / '日志'
    directory.mkdir()
    path = directory / 'kodi.log'
    old = b'2026-12-03 03:09:50.000 T:92      debug <general>: prior activity\n'
    path.write_bytes(old)
    env = SimpleNamespace(path=path, emitted=[], translated=[], on_log=lambda *_: None)

    def translate(special):
        env.translated.append(special)
        return str(env.path)

    def log(message, level):
        env.emitted.append((message, level))
        env.on_log(message, level)

    def append(data):
        with path.open('ab') as handle:
            handle.write(data)

    def write_record(message, level, ending=b'\n'):
        append(f'2026-12-03 03:09:56.998 T:92   {level:>7} <general>: {message}'.encode() + ending)

    env.append, env.write_record = append, write_record
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(log=log, LOGDEBUG=0, LOGINFO=1))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=translate))
    return env


@pytest.mark.parametrize('debug_active', [False, True])
def test_reads_real_log_markers_beyond_start_offset(kodi_log, capsys, debug_active):
    def write(message, level):
        if level or debug_active:
            kodi_log.write_record(message, 'info' if level else 'debug', ending=b'\r\n')

    kodi_log.on_log = write
    assert private_input.keyboard_input_allowed() is not debug_active
    assert kodi_log.translated == ['special://logpath/kodi.log'] * (1 if debug_active else 2)
    assert [level for _, level in kodi_log.emitted] == [0, 1]
    assert all(re.fullmatch(r'BobbiInputCheck-[0-9a-f]{32}-(debug|info)', msg)
               for msg, _ in kodi_log.emitted)
    assert capsys.readouterr() == ('', '')


def test_rechecks_next_attempt_without_cached_permission(kodi_log):
    kodi_log.on_log = lambda message, level: level and kodi_log.write_record(message, 'info')
    assert private_input.keyboard_input_allowed()
    kodi_log.on_log = lambda message, level: kodi_log.write_record(message, 'info' if level else 'debug')
    assert not private_input.keyboard_input_allowed()
    assert kodi_log.emitted[0][0] != kodi_log.emitted[2][0]


@pytest.mark.parametrize('malformed', [False, True])
def test_missing_or_unframed_barrier_expires_closed(kodi_log, monkeypatch, malformed):
    time = [25.0]
    monkeypatch.setattr(private_input, 'monotonic', lambda: time[0])

    def advance(seconds):
        time[0] += seconds

    monkeypatch.setattr(private_input, 'sleep', advance)
    if malformed:
        kodi_log.on_log = lambda message, level: kodi_log.append((message + '\n').encode()) if level else None
    assert not private_input.keyboard_input_allowed()
    assert 0 < time[0] - 25 <= 0.5


def test_waits_for_complete_delayed_barrier(kodi_log, monkeypatch):
    partial = []

    def write(message, level):
        if level:
            kodi_log.write_record(message, 'info', ending=b'')
            partial.append(message)

    def finish(_):
        assert len(partial) == 1
        partial.pop()
        kodi_log.append(b'\n')

    kodi_log.on_log = write
    monkeypatch.setattr(private_input, 'sleep', finish)
    assert private_input.keyboard_input_allowed()
    assert not partial


@pytest.mark.parametrize('change', ('truncated', 'path_changed', 'unreadable', 'flood'))
def test_untrusted_log_fails_closed(kodi_log, tmp_path, monkeypatch, change):
    def write(message, level):
        if not level:
            return
        if change == 'truncated':
            kodi_log.path.write_bytes(b'')
        elif change == 'path_changed':
            kodi_log.write_record(message, 'info')
            kodi_log.path = tmp_path / 'kodi.log'
        elif change == 'unreadable':
            def fail(*_):
                raise PermissionError('opaque/read/error')
            monkeypatch.setattr(private_input.os, 'read', fail)
            kodi_log.write_record(message, 'info')
        else:
            kodi_log.append(b'x' * (64 * 1024 + 1) + b'\n')
            kodi_log.write_record(message, 'info')

    kodi_log.on_log = write
    assert not private_input.keyboard_input_allowed()


def test_disallows_renamed_log_even_if_old_descriptor_receives_barrier(kodi_log):
    def write(message, level):
        if level:
            kodi_log.write_record(message, 'info')
            try:
                kodi_log.path.rename(kodi_log.path.with_name('kodi.old.log'))
            except PermissionError:
                # Some filesystems cannot rename an open Windows file.
                pytest.skip('rename while open was denied')
            kodi_log.path.write_bytes(b'new log\n')

    kodi_log.on_log = write
    assert not private_input.keyboard_input_allowed()


@pytest.mark.parametrize('path', ('special://logpath/kodi.log', 'smb://server/kodi.log', '//server/kodi.log',
                                'relative/path/kodi.log', 'kodi.log', '/path/other.log', '/bad\x00/kodi.log'))
def test_refuses_nonlocal_or_wrong_path_before_emitting_markers(kodi_log, path):
    kodi_log.path = path
    assert not private_input.keyboard_input_allowed()
    assert not kodi_log.emitted


def test_disallows_symlink(kodi_log):
    path = kodi_log.path
    target = path.with_name('real.log')
    path.rename(target)
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip('symlink creation unavailable')
    assert not private_input.keyboard_input_allowed()
    assert not kodi_log.emitted


def test_disallows_fifo_without_opening(kodi_log):
    if not hasattr(os, 'mkfifo'):
        pytest.skip('filesystem does not provide named pipes')
    kodi_log.path.unlink()
    os.mkfifo(kodi_log.path)
    assert not private_input.keyboard_input_allowed()
    assert not kodi_log.emitted
