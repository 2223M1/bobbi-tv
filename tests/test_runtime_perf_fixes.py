"""Regression suite for runtime performance, idle CPU, streaming, and disk-leak fixes."""
from copy import deepcopy
from datetime import timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import importlib.util
import json
from pathlib import Path
import socket
import sqlite3
import sys
from threading import BoundedSemaphore, Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from test_ce_general_installer import environment, signing
from test_preparation_composition import setup
from test_preparation_owner_binding import account_font_actor, prepared_fonts

ROOT = Path(__file__).resolve().parents[1]
for path in (
    ROOT / 'addons' / 'plugin.video.bobbi',
    ROOT / 'addons' / 'script.module.bobbi.core' / 'lib',
    ROOT / 'addons' / 'script.module.bobbi.platform' / 'lib',
    ROOT / 'addons' / 'script.module.bobbi.catalog' / 'lib',
):
    text = str(path)
    if text not in sys.path:
        sys.path.insert(0, text)


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_resolver_failure_and_idle_ipc_poll_interval(monkeypatch):
    from lib.services import playback_control
    now = [100.0]
    monkeypatch.setattr(playback_control.time, 'monotonic', lambda: now[0])
    control = playback_control.PlaybackControlServer.__new__(playback_control.PlaybackControlServer)
    owner = SimpleNamespace(desired=dict(request_id='a' * 32, cancelled=False,
                                         resolver_failure={'request_id': 'a' * 32, 'category': 'buffer_timeout'}),
                            observed=None, terminal=None)
    control.authority = SimpleNamespace(owner=owner)
    control.selector = None
    control.refresh_pending = False
    control.clients = {}
    control.host = SimpleNamespace(calls=SimpleNamespace(empty=lambda: True))
    # Pre-AV resolver_failure and idle periodic IPC must stay at 0.25s (never lock at 100 Hz).
    assert control.poll_interval() == .25
    # Active pre-AV selection (without resolver_failure) stays at 0.01s.
    owner.desired = dict(request_id='b' * 32, cancelled=False)
    assert control.poll_interval() == .01


def test_owner_loop_drains_queued_pending_work_without_trailing_sleep(monkeypatch):
    from threading import Event

    waits, tick_waits = [], []

    class Monitor:
        def __init__(self):
            pass

        def abortRequested(self):
            return False

        def waitForAbort(self, seconds):
            waits.append(seconds)
            return True

    class FakeControl:
        def __init__(self, events=None, host=None):
            self.authority = SimpleNamespace(dispatch=lambda *a: None,
                                             configure_accounts=lambda *a: None,
                                             account_changed=lambda: None)
            self.native = SimpleNamespace(subtitle_fallback=SimpleNamespace())

        def poll_interval(self):
            return .25

        def tick(self):
            pass

        def close(self):
            pass

    class FakeHost:
        def __init__(self):
            self.stopping = Event()
            self.accounts = object()
            self.playback_accounts = self.accounts
            self.sidecar_candidate = lambda *a: None
            self.pending_count = 1
            self.host_ticks = 0

        def bind_owner(self, *args):
            pass

        def check_profile(self):
            return True

        def owner_work_pending(self):
            return self.pending_count > 0

        def tick(self):
            self.host_ticks += 1
            tick_waits.append(len(waits))
            if self.host_ticks == 1:
                # A second IPC call arrives while tick #1 is executing.
                self.pending_count = 1
            else:
                self.pending_count = 0
                self.stopping.set()

    if 'xbmc' in sys.modules:
        monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', Monitor)
    else:
        monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
            Monitor=Monitor, log=lambda *a, **k: None,
            LOGDEBUG=0, LOGINFO=1, LOGWARNING=2, LOGERROR=3,
        ))
        monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(
            Addon=lambda *a, **k: SimpleNamespace(
                getAddonInfo=lambda key='': '', getSetting=lambda key='': '',
                setSetting=lambda *a, **k: None, getLocalizedString=lambda key=0: '',
            ),
        ))
        monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
            translatePath=lambda path: path, exists=lambda path: False,
        ))
        monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
            Window=lambda *a, **k: SimpleNamespace(
                setProperty=lambda *a, **k: None, clearProperty=lambda *a, **k: None,
                getProperty=lambda *a, **k: '',
            ),
        ))
        monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings', SimpleNamespace(
            update_delay=lambda: 60,
        ))
        monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
            ADDON_VERSION='0.0.0', clear_cached_settings=lambda: None,
            clear_property=lambda *a, **k: None, dialog_ok=lambda *a, **k: None,
            get_kodi_version=lambda: 21, get_setting=lambda *a, **k: '',
            kodilog=lambda *a, **k: None, set_property_no_fallback=lambda *a, **k: None,
            set_setting=lambda *a, **k: None, translatePath=lambda path: path,
            translation=lambda key=0: '',
        ))
        monkeypatch.setitem(sys.modules, 'lib.services.osd_playback', SimpleNamespace(
            TAP_SCOPE='Bobbi.OSD.Tap',
            client=lambda: SimpleNamespace(window=SimpleNamespace(
                clearProperty=lambda *a: None, setProperty=lambda *a: None,
            )),
            resident_tap=lambda *a: None,
        ))
    monkeypatch.setitem(sys.modules, 'lib.services.playback_control',
                        SimpleNamespace(PlaybackControlServer=FakeControl))
    mod = _load('bg_service_drain_test', 'addons/plugin.video.bobbi/lib/services/background_service.py')
    actor = mod.NativePlaybackMonitor()
    monkeypatch.setattr(actor, '_start_auxiliary_services', lambda: None)

    host = FakeHost()
    actor.run_owner_loop(host=host)
    assert host.host_ticks == 2
    # Both tick #1 and tick #2 ran with zero trailing waitForAbort sleeps between them.
    assert tick_waits == [0, 0]


def test_server_accounts_poll_if_changed_skips_unchanged_sqlite(tmp_path, monkeypatch):
    from bobbi_platform.libraries import Registry
    from bobbi_platform.server_accounts import Accounts
    from test_server_scope_poll import server_source

    accounts = Accounts(tmp_path)
    for provider in ('emby', 'jellyfin', 'plex'):
        accounts.snapshot(provider)
    original = sqlite3.connect
    opens = []

    def tracked_connect(*args, **kwargs):
        opens.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', tracked_connect)
    assert accounts.poll(if_changed=True) is True
    assert len(opens) == 1
    for _ in range(5):
        assert accounts.poll(if_changed=True) is True
    assert len(opens) == 1  # No repeated SQLite opens while libraries.sqlite3 is unchanged.

    monkeypatch.setattr(sqlite3, 'connect', original)
    store = Registry(accounts.path)
    store.save(server_source())
    store.close()
    monkeypatch.setattr(sqlite3, 'connect', tracked_connect)
    assert accounts.poll(if_changed=True) is True
    assert len(opens) == 2
    assert accounts.observed['emby']['authenticated'] is True


def test_widget_refresh_waits_1s_chunks_and_full_interval_without_emby(monkeypatch):
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.bobbi.cinema',
        getCondVisibility=lambda _: False,
        getInfoLabel=lambda _: '',
    ))
    mod = _load('widget_refresh_perf_test', 'addons/plugin.video.bobbi/lib/services/widget_refresh.py')
    waits = []
    clock = [0.0]

    class Monitor:
        def abortRequested(self):
            return len(waits) >= 3

        def waitForAbort(self, seconds):
            waits.append(seconds)
            clock[0] += seconds
            return self.abortRequested()

    monkeypatch.setattr(mod, 'monotonic', lambda: clock[0])
    service = mod.WidgetRefreshService(monitor=Monitor(), interval=10)
    service._wait(Monitor(), seconds=2.5)
    assert waits == [1.0, 1.0, 0.5]


def test_discovery_queue_caps_retries_and_skips_idle_write_tx(tmp_path, monkeypatch):
    from bobbi_core import discovery_queue
    from bobbi_core.discovery_queue import DiscoveryQueue
    from bobbi_core.ledger import Ledger
    from bobbi_core.preparation import PreparationQueue
    rolling = _load('rolling_prep_helper', 'tests/preparation_regression/test_rolling_preparation.py')
    admission, source = rolling.admission, rolling.source

    monkeypatch.setattr(sqlite3, 'connect', sqlite3.dbapi2.connect)
    monkeypatch.setattr(discovery_queue, 'MAX_ATTEMPTS', 3)
    with Ledger(tmp_path / 'disc.db') as ledger:
        queue = PreparationQueue(ledger)
        disc = DiscoveryQueue(queue)
        sql = []
        ledger.db.set_trace_callback(sql.append)
        assert disc.claim() is None
        assert not any('BEGIN' in stmt.upper() for stmt in sql)
        ledger.db.set_trace_callback(None)

        targets, accepted = admission(queue, source())
        key = disc.schedule(accepted[0]['task_id'], targets[0][0]['media_id'],
                            targets[0][0]['version_key'], target_offset=1)
        for attempt in range(3):
            ledger.db.execute('UPDATE next_discovery_jobs SET next_poll=0 WHERE id=?', (key,))
            job = disc.claim()
            assert job is not None and job['attempts'] == attempt + 1
            assert disc.defer(key, job['nonce'], 'DISCOVERY_IO_FAILED') is True
        row = disc.get(key)
        assert row['state'] == 'exhausted'
        assert row['result']['exhausted'] is True
        assert disc.claim() is None


def test_discovery_playback_prefers_in_process_state_without_tcp_9090(monkeypatch):
    from bobbi_core import discovery_playback

    def no_tcp(*args, **kwargs):
        raise AssertionError('TCP 127.0.0.1:9090 must not be dialed when in-process state is provided')

    monkeypatch.setattr(discovery_playback.socket, 'create_connection', no_tcp)
    assert discovery_playback.may_discover({}, playing=lambda: False) is True
    assert discovery_playback.may_discover({}, playing=lambda: True) is False


def test_ledger_audit_table_is_bounded(tmp_path, monkeypatch):
    from bobbi_core import ledger as ledger_mod

    monkeypatch.setattr(sqlite3, 'connect', sqlite3.dbapi2.connect)
    monkeypatch.setattr(ledger_mod, 'MAX_AUDIT_ROWS', 20)
    monkeypatch.setattr(ledger_mod, '_AUDIT_PRUNE_INTERVAL', 5)
    with ledger_mod.Ledger(tmp_path / 'audit.db') as db:
        with db.transaction():
            for i in range(60):
                db._audit('test_event', None, {'i': i})
        count = db.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0]
        last_seq = db.db.execute('SELECT MAX(seq) FROM audit').fetchone()[0]
        assert count <= 25
        assert last_seq == 60
        rows = db.audit_since(0, limit=100)
        assert rows[-1]['detail'] == {'i': 59}


def test_preparation_idle_scan_avoids_write_tx_and_backs_off(tmp_path, monkeypatch):
    from bobbi_core import preparation_host
    from bobbi_core.cd2 import CD2
    from bobbi_core.preparation_host import Lease, Session
    from bobbi_platform.instance_lock import InstanceLock
    from test_accounts import logged_in

    accounts, scope = logged_in(tmp_path)
    token, tmdb = tmp_path / 'token', tmp_path / 'tmdb'
    token.write_text('fixture-local-token')
    tmdb.write_text('fixture-api-key')
    monkeypatch.setattr(CD2, 'rpc', lambda *a, **kw: pytest.fail('idle must not call CD2'))
    config = dict(account='a' * 64, destination='/115open/fixture', cd2_endpoint='http://127.0.0.1:19798',
                  torrserver_endpoint='http://127.0.0.1:8090', cd2_token_file=str(token),
                  tmdb_api_key_file=str(tmdb), ffprobe='unused', download_capability='GetDownloadUrlPath')
    session = Session(tmp_path, config, Lease(accounts, scope), lambda: False, lambda _: None,
                      lock_factory=InstanceLock, owner_call=lambda _: None, subtitle_exporter=lambda *a: None)
    now = [time.monotonic()]
    monkeypatch.setattr(preparation_host, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    trace = []
    session.queue.db.set_trace_callback(trace.append)
    try:
        session.readiness.begin()
        session.readiness.complete(account=config['account'])
        session.protection_lane.due = now[0] + 60
        session.tick()
        assert not any('BEGIN IMMEDIATE' in stmt.upper() for stmt in trace)
        # First idle pass schedules next_work at +1s; second backs off further.
        now[0] += 1.0
        trace.clear()
        session.tick()
        assert not any('BEGIN IMMEDIATE' in stmt.upper() for stmt in trace)
        assert session.next_work > now[0] + 1.5
    finally:
        session.close()


def test_cached_creates_expires_index_and_registers_atexit(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(LOGERROR=4, LOGWARNING=3, LOGINFO=1, LOGDEBUG=0, log=lambda *a, **kw: None))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda *a: SimpleNamespace(
        getAddonInfo=lambda key: str(tmp_path) if key == 'profile' else 'plugin.video.bobbi',
        getSetting=lambda *a: '')))
    props = {}
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda wid: SimpleNamespace(
        getProperty=lambda k: props.get(k, ''),
        setProperty=lambda k, v: props.__setitem__(k, v),
        clearProperty=lambda k: props.pop(k, None))))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda p: p))
    cached = _load('cached_perf_test', 'addons/plugin.video.bobbi/lib/db/cached.py')
    owner = cached.HybridCache(str(tmp_path / 'cache.sqlite'))
    try:
        idx = owner.db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_cached_expires'"
        ).fetchone()
        assert idx is not None
        plan = owner.db._conn.execute(
            "EXPLAIN QUERY PLAN DELETE FROM `cached` WHERE expires <= STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')"
        ).fetchall()
        assert any('idx_cached_expires' in str(row) for row in plan)
        assert 'atexit.register(cache.close)' in (ROOT / 'addons/plugin.video.bobbi/lib/db/cached.py').read_text(encoding='utf-8')
    finally:
        owner.close()
        cached.cache.close()


def test_deferred_legacy_history_coalesces_fast_start_stop_and_strips_seq(tmp_path, monkeypatch):
    from threading import Event
    deferred = _load('legacy_coalesce_deferred', 'addons/plugin.video.bobbi/lib/db/deferred_history.py')
    submission = _load('legacy_coalesce_submit', 'addons/plugin.video.bobbi/lib/services/playback_history.py')
    storage = _load('legacy_coalesce_pickle', 'addons/plugin.video.bobbi/lib/db/pickle_db.py')
    monkeypatch.setitem(sys.modules, 'lib.db.deferred_history', deferred)
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', storage)
    monkeypatch.setitem(sys.modules, 'lib.jacktook.utils', SimpleNamespace(kodilog=lambda *a: None))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda _: str(tmp_path), mkdirs=lambda p: Path(p).mkdir(parents=True, exist_ok=True)))
    entered, release = Event(), Event()
    saved = []

    def fake_save(snap, database=None):
        assert '_legacy_history_sequence' not in snap
        saved.append(deepcopy(snap))
        if len(saved) == 1:
            entered.set()
            assert release.wait(3)
        return True

    monkeypatch.setitem(sys.modules, 'lib.utils.general.utils', SimpleNamespace(set_watched_file=fake_save))
    workers = []
    orig_thread = deferred.Thread

    def tracked_thread(**kwargs):
        t = orig_thread(**kwargs)
        workers.append(t)
        return t

    monkeypatch.setattr(deferred, 'Thread', tracked_thread)
    data = dict(request_id='c' * 32, title='Movie', current_time=1, total_time=100)
    try:
        assert submission.submit_native(data, deferred=True, save=lambda *a: pytest.fail('sync fallback'))
        assert entered.wait(2)
        data['current_time'] = 88
        assert submission.submit_native(data, deferred=True, reason='STOP',
                                        save=lambda *a: pytest.fail('sync fallback'))
        release.set()
        for w in workers:
            w.join(3)
            assert not w.is_alive()
        assert len(workers) == 1
        assert [s['current_time'] for s in saved] == [1, 88]
        assert saved[-1]['terminal_reason'] == 'STOP'
    finally:
        release.set()
        for w in workers:
            w.join(3)


@pytest.mark.parametrize('progressive', [False, True])
@pytest.mark.parametrize('code,api_code,expected_status', [
    ('share_revoked', 4100010, 410),
    ('identity_changed', None, 410),
    ('network', None, 503),
])
def test_share_stream_maps_permanent_share_errors_to_410_and_transient_to_503(
        progressive, code, api_code, expected_status):
    from bobbi_catalog.api import ShareError
    from bobbi_core.share_stream import ShareStream

    def resolve(body, expected=None):
        raise ShareError(code, api_code=api_code)

    events = []
    service = ShareStream(lambda _: None, resolve, lambda _: True,
                          progressive=progressive, observer=events.append)
    try:
        ready = service.register(dict(request_id='a' * 32, locator='am6bsharelib://' + '1' * 64,
                                      guid='sharelib:' + '1' * 64, title='Movie.mkv',
                                      size=1024, media='movies:1:0:0'))
        url = urlsplit(ready['url'])
        conn = HTTPConnection(url.hostname, url.port, timeout=5)
        try:
            conn.request('GET', url.path, headers={'Range': 'bytes=0-100'})
            resp = conn.getresponse()
            resp.read()
            assert resp.status == expected_status
        finally:
            conn.close()
    finally:
        service.close()


def test_share_stream_mkv_mp4_enable_peer_probe_throttle():
    from bobbi_core.share_stream import ShareStream, Handler
    from test_ce_progressive_http import pipeline, PAYLOAD, wait_end

    probes = []
    orig_probe = Handler.probe_socket

    def counted_probe(self):
        probes.append(self.entry.body['title'])
        return orig_probe(self)

    with pipeline(True, payload=PAYLOAD[:512 * 1024]) as (service, connect, _, events, _, _):
        old = Handler.probe_socket
        Handler.probe_socket = counted_probe
        try:
            conn, resp = connect('bytes=0-524287')
            try:
                assert resp.read() == PAYLOAD[:512 * 1024]
            finally:
                resp.close()
                conn.close()
            wait_end(events)
        finally:
            Handler.probe_socket = old
    # 512 KiB in 32 KiB chunks would normally probe 16+ times; throttled to a tiny count.
    assert len(probes) <= 6


def test_transport_preferences_default_progressive_and_explicit_block(tmp_path):
    from bobbi_platform import transport_preferences as tp

    assert tp.load(tmp_path) is True
    tp.save(tmp_path, False)
    assert tp.load(tmp_path) is False
    tp.save(tmp_path, True)
    assert tp.load(tmp_path) is True
    (tmp_path / 'share-transport.json').write_text('{bad', encoding='utf-8')
    with pytest.raises(ValueError):
        tp.load(tmp_path)
    (tmp_path / 'share-transport.json').write_text('{"schema":1,"mode":"invalid"}', encoding='utf-8')
    with pytest.raises(ValueError, match='SHARE_PREFERENCE_INVALID'):
        tp.load(tmp_path)


def test_portable_http_keep_alive_pool_and_indexer_circuit_breaker():
    http = _load('portable_http_perf', 'addons/plugin.video.bobbi/lib/clients/portable_http.py')
    slots = BoundedSemaphore(4)
    slot_factory = lambda key=None: SimpleNamespace(release=slots.release) if slots.acquire(blocking=False) else None

    # 1. Verify keep-alive pooling creates <= WORKERS sessions across 8 requests and closes them all.
    created_sessions = []
    closed_sessions = []
    orig_session_fn = http._session

    def tracked_session(template):
        sess, owned = orig_session_fn(template)
        if owned:
            created_sessions.append(sess)
            orig_close = sess.close
            def tracked_close():
                closed_sessions.append(sess)
                return orig_close()
            sess.close = tracked_close
        return sess, owned

    class KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *args):
            pass
        def do_GET(self):
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), KeepAliveHandler)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
    thread.start()
    http._session = tracked_session
    template = requests.Session()
    template.trust_env = False
    try:
        urls = [f'http://127.0.0.1:{server.server_port}/item/{i}' for i in range(8)]
        events = list(http.iter_events(template, urls, time.monotonic() + 5,
                                       lambda: False, 'json', 4096, slot_factory=slot_factory))
        succeeded = [e for e in events if e[1] == 'succeeded']
        assert len(succeeded) == 8
        assert 1 <= len(created_sessions) <= http.WORKERS
        assert len(closed_sessions) == len(created_sessions)
    finally:
        http._session = orig_session_fn
        template.close()
        server.shutdown()
        server.server_close()
        thread.join(2)

    # 2. Verify per-indexer circuit breaker skips remaining URLs after 2 consecutive timeouts.
    called_urls = []

    class FakeResp:
        status_code = 200
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_content(self, size): yield b'{}'

    def fake_get(url, **kw):
        called_urls.append(url)
        if '/indexers/broken/' in url:
            raise requests.Timeout('simulated timeout')
        return FakeResp()

    breaker_urls = [
        'http://127.0.0.1:9117/api/v2.0/indexers/broken/results/torznab/api?q=1',
        'http://127.0.0.1:9117/api/v2.0/indexers/broken/results/torznab/api?q=2',
        'http://127.0.0.1:9117/api/v2.0/indexers/broken/results/torznab/api?q=3',
        'http://127.0.0.1:9117/api/v2.0/indexers/broken/results/torznab/api?q=4',
        'http://127.0.0.1:9117/api/v2.0/indexers/healthy/results/torznab/api?q=1',
    ]
    # Use a 1-slot factory so requests execute sequentially and deterministic order triggers breaker.
    one_slot = BoundedSemaphore(1)
    seq_slot = lambda key=None: SimpleNamespace(release=one_slot.release) if one_slot.acquire(blocking=False) else None
    rows = list(http.iter_events(SimpleNamespace(get=fake_get), breaker_urls, time.monotonic() + 5,
                                 lambda: False, 'json', 4096, slot_factory=seq_slot))
    terminals = {e[0]: (e[1], e[2]) for e in rows if e[1] != 'started'}
    assert terminals[0][0] == 'timed_out' and terminals[1][0] == 'timed_out'
    assert terminals[2] == ('skipped', 'indexer_circuit_open')
    assert terminals[3] == ('skipped', 'indexer_circuit_open')
    assert terminals[4] == ('succeeded', 'http_ok')
    assert len([u for u in called_urls if '/indexers/broken/' in u]) == 2


def test_season_cards_paused_no_cooldown_and_call2_timeout_keeps_call1_details(monkeypatch):
    import ast
    from urllib.parse import urlencode

    source = (ROOT / 'addons/plugin.video.bobbi/lib/clients/tmdb/season_cards.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_fetch')

    # Case 1: _playing() == True raises InterruptedError (never fake TimeoutError).
    monkeypatch.setitem(sys.modules, 'lib.api.tmdbv3api.tmdb', SimpleNamespace(TMDb=type('TMDb', (), {
        '__init__': lambda self, **kw: None,
        '_request_obj': lambda self, *a, **kw: pytest.fail('must not request while playing'),
    })))
    monkeypatch.setitem(sys.modules, 'lib.api.tmdbv3api.objs.anime', SimpleNamespace(_am6b_tokyo_today=lambda: None))
    ns1 = dict(time=time, urlencode=urlencode, _playing=lambda: True, latest_season=lambda *a: None)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'season_cards.py', 'exec'), ns1)
    with pytest.raises(InterruptedError):
        ns1['_fetch'](123, time.monotonic() + 30)

    # Case 2: Call #2 episode_group timeout preserves Call #1 details fallback.
    calls = []
    class FakeTMDb:
        def __init__(self, **kw): pass
        def _request_obj(self, path, **kw):
            calls.append(path)
            if path == '/tv/123':
                return {
                    'id': 123, 'number_of_seasons': 1,
                    'episode_groups': {'results': [{'id': 'grp1', 'type': 6, 'group_count': 2}]},
                }
            raise TimeoutError('call 2 timed out')

    monkeypatch.setitem(sys.modules, 'lib.api.tmdbv3api.tmdb', SimpleNamespace(TMDb=FakeTMDb))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.episode_order', SimpleNamespace(get_order=lambda *a, **kw: None))
    latest_calls = []

    def fake_latest(details, today, order):
        latest_calls.append((details['id'], order))
        return None if len(latest_calls) == 1 else {'tmdb_id': 123, 'season': 1}

    ns2 = dict(time=time, urlencode=urlencode, _playing=lambda: False, latest_season=fake_latest)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'season_cards.py', 'exec'), ns2)
    result = ns2['_fetch'](123, time.monotonic() + 30)
    assert result == {'tmdb_id': 123, 'season': 1}
    assert calls == ['/tv/123', '/tv/episode_group/grp1']


def test_ce_installer_auto_prunes_retired_backups_preserving_rollback(environment, signing):
    from bobbi_platform import ce_installer
    from bobbi_platform.ce_storage import Maintenance
    from test_ce_general_installer import package

    env = environment
    txs = []
    for seq in range(1, 5):
        env.installer.apply(package(env.root / f'gen{seq}.zip', signing, seq, f'{seq}.0.0'))
        txs.append(env.installer._read()['tx'])
    # Retired tx1 and tx2 had their backup trees auto-pruned while keeping complete.json valid.
    assert not (env.work / txs[0] / 'backup').exists()
    assert not (env.work / txs[1] / 'backup').exists()
    # Current tx4 and previous tx3 keep their backup trees intact for rollback!
    assert (env.work / txs[2] / 'backup').is_dir()
    assert (env.work / txs[3] / 'backup').is_dir()
    with Maintenance(env.installer) as storage:
        plan = storage.preview()
        assert plan['retired_transactions'] == 2
    env.installer.rollback()
    for name in ce_installer.MANAGED:
        assert 'version="3.0.0"' in (env.addons / name / 'addon.xml').read_text()


def test_ce_storage_preview_per_tree_budget_does_not_lock_out_cleanup(environment, signing, monkeypatch):
    from bobbi_platform import ce_storage
    from test_ce_general_installer import package

    env = environment
    txs = []
    for seq in range(1, 4):
        env.installer.apply(package(env.root / f'gen{seq}.zip', signing, seq, f'{seq}.0.0'))
        txs.append(env.installer._read()['tx'])
    # Add three legacy unreceipted directories whose combined file count exceeds SCAN_FILES,
    # while each individual directory (including tx1) fits comfortably under SCAN_FILES.
    tx1_entries = sum(1 for _ in (env.work / txs[0]).rglob('*')) + 1
    limit = max(tx1_entries + 5, 40)
    for idx in range(3):
        legacy = env.work / f'{idx:032x}'
        legacy.mkdir()
        for f in range(limit - 5):
            (legacy / f'file-{f}.txt').write_bytes(b'x')
    monkeypatch.setattr(ce_storage, 'SCAN_FILES', limit)
    with ce_storage.Maintenance(env.installer) as storage:
        plan = storage.preview()
        # With per-tree budget, retired tx1 is still discovered and reclaimable!
        assert plan['retired_transactions'] == 1
        result = storage.clear(plan)
        assert result['removed_transactions'] == 1
    assert not (env.work / txs[0]).exists()


def test_release_font_loader_cleans_failed_work_and_prunes_orphans(tmp_path):
    from bobbi_core.release_font_loader import ReleaseFontLoader
    from bobbi_core.video_context import video_identity

    root = tmp_path / 'font-work'
    provider = SimpleNamespace(account_scope=lambda: 'wrong-account')
    loader = ReleaseFontLoader(provider, None, root, Path('unused'), lambda: True)
    video = video_identity('tmdb:tv:1:s1:e1', 'b' * 64,
                           dict(source_info_hash='a' * 40, torrent_file_id=1,
                                torrent_path='Show/Episode01.mkv', torrent_file_bytes=1000))
    plan = dict(
        account='expected-account',
        destination='/115open/dest',
        video=video,
        metadata=dict(hash='a' * 40, title='Show',
                      file_stats=[dict(id=1, path='Show/Episode01.mkv', length=1000),
                                  dict(id=2, path='Show/fonts.ttf', length=100)]),
        observation=dict(state='finished', file_id='f1', parent_id='p1'),
        requirements=dict(subtitle_sha256='b' * 64, fonts=[]),
    )
    with pytest.raises(ValueError, match='Font cloud account changed'):
        loader.perform(plan)
    assert list(root.iterdir()) == []  # Failed run left zero leaked directories!

    orphan = root / ('1' * 32)
    active = root / ('2' * 32)
    other = root / 'keep-me'
    for d in (orphan, active, other):
        d.mkdir()
        (d / 'a.ttf').write_bytes(b'x')
    removed = loader.prune_orphans({str(active)})
    assert removed == 1
    assert not orphan.exists()
    assert active.is_dir() and other.is_dir()


def test_subtitle_font_preparation_cleans_workspace_on_retired_and_error(prepared_fonts, monkeypatch):
    from test_preparation_owner_binding import font_bytes

    p = prepared_fonts
    worker = p.session.font_work
    row = worker.queue.db.execute(
        'SELECT revision FROM subtitle_current WHERE binding_key=?',
        (p.font_record['key'],)).fetchone()
    base_plan = dict(binding=deepcopy(p.font_record), resource=p.body['resource_id'],
                     revision=row['revision'], video=deepcopy(p.video), attempts=1)

    # 1. Import error cleans workspace instead of leaking.
    work_err = worker.loader.root / ('e' * 32)
    work_err.mkdir()
    bad_font = work_err / 'bad.ttf'
    bad_font.write_bytes(b'not-a-valid-font')
    plan1 = deepcopy(base_plan)
    worker.pending = deepcopy(plan1)
    p.session.playing = False
    with pytest.raises(ValueError):
        worker.complete(plan1, dict(state='FONT_INPUTS_NOT_NATIVE_OR_VISUAL_PROOF', workspace=str(work_err),
                                    fonts=[dict(path=str(bad_font), sha256='0' * 64)]))
    assert not work_err.exists()

    # 2. BINDING_RETIRED cleans workspace instead of leaking.
    work_ret = worker.loader.root / ('f' * 32)
    work_ret.mkdir()
    data = font_bytes('Retired Font')
    font_file = work_ret / 'font.ttf'
    font_file.write_bytes(data)
    worker.queue.db.execute('DELETE FROM subtitle_current WHERE binding_key=?', (p.font_record['key'],))
    plan2 = deepcopy(base_plan)
    worker.pending = deepcopy(plan2)
    assert worker.complete(plan2, dict(state='FONT_INPUTS_NOT_NATIVE_OR_VISUAL_PROOF', workspace=str(work_ret),
                                       fonts=[dict(path=str(font_file), sha256=hashlib.sha256(data).hexdigest())]))
    assert not work_ret.exists()


def test_preparation_idle_maintenance_prunes_font_cache_and_orphans(prepared_fonts, monkeypatch):
    from bobbi_core import fonts as fonts_mod

    p = prepared_fonts
    session = p.session
    orphan = session.font_work.loader.root / ('c' * 32)
    orphan.mkdir()
    (orphan / 'stale.ttf').write_bytes(b'stale')
    # Add an unpinned font object and lower soft cap so idle maintenance prunes it.
    from test_preparation_owner_binding import font_bytes
    extra = session.font_cache.import_font(font_bytes('Evictable Font'), 'same_release_pack', 'old-release')
    monkeypatch.setattr(fonts_mod, 'FONT_CACHE_SOFT_BYTES', 1)
    session.playing = False
    session.next_font_prune = 0
    session.tick()
    assert not orphan.exists()
    assert not session.font_cache._path(extra).exists()
