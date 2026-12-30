"""Pure Kodi-free tests for MDsub stat-keyed cache, bobbi_library IPC coalescing,
ProgressiveSearch cancel-log suppression, and router am6b_streaming_search policy.
"""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
from threading import Event

ROOT = Path(__file__).resolve().parents[1]
for rel in (
    'addons/script.module.bobbi.core/lib',
    'addons/script.module.bobbi.platform/lib',
    'addons/script.module.bobbi.mdsub/lib',
    'addons/plugin.video.bobbi',
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from bobbi_core.capabilities import descriptor
from bobbi_core.progressive_search import ProgressiveSearch
from bobbi_core.search_admission import try_acquire
from bobbi_core.source_list_session import SourceListSession
from bobbi_mdsub import catalog as mdsub_catalog
from bobbi_platform import prepared_sessions


def test_mdsub_catalog_stat_keyed_index_parses_once_and_invalidates_on_change(tmp_path, monkeypatch):
    mdsub_catalog.clear_cache()
    path = tmp_path / 'catalog.json'
    payload = {
        'schema': 1,
        'catalog_date': '2026-12-24',
        'files': [
            {
                'path': '/Anime/ShowA/S01E01.mkv',
                'kind': 'tv',
                'tmdb_id': 1001,
                'season': 1,
                'episodes': [1],
                'size': 500_000_000,
                'work': 'Show A',
                'evidence': 'exact',
            },
            {
                'path': '/Movies/FilmB/FilmB.mkv',
                'kind': 'movie',
                'tmdb_id': 2002,
                'size': 2_000_000_000,
                'work': 'Film B',
                'evidence': 'exact',
            },
        ],
    }
    path.write_text(json.dumps(payload), encoding='utf-8')

    parse_calls = []
    real_validate = mdsub_catalog.validate

    def counted_validate(data):
        parse_calls.append(len(data['files']))
        return real_validate(data)

    monkeypatch.setattr(mdsub_catalog, 'validate', counted_validate)

    # Concurrent multi-threaded loads & lookups parse/validate exactly once
    def worker(_):
        data = mdsub_catalog.load(path)
        hits = mdsub_catalog.find_sources(data, 1001, 'tv', 1, 1)
        assert len(hits) == 1 and hits[0]['path'] == '/Anime/ShowA/S01E01.mkv'
        # Mutating returned dict must never corrupt cached rows
        hits[0]['path'] = '/mutated.mkv'
        return hits

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(16)))

    assert parse_calls == [2]
    assert mdsub_catalog.find_sources(mdsub_catalog.load(path), 1001, 'tv', 1, 1)[0]['path'] == '/Anime/ShowA/S01E01.mkv'

    # Modifying the file invalidates the stat-keyed cache and reloads cleanly
    payload['files'].append({
        'path': '/Anime/ShowA/S01E02.mkv',
        'kind': 'tv',
        'tmdb_id': 1001,
        'season': 1,
        'episodes': [2],
        'size': 510_000_000,
        'work': 'Show A',
        'evidence': 'exact',
    })
    path.write_text(json.dumps(payload), encoding='utf-8')
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    hits2 = mdsub_catalog.find_sources(mdsub_catalog.load(path), 1001, 'tv', 1, 2)
    assert len(hits2) == 1 and hits2[0]['path'] == '/Anime/ShowA/S01E02.mkv'
    assert parse_calls == [2, 3]
    mdsub_catalog.clear_cache()


def test_bobbi_library_searchable_index_coalesces_account_status_ipc(tmp_path):
    from lib.clients import bobbi_library

    account = dict(account_id='115:' + 'a' * 64, epoch=3, authenticated=True)
    calls = []

    def make_session(live_account=None):
        def rpc(action, body, timeout=0.3):
            calls.append(action)
            if action == 'account_status':
                return dict(account if live_account is None else live_account)
            if action == 'preparation' and body.get('method') == 'ping':
                return dict(
                    component=descriptor(),
                    state='RUNNING',
                    account=dict(account),
                    dependency={'ready': True},
                )
            raise AssertionError(f'unexpected rpc: {action} {body}')

        return prepared_sessions.PreparedSession(tmp_path, rpc, account, lambda: True)

    # Case 1: Empty library -> 0 account_status, 0 ping
    calls.clear()
    empty = bobbi_library.searchable_index(make_session())
    assert empty['titles'] == [] and calls == []

    # Case 2: Legacy-only library -> 1 account_status, 0 ping
    legacy = {
        'schema_version': 1,
        'mount_root': '/storage/videos/Clouddrive/CloudDrive',
        'titles': [{
            'key': 'k1', 'kind': 'movie', 'tmdb_id': '42', 'title': 'Legacy',
            'original_title': 'Legacy', 'year': 2024, 'anime': False,
            'sources': [{'key': 's1', 'title': 'Legacy.mkv', 'bytes': 100, 'path': '/115open/Legacy.mkv'}],
        }],
    }
    (tmp_path / 'bobi-library.json').write_text(json.dumps(legacy), encoding='utf-8')
    calls.clear()
    bobbi_library.searchable_index(make_session())
    assert calls == ['account_status']

    # Case 3: Prepared/qualified library -> 1 account_status + 1 ping (was 4 account_status + 1 ping)
    (tmp_path / 'bobi-library.json').unlink()
    prepared = {
        'schema_version': 1,
        'prepared_schema': 2,
        'generation': 5,
        'account': 'fixture',
        'account_scope': account,
        'mount_root': '/storage/videos/Clouddrive/CloudDrive',
        'titles': [{
            'key': 'k2', 'kind': 'movie', 'tmdb_id': '99', 'title': 'Ready',
            'original_title': 'Ready', 'year': 2024, 'anime': False,
            'sources': [{
                'key': 'a' * 64, 'title': 'Ready.mkv', 'bytes': 1024,
                'path': '/115open/Ready.mkv', 'state': 'qualified',
                'prepared_file_id': 'file-99',
                'prepared_account': 'fixture',
                'prepared_version_key': 'b' * 64,
                'prepared_source_info_hash': 'c' * 40,
            }],
        }],
    }
    (tmp_path / 'bobi-prepared.json').write_text(json.dumps(prepared), encoding='utf-8')
    calls.clear()
    res = bobbi_library.searchable_index(make_session())
    assert len(res['titles']) == 1 and res['titles'][0]['tmdb_id'] == '99'
    assert calls == ['account_status', 'preparation']

    # Case 4: Revoked account -> returns empty titles without leaking prepared rows
    calls.clear()
    revoked = bobbi_library.searchable_index(
        make_session(live_account=dict(account_id='115:' + 'b' * 64, epoch=4, authenticated=True))
    )
    assert revoked['titles'] == []
    assert calls.count('account_status') == 1


def test_progressive_search_skips_failure_diagnostic_on_cancel(tmp_path, caplog):
    class CancelledError(RuntimeError):
        code = 'CANCELLED'

    # (a) Explicit error.code == 'CANCELLED' skips diagnostic
    session1 = SourceListSession({}, lambda rows: rows)
    pump1 = ProgressiveSearch(
        session1,
        lambda m: m.submit_task('Canceled', 'jackett', lambda: (_ for _ in ()).throw(CancelledError('aborted'))),
        lambda rows: rows,
        admission=lambda: try_acquire(tmp_path / 'lease1'),
    )
    with caplog.at_level(logging.WARNING, logger='bobbi_core.progressive_search'):
        pump1.start()
        pump1.thread.join(3)
        pump1.cancel()
    assert 'BOBBI-SEARCH-FAILURE' not in caplog.text
    assert session1.status()['providers']['jackett:1']['state'] == 'TIMEOUT'

    # (b) Scope already cancelled when exception raises skips diagnostic
    caplog.clear()
    entered, release = Event(), Event()
    session2 = SourceListSession({}, lambda rows: rows)

    def fail_on_cancel():
        entered.set()
        release.wait(2)
        raise RuntimeError('cancelled-mid-flight')

    pump2 = ProgressiveSearch(
        session2,
        lambda m: m.submit_task('Slow', 'jackett', fail_on_cancel),
        lambda rows: rows,
        admission=lambda: try_acquire(tmp_path / 'lease2'),
    )
    with caplog.at_level(logging.WARNING, logger='bobbi_core.progressive_search'):
        pump2.start()
        assert entered.wait(2)
        pump2.cancel()
        release.set()
        pump2.thread.join(3)
        for f in pump2._futures:
            f.result(2)
    assert 'BOBBI-SEARCH-FAILURE' not in caplog.text

    # (c) Real non-cancelled error STILL logs BOBBI-SEARCH-FAILURE
    caplog.clear()
    session3 = SourceListSession({}, lambda rows: rows)
    pump3 = ProgressiveSearch(
        session3,
        lambda m: m.submit_task('Broken', 'jackett', lambda: (_ for _ in ()).throw(ValueError('real-bug'))),
        lambda rows: rows,
        admission=lambda: try_acquire(tmp_path / 'lease3'),
    )
    with caplog.at_level(logging.WARNING, logger='bobbi_core.progressive_search'):
        pump3.start()
        pump3.thread.join(3)
        pump3.cancel()
    assert 'BOBBI-SEARCH-FAILURE' in caplog.text
    assert 'real-bug' not in caplog.text


def test_router_am6b_streaming_search_bypasses_prepare_catalog():
    spec_obj = importlib.util.spec_from_file_location(
        'router_stream_search_policy_test', ROOT / 'addons/plugin.video.bobbi/lib/router.py'
    )
    router = importlib.util.module_from_spec(spec_obj)
    spec_obj.loader.exec_module(router)

    route = router.ROUTE_BY_ACTION['am6b_streaming_search']
    assert route.bypass_prepare_catalog is True
    assert route.ensure_tmdb is False
    assert route.group == 'am6b_fast'


def test_live_picker_retries_only_an_unsettled_read_on_the_same_session(monkeypatch):
    from lib.clients import bobbi_library as library
    from types import SimpleNamespace
    delays = []
    monkeypatch.setattr(library.time, 'sleep', delays.append)
    monkeypatch.setattr(library, 'load_index', lambda **kw: dict(titles=[dict(sources=[dict(state='qualified')])]))
    session = SimpleNamespace(account='original')
    def available(*steps, cancel=lambda: False):
        replies = iter(steps)
        def read(method, args):
            assert (method, args) == ('ping', {})
            state = next(replies)
            if state == 'timeout':
                raise TimeoutError()
            return dict(state='RUNNING', account='changed' if state == 'changed' else 'original',
                        dependency=dict(state=state, ready=state in ('ready', 'changed')))
        session.call = read
        delays.clear()
        return bool(library.searchable_index(session, cancelled=cancel)['titles'])

    assert available('CHECKING', 'ready') and delays == [.12]
    assert available('timeout', 'UNVERIFIED', 'ready') and delays == [.12, .28]
    assert not available('changed') and not delays
    assert not available('DEPENDENCY_UNAVAILABLE') and not delays
    assert not available('CHECKING', cancel=lambda: bool(delays))
    assert not available('timeout', 'timeout', 'timeout')
