"""Synthetic 127.0.0.1-only ShareLib protocol and picker tests."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import sys
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/plugin.video.bobbi'))
from bobbi_core import sharelib_api as api, sharelib_catalog as catalogue
from bobbi_core.search_completion import provider_diagnostics
from lib.cinema.source_presentation import search_status


SPEC = dict(tmdb_id=123, mode='movies', year=2024,
            aliases=['Test Movie', 'Second Name', 'Third Name'])
COUNTS = dict(planned=2, succeeded=0, failed=2, skipped=0, timed_out=0, stale=0, truncated=1)
SENTINEL = 'private-sentinel: https://reserved.invalid/path?secret=hidden'


@pytest.fixture(autouse=True)
def isolate_hot_cache():
    catalogue.clear_global_sharelib_cache()
    yield
    catalogue.clear_global_sharelib_cache()


@contextmanager
def loopback(replies):
    calls = []
    def reply(handler):
        path = urlsplit(handler.path).path
        index = len(calls)
        calls.append((handler.command, path))
        status, body, extra = replies[min(index, len(replies) - 1)]
        handler.send_response(status)
        handler.send_header('Content-Length', str(len(body) + extra))
        handler.send_header('Connection', 'close')
        handler.end_headers()
        handler.wfile.write(body)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        do_GET = do_POST = reply
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        worker.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            worker.join(timeout=1)


def client(tmp_path, port, monkeypatch, *, with_key=True, endpoint='https://fixture.invalid'):
    wire = build_opener(ProxyHandler({}), api.NoRedirect())
    class Opener:
        def open(self, request, timeout):
            target = urlsplit(request.full_url)
            assert target.netloc == urlsplit(endpoint).netloc
            return wire.open(Request('http://127.0.0.1:%d%s%s' % (
                port, target.path, ('?' + target.query) if target.query else ''),
                data=request.data, headers=dict(request.header_items()),
                method=request.get_method()), timeout=timeout)
    if with_key:
        monkeypatch.setattr(api.Client, '_key', lambda self: object())
        monkeypatch.setattr(api, 'sign_payload', lambda key, payload: b'fixture-only')
    else:
        def missing(self):
            raise api.ShareLibError('AUTH_KEY_MISSING')
        monkeypatch.setattr(api.Client, '_key', missing)
    tmp_path.mkdir(parents=True, exist_ok=True)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    api.atomic_json(tmp_path / 'session.json', dict(deviceId='test-device',
        accessToken='fixture-access', refreshToken='fixture-refresh',
        accessExpiresAt=expires, refreshExpiresAt=expires))
    return api.Client(state=tmp_path, endpoint=endpoint, opener=Opener())


def search(client, spec=None):
    events = []
    result = catalogue.search(spec or SPEC, time.monotonic() + 3, lambda: False,
        state=client.root, client=client, diagnostic=events.append)
    receipt = asdict(result.completion)
    providers = {'sharelib': dict(state=result.completion.state, count=len(result), completion=receipt)}
    return result, events, providers


GOOD = b'{"success":true,"data":{"items":[],"pagination":{"total":0}}}'


@pytest.mark.parametrize('status,body,extra,key,reason,issue,text,calls', [
    (403, SENTINEL.encode(), 0, True, 'HTTP_403', 'access', '无法打开，请检查权限', 2),
    (429, SENTINEL.encode(), 0, True, 'HTTP_429', 'rate', '服务限流', 1),
    (503, SENTINEL.encode(), 0, True, 'HTTP_503', 'service', '服务暂不可用', 1),
    (200, b'invalid ' + SENTINEL.encode(), 0, True, 'RESPONSE_SCHEMA', 'response', '加载失败，请换源', 2),
    (200, b'{"success":true,"data":{"items":{}}}', 0, True, 'RESPONSE_SCHEMA', 'response', '加载失败，请换源', 2),
    (200, GOOD, 0, False, 'AUTH_KEY_MISSING', 'auth', '连接失败，请检查权限', 0),
    (200, GOOD, 9, True, 'NETWORK_SHORT_READ', 'network', '连接中断，请重试', 1),
])
def test_same_counters_do_not_erase_specific_safe_failure(tmp_path, monkeypatch,
        status, body, extra, key, reason, issue, text, calls):
    with loopback([(status, body, extra)]) as (port, observed):
        local = client(tmp_path, port, monkeypatch, with_key=key)
        result, events, providers = search(local)
    assert observed == [('GET', '/videos/search')] * calls
    assert not result and result.completion.state == 'FAILED'
    assert {k: asdict(result.completion)[k] for k in COUNTS} == COUNTS
    note = search_status(providers, False)[1]
    public = provider_diagnostics(providers)
    print(f'HTTP {status}, wire GET {calls}, outcomes {COUNTS}, cause {reason}')
    assert text in note and public[0]['completion']['sharelib_issue'] == issue
    second = 'CATALOGUE_RETRY_LATER' if calls == 1 else reason
    assert events == [dict(stage='main', state='UNAVAILABLE', reason=cause) for cause in (reason, second)]
    for marker in (SENTINEL, 'fixture-access', 'fixture-refresh', 'https://', 'hidden', 'Test Movie'):
        assert marker not in json.dumps([public, events, note], ensure_ascii=False)


@pytest.mark.parametrize('from_directory', [False, True])
def test_planned_truncation_with_success_is_not_failure(tmp_path, monkeypatch, from_directory):
    with loopback([(200, GOOD, 0)]) as (port, calls):
        local = client(tmp_path, port, monkeypatch)
        spec = SPEC
        if from_directory:
            with catalogue._cache(local.root) as cache, cache.db:
                cache.db.execute("INSERT INTO maintenance VALUES('directory', ?)", ('{"truncated":true}',))
            spec = dict(SPEC, aliases=SPEC['aliases'][:2])
        result, events, providers = search(local, spec)
    assert calls == [('GET', '/videos/search')] * 2 and not events
    assert result.completion.succeeded == 2 and result.completion.failed == 0
    assert result.completion.truncated == 1
    assert search_status(providers, False) == ('未找到匹配片源', '', '1 个来源仅返回部分结果')


def test_mixed_failure_codes_stay_generic(tmp_path, monkeypatch):
    with loopback([(403, b'', 0), (429, b'', 0)]) as (port, calls):
        result, events, providers = search(client(tmp_path, port, monkeypatch))
    assert len(calls) == 2 and result.completion.failed == 2
    assert {e['reason'] for e in events} == {'HTTP_403', 'HTTP_429'}
    assert search_status(providers, False)[1] == '共享目录查询失败'


def test_untrusted_reason_strings_are_not_projected():
    record = {'sharelib': dict(state='FAILED', count=0, completion=dict(failed=2, sharelib_issue=SENTINEL))}
    assert search_status(record, False)[1] == '共享目录查询失败'
    assert 'sharelib_issue' not in provider_diagnostics(record)[0]['completion']
