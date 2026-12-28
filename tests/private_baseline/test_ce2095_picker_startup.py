"""Local catalog IO must not block picker construction or outlive its owner."""
from threading import Event, current_thread
from time import monotonic

import pytest

from test_ce2089_shared_search import shared


def build(shared, scoped='', jackgram=False, budget=30):
    return shared.search._create_source_search({}, 'Fixture', {'tmdb_id': 123},
        'tv', 'tv', {'season': 1, 'episode': 1}, False, scoped, 'default',
        'localized_first', 2020, jackgram, {}, [], budget=budget)


def join(pump):
    pump.thread.join(3)
    assert not pump.thread.is_alive()


def local_source():
    from lib.domain.torrent import TorrentStream
    return TorrentStream(title='Fixture S01E01 1080p', type='Direct',
        guid='mdsub:fixture', url='https://pan.mdsub.top/api/raw?path=fixture',
        catalogIdentity={'tmdb_id': '123', 'mode': 'tv', 'season': 1, 'episode': 1})


def test_construction_registers_local_providers_without_loading_them(shared, monkeypatch):
    from lib.clients import mdsub_provider, bobbi_library
    calls = []
    monkeypatch.setattr(mdsub_provider, 'find_sources', lambda *a, **kw: calls.append('mdsub') or [])
    monkeypatch.setattr(bobbi_library, 'load_index', lambda **kw: calls.append('cloud') or {})
    session, pump = build(shared)
    try:
        assert calls == []
        assert {k: v['state'] for k, v in session.status()['providers'].items()} == {
            '漫迪 MDsub': 'PENDING', '115-local-index': 'PENDING'}
    finally:
        pump.cancel()


def test_picker_construction_does_not_load_http_before_a_slot_is_needed(shared, monkeypatch):
    import builtins
    calls = []
    original = builtins.__import__

    def observe(name, *args, **kwargs):
        if name == 'lib.clients.portable_http':
            calls.append(current_thread().name)
        return original(name, *args, **kwargs)

    def submit(manager, *args, slot_factory, **kwargs):
        lease = slot_factory('fixture')
        if lease:
            lease.release()
            calls.append('released')

    monkeypatch.setattr(builtins, '__import__', observe)
    monkeypatch.setattr(shared.search, '_submit_search_tasks_managed', submit)
    _, pump = build(shared)
    try:
        assert not calls
        pump.start()
        join(pump)
        assert len(calls) == 2 and calls[0] != current_thread().name and calls[1] == 'released'
    finally:
        pump.cancel()


@pytest.mark.parametrize('state', ['ready', 'waiting', 'back'])
def test_short_initial_wait_ends_on_first_card_or_after_one_second(monkeypatch, state):
    from types import SimpleNamespace
    from lib.gui import source_select as ui
    waits, refreshes = [], []
    clock = [0]
    win = ui.SourceSelect.__new__(ui.SourceSelect)
    win.source_pump, win.sources, win._selection_locked = SimpleNamespace(), [], False
    win.show = lambda: win._source_ready.set()
    win._maybe_auto_select = lambda: None

    def refresh():
        refreshes.append(True)
        if state == 'ready':
            win.sources.append(local_source())
        else:
            clock[0] = 1.01

    def wait(interval):
        waits.append(interval)
        if state == 'back' or len(waits) == 2:
            win.close()
        return False

    win._refresh_progressive_sources = refresh
    monkeypatch.setattr(ui, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(ui.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=wait))
    win._run_progressive_window()
    assert waits == ([.04] if state == 'back' else [.04, .12])
    assert len(refreshes) == (0 if state == 'back' else 1)


def test_local_load_runs_off_caller_and_late_result_after_close_is_rejected(shared, monkeypatch):
    from lib.clients import mdsub_provider, bobbi_library
    started, release = Event(), Event()
    worker_names, cloud_calls = [], []
    def load(*args, **kwargs):
        worker_names.append(current_thread().name)
        started.set()
        assert release.wait(3)
        return [local_source()]
    # Build first so this test cannot hang on the old synchronous constructor.
    session, pump = build(shared)
    monkeypatch.setattr(mdsub_provider, 'find_sources', load)
    monkeypatch.setattr(bobbi_library, 'load_index', lambda **kw: cloud_calls.append(True) or {})
    pump.start()
    try:
        assert started.wait(1)
        assert len(worker_names) == 1 and worker_names[0].startswith('BobbiSource_')
        pump.cancel()
    finally:
        release.set()
        join(pump)
        pump.cancel()
    assert session.snapshot()['entries'] == []
    assert session.status()['providers']['漫迪 MDsub']['state'] == 'CANCELLED'


def test_replaced_picker_does_not_refresh_or_select_after_native_wait(monkeypatch):
    from types import SimpleNamespace
    from lib.gui import source_select as ui
    win = ui.SourceSelect.__new__(ui.SourceSelect)
    active = [True]
    win.source_pump = SimpleNamespace(window_current=lambda: active[0])
    win.sources, win._selection_locked = [], False
    win.show = lambda: win._source_ready.set()
    win._refresh_progressive_sources = lambda: pytest.fail('refreshed replaced window')
    win._maybe_auto_select = lambda: pytest.fail('autoplay from replaced window')

    def wait(_):
        active[0] = False
        return False

    monkeypatch.setattr(ui.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=wait))
    win._run_progressive_window()
    assert win._source_closed.is_set()


def test_local_identity_rows_do_not_use_remote_filtering_or_cache(shared, monkeypatch):
    from lib.clients import mdsub_provider
    source = local_source()
    session, pump = build(shared)
    monkeypatch.setattr(mdsub_provider, 'find_sources', lambda *a, **kw: [source])
    pump.start()
    try:
        join(pump)
        rows = dict(session.snapshot()['entries'])
        assert rows[session.key(source)].catalogIdentity == source.catalogIdentity
        assert rows[session.key(source)].url == source.url
        assert session.status()['providers']['漫迪 MDsub']['state'] == 'COMPLETE'
        assert not any(not value for value in shared.processed)
    finally:
        pump.cancel()


def test_deadline_during_local_load_does_not_publish_late_card(shared, monkeypatch):
    from lib.clients import mdsub_provider, bobbi_library
    session, pump = build(shared)
    clouds = []
    def load(*args, **kwargs):
        pump.deadline = monotonic() - 1
        return [local_source()]
    monkeypatch.setattr(mdsub_provider, 'find_sources', load)
    monkeypatch.setattr(bobbi_library, 'load_index', lambda **kw: clouds.append(True) or {})
    pump.start()
    try:
        join(pump)
        assert session.snapshot()['entries'] == []
        assert all(session.status()['providers'][key]['state'] == 'TIMEOUT'
                   for key in ('漫迪 MDsub', '115-local-index'))
    finally:
        pump.cancel()


@pytest.mark.parametrize('scoped,jackgram', [('plugin://fixture', False), ('', True)])
def test_restricted_search_does_not_register_or_read_local_catalogs(shared, monkeypatch, scoped, jackgram):
    from lib.clients import mdsub_provider, bobbi_library
    def forbidden(*args, **kwargs):
        pytest.fail('Restricted search must not read local catalogues')
    monkeypatch.setattr(mdsub_provider, 'find_sources', forbidden)
    monkeypatch.setattr(bobbi_library, 'load_index', forbidden)
    session, pump = build(shared, scoped, jackgram)
    try:
        assert '漫迪 MDsub' not in session.status()['providers']
        assert '115-local-index' not in session.status()['providers']
    finally:
        pump.cancel()


def test_retry_failed_network_provider_does_not_rescan_successful_local_catalogues(shared, monkeypatch):
    from lib.clients import mdsub_provider
    calls = []
    monkeypatch.setattr(mdsub_provider, 'find_sources', lambda *a, **kw: calls.append(True) or [local_source()])
    session, pump = build(shared)
    pump.start()
    try:
        join(pump)
        shared.failed[0] = False
        assert pump.retry_failed()
        join(pump)
        assert calls == [True]
        assert session.status()['providers']['漫迪 MDsub']['state'] == 'COMPLETE'
        assert shared.calls == ['Q1', 'Q2', 'Q2']
    finally:
        pump.cancel()


def test_slow_local_catalogue_does_not_delay_remote_setup_or_first_remote_rows(shared, monkeypatch):
    from lib.clients import mdsub_provider
    from lib.clients.tmdb.utils import utils as tmdb
    started, release, remote_setup = Event(), Event(), Event()
    def load(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return [local_source()]
    monkeypatch.setattr(mdsub_provider, 'find_sources', load)
    monkeypatch.setattr(tmdb, 'get_tmdb_media_details', lambda *args: remote_setup.set() or {})
    session, pump = build(shared)
    pump.start()
    try:
        assert started.wait(1)
        assert remote_setup.wait(1), 'Remote identity setup waited for a local read'
        until = monotonic() + 1
        while not shared.calls and monotonic() < until:
            release.wait(.005)
        assert shared.calls, 'A held local catalogue prevented remote search'
        assert not release.is_set()
        pump.cancel()
    finally:
        release.set()
        join(pump)
        pump.cancel()
    assert all(row.guid != 'mdsub:fixture' for _, row in session.snapshot()['entries'])


def test_failed_remote_configuration_still_waits_for_admitted_local_rows(shared, monkeypatch):
    from lib.clients import mdsub_provider
    started, release = Event(), Event()
    def load(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return [local_source()]
    def unavailable(*args, **kwargs):
        raise OSError('fixture')
    monkeypatch.setattr(mdsub_provider, 'find_sources', load)
    monkeypatch.setattr(shared.search, 'HybridCache', unavailable)
    session, pump = build(shared)
    pump.start()
    try:
        assert started.wait(1)
        until = monotonic()+1
        while 'coordinator' not in session.status()['providers'] and monotonic()<until:
            release.wait(.005)
        assert session.status()['providers']['coordinator']['state'] == 'FAILED'
        assert pump.thread.is_alive() and shared.calls == []
        release.set()
        join(pump)
        assert any(row.guid == 'mdsub:fixture' for _, row in session.snapshot()['entries'])
    finally:
        release.set()
        join(pump)
        pump.cancel()


def test_failed_local_catalogue_retries_without_repeating_successful_remote_queries(shared, monkeypatch):
    from lib.clients import mdsub_provider
    attempts=[]
    def load(*args, **kwargs):
        attempts.append(True)
        if len(attempts)==1:
            raise OSError('fixture-local-read')
        return [local_source()]
    shared.failed[0]=False
    monkeypatch.setattr(mdsub_provider, 'find_sources', load)
    session, pump=build(shared)
    pump.start()
    try:
        join(pump)
        assert session.status()['providers']['漫迪 MDsub']['state']=='FAILED'
        remote=list(shared.calls)
        assert pump.retry_failed()
        join(pump)
        assert len(attempts)==2
        assert shared.calls==remote
        assert session.status()['providers']['漫迪 MDsub']['state']=='COMPLETE'
        assert any(row.guid=='mdsub:fixture' for _,row in session.snapshot()['entries'])
    finally:
        pump.cancel()
