"""Exercise stock selection through a loopback MatriX-compatible HTTP fixture."""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread, enumerate as threads
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from test_bobbi_torrent_adapter import (Clock, FakeOwner, Response, Session, FILE, HASH, RID,
                                       config, request, status)
from bobbi_torrent import entry
from bobbi_torrent.backend import Backend, BackendError
from bobbi_torrent.opening import MIB
from bobbi_torrent.resolver import Resolver


@pytest.mark.parametrize('case', ['healthy', 'short_head', 'short_tail', 'empty', 'always_short',
                                  'changed', 'hash', 'cancel', 'wrong_range', 'wrong_total', 'wrong_length'])
def test_stock_opens_only_after_exact_selected_bytes(monkeypatch, case):
    # Mirror cold selections with only a small part of the first MiB delivered.
    length = 374498736
    row = dict(FILE, length=length)
    calls, operations, logs, props = [], [], [], {}
    progress = SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
                               close=lambda: None, iscanceled=lambda: False)
    window = SimpleNamespace(getProperty=lambda key: props.get(key, ''), setProperty=props.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda *_: window, DialogProgress=lambda: progress))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False),
        executeJSONRPC=lambda _: '{"result":{"value":524288}}',
        LOGINFO=1, log=lambda line, level: logs.append(line)))

    def host(action, body):
        assert action == 'standard_playback'
        assert body['operation'] in ('torrent_reserve', 'torrent_current')
        return dict(state='selected', request_id=RID, generation=1,
                    account={}, selection_identity=body['selection_identity'])

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def reply(self, data):
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            op = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            operations.append(op['action'])
            selected = status(dict(row, id=3) if calls and case == 'changed' else row)
            if calls and case == 'hash':
                selected['hash'] = '2' * 40
            self.reply(json.dumps(selected).encode())

        def do_GET(self):
            if self.path == '/echo':
                return self.reply(b'MatriX.147')
            start, end = map(int, self.headers['Range'][6:].split('-'))
            operations.append('range')
            calls.append((start, end, self.path, self.headers.get('Authorization')))
            total = length + int(case == 'wrong_total' and len(calls) == 2)
            offset = start + int(case == 'wrong_range' and len(calls) == 2)
            size = end - start + 1
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {offset}-{end}/{total}')
            self.send_header('Content-Length', str(size - int(case == 'wrong_length')))
            self.end_headers()
            if case in ('empty', 'wrong_length') or total != length or offset != start:
                return
            if case == 'always_short' or (case == 'short_tail' and end == length-1 and len(calls) == 2):
                size = 32768
            elif case not in ('healthy', 'short_tail') and len(calls) == 1:
                size = 32768
            self.wfile.write(bytes(size))

    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as server:
        service = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        service.start()
        endpoint = f'http://127.0.0.1:{server.server_port}'
        monkeypatch.setattr(entry, 'playback_config', lambda **_: config(
            endpoint=endpoint, buffering_seconds=5, auth=dict(username='test', password='test')))
        query = request()
        action = query.pop('action')
        data = dict(request_id=RID, info_hash=HASH, _account={},
                    url=f'plugin://plugin.video.bobbi.torrent/{action}?{urlencode(query)}')

        def run():
            return entry.resolve_for_stock(data, host, lambda: case == 'cancel' and operations.count('get') == 2)

        try:
            if case in ('healthy', 'short_head', 'short_tail'):
                result = run()
                assert result['_torrent'] == dict(info_hash=HASH, file=row)
                assert result['url'] == endpoint + calls[0][2]
                report = json.loads(logs[-1].split(' detail=')[1])
                assert report['selected_opening_bytes'] == 2*MIB
                assert {name: span['resume_offset'] for name, span in report['ranges'].items()
                        if 'resume_offset' in span} == ({} if case == 'healthy' else {case[6:]: 32768})
                sequence = ['add', 'get', 'range', 'range', 'get']
                if case != 'healthy':
                    at = 3 if case == 'short_head' else 4
                    sequence[at:at] = ['get', 'range']
                assert operations == sequence
            else:
                with pytest.raises(BackendError) as error:
                    run()
                assert error.value.category == {'changed': 'selected_file_missing',
                                                'hash': 'source_identity_mismatch',
                                                'cancel': 'cancelled'}.get(case, 'preload_error')
        finally:
            server.shutdown()
            service.join()
    assert operations.count('add') == 1
    assert len({(path, auth) for _, _, path, auth in calls}) == 1 and calls[0][-1] is None
    assert not any(t.name in ('bobbi-selected-file-opening', 'bobbi-control-io') for t in threads())
    expected = [(0, MIB-1)]
    if case in ('short_head', 'always_short', 'wrong_range', 'wrong_total'):
        expected.append((32768, MIB-1))
    if case in ('healthy', 'short_head', 'short_tail'):
        expected.append((length-MIB, length-1))
    if case == 'short_tail':
        expected.append((length-MIB+32768, length-1))
    assert [(start, end) for start, end, *_ in calls] == expected


def test_resume_recheck_does_not_extend_the_deadline_or_replay_after_decline():
    clock, prompts = Clock(), []
    owner = FakeOwner(clock)
    owner.wait_for_buffer = lambda detail: prompts.append(detail['wait_reason']) or False
    row = dict(FILE, length=324083158)
    head = Response(bytes(32768), 206)
    head.headers = {'Content-Range': f'bytes 0-{MIB-1}/{row["length"]}', 'Content-Length': str(MIB)}
    media = Session([head])
    backend = Backend(config(), Session([]), clock, media_session_factory=lambda: media)

    def status_at_deadline(info_hash, deadline, active):
        assert info_hash == HASH and deadline == 2
        clock.now = deadline
        raise BackendError('TORRENT_CONTROL_DEADLINE')

    backend.status = status_at_deadline
    resolver = Resolver(backend, owner, Session([]), clock)
    with pytest.raises(BackendError, match='TORRENT_BUFFER_TIMEOUT'):
        resolver._seekable_opening(HASH, row, 2, lambda *_: None)
    assert prompts == ['deadline'] and clock() == 2
    assert head.closed and media.closed and len(media.calls) == 1
    assert not any(t.name in ('bobbi-selected-file-opening', 'bobbi-control-io') for t in threads())
