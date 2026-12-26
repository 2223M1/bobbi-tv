"""Exercise file durability, worker shutdown and Kodi's actual installer boundaries."""
import hashlib
from io import BytesIO
import os
import stat
import sys
from threading import Event, Lock, enumerate as threads, get_ident
from types import SimpleNamespace
import zipfile

import pytest

from bobbi_platform import ce_install_ui as ui, updates
from test_ce_general_installer import environment, package, signing


def test_stage_fsyncs_each_original_descriptor_and_only_then_its_directories(tmp_path, monkeypatch):
    raw = BytesIO()
    ident = 'plugin.video.bobbi'
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr(ident + '/addon.xml', f'<addon id="{ident}" version="1.0.0"/>')
        for n in range(77):
            z.writestr(f'{ident}/path/{n}.py', f'INDEX = {n}\n')
    data = raw.getvalue()
    item = dict(id=ident, version='1.0.0', size=len(data), sha256=hashlib.sha256(data).hexdigest())
    stage = tmp_path / 'stage'
    owner = get_ident()
    lock, ready = Lock(), Event()
    touched, in_use, workers, counts = [], set(), set(), []
    original = os.fsync

    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            assert len(touched) == 78 and not in_use and get_ident() == owner
            return original(fd)
        with lock:
            workers.add(get_ident())
            in_use.add(fd)
            if len(in_use) == 2:
                ready.set()
            assert len(in_use) <= 8
        assert ready.wait(5), 'one slow device flush must not block all staging'
        original(fd)
        with lock:
            touched.append((info.st_dev, info.st_ino))
            in_use.remove(fd)

    def progress(value):
        assert get_ident() == owner and len(touched) == sum(counts) + value
        counts.append(value)

    engine = SimpleNamespace(profile='coreelec', stage_progress=progress, _addon=lambda p: (ident, '1.0.0'))
    monkeypatch.setattr(os, 'fsync', sync)
    updates.UpdateEngine._extract(engine, data, item, stage)
    assert len(touched) == len(set(touched)) == sum(counts) == 78
    assert 2 <= len(workers) <= 8 and owner not in workers
    assert max(counts) <= 24
    assert all((stage / ident / 'path' / f'{n}.py').read_text() == f'INDEX = {n}\n' for n in range(77))
    assert not [t for t in threads() if t.name.startswith('bobbi-stage')]


def test_failed_worker_cannot_publish_or_survive_stage_cleanup(environment, signing, monkeypatch):
    env = environment
    env.installer.apply(package(env.root / 'one.zip', signing))
    before = env.installer._read()
    previous = env.addons / 'script.module.bobbi.platform' / 'addon.xml'
    manifest = previous.read_bytes()
    calls = env.calls[:]
    original = updates._write_member
    owner = get_ident()

    def fail(archive, row, target):
        if row.filename.endswith('/ce_install_ui.py'):
            assert get_ident() != owner
            raise OSError('fixture failed to flush')
        original(archive, row, target)

    monkeypatch.setattr(updates, '_write_member', fail)
    with pytest.raises(OSError, match='fixture failed to flush'):
        env.installer.apply(package(env.root / 'two.zip', signing, 2, '2.0.0'))
    assert not [t for t in threads() if t.name.startswith('bobbi-stage')]
    assert env.installer._read() == before and previous.read_bytes() == manifest
    assert env.calls == calls


def test_dialog_progress_lifetime_follows_kodi_skin_and_unattended_is_silent(environment, signing, monkeypatch):
    env = environment
    events, active = [], set()
    owner = get_ident()

    class Status:
        def create(self, title, message):
            assert not active and get_ident() == owner and title and message
            active.add(self)
            events.append('create')

        def update(self, percent, title, message):
            assert self in active and get_ident() == owner and title and message
            events.append(percent)

        def close(self):
            assert self in active and get_ident() == owner
            active.remove(self)
            events.append('close')

    def switch():
        assert not active
        events.append('switch')

    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(DialogProgressBG=Status))
    env.host.prepare_install_skin = switch
    selected = package(env.root / 'one.zip', signing)
    _, pending = ui._install_selected(env.installer, env.host, selected, 'offline')
    assert not pending and not active
    levels = [v for v in events if type(v) is int]
    assert levels == sorted(levels) and levels[0] == 1 and levels[-1] == 98
    i = events.index('switch')
    assert events[i-1:i+2] == ['close', 'switch', 'create']
    assert events[-1] == 'close'
    events.clear()
    ui._install_selected(env.installer, env.host, package(env.root / 'two.zip', signing, 2, '2.0.0'), 'auto', 2)
    assert events == ['switch']


def test_progress_exception_does_not_cancel_a_valid_install(environment, signing):
    def gone(*args):
        raise RuntimeError('fixture window was closed')

    env = environment
    env.installer.apply(package(env.root / 'one.zip', signing), progress=gone)
    assert env.installer._read()['phase'] == 'complete'



def test_recovery_fast_path_still_enforces_the_directory_limit(tmp_path, signing):
    from bobbi_platform.ce_recovery import RecoveryStore

    store = RecoveryStore(tmp_path, signing[1])
    store.root.mkdir()
    for index in range(129):
        (store.root / str(index)).touch()
    with pytest.raises(updates.UpdateError, match='RECOVERY_STORE_LIMIT'):
        list(store._archive_names())
    assert len(list(store.root.iterdir())) == 129
