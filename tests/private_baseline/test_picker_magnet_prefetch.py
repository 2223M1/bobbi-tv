"""Use the real search worker, TorrentStream and public-source admission."""
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from test_ce2089_shared_search import shared
from test_ce2095_picker_startup import build, join


@pytest.mark.parametrize('case', ['stream', 'final', 'private', 'guest', 'headless', 'file_index', 'expired',
                                  'cache', 'lost_ack', 'public_magnet'])
def test_prefetch_is_after_publication_once_for_the_captured_public_picker(shared, monkeypatch, case):
    from bobbi_core.public_torrent import source_origin
    from bobbi_platform import prepared_sessions
    from lib.domain.torrent import TorrentStream
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi.torrent/lib'))
    link = 'magnet:?xt=urn:btih:' + 'b' * 40
    source = TorrentStream(title='Fixture S01E01', type='Torrent', indexer='Jackett',
        infoHash='b' * 40, url=link, publicBtOrigin=source_origin('acgrip', link))
    if case == 'private':
        source.publicBtOrigin = ''
    if case == 'public_magnet':
        source.publicBtOrigin, source.indexer = '', 'public'
    if case == 'file_index':
        source.stremioMetadata = dict(fileIdx=1)
    started, finish, calls, log = Event(), Event(), [], []
    monkeypatch.setattr(shared.search, 'kodilog', lambda msg, **_: log.append(msg))
    def request(method, body, timeout):
        calls.append((method, body, timeout, get_ident()))
        started.set()
        assert finish.wait(2)
        if case == 'expired' or case == 'lost_ack' and len(calls) == 1:
            raise TimeoutError()
        if case == 'lost_ack':
            return dict(state='accepted', queued=False, active=True)
        return dict(state='accepted', queued=True)
    captured = SimpleNamespace(account=dict(authenticated=case != 'guest'), call=request)
    monkeypatch.setattr(prepared_sessions, 'capture', lambda **_: captured)
    def submit(manager, *args, **kwargs):
        if case == 'cache':
            manager.result_cache.get = lambda *_: [source]
        def produce(publish):
            assert case != 'cache'
            if case == 'stream':
                assert publish([source])
            return [source]
        manager.submit_task('Public', 'public', produce, _progressive=True)
    monkeypatch.setattr(shared.search, '_submit_search_tasks_managed', submit)
    session, pump = build(shared)
    if case != 'headless':
        pump.window_current = lambda: True
    pump.start()
    try:
        eligible = case in ('stream', 'final', 'expired', 'cache', 'lost_ack', 'public_magnet')
        if eligible:
            assert started.wait(2)
            assert session.snapshot()['entries']  # Still waiting on IPC. The first card is visible.
        finish.set()
        join(pump)
        if eligible:
            method, body, timeout, thread = calls[0]
            assert [c[2] for c in calls] == ([.1, .2] if case in ('lost_ack', 'expired') else [.1])
            assert method == 'magnet_prefetch' and timeout <= .1 and thread != get_ident()
            assert body == dict(media=dict(tmdb_id=123, kind='tv', season=1, episode=1, title='Fixture',
                                           release_title='Fixture S01E01', anime=False))
        else:
            assert not calls
        assert sum('MAGNET_PREFETCH' in line for line in log) == int(eligible and case != 'expired')
        assert session.snapshot()['entries']
    finally:
        finish.set()
        pump.cancel()
