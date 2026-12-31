"""Stock Kodi playback and server contracts, including stale callbacks, EOF,
remote progress conflicts, WebSocket hints and graceful shutdown.
"""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
import socket
import sqlite3
import struct
import sys
import threading
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for rel in ('addons/script.module.bobbi.core/lib', 'addons/script.module.bobbi.platform/lib'):
    if str(ROOT / rel) not in sys.path:
        sys.path.insert(0, str(ROOT / rel))

from bobbi_core.library_contract import Source
from bobbi_core.next_episode_summary import label, project
from bobbi_platform.standard_session import StandardSession
from bobbi_platform import emby_session as emby_mod
from bobbi_platform.emby_session import (
    EmbyInvalidationHub,
    EmbySessionReporter,
    TICKS_PER_SECOND,
    _WSFrameStream,
    _WSProtocolError,
    build_ws_client_frame,
    verify_ws_handshake,
    ws_accept_digest,
)
from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry
from bobbi_platform.owned_playback import (
    OwnedPlaybackReservation,
    emby_source_scope,
    resolve_owned_next_result,
)
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.server_http import Session as ServerHttpSession


def _make_server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    plen = len(payload)
    if plen < 126:
        hdr = bytes([b0, plen])
    elif plen <= 65535:
        hdr = bytes([b0, 126]) + struct.pack('!H', plen)
    else:
        hdr = bytes([b0, 127]) + struct.pack('!Q', plen)
    return hdr + payload


def _parse_client_frame(raw: bytes) -> tuple[bool, int, bool, bytes, bytes]:
    assert len(raw) >= 6
    b0, b1 = raw[0], raw[1]
    fin = (b0 & 0x80) != 0
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    plen = b1 & 0x7F
    idx = 2
    if plen == 126:
        plen = struct.unpack('!H', raw[2:4])[0]
        idx = 4
    mask = raw[idx:idx + 4] if masked else b''
    body = raw[idx + (4 if masked else 0):idx + (4 if masked else 0) + plen]
    unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(body)) if masked else body
    return fin, opcode, masked, unmasked, raw[idx + (4 if masked else 0) + plen:]


# ==============================================================================
# U01: CT-INVALIDATION & CT-DRAIN (PB-01)
# ==============================================================================

@pytest.mark.parametrize('branch', ['ws_connected', 'throttled', 'auth_required'])
def test_u01_three_fast_paths_complete_under_100ms_with_zero_io_and_multi_account_concurrency(tmp_path, branch):
    """A01-01, PB-01: WS connected, throttled second poll, and AUTH_REQUIRED never reacquire _lock or perform IO."""
    clock = [100.0]
    hub = EmbyInvalidationHub(tmp_path, clock=lambda: clock[0])
    sid_a, gen_a = 'a' * 32, 'b' * 64
    sid_b, gen_b = 'c' * 32, 'd' * 64

    ok_client = SimpleNamespace(
        session=SimpleNamespace(budget=lambda _s: nullcontext()),
        _identity=lambda **_kw: None,
        page_rows=lambda *_a, **_kw: ([], 0),
    )
    if branch == 'throttled':
        first = hub.poll_server_digest(sid_a, gen_a, client_loader=lambda *_: (ok_client, {}))
        assert first['last_confirmed_at'] == 100.0
        clock[0] = 110.0
    elif branch == 'auth_required':
        hub.mark_auth_state(sid_a, gen_a, 'AUTH_REQUIRED')
    else:
        with hub._lock:
            hub._entry(sid_a, gen_a)['ws_connected'] = True

    def forbid_io(*_args):
        raise AssertionError('Fast-path poll must never invoke client_loader')

    t0 = time.monotonic()
    snap = hub.poll_server_digest(sid_a, gen_a, client_loader=forbid_io)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.1
    assert snap['revision'] >= 1

    # Concurrent snapshot / notify / second-account poll / close must never deadlock
    errors = []
    workers = []
    for idx in range(6):
        def _spin(i=idx):
            try:
                for _ in range(25):
                    hub.snapshot(sid_a, gen_a)
                    hub.notify_event(sid_b, gen_b, item_ids=[f'item-{i}'])
                    hub.poll_server_digest(sid_a, gen_a, client_loader=forbid_io)
            except BaseException as exc:
                errors.append(exc)
        t = Thread(target=_spin, daemon=True)
        workers.append(t)
        t.start()
    for t in workers:
        t.join(2.0)
        assert not t.is_alive()
    assert not errors
    assert hub.close() is True
    assert hub.close() is True  # Idempotent repeat close


# ==============================================================================
# Stock playback supplies an observed player clock and a request property.
# ==============================================================================

@pytest.mark.parametrize('kind, position, duration, age, reason', [
    ('ENDED', 3599., 3600., 0, 'NATURAL_EOF'),
    ('ENDED', 3597., 3600., 3, 'NATURAL_EOF'),
    ('ENDED', 120., 3600., 0, 'ERROR'),
    ('ENDED', 3599., 3600., 5, 'ERROR'),
    ('ENDED', 0., 0., 0, 'ERROR'),
    ('STOPPED', 3599., 3600., 0, 'STOP'),
    ('ERROR', 3599., 3600., 0, 'ERROR'),
])
def test_u02_pb02_only_observed_end_marks_played_and_opens_a_successor(tmp_path, kind, position, duration, age, reason):
    clock, events, opened, played = [100.], [], [], []
    account = emby_source_scope(source_id='a' * 32, generation='b' * 64, server_id='server', user_id='user')
    meta = dict(provider='emby', server_id='server', user_id='user', source_id=account['source_id'],
                source_generation=account['generation'], item_id='episode', media_source_id='cut',
                initial_ticks='0', initial_played='0')
    request = 'c' * 32
    data = dict(request_id=request, _account=account, _owned_source=meta,
                url='http://127.0.0.1:44321/stream/' + request + '/video.mkv')
    remote = dict(PlaybackPositionTicks=0, Played=False)

    def post(_path, *, data, **_):
        remote['PlaybackPositionTicks'] = data['PositionTicks']

    client = SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext(), request=post),
                             _item=lambda _: dict(UserData=remote), set_played=lambda *args: played.append(args))
    hub = EmbyInvalidationHub(tmp_path)
    reporter = EmbySessionReporter(tmp_path, hub, client_loader=lambda *_: (client, {}), start_worker=False)

    def notify(event):
        events.append(event)
        assert reporter.on_playback_event(event)
        reporter.drain_once()

    accounts = SimpleNamespace(require_current=lambda *a, **kw: None, is_current=lambda value: value == account)
    session = StandardSession(accounts, clock=lambda: clock[0], observer=notify,
                              next_loader=lambda *_: {'title': 'Second'}, open_next=opened.append)
    try:
        session.select(request, account)
        assert session.register(request, data)['accepted']
        assert not session.observe('d' * 32, data['url'], position, duration)
        assert not session.observe(request, data['url'] + '.other', position, duration)
        assert session.observe(request, data['url'], position, duration)
        clock[0] += age
        assert not session.terminal('d' * 32, kind)
        natural = reason == 'NATURAL_EOF'
        assert session.terminal(request, kind) == natural
        assert events[-1]['reason'] == reason
        assert played == ([('episode', True)] if natural else [])
        session.tick(playing=False)
        if session.worker is not None:
            session.worker.join(1)
        clock[0] += .3
        session.tick(playing=False)
        session.tick(playing=False)
        assert opened == ([{'title': 'Second'}] if natural else [])
    finally:
        session.close()
        reporter.close()
        hub.close()


@pytest.mark.parametrize('interference', ['another_request', 'foreign_file', 'late_stop', 'expired', 'account'])
def test_u03_inflight_next_never_preempts_a_later_choice(interference):
    clock, current, opened = [100.], [True], []
    entered, release = Event(), Event()
    accounts = SimpleNamespace(require_current=lambda *_a, **_kw: None, is_current=lambda _: current[0])

    def next_item(_data, _cancelled):
        entered.set()
        assert release.wait(2)
        return {'title': 'Late result'}

    session = StandardSession(accounts, clock=lambda: clock[0], next_loader=next_item, open_next=opened.append)
    request, other = 'a' * 32, 'b' * 32
    data = dict(request_id=request, _account={}, url='http://127.0.0.1/current.mkv')
    try:
        session.select(request, {})
        assert session.register(request, data)['accepted']
        assert session.observe(request, data['url'], 600., 600.)
        assert session.terminal(request, 'ENDED')
        session.tick(playing=False)
        assert entered.wait(1)
        if interference == 'another_request':
            session.select(other, {})
        elif interference == 'foreign_file':
            assert session.observe_other('', 'http://127.0.0.1/other.mkv')
        elif interference == 'late_stop':
            session.terminal(request, 'STOPPED')
        elif interference == 'expired':
            clock[0] += 21
        else:
            current[0] = False
        release.set()
        session.worker.join(1)
        clock[0] += .3
        session.tick(playing=False)
        assert not opened
        if interference == 'another_request':
            assert session.current_request(other)
    finally:
        release.set()
        session.close()


def test_u03_pb09_six_distinct_summary_states_and_4k_to_1080p_not_same_release(tmp_path, monkeypatch):
    """A02-03, A02-04, PB-09: Distinct states for offline/auth/multi_version/page_limit/confirmed_end; 4K->1080p never SAME_RELEASE_PREPARED; zero PlaybackInfo during summary."""
    sid, gen = 'a' * 32, 'b' * 64
    scope = emby_source_scope(source_id=sid, generation=gen, server_id='srv', user_id='usr')
    res_obj = OwnedPlaybackReservation(
        binding=None,
        host_call=None,
        adapter='standard',
        request_id='d' * 32,
        account_scope=scope,
    )
    current = res_obj.build_data(
        'http://127.0.0.1:8096/stream/' + 'd' * 32 + '/video.mkv',
        title='Current 4K',
        source_meta={'provider': 'emby', 'server_id': 'srv', 'user_id': 'usr', 'source_id': sid, 'source_generation': gen, 'item_id': 'ep1', 'media_source_id': 'v4k'},
        info={'season': 1, 'episode': 1},
        next_candidate={'resolver': 'emby_same_season', 'profile_root': str(tmp_path), 'season_id': 's1', 'season': 1, 'episode': 1},
    )
    saved = {'location': 'http://127.0.0.1:8096', 'token': 'tok', 'server_id': 'srv', 'user_id': 'usr'}
    pb_sessions = []

    class _ModeClient:
        def __init__(self, mode):
            self.mode = mode
            self.session = SimpleNamespace(budget=lambda *_: nullcontext())

        def _identity(self, **_kw):
            if self.mode == 'auth':
                raise PanError('PAN_SERVER_UNAUTHORIZED')

        def page_rows(self, _parent, page, _size, display=True):
            if self.mode == 'network':
                raise PanError('PAN_NETWORK_ERROR')
            current_row = dict(Type='Episode', ParentIndexNumber=1, IndexNumber=1, Id='ep1', SeasonId='s1')
            if self.mode == 'confirmed_end':
                return [current_row], 1
            if self.mode == 'page_limit':
                start = 3 + (page - 1) * 20
                return [{'Type': 'Episode', 'ParentIndexNumber': 1, 'IndexNumber': i, 'Id': f'ep{i}'} for i in range(start, start + 20)], 205
            return [current_row, dict(current_row, IndexNumber=2, Id='ep2')], 2

        def _item(self, iid):
            sources = [{'Id': 'v1080', 'Protocol': 'File', 'MediaStreams': [{'Type': 'Video', 'Width': 1920, 'Height': 1080}]}]
            if self.mode == 'unsupported':
                sources[0]['Protocol'] = 'unsupported'
            if self.mode == 'multi_version':
                sources.append({'Id': 'v4k', 'Protocol': 'File'})
            return dict(Id=iid, Name='Ep 2 (1080p)', Type='Episode', SeasonId='s1', ParentIndexNumber=1,
                        IndexNumber=2, MediaSources=sources, RunTimeTicks=1200 * TICKS_PER_SECOND)

        def open_playback_session(self, *a, **kw):
            pb_sessions.append(self.mode)
            return {'url': 'http://127.0.0.1:8096/Videos/ep2/stream?Static=true&MediaSourceId=v1080', 'mime': 'video/x-matroska', 'play_session_id': 'ps2'}

    got = {}
    for mode in ('network', 'auth', 'multi_version', 'unsupported', 'confirmed_end', 'page_limit', 'single_1080'):
        monkeypatch.setattr(emby_mod, '_load_emby_client', lambda *_a, _m=mode, **_k: (_ModeClient(_m), saved))
        result = resolve_owned_next_result(current, current['_owned_next'], lambda: False, open_session=False)
        got[mode] = project(current, resolution=result)

    assert pb_sessions == []
    states = [got[m]['state'] for m in ('network', 'auth', 'unsupported', 'confirmed_end', 'page_limit', 'single_1080')]
    assert got['unsupported']['state'] == 'needs_selection'
    assert got['multi_version']['state'] == 'preparing' and not got['multi_version']['release_family_ref']
    assert len(set(states)) == 6
    assert got['confirmed_end']['state'] == 'complete'
    assert got['page_limit']['state'] == 'unavailable' and got['page_limit']['reason_code'] == 'SCAN_LIMIT_REACHED'
    assert got['single_1080']['state'] == 'preparing' and got['single_1080']['reason_code'] == 'FINAL_CHECK_REQUIRED'
    assert got['single_1080']['release_family_ref'] is None
    assert 'S01E02' in label(got['single_1080'])


# ==============================================================================
# U04: CT-STORAGE-RECOVERY, CT-PROGRESS-QUEUE, CT-EMBY-CONFLICT, CT-DRAIN
# ==============================================================================

def test_u04_pb05_sqlite_exclusive_lock_recovery_and_generation_isolation(tmp_path):
    """F-PB-05-1..3: Reporter survives SQLite EXCLUSIVE lock, recovers Playing->Progress->Stopped, and drops removed/re-generated sources."""
    unhandled = []
    old_hook = threading.excepthook
    threading.excepthook = lambda info: unhandled.append(info)
    try:
        reg = Registry(tmp_path / 'libraries.sqlite3')
        src = Source(
            'a' * 32,
            'Emby A',
            'media_server',
            'http://127.0.0.1:8096',
            password='tok-a',
            metadata={'schema': 1, 'provider': 'emby', 'server_id': 's1', 'user_id': 'u1'},
        )
        reg.save(src)
        rev1 = reg.source_snapshot(src.id)[1]
        reg.close()

        recorded = []

        class _FakeSession:
            def budget(self, *_a):
                return nullcontext()

            def request(self, path, **kw):
                if path == '/System/Info/Public':
                    return {'Id': 's1'}
                if path == '/Users/u1':
                    return {'Id': 'u1'}
                if path.startswith('/Users/u1/Items/'):
                    return {'Id': 'ep1', 'UserData': {'Played': True, 'PlaybackPositionTicks': 0}}
                recorded.append((path, kw.get('data', {}).get('PositionTicks')))
                return None

        orig_load = emby_mod._load_emby_client
        hub = EmbyInvalidationHub(tmp_path)
        reporter = EmbySessionReporter(
            tmp_path,
            hub,
            client_loader=lambda sid, gen: orig_load(tmp_path, sid, gen, session_factory=lambda _saved: _FakeSession()),
        )

        blocker = sqlite3.connect(tmp_path / 'libraries.sqlite3', timeout=0)
        blocker.execute('BEGIN EXCLUSIVE')
        meta = {
            'provider': 'emby',
            'source_id': src.id,
            'source_generation': rev1,
            'server_id': 's1',
            'user_id': 'u1',
            'item_id': 'ep1',
            'media_source_id': 'ms1',
            'play_session_id': 'ps1',
        }
        req = '1' * 32
        reporter.on_playback_event({'event': 'AV_START', 'request_id': req, 'position': 5.0, 'duration': 600.0, 'observed_clock': True, 'data': {'_owned_source': meta}})
        time.sleep(0.25)
        assert reporter._worker.is_alive()
        assert unhandled == []

        # Release SQLite lock -> worker recovers AV_START, then processes PROGRESS and TERMINAL in order!
        blocker.rollback()
        blocker.close()
        reporter.on_playback_event({'event': 'PROGRESS', 'request_id': req, 'position': 120.0, 'duration': 600.0, 'observed_clock': True, 'data': {'_owned_source': meta}})
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if [p for p, _ in recorded] == ['/Sessions/Playing', '/Sessions/Playing/Progress']:
                break
            time.sleep(0.03)
        reporter.on_playback_event({'event': 'TERMINAL', 'request_id': req, 'position': 600.0, 'duration': 600.0, 'reason': 'NATURAL_EOF', 'observed_clock': True, 'data': {'_owned_source': meta}})

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            if [p for p, _ in recorded] == ['/Sessions/Playing', '/Sessions/Playing/Progress', '/Sessions/Playing/Stopped']:
                break
            time.sleep(0.03)
        assert [p for p, _ in recorded] == ['/Sessions/Playing', '/Sessions/Playing/Progress', '/Sessions/Playing/Stopped']

        # Credential generation change discards stale work cleanly (F-PB-05-2)
        reg2 = Registry(tmp_path / 'libraries.sqlite3')
        reg2.save(Source(src.id, 'Emby A', 'media_server', 'http://127.0.0.1:8096', password='tok-a-rotated', metadata=src.metadata))
        rev2 = reg2.source_snapshot(src.id)[1]
        reg2.close()
        assert rev2 != rev1

        recorded.clear()
        reporter.on_playback_event({'event': 'AV_START', 'request_id': '2' * 32, 'position': 10.0, 'duration': 600.0, 'observed_clock': True, 'data': {'_owned_source': meta}})
        time.sleep(0.25)
        assert recorded == []
        assert reporter.close() is True
        assert hub.close() is True
    finally:
        threading.excepthook = old_hook


def test_u04_pb06_capacity_64_saturation_multi_account_coalescing_seal_and_task_count(tmp_path):
    """F-PB-06-1..4: 64-slot queue saturation recovers, coalesces per request/account, seals after TERMINAL, and keeps exact task_done count."""
    calls = []

    class _Client:
        session = SimpleNamespace(
            budget=lambda *_: nullcontext(),
            request=lambda path, **kw: calls.append((path, kw['data']['ItemId'], kw['data']['PositionTicks'])),
        )

        def _item(self, _iid):
            return {'UserData': {'Played': False, 'PlaybackPositionTicks': 0}}

    hub = EmbyInvalidationHub(tmp_path)
    reporter = EmbySessionReporter(tmp_path, hub, client_loader=lambda *_: (_Client(), {}), start_worker=False)

    def _ev(req, kind, pos, user='u1', item='i1'):
        return {
            'event': kind,
            'request_id': req,
            'position': pos,
            'duration': 1000.0,
            'observed_clock': True,
            'reason': 'STOP' if kind == 'TERMINAL' else '',
            'data': {
                '_owned_source': {
                    'provider': 'emby',
                    'source_id': 'a' * 32 if user == 'u1' else 'b' * 32,
                    'source_generation': 'c' * 64,
                    'server_id': 's1',
                    'user_id': user,
                    'item_id': item,
                    'media_source_id': 'm1',
                }
            },
        }

    # Fill all 64 slots
    for i in range(31):
        r = f'{i:032x}'
        reporter.on_playback_event(_ev(r, 'AV_START', 1.0))
        reporter.on_playback_event(_ev(r, 'TERMINAL', 2.0))
    req_a = 'e' * 32
    req_b = 'f' * 32
    reporter.on_playback_event(_ev(req_a, 'AV_START', 5.0, user='u1', item='itemA'))
    reporter.on_playback_event(_ev(req_b, 'AV_START', 6.0, user='u2', item='itemB'))
    assert reporter._queue.qsize() == 64

    # Both accounts emit multiple PROGRESS updates while queue is completely full!
    reporter.on_playback_event(_ev(req_a, 'PROGRESS', 20.0, user='u1', item='itemA'))
    reporter.on_playback_event(_ev(req_a, 'PROGRESS', 45.0, user='u1', item='itemA'))
    reporter.on_playback_event(_ev(req_b, 'PROGRESS', 80.0, user='u2', item='itemB'))
    reporter.on_playback_event(_ev(req_b, 'PROGRESS', 95.0, user='u2', item='itemB'))

    # Drain recovers unqueued coalesced progress with latest positions for BOTH accounts!
    reporter.drain_once(flush_pending=False)
    prog_calls = [(iid, ticks // TICKS_PER_SECOND) for path, iid, ticks in calls if path == '/Sessions/Playing/Progress']
    assert ('itemA', 45) in prog_calls
    assert ('itemB', 95) in prog_calls
    assert not reporter._coalesced_progress
    assert not reporter._queued_progress_markers
    assert reporter._queue.unfinished_tasks == 0

    # Subsequent PROGRESS after recovery continues working normally
    calls.clear()
    reporter.on_playback_event(_ev(req_a, 'PROGRESS', 60.0, user='u1', item='itemA'))
    reporter.drain_once(flush_pending=False)
    assert calls == [('/Sessions/Playing/Progress', 'itemA', 60 * TICKS_PER_SECOND)]

    # Terminal seal prevents any late progress
    reporter.on_playback_event(_ev(req_a, 'TERMINAL', 65.0, user='u1', item='itemA'))
    assert reporter.on_playback_event(_ev(req_a, 'PROGRESS', 99.0, user='u1', item='itemA')) is False
    reporter.drain_once(flush_pending=False)
    assert calls[-1] == ('/Sessions/Playing/Stopped', 'itemA', 65 * TICKS_PER_SECOND)
    assert reporter.close() is True
    assert reporter._queue.unfinished_tasks == 0
    hub.close()


def test_u04_pb07_conflict_variants_backward_seek_lost_ack_and_readd_isolation(tmp_path):
    """A03-01..03, PB-07: Offline 900s vs external 200/0/Played; live & offline backward seek 900->600; lost ACK effect_observed; delete+re-add isolation."""
    sid_a, gen_a1 = 'a' * 32, '1' * 64
    sid_b, gen_b1 = 'b' * 32, '2' * 64

    state = {
        (sid_a, 'u1', 'shared-item'): {'Played': False, 'PlaybackPositionTicks': 100 * TICKS_PER_SECOND},
        (sid_b, 'u2', 'shared-item'): {'Played': False, 'PlaybackPositionTicks': 500 * TICKS_PER_SECOND},
    }
    active_gens = {sid_a: gen_a1, sid_b: gen_b1}
    calls = []
    fail_stop = [False]

    def _loader(sid, gen):
        if active_gens.get(sid) != gen:
            raise PanError('PAN_ACCOUNT_CHANGED')
        uid = 'u1' if sid == sid_a else 'u2'

        class _C:
            session = SimpleNamespace(
                budget=lambda *_: nullcontext(),
                request=lambda path, **kw: _req(path, kw.get('data', {})),
            )

            def _item(self, iid):
                return {'UserData': deepcopy(state[(sid, uid, iid)])}

            def set_played(self, iid, val):
                state[(sid, uid, iid)]['Played'] = val

        def _req(path, body):
            calls.append((sid, path, body.get('PositionTicks')))
            if path.endswith('/Stopped') and fail_stop[0]:
                raise PanError('PAN_NETWORK_ERROR')
            if 'PositionTicks' in body:
                state[(sid, uid, body['ItemId'])]['PlaybackPositionTicks'] = body['PositionTicks']

        return _C(), {'server_id': 'srv1', 'user_id': uid}

    hub = EmbyInvalidationHub(tmp_path)
    reporter = EmbySessionReporter(tmp_path, hub, client_loader=_loader, start_worker=False)

    meta_a = {
        'provider': 'emby',
        'source_id': sid_a,
        'source_generation': gen_a1,
        'server_id': 'srv1',
        'user_id': 'u1',
        'item_id': 'shared-item',
        'media_source_id': 'ms1',
        'play_session_id': 'ps-a1',
    }

    # 1. Live backward seek (900s -> 600s) + offline Stop at 580s when server still holds our proven 600s baseline!
    req1 = '1' * 32
    reporter.on_playback_event({'event': 'AV_START', 'request_id': req1, 'position': 100.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    reporter.on_playback_event({'event': 'PROGRESS', 'request_id': req1, 'position': 900.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    assert state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] == 900 * TICKS_PER_SECOND
    # Backward seek to 600s in live session writes smaller 600s!
    reporter.on_playback_event({'event': 'PROGRESS', 'request_id': req1, 'position': 600.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    assert state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] == 600 * TICKS_PER_SECOND

    # Offline Stop at 550s over proven 600s baseline -> replays 550s when untouched!
    fail_stop[0] = True
    reporter.on_playback_event({'event': 'TERMINAL', 'request_id': req1, 'position': 550.0, 'duration': 1800.0, 'reason': 'STOP', 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    fail_stop[0] = False
    reporter._flush_pending_stops()
    assert state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] == 550 * TICKS_PER_SECOND
    # User B's identical item_id='shared-item' is untouched at 500s!
    assert state[(sid_b, 'u2', 'shared-item')]['PlaybackPositionTicks'] == 500 * TICKS_PER_SECOND

    # 2. Offline 900s Stop + second client saves 200s -> reconnect preserves 200s!
    req2 = '2' * 32
    reporter.on_playback_event({'event': 'AV_START', 'request_id': req2, 'position': 550.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    reporter.on_playback_event({'event': 'PROGRESS', 'request_id': req2, 'position': 890.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    fail_stop[0] = True
    reporter.on_playback_event({'event': 'TERMINAL', 'request_id': req2, 'position': 900.0, 'duration': 1800.0, 'reason': 'STOP', 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] = 200 * TICKS_PER_SECOND
    fail_stop[0] = False
    reporter._flush_pending_stops()
    assert state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] == 200 * TICKS_PER_SECOND

    # 3. Account deleted and re-added (generation rotates) -> pending stop purged without touching server!
    req3 = '3' * 32
    reporter.on_playback_event({'event': 'AV_START', 'request_id': req3, 'position': 200.0, 'duration': 1800.0, 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    fail_stop[0] = True
    reporter.on_playback_event({'event': 'TERMINAL', 'request_id': req3, 'position': 777.0, 'duration': 1800.0, 'reason': 'STOP', 'observed_clock': True, 'data': {'_owned_source': meta_a}})
    reporter.drain_once(flush_pending=False)
    assert req3 in reporter._pending_stops
    active_gens[sid_a] = '9' * 64  # Re-added with new generation
    fail_stop[0] = False
    calls.clear()
    reporter._flush_pending_stops()
    assert req3 not in reporter._pending_stops
    assert calls == []
    assert state[(sid_a, 'u1', 'shared-item')]['PlaybackPositionTicks'] == 200 * TICKS_PER_SECOND
    reporter.close()
    hub.close()


def test_u04_pb10_real_host_close_retains_lease_on_undrained_worker_and_aborts_real_http_socket(tmp_path):
    """A03-04, A15-02, PB-10: Undrained slow worker prevents drained report & lease release, zero post-close HTTP; real Session aborts socket immediately."""
    # Part A: Slow non-abortable boundary (>3s) -> Host.close raises, retains lease, records UNKNOWN, zero post-close HTTP
    entered, release = Event(), Event()
    starts, reports, lease_releases = [], [], []
    sid, gen = 'a' * 32, 'b' * 64
    meta = {'provider': 'emby', 'source_id': sid, 'source_generation': gen, 'server_id': 's', 'user_id': 'u', 'item_id': 'i', 'media_source_id': 'm'}

    class _SlowBoundary:
        session = None

        def __init__(self):
            self.session = self

        def budget(self, *_a):
            return nullcontext()

        def request(self, path, **_kw):
            starts.append((path, time.monotonic()))
            if path == '/Sessions/Playing':
                entered.set()
                release.wait(5.0)
            return None

        def _item(self, _iid):
            starts.append(('GET_ITEM', time.monotonic()))
            return {'UserData': {'PlaybackPositionTicks': 0, 'Played': False}}

    hub = EmbyInvalidationHub(tmp_path)
    reporter = EmbySessionReporter(tmp_path, hub, client_loader=lambda *_: (_SlowBoundary(), {'server_id': 's', 'user_id': 'u'}))
    host = Host.__new__(Host)
    host.stopping, host.calls = Event(), Queue()
    host.lock, host.engine_lock = Lock(), Lock()
    for attr in ('pans', 'catalog', 'playback', 'images', 'preparation', 'streams', 'source_streams',
                 'engine', 'engine_worker', 'refresh_worker', 'diagnostic_worker'):
        setattr(host, attr, None)
    host.runtime = SimpleNamespace(
        close=lambda **_kw: None,
        lease=SimpleNamespace(close=lambda: lease_releases.append(time.monotonic())),
    )
    host.report = reports.append
    host.emby_sessions, host.emby_invalidation = reporter, hub
    host.unsubscribe = host.pan_unsubscribe = lambda: None

    try:
        reporter.on_playback_event({'event': 'AV_START', 'request_id': '1' * 32, 'position': 10.0, 'duration': 100.0, 'observed_clock': True, 'data': {'_owned_source': meta}})
        assert entered.wait(1.0)
        reporter.on_playback_event({'event': 'TERMINAL', 'request_id': '1' * 32, 'position': 20.0, 'duration': 100.0, 'reason': 'STOP', 'observed_clock': True, 'data': {'_owned_source': meta}})

        with pytest.raises(RuntimeError, match='EMBY_SESSIONS_DRAIN_PENDING'):
            host.close()
        close_returned_at = time.monotonic()
        assert reporter._worker.is_alive() is True
        assert 'SHUTDOWN_DRAINED_EMBY_SESSIONS' not in reports
        assert lease_releases == []
        # New events after close are rejected
        assert reporter.on_playback_event({'event': 'PROGRESS', 'request_id': '1' * 32, 'position': 30.0, 'duration': 100.0, 'observed_clock': True, 'data': {'_owned_source': meta}}) is False

        release.set()
        reporter._worker.join(1.0)
        assert not reporter._worker.is_alive()
        # Zero newly started HTTP requests after close()!
        assert [p for p, t in starts if t > close_returned_at] == []
        assert any(u['path'] == '/Sessions/Playing' and u['status'] == 'UNKNOWN' for u in reporter._unknown_requests)
        assert reporter._sessions['1' * 32]['started_sent'] is False

        # Second Host.close() drains cleanly and releases lease once
        host.close()
        assert 'SHUTDOWN_DRAINED_EMBY_SESSIONS' in reports
        assert len(lease_releases) == 1
        host.close()
        assert len(lease_releases) == 1
    finally:
        release.set()
        reporter._worker.join(1.0)
        hub.close()

    # Part B: Real ServerHttpSession socket blocked on slow TCP peer is aborted in <<1s by reporter.close()!
    srv_entered = Event()
    srv_stop = Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(2)
    port = listener.getsockname()[1]

    def _stall_server():
        try:
            conn, _ = listener.accept()
            srv_entered.set()
            srv_stop.wait(5.0)
            conn.close()
        except OSError:
            pass

    staller = Thread(target=_stall_server, daemon=True)
    staller.start()
    hub2 = EmbyInvalidationHub(tmp_path)
    from bobbi_platform.server_emby import Client
    real_client = Client('emby', {'user_id': 'u'},
                         session=ServerHttpSession('emby', f'http://127.0.0.1:{port}', 'tok123'))
    reporter2 = EmbySessionReporter(tmp_path, hub2, client_loader=lambda *_: (real_client, {'server_id': 's', 'user_id': 'u'}))
    try:
        reporter2.on_playback_event({'event': 'AV_START', 'request_id': '2' * 32, 'position': 1.0, 'duration': 100.0, 'observed_clock': True, 'data': {'_owned_source': meta}})
        assert srv_entered.wait(1.5)
        t0 = time.monotonic()
        assert reporter2.close(timeout=2.0) is True
        assert (time.monotonic() - t0) < 1.0
        assert not reporter2._worker.is_alive()
    finally:
        srv_stop.set()
        listener.close()
        hub2.close()


# ==============================================================================
# U05: CT-WEBSOCKET (A04-01..02, PB-08)
# ==============================================================================

def test_u05_pb08_ws_handshake_verification_fragmentation_masked_pong_and_protocol_rejections(tmp_path):
    """A04-01, A04-02, PB-08: Handshake digest check, multi-frame UTF-8 + interleaved Ping->masked Pong, Close/oversized/bad-opcode cleanup."""
    # 1. Handshake validator unit checks
    key = base64.b64encode(b'0123456789abcdef').decode('ascii') if False else 'dGhlIHNhbXBsZSBub25jZQ=='
    valid_reply = SimpleNamespace(
        status=101,
        headers={
            'Upgrade': 'websocket',
            'Connection': 'keep-alive, Upgrade',
            'Sec-WebSocket-Accept': ws_accept_digest(key),
        },
    )
    assert verify_ws_handshake(valid_reply, key) is True
    assert verify_ws_handshake(SimpleNamespace(status=200, headers=valid_reply.headers), key) is False
    assert verify_ws_handshake(SimpleNamespace(status=101, headers={'Upgrade': 'h2c', 'Connection': 'Upgrade', 'Sec-WebSocket-Accept': ws_accept_digest(key)}), key) is False
    assert verify_ws_handshake(SimpleNamespace(status=101, headers={'Upgrade': 'websocket', 'Connection': 'close', 'Sec-WebSocket-Accept': ws_accept_digest(key)}), key) is False
    assert verify_ws_handshake(SimpleNamespace(status=101, headers={'Upgrade': 'websocket', 'Connection': 'Upgrade', 'Sec-WebSocket-Accept': 'wrongaccept=='}), key) is False

    # 2. Frame stream: multi-frame UTF-8 (split mid-Chinese char) + interleaved Ping + Close + protocol errors
    msg_obj = {'MessageType': 'UserDataChanged', 'Data': {'UserId': 'u1', 'Title': '剧集测试', 'UserDataList': [{'ItemId': 'ep9'}]}}
    raw_utf8 = json.dumps(msg_obj, ensure_ascii=False).encode('utf-8')
    # Split right inside a 3-byte UTF-8 Chinese character!
    zh_idx = raw_utf8.index('剧'.encode('utf-8')) + 1
    part1, part2, part3 = raw_utf8[:zh_idx], raw_utf8[zh_idx:zh_idx + 4], raw_utf8[zh_idx + 4:]

    stream = _WSFrameStream()
    ev1 = stream.feed(_make_server_frame(0x1, part1, fin=False))
    assert ev1 == []
    # Interleaved server Ping during fragmentation!
    ev_ping = stream.feed(_make_server_frame(0x9, b'ping-payload', fin=True))
    assert ev_ping == [('pong', b'ping-payload')]
    ev2 = stream.feed(_make_server_frame(0x0, part2, fin=False))
    assert ev2 == []
    ev3 = stream.feed(_make_server_frame(0x0, part3, fin=True))
    assert ev3 == [('text', raw_utf8.decode('utf-8'))]

    # Verify client Pong frame is strictly client-masked with exact payload
    pong_wire = build_ws_client_frame(0xA, b'ping-payload')
    fin, op, masked, unmasked, rest = _parse_client_frame(pong_wire)
    assert (fin, op, masked, unmasked, rest) == (True, 0xA, True, b'ping-payload', b'')

    # Reject binary opcode (0x2), unexpected continuation (0x0), >32 fragments, and oversized frames
    with pytest.raises(_WSProtocolError) as e_bin:
        _WSFrameStream().feed(_make_server_frame(0x2, b'bin'))
    assert e_bin.value.close_code == 1003

    with pytest.raises(_WSProtocolError):
        _WSFrameStream().feed(_make_server_frame(0x0, b'orphan'))

    s_many = _WSFrameStream()
    s_many.feed(_make_server_frame(0x1, b'a', fin=False))
    with pytest.raises(_WSProtocolError) as e_frag:
        for _ in range(33):
            s_many.feed(_make_server_frame(0x0, b'b', fin=False))
    assert e_frag.value.close_code == 1009

    # 3. Live loopback end-to-end WS server: bad accept fallback -> valid fragmented WS + Ping/Pong + Close -> clean socket release
    server_mode = ['bad_accept']
    client_frames_received = []
    ws_ready = Event()
    pong_received = Event()
    close_received = Event()

    class _WSHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_a):
            pass

        def do_GET(self):
            if self.path.startswith('/embywebsocket'):
                sec_key = self.headers.get('Sec-WebSocket-Key', '')
                self.send_response(101, 'Switching Protocols')
                self.send_header('Upgrade', 'websocket')
                self.send_header('Connection', 'Upgrade')
                accept = 'bad-digest' if server_mode[0] == 'bad_accept' else ws_accept_digest(sec_key)
                self.send_header('Sec-WebSocket-Accept', accept)
                self.end_headers()
                self.wfile.flush()
                if server_mode[0] == 'bad_accept':
                    return
                ws_ready.set()
                # Send fragmented UserDataChanged with interleaved Ping, then read Pong, then send Close(1000)
                self.connection.sendall(
                    _make_server_frame(0x1, part1, fin=False)
                    + _make_server_frame(0x9, b'emby-hb', fin=True)
                    + _make_server_frame(0x0, part2, fin=False)
                    + _make_server_frame(0x0, part3, fin=True)
                )
                self.connection.settimeout(2.0)
                wire = self.connection.recv(256)
                if wire:
                    fin_c, op_c, masked_c, body_c, _ = _parse_client_frame(wire)
                    client_frames_received.append((fin_c, op_c, masked_c, body_c))
                    if op_c == 0xA and masked_c and body_c == b'emby-hb':
                        pong_received.set()
                self.connection.sendall(_make_server_frame(0x8, struct.pack('!H', 1000), fin=True))
                try:
                    wire2 = self.connection.recv(256)
                    if wire2:
                        fin2, op2, masked2, body2, _ = _parse_client_frame(wire2)
                        client_frames_received.append((fin2, op2, masked2, body2))
                        if op2 == 0x8 and masked2:
                            close_received.set()
                except OSError:
                    pass
                return
            if self.path == '/System/Info/Public':
                raw = b'{"Id":"srv1"}'
            elif self.path == '/Users/u1':
                raw = b'{"Id":"u1"}'
            else:
                raw = b'{"Items":[],"TotalRecordCount":0}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(raw)

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), _WSHandler)
    httpd_thread = Thread(target=httpd.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
    httpd_thread.start()

    reg = Registry(tmp_path / 'libraries.sqlite3')
    src = Source(
        'a' * 32,
        'Emby WS',
        'media_server',
        f'http://127.0.0.1:{httpd.server_port}',
        password='tok-ws',
        metadata={'schema': 1, 'provider': 'emby', 'server_id': 'srv1', 'user_id': 'u1'},
    )
    reg.save(src)
    rev = reg.source_snapshot(src.id)[1]
    reg.close()

    clock = [100.0]
    hub = EmbyInvalidationHub(tmp_path, clock=lambda: clock[0])
    try:
        # Phase 1: Bad Sec-WebSocket-Accept is rejected and falls back to bounded 25s poll!
        hub.ensure_ws_listener(src.id, rev, force=True)
        time.sleep(0.2)
        snap_bad = hub.snapshot(src.id, rev)
        assert snap_bad['ws_connected'] is False
        polled = hub.poll_server_digest(src.id, rev)
        assert polled['last_confirmed_at'] == 100.0

        # Phase 2: Valid handshake + fragmented text + interleaved Ping->masked Pong + server Close->masked Close!
        server_mode[0] = 'ok'
        clock[0] = 130.0
        hub.ensure_ws_listener(src.id, rev, force=True)
        assert ws_ready.wait(2.0)
        assert pong_received.wait(2.0)
        assert close_received.wait(2.0)

        # Wait for worker cleanup after server Close
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not hub._ws_workers:
                break
            time.sleep(0.02)
        assert not hub._ws_workers
        snap_after = hub.snapshot(src.id, rev)
        assert snap_after['ws_connected'] is False
        assert 'ep9' in hub._entry(src.id, rev)['changed_items']
        assert hub.close() is True
    finally:
        hub.close()
        httpd.shutdown()
        httpd.server_close()
        httpd_thread.join(2.0)
