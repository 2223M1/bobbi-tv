"""Real search, picker and consent on a local fake Host, without starting any provider."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from bobbi_core.capabilities import descriptor
from bobbi_core.public_torrent import source_origin
from bobbi_platform import prepared_sessions, runtime, source_libraries
from bobbi_platform.prepared_sessions import capture as capture_session
from lib import portable
from lib.domain.torrent import TorrentStream
from lib.gui import custom_dialogs, source_select
from test_ce2089_shared_search import shared
from test_ce2095_picker_startup import build
from test_cinema_return_anchor import scene


@pytest.mark.parametrize('case', ['busy_window', 'busy_search', 'both_busy', 'changed_account',
                                  'guest', 'unknown_account', 'unbound_origin'])
def test_a_real_click_reuses_the_search_capture_without_adopting_another_account(
        shared, scene, monkeypatch, case):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi.torrent/lib'))
    calls, receipts = [], []
    scope = dict(account_id='115:' + 'a' * 64, epoch=3, authenticated=True)
    if case == 'guest':
        scope.update(account_id='', authenticated=False)
    phase = 'search'

    def call(action, body, timeout=3):
        calls.append((phase, body.get('method', body.get('operation', action))))
        if action == 'account_status':
            if (phase == 'search' and case in ('busy_search', 'both_busy')
                    or phase == 'window' and case in ('busy_window', 'both_busy')):
                raise TimeoutError('private fixture')
            return dict(scope)
        if action == 'preparation':
            assert body['method'] == 'ping' and body['account'] == scope
            return dict(component=descriptor(), state='RUNNING', account=dict(scope), dependency={'ready': True})
        assert action == 'standard_playback' and body['operation'] == 'select'
        receipts.append(body)
        return dict(request_id=body['request_id'])

    monkeypatch.setattr(runtime, 'bind_call', lambda _: call)
    monkeypatch.setattr(prepared_sessions, 'capture', capture_session)
    monkeypatch.setattr(source_libraries, 'capture_context', lambda binding=None:
                        SimpleNamespace(binding=binding, reader=None, source=None) if binding else None)
    monkeypatch.setattr(source_select, '_native_source_matches', lambda _: True)
    monkeypatch.setattr(portable, '_playing_request', lambda: '')
    session, pump = build(shared)
    btih = 'b' * 40
    magnet = 'magnet:?xt=urn:btih:' + btih + ''.join(
        '&tr=' + quote(f'udp://tracker{i}.example.org:80/announce', safe='') for i in range(18))
    card = TorrentStream(title='Fixture S01E01 2160p', type='Torrent', size=3023735232, indexer='Jackett',
                         url=magnet, infoHash=btih, publicBtOrigin=source_origin('knaben', magnet))
    assert portable.offline_115_source(card) == (btih, magnet, '', 'knaben')
    if case == 'unbound_origin':
        card.url += '&dn=changed'
    session.publish(session.epoch, 'fixture', [card])

    def select(window, show):
        nonlocal phase
        phase = 'click'
        if case == 'changed_account':
            scope['epoch'] += 1
        window.list_sources = [card]
        window._source_cursor = lambda: (session.key(card), 0)
        window.onClick(1000)
        return bool(receipts)

    monkeypatch.setattr(portable, 'manual_modal', select)
    media = dict(mode='tv', ids={'tmdb_id': 123}, tv_data=dict(season=1, episode=1))
    if case == 'unknown_account':
        media['_account'] = None
    phase = 'window'
    try:
        custom_dialogs.source_select(media, 'source_select.xml', [card], session, pump,
                                     playback_client=session.indexed_transport[1])
    finally:
        pump.cancel()
    assert calls.count(('search', 'account_status')) == 1
    assert calls.count(('window', 'account_status')) == int(case in ('busy_search', 'both_busy'))
    assert not any(phase != 'click' and operation == 'ping' for phase, operation in calls)
    if case == 'changed_account':
        assert not receipts and ('click', 'ping') not in calls
    else:
        expected = case in ('busy_window', 'busy_search')
        assert len(receipts) == 1 and bool(receipts[0].get('offline_115')) is expected
        assert calls.count(('click', 'ping')) == int(expected)
        assert bool(receipts[0].get('local_bt')) is (case == 'unbound_origin')
