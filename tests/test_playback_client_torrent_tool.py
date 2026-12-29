"""Real stock selection, controlled BT resolver entry and single Kodi handoff."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import RemoteDisconnected
import importlib.util
from pathlib import Path
import sys
from threading import Barrier, get_ident
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import urlencode
from weakref import ref

import pytest

from bobbi_platform import playback_client, paths
from test_standard_product import product, selected
from test_bobbi_torrent_adapter import ROOT, RID, HASH, FILE, MAGNET, Clock, config
from bobbi_torrent import entry
from bobbi_torrent import stock
from bobbi_torrent.backend import BackendError
from bobbi_torrent.stock import Selection, selected_source


def request(**values):
    return dict({'request_id':RID, 'title':'Fixture', 'action':'play_magnet',
                 'selection_policy':'exact', 'magnet':MAGNET}, **values)


def argv(**values):
    query = request(**values)
    action = query.pop('action')
    return ['plugin://plugin.video.bobbi.torrent/' + action, '7', '?' + urlencode(query)]


@pytest.fixture
def surface(product, monkeypatch):
    actor = product.actor
    data = selected(product)
    state = SimpleNamespace(product=product, data=data, opened=[], operations=[], captures=[],
                            backend_config=[], closed=[], current=True)
    state.url = 'http://127.0.0.1:18090/stream/Fixture.mkv?link=' + HASH + '&index=2&play'
    state.monitor = SimpleNamespace(abortRequested=lambda: False)
    state.progress = []
    monkeypatch.setattr(sys.modules['xbmcgui'], 'DialogProgress', lambda: SimpleNamespace(
        create=lambda *args: state.progress.append('create'), update=lambda *args: state.progress.append('update'),
        close=lambda: state.progress.append('close'), iscanceled=lambda: False), raising=False)
    monkeypatch.setattr(sys.modules['xbmcgui'].ListItem, 'setContentLookup',
                        lambda item, lookup: setattr(item, 'lookup', lookup), raising=False)
    monkeypatch.setattr(sys.modules['xbmcgui'].ListItem, 'setMimeType',
                        lambda item, mime: setattr(item, 'mime', mime), raising=False)
    actor.host.check_profile = lambda: state.current
    actor.session.next_loader = None
    product.state.props['bobbi.portable_selection'] = RID

    def call(action, body, **kw):
        assert action == 'standard_playback'
        if not state.current:
            raise OSError('PROFILE_CHANGED')
        state.operations.append(body['operation'])
        return actor.dispatch(body)
    state.call = call
    def capture():
        state.captures.append(True)
        return SimpleNamespace(is_current=lambda: state.current), None, call
    monkeypatch.setattr(playback_client, 'capture_transport', capture)
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(xbmc, 'Monitor', lambda: state.monitor, raising=False)
    monkeypatch.setattr(xbmc, 'LOGWARNING', 3, raising=False)
    monkeypatch.setattr(xbmc, 'LOGINFO', 1, raising=False)
    monkeypatch.setattr(xbmc, 'log', lambda *a: None, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setResolvedUrl=lambda *a: state.opened.append(a)))
    class Download:
        def close(self): state.closed.append('download')
        def __enter__(self): return self
        def __exit__(self, *a): self.close()
    monkeypatch.setitem(sys.modules, 'requests', SimpleNamespace(Session=Download))
    monkeypatch.setattr(entry, 'playback_config',
        lambda cancelled: state.backend_config.append(True) or config())
    monkeypatch.setattr(entry, 'Backend', lambda config: SimpleNamespace(
        close=lambda: state.closed.append('backend')))

    def resolve(resolver, req):
        protocol = resolver.owner.protocol
        proof = protocol.resolve_torrent(RID, req['magnet'], HASH, HASH)
        return dict(info_hash=HASH, file=FILE, url=state.url, resolution=proof)
    monkeypatch.setattr(entry.Resolver, 'resolve', resolve)
    return state


def test_exact_plugin_request_uses_real_owner_and_attaches_once(surface, monkeypatch):
    state = surface
    state.url = state.url.replace('Fixture.mkv', FILE['path'])
    monkeypatch.setattr(sys.modules['xbmcgui'].ListItem, 'setPath',
                        lambda self, url: setattr(self, 'path', url), raising=False)
    Selection(request(), state.call, prepare=True)
    state.product.actor.session.current['subtitle'] = dict(file='/profile/verified.srt')
    entry.main(argv())
    assert state.captures == state.backend_config == [True]
    assert sorted(state.closed) == ['backend', 'download']
    assert [(h, ok) for h, ok, _ in state.opened] == [(7, True)]
    item = state.opened[0][2]
    assert item.getProperty('bobbi.standard.request') == RID
    assert item.getVideoInfoTag().getUniqueID('bobbi_request') == RID
    assert item.subs == ['/profile/verified.srt']
    assert state.operations.count('register') == 1 and 'select' not in state.operations
    row = state.product.actor.session.current
    assert row['state'] == 'submitted' and row['data']['_torrent'] == dict(info_hash=HASH, file=FILE)
    assert row['torrent_origin'] == state.url and item.path == row['data']['url'] != state.url
    state.product.state.url = item.path
    state.product.state.item = item
    state.product.state.playing = True
    state.product.actor.tick()
    assert row['state'] == 'playing'


@pytest.mark.parametrize('reason', ['unreserved', 'other_source', 'account', 'profile', 'request', 'cancelled', 'already_sent'])
def test_same_url_or_window_property_does_not_authorize_an_old_plugin(surface, reason):
    actor = surface.product.actor
    if reason != 'unreserved':
        Selection(request(), surface.call, prepare=True)
    if reason == 'account':
        actor.session.accounts.is_current = lambda _: False
    if reason == 'profile':
        surface.current = False
    if reason == 'request':
        selected(surface.product, 'b')
    if reason == 'cancelled':
        actor.session.retire('CANCELLED')
    if reason == 'already_sent':
        actor.dispatch(dict(operation='register', request_id=RID, data=dict(surface.data,
            url=surface.url, _torrent=dict(info_hash=HASH, file=FILE))))
    entry.main(argv(magnet='magnet:?xt=urn:btih:'+'2'*40) if reason == 'other_source' else argv())
    assert len(surface.opened) == 1 and surface.opened[0][1] is False
    assert not surface.backend_config and surface.captures == [True]
    assert 'register' not in surface.operations


@pytest.mark.parametrize('kind', ['request', 'hash', 'generation', 'locator', 'missing'])
def test_original_hash_and_generation_rechecked_after_buffering(surface, kind):
    ticket = Selection(request(), surface.call, prepare=True)
    proof = ticket.resolve_torrent(RID, MAGNET, HASH, HASH)
    if kind == 'request':
        proof['request_id'] = 'f'*32
    elif kind == 'generation':
        selected(surface.product)
        Selection(request(), surface.call, prepare=True)
    elif kind == 'locator':
        with pytest.raises(BackendError, match='^TORRENT_(SOURCE|SELECTION)_CHANGED$'):
            ticket.resolve_torrent(RID, 'https://other.invalid/torrent', HASH, HASH)
        return
    elif kind == 'hash':
        proof['info_hash'] = '2'*40
    elif kind == 'missing':
        proof = None
    with pytest.raises(BackendError, match='^TORRENT_(SOURCE|SELECTION)_CHANGED$'):
        ticket.validate_torrent_resolution(RID, proof, HASH)
    assert 'register' not in surface.operations


def test_http_receipt_binds_the_selected_locator_and_known_expected_hash(surface):
    url = 'https://fixture.invalid/selected.torrent'
    req = request(action='play_url', url=url)
    req.pop('magnet')
    ticket = Selection(req, surface.call, prepare=True, expected_hash=HASH)
    assert selected_source(url).startswith('transport:')
    with pytest.raises(BackendError, match='^TORRENT_(SOURCE|SELECTION)_CHANGED$'):
        ticket.resolve_torrent(RID, url, '9'*40, '9'*40)
    proof = ticket.resolve_torrent(RID, url, HASH, HASH)
    assert ticket.validate_torrent_resolution(RID, proof, HASH) == selected_source(url)


def test_real_stock_player_runs_controlled_bt_and_preserves_the_manual_file(surface, tmp_path, monkeypatch):
    source = ROOT / 'addons/plugin.video.bobbi/lib/stock_player.py'
    spec = importlib.util.spec_from_file_location('stock_bt_picker', source)
    player = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(player)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_addon_handle=lambda: 7))
    monkeypatch.setattr(paths, '_translated_profile_root', lambda addon: tmp_path / addon)
    raw = tmp_path / 'manual.srt'
    raw.write_text('1\n00:00:01,000 --> 00:00:02,000\n手动字幕\n', encoding='utf8')
    plugin, _, query = argv()
    data = dict(surface.data, _ui_reserved_request=RID, url=plugin+query, info_hash=HASH,
                is_torrent=True, magnet=MAGNET, _manual_subtitle_file=(str(raw), 'phone_upload'))
    instance = player.JacktookPLayer(prepared_session=None, host_call=surface.call)
    instance.run(data)
    assert instance._resolution_answered and len(surface.opened) == 1
    assert surface.progress == ['create', 'update', 'close']
    assert surface.opened[0][2].subs == [str(raw)]
    assert 'subtitle_start' not in surface.operations
    assert surface.operations.count('register') == 1
    assert surface.product.actor.session.current['data']['url'] == surface.url
    assert 'manual.srt' not in plugin + query
    assert sorted(surface.closed) == ['backend', 'download']


@pytest.mark.parametrize('case', ['same', 'legacy', 'hash', 'id', 'path', 'length', 'missing',
                                  'alias', 'size_alias', 'float_alias', 'digest', 'completed', 'start_over'])
def test_history_position_follows_only_the_reselected_torrent_file(surface, monkeypatch, case):
    from bobbi_core.playback_request import torrent_file_identity
    from lib.cinema.frontend_contract import history_digest
    from lib import player

    monkeypatch.setattr(player, 'uuid4', lambda: SimpleNamespace(hex=RID))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_addon_handle=lambda: 7))
    old = dict(FILE)
    if case in ('id', 'path', 'length'):
        old[case] = dict(id=3, path='Other.mkv', length=1234)[case]
    prior_hash = '2'*40 if case == 'hash' else HASH
    digest = history_digest(torrent_file_identity(prior_hash, old['id'], old['path'], old['length']))
    stale = dict(_bt_next_selected={'id': 9}, video_context={'selected': 'stale'}, _owned_next={},
                 prepared_resource_id='old-entry', prepared_version_key='old-key', _manual_subtitles=True,
                 _manual_subtitle_file=('missing.srt', 'phone_upload'), subtitles_path=['old.srt'],
                 stream_subtitles=['old.srt'], manual_audio=True, file_identity='old-file',
                 _bt_current_selected={'id': 9}, _next_transport='bt', _file_resume_position=88,
                 progress=62.5, current_time=100, total_time=160, resume=100)
    record = dict(surface.data, request_id='d'*32, resolved_backend='local_torrserver',
                  info_hash=HASH, file_id=old['id'], torrent_path=old['path'],
                  _torrent=dict(info_hash=prior_hash, file=old), _bt_history_key=digest,
                  _bobbi_resume_percent=62.5, completed=case=='completed', **stale)
    if case == 'legacy':
        record.pop('_bt_history_key')
    elif case == 'missing':
        record.pop('_torrent')
    elif case == 'alias':
        record['file_id'] = 9
    elif case == 'size_alias':
        record['torrent_file_bytes'] = old['length'] + 1
    elif case == 'float_alias':
        record['torrent_file_bytes'] = float(old['length'])
    elif case == 'digest':
        record['_bt_history_key'] = 'f'*64
    elif case == 'start_over':
        record['_bobbi_start_over'] = True
    matching = case in ('same', 'legacy')
    if not matching:
        record.update(_resume_offset_seconds=100, simkl_resume_progress=30,
                      trakt_resume_progress=40, nuvio_resume_percent=50)

    def resolve(data, *, playback_client):
        assert not stale.keys() & data.keys()  # No stale expected_file in a newly generated URL.
        root, _, query = argv()
        return dict(data, url=root+query)

    def call(action, body, **kw):
        if action == 'status':
            return dict(playback_adapter='standard')
        if action == 'account_status':
            return surface.data['_account']
        return surface.call(action, body)

    assert player.play_selection(record, resolve, client=SimpleNamespace(host_call=call))
    (_, ok, item), = surface.opened
    assert ok and not item.subs and item.getProperty('bobbi.standard.request') == RID
    assert item.getProperty('StartPercent') == ('62.5' if matching else '')
    assert item.getProperty('StartOffset') == ('' if matching else '0')
    current = surface.product.actor.session.current['data']
    assert not stale.keys() & current.keys()
    assert current['_torrent'] == dict(info_hash=HASH, file=FILE)
    if not matching:
        assert current['_bobbi_start_over'] is True
        assert not {'_bobbi_resume_percent', '_resume_offset_seconds', 'trakt_resume_progress',
                    'nuvio_resume_percent', 'simkl_resume_progress'} & current.keys()
    assert surface.operations.count('register') == 1 and record['request_id'] == 'd'*32


@pytest.mark.parametrize('interrupt, busy', [(False, False), (False, True), (True, False),
                                             ('sources', False), ('cancel', False)])
def test_progressive_tv_picker_keeps_adapter_request_without_helper_pairing(surface, monkeypatch, interrupt, busy):
    """Exercise the real manual window, inline stock resolver and resident reservation."""
    monkeypatch.syspath_prepend(str(ROOT/'addons/plugin.video.bobbi'))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_addon_handle=lambda: 7))
    monkeypatch.setitem(sys.modules, 'lib.clients.owned_sources', SimpleNamespace(OwnedFile=type('OwnedFile',(),{}), play_selected=None))
    monkeypatch.setitem(sys.modules, 'lib.clients.catalog_providers', SimpleNamespace(provider_for=lambda src: None))
    monkeypatch.setitem(sys.modules, 'lib.utils.player.next_source_picker', SimpleNamespace(watch_submission=lambda *args: None))
    # The pasted-magnet tests import this module with their own xbmcgui.
    # Capture the current product fixture exactly once, like a stock invocation.
    spec = importlib.util.spec_from_file_location('stock_torrent_picker', ROOT/'addons/plugin.video.bobbi/lib/portable.py')
    picker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(picker)
    monkeypatch.setattr(picker, 'local_client', lambda: pytest.fail('Configured BT must not require a helper'))
    monkeypatch.setattr(picker, 'uuid4', lambda: SimpleNamespace(hex=RID))
    monitors = []
    monkeypatch.setattr(picker.xbmc, 'Monitor', lambda: monitors.append(True) or surface.monitor)
    item = SimpleNamespace(type='Torrent', guid='provider:one', title='Fixture S01E02', url=MAGNET, infoHash=HASH, debridType='')
    root, _, query = argv(season='1', episode='2', release_title=item.title)
    account = surface.data['_account']
    events = []
    reads = []
    def call(action, body, *, timeout=3):
        if action=='account_status':
            return account
        if body['operation']=='select':
            return {'request_id':RID}
        if body['operation']=='subtitle_start':
            return {'state':'pending'}
        if busy and body['operation']=='torrent_current' and events:
            reads.append((deepcopy(body), timeout))
            if len(reads) == 1:
                raise RemoteDisconnected()
        return surface.call(action,body)
    monkeypatch.setattr(picker,'call',call)
    def progress():
        return SimpleNamespace(create=lambda *a: events.append('show'), update=lambda *a: None,
            iscanceled=lambda:interrupt is True, close=lambda: events.append('close'))
    monkeypatch.setattr(sys.modules['xbmcgui'], 'DialogProgress', progress)
    win = SimpleNamespace(_selection_locked=False, item_information={'title':'Fixture', 'mode':'tv',
        'tv_data':{'season':1,'episode':2}}, position=1, close=lambda:None, setProperty=lambda *a: None,
        _ensure_playback_info=lambda src: dict(url=root+query, info_hash=HASH, magnet=MAGNET, is_torrent=True),
        source_session=SimpleNamespace(reopen=lambda:events.append('retry'),cancel=lambda:None),
        source_pump=SimpleNamespace(cancel=lambda:None))
    win._run_progressive_window=lambda: picker.queue_selected(win,item) if not events else None
    if interrupt is True:
        # A stop request can arrive while the backend is reading its first metadata.
        monkeypatch.setattr(entry.Resolver,'resolve',lambda self,req:self.owner.active())
    elif interrupt:
        answer = 2 if interrupt == 'cancel' else 0
        monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog',
                            lambda: SimpleNamespace(yesnocustom=lambda *a, **kw: answer), raising=False)
        monkeypatch.setattr(entry.Resolver, 'resolve',
                            lambda self, req: self.owner.wait_for_buffer({'wait_reason': 'deadline'}))
    assert picker.manual_modal(win, None) is (not interrupt)
    assert len(monitors) == 2  # One picker and one resolver, including every cancellation probe.
    assert events == (['show','close','retry'] if interrupt in (True, 'sources') else ['show','close'])
    assert surface.operations.count('torrent_reserve') == 1
    assert surface.operations.count('cancel') == int(bool(interrupt))
    assert surface.operations.count('register') == len(surface.opened) == int(not interrupt)
    if busy:
        assert reads[0][0] == reads[1][0] and reads[0][1] == 3 and 0 < reads[1][1] < 3
    if not interrupt:
        assert surface.opened[0][2].path == surface.url
        assert surface.product.actor.session.current['data']['_torrent']==dict(info_hash=HASH,file=FILE)


@pytest.mark.parametrize('case, expected, attempts', [
    ('exhausted', 'TORRENT_OWNERSHIP_UNAVAILABLE', 3),
    ('deadline', 'TORRENT_OWNERSHIP_UNAVAILABLE', 1),
    ('late_first', 'TORRENT_OWNERSHIP_UNAVAILABLE', 1),
    ('late', 'TORRENT_OWNERSHIP_UNAVAILABLE', 2),
    ('rejected', 'TORRENT_OWNERSHIP_UNAVAILABLE', 1),
    ('runtime', 'TORRENT_OWNERSHIP_UNAVAILABLE', 1),
    ('profile', 'TORRENT_OWNERSHIP_UNAVAILABLE', 1),
    ('runtime_after_reset', 'TORRENT_OWNERSHIP_UNAVAILABLE', 2),
    ('back', 'TORRENT_CANCELLED', 1),
    ('back_during_read', 'TORRENT_CANCELLED', 2),
    ('back_during_pause', 'TORRENT_CANCELLED', 2),
    ('abort', 'TORRENT_ABORTED', 1),
    ('replaced', 'TORRENT_SUPERSEDED', 1),
    ('generation', 'TORRENT_SELECTION_CHANGED', 2),
    ('other_account', 'TORRENT_SELECTION_CHANGED', 2),
    ('other_request', 'TORRENT_SELECTION_CHANGED', 2),
    ('other_source', 'TORRENT_SELECTION_CHANGED', 2),
    ('empty', 'TORRENT_SELECTION_CHANGED', 2),
])
def test_owner_rechecks_stop_on_expiry_revocation_and_mismatch(surface, monkeypatch, case, expected, attempts):
    clock, reads = Clock(), []
    def sleep(seconds):
        clock.now += seconds
    monkeypatch.setattr(stock, 'monotonic', clock)
    monkeypatch.setattr(stock, 'sleep', sleep)
    def call(action, body, *, timeout=3):
        if body['operation'] != 'torrent_current':
            return surface.call(action, body)
        reads.append((deepcopy(body), timeout))
        if len(reads) == 1:
            if case == 'rejected':
                raise ValueError('Local service rejected request')
            if case == 'runtime':
                raise OSError('RUNTIME_INSTANCE_CHANGED')
            if case == 'profile':
                raise OSError('PROFILE_CHANGED')
            if case == 'late_first':
                clock.now += 3
                return surface.call(action, body)
            if case == 'abort':
                surface.monitor.abortRequested = lambda: True
            if case == 'replaced':
                surface.product.state.props['bobbi.portable_selection'] = 'f' * 32
            if case == 'deadline':
                clock.now += 3
                raise TimeoutError()
            clock.now += 1
            raise URLError(ConnectionResetError())
        if case == 'runtime_after_reset':
            raise OSError('RUNTIME_INSTANCE_CHANGED')
        if case in ('exhausted', 'back_during_pause'):
            raise OSError('Local service temporarily unavailable')
        result = surface.call(action, body)
        if case == 'generation':
            result['generation'] += 1
        if case == 'other_account':
            result['account']['epoch'] += 1
        if case == 'other_request':
            result['request_id'] = 'b' * 32
        if case == 'other_source':
            result['selection_identity'] = 'bt:' + 'b' * 40
        if case == 'empty':
            return {}
        if case == 'late':
            clock.now += 2
        return result
    selection = Selection(request(), call, prepare=True)
    owner = entry.Owner(RID, selection)
    owner.cancel_probe = lambda: (case == 'back' and bool(reads) or
                                  case == 'back_during_pause' and clock.now > 1.05 or
                                  case == 'back_during_read' and len(reads) == 2)
    with pytest.raises(BackendError) as raised:
        owner.active()
    assert raised.value.code == expected
    if expected == 'TORRENT_OWNERSHIP_UNAVAILABLE':
        assert raised.value.category != 'superseded' and raised.value.diagnostic['stage'] == 'binding'
    assert len(reads) == attempts
    assert reads[0][1] == 3 and all(body == reads[0][0] for body, _ in reads)
    if len(reads) >= 2:
        assert 0 < reads[1][1] <= 2
    if len(reads) == 3:
        assert 0 < reads[2][1] < reads[1][1]
    assert surface.operations.count('torrent_reserve') == 1 and 'register' not in surface.operations


@pytest.mark.parametrize('step', ['resolve', 'validate', 'register', 'submitted', 'cancel', 'back'])
def test_later_reserved_read_can_recover_again_without_replaying_any_write(surface, step):
    reads = []
    interrupt_at = 2 if step == 'submitted' else 1
    def call(action, body, *, timeout=3):
        if body['operation'] == 'torrent_current':
            reads.append((dict(body), timeout))
            if len(reads) == interrupt_at:
                raise RemoteDisconnected()
        return surface.call(action, body)
    selection = Selection(request(), call, prepare=True)
    owner = entry.Owner(RID, selection)
    proof = dict(generation=selection.reserved['generation'], request_id=RID,
                 selection_identity=selection.source, info_hash=HASH)
    result = dict(url=surface.url, info_hash=HASH, file=FILE, resolution=proof)
    if step == 'resolve':
        assert selection.resolve_torrent(RID, MAGNET, HASH, HASH) == proof
    elif step == 'validate':
        assert selection.validate_torrent_resolution(RID, proof, HASH) == selection.source
    elif step == 'cancel':
        assert selection.cancel()
    elif step == 'back':
        owner.cancel_probe = lambda: len(reads) == 2
        with pytest.raises(BackendError, match='TORRENT_CANCELLED'):
            selection.register(result)
        assert 'register' not in surface.operations
        return
    else:
        selection.register(result)
        assert selection.reserved['state'] == 'submitted'
    assert surface.operations.count('register') == int(step in ('register', 'submitted'))
    assert surface.operations.count('cancel') == int(step == 'cancel')
    assert sum(timeout < 3 for _, timeout in reads) == 1
    assert all(body == reads[0][0] for body, _ in reads)
    interrupt_at = len(reads) + 1
    if step == 'cancel':
        with pytest.raises(BackendError, match='TORRENT_SELECTION_CHANGED'):
            owner.active()
    else:
        assert owner.active() == selection.reserved
    assert len(reads) == interrupt_at + 1
    assert surface.operations.count('register') == int(step in ('register', 'submitted'))
    assert surface.operations.count('cancel') == int(step == 'cancel')


def test_concurrent_observers_retry_their_own_unchanged_read_on_their_calling_thread(surface):
    barrier, reads = Barrier(2), {}
    def call(action, body, *, timeout=3):
        if body['operation'] == 'torrent_current':
            observations = reads.setdefault(get_ident(), [])
            observations.append((deepcopy(body), timeout))
            if len(observations) == 1:
                barrier.wait(2)
                body['request_id'] = 'b' * 32
                raise RemoteDisconnected()
            if len(observations) == 2:
                raise URLError(TimeoutError())
        return surface.call(action, body)
    selection = Selection(request(), call, prepare=True)
    owner = entry.Owner(RID, selection)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(owner.active) for _ in range(2)]
        assert all(job.result(3) == selection.reserved for job in jobs)
    assert len(reads) == 2
    for observations in reads.values():
        assert len(observations) == 3 and 0 < observations[2][1] < observations[1][1] < observations[0][1] == 3
        assert all(body == dict(operation='torrent_current', request_id=RID, selection_identity=selection.source)
                   for body, _ in observations)
    assert surface.operations == ['torrent_reserve', 'torrent_current', 'torrent_current']


@pytest.mark.parametrize('switch', [False, True])
def test_loopback_retry_keeps_the_original_profile_and_resident_owner_thread(product, tmp_path, switch):
    from bobbi_platform.host import Host
    selected(product)
    profile, observed = ['A'], []
    binding = paths.ProfileBinding(lambda addon: tmp_path / profile[0] / addon)
    host = Host(binding.root(), profile_current=binding.is_current)
    host.accounts = product.actor.session.accounts
    def dispatch(body):
        observed.append((body['operation'], get_ident()))
        if len(observed) == 2:
            if switch:
                profile[0] = 'B'
            raise OSError('temporary owner error')
        return product.actor.dispatch(body)
    host.bind_owner(dispatch)
    host.runtime.start()
    try:
        call = playback_client.capture(binding=binding).host_call
        def observe():
            selection = Selection(request(), call, prepare=True)
            window = SimpleNamespace(getProperty=lambda key: RID if key == 'bobbi.portable_selection' else '')
            owner = entry.Owner(RID, selection, window, SimpleNamespace(abortRequested=lambda: False))
            return owner.active()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(observe)
            for _ in range(2 if switch else 3):
                assert host._owner_wake.wait(2)
                host._owner_wake.clear()
                host.tick()
            if switch:
                with pytest.raises(BackendError, match='TORRENT_OWNERSHIP_UNAVAILABLE'):
                    result.result(2)
                profile[0] = 'A'
                assert not binding.is_current()
            else:
                assert result.result(2)['request_id'] == RID
        assert observed == [('torrent_reserve', get_ident())] + [('torrent_current', get_ident())] * (1 if switch else 2)
    finally:
        host.close()


@pytest.mark.parametrize('operation', ['torrent_reserve', 'register', 'cancel'])
def test_lost_write_reply_never_replays_the_command(surface, operation):
    def call(action, body, **kwargs):
        reply = surface.call(action, body)
        if body['operation'] == operation:
            raise RemoteDisconnected()
        return reply
    with pytest.raises(BackendError, match='TORRENT_OWNERSHIP_UNAVAILABLE'):
        selection = Selection(request(), call, prepare=True)
        owner = entry.Owner(RID, selection)
        if operation == 'cancel':
            owner.protocol.cancel()
        else:
            proof = selection.resolve_torrent(RID, MAGNET, HASH, HASH)
            owner.protocol.register(dict(url=surface.url, info_hash=HASH, file=FILE, resolution=proof))
    assert surface.operations.count(operation) == 1


def test_selection_does_not_keep_its_window_owner_alive(surface):
    attempts = []
    def call(action, body, **kwargs):
        if body['operation'] == 'torrent_current':
            attempts.append(body)
            raise RemoteDisconnected()
        return surface.call(action, body)
    selection = Selection(request(), call, prepare=True)
    owner = entry.Owner(RID, selection)
    reference = ref(owner)
    del owner
    assert reference() is None
    with pytest.raises(BackendError, match='TORRENT_OWNERSHIP_UNAVAILABLE'):
        selection.owned_state(RID)
    assert len(attempts) == 1
