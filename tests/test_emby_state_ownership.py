"""Exercise Emby state transitions using a synthetic loopback server and a real Registry."""
import importlib.util
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from bobbi_platform import emby_dynamic, emby_version_resume as resume
from bobbi_platform.emby_session import EmbyInvalidationHub, TICKS_PER_SECOND
from bobbi_platform.libraries import Registry
from test_emby_playback_closed_loop import emby_env
from test_emby_version_resume import _event, _route, local_reporter
from test_library_plugin import plugin


@pytest.mark.parametrize('section', ['resume', 'recent'])
def test_home_does_not_contact_a_removed_source(plugin, emby_env, monkeypatch, section):
    env = emby_env
    from bobbi_platform import server_emby
    original = server_emby.Client.page_rows
    removed = []

    def read(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if not removed:
            first_user = env.srv.calls[-1][2]
            victim = env.src_a if first_user == env.src_b.password else env.src_b
            reg = Registry(plugin.path)
            try:
                reg.remove(victim.id)
            finally:
                reg.close()
            removed.append((len(env.srv.calls), victim))
        return result

    monkeypatch.setattr(server_emby.Client, 'page_rows', read)
    emby_dynamic.execute_home_rail(19, {'section': section})
    index, victim = removed[0]
    assert [path for _, path, token, _ in env.srv.calls[index:] if token == victim.password] == []


def test_home_rechecks_credentials_after_slow_identity(plugin, emby_env, monkeypatch):
    env = emby_env
    from bobbi_platform import server_emby
    original = server_emby.Client._identity
    removed = []

    def verify(self, **kwargs):
        result = original(self, **kwargs)
        if env.srv.calls[-1][2] == env.src_a.password:
            store = Registry(plugin.path)
            try:
                store.remove(env.src_a.id)
            finally:
                store.close()
            removed.append(len(env.srv.calls))
        return result

    monkeypatch.setattr(server_emby.Client, '_identity', verify)
    emby_dynamic.execute_home_rail(19, {'section': 'resume'})
    assert len(removed) == 1
    assert not [path for _, path, token, _ in env.srv.calls[removed[0]:] if token == env.src_a.password]


@pytest.mark.parametrize('lock_sql', ['BEGIN EXCLUSIVE', 'BEGIN IMMEDIATE'])
@pytest.mark.parametrize('journal', ['delete', 'wal'])
def test_terminal_storage_lock_recovers_the_local_cut(plugin, emby_env, local_reporter, lock_sql, journal):
    env = emby_env
    now = [100.]
    local_reporter.clock = lambda: now[0]
    env.srv.media_etags['v4k'] = '"known"'
    _, rid, data = _route(plugin, env, 0)
    _event(local_reporter, rid, data, 'AV_START', 10)
    lock = sqlite3.connect(plugin.path)
    try:
        assert lock.execute("PRAGMA journal_mode=" + journal).fetchone() == (journal,)
        lock.execute(lock_sql)
        assert local_reporter.on_playback_event(dict(event='TERMINAL', request_id=rid,
            data=data, position=173, duration=3600, observed_clock=True, reason='STOP'))
        local_reporter.drain_once(flush_pending=False)
        assert (rid in local_reporter._pending_stops) == (journal == 'delete' and lock_sql == 'BEGIN EXCLUSIVE')
    finally:
        lock.rollback()
        lock.close()
    now[0] += 1
    local_reporter.drain_once()
    assert len([path for _, path, _, _ in env.srv.calls if path == '/Sessions/Playing/Stopped']) == 1
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 173 * TICKS_PER_SECOND
    assert resume.load(env.tmp_path, data['_owned_source']) == 173


def test_same_request_cannot_be_redirected_to_other_emby_user(plugin, emby_env, local_reporter):
    env = emby_env
    _, rid, data_a = _route(plugin, env, user='a')
    _, _, data_b = _route(plugin, env, user='b')
    _event(local_reporter, rid, data_a, 'AV_START', 20)
    before = env.srv.items[('ub', '1001')]['UserData'].copy()
    local_reporter.on_playback_event(dict(event='TERMINAL', request_id=rid, data=data_b,
        position=733, duration=3600, observed_clock=True, reason='STOP'))
    local_reporter.drain_once()
    assert env.srv.items[('ub', '1001')]['UserData'] == before
    _event(local_reporter, rid, data_a, 'TERMINAL', 171)
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 171 * TICKS_PER_SECOND


@pytest.mark.parametrize('new_cut', [0, 1])
def test_delayed_local_stop_only_retries_if_it_still_owns_its_cut(plugin, emby_env, local_reporter, new_cut):
    env = emby_env
    now = [100.]
    local_reporter.clock = lambda: now[0]
    env.srv.media_etags.update(v4k='"old"', v1080='"new"')
    _, old_rid, old = _route(plugin, env, 0)
    _event(local_reporter, old_rid, old, 'AV_START', 10)
    lock = sqlite3.connect(plugin.path)
    try:
        lock.execute('BEGIN IMMEDIATE')
        _event(local_reporter, old_rid, old, 'TERMINAL', 173)
    finally:
        lock.rollback()
        lock.close()
    _, new_rid, new = _route(plugin, env, new_cut)
    _event(local_reporter, new_rid, new, 'AV_START', 15)
    _event(local_reporter, new_rid, new, 'TERMINAL', 55)
    now[0] += 1
    local_reporter.drain_once()
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 55 * TICKS_PER_SECOND
    assert resume.load(env.tmp_path, new['_owned_source']) == 55
    assert resume.load(env.tmp_path, old['_owned_source']) == (173 if new_cut else 55)


def test_browsing_starts_no_playback_worker_and_first_play_subscribes_once(plugin, emby_env):
    env = emby_env
    host = env.host
    before = list(host.playback_observers)
    assert host.emby_sessions is None
    host.dispatch('emby_invalidation_status', dict(source_id=env.src_a.id, generation=env.rev_a))
    hub = host.emby_invalidation
    assert hub is not None and host.emby_sessions is None
    assert host.playback_observers == before
    _route(plugin, env, 0)
    reporter = host.emby_sessions
    assert reporter is not None and reporter.invalidation is hub
    _route(plugin, env, 1)
    assert host.emby_sessions is reporter
    assert host.playback_observers == before + [reporter.on_playback_event]


def _widget(monkeypatch, host):
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(getCondVisibility=lambda _: True,
        getInfoLabel=lambda _: ''))
    spec = importlib.util.spec_from_file_location('emby_widget_refresh',
        Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi/lib/services/widget_refresh.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    clock = [20.]
    monkeypatch.setattr(mod, 'monotonic', lambda: clock[0])
    svc = mod.WidgetRefreshService(host=host, seed_initial=True)
    return svc, clock


def test_registry_removal_retires_old_ws_and_refreshes_empty_rails(plugin, emby_env, monkeypatch):
    env = emby_env
    env.srv.ws_enabled = True
    svc, clock = _widget(monkeypatch, env.host)
    svc.refresh_emby_realtime()
    hub = env.host.emby_invalidation
    assert hub is not None and env.host.emby_sessions is None
    try:
        deadline = time.monotonic() + 3.
        while time.monotonic() < deadline and not all(hub.snapshot(sid, gen)['ws_connected']
                for sid, gen in [(env.src_a.id, env.rev_a), (env.src_b.id, env.rev_b)]):
            time.sleep(.01)
        with hub._lock:
            workers = list(hub._ws_workers.values())
        assert len(workers) == 2
        svc.refresh_emby_realtime()
        while not svc.mailbox.empty():
            svc.mailbox.get_nowait()
        store = Registry(plugin.path)
        try:
            store.remove(env.src_a.id)
            store.remove(env.src_b.id)
        finally:
            store.close()
        clock[0] += 6
        svc.refresh_emby_realtime()
        for _, thread, _ in workers:
            thread.join(1.)
        assert not [thread.name for _, thread, _ in workers if thread.is_alive()]
        assert {'emby_resume', 'emby_recent'} <= svc.mailbox.get_nowait().keys()
    finally:
        hub.close()
