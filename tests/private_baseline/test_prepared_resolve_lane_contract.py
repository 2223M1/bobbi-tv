"""Portable proof crosses the real lane/session, never a truthiness shortcut."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from test_cinema_prepared_index_resolve import prepared, Provider, scoped_body
from bobbi_core import preparation_client
from bobbi_core.capabilities import descriptor
from bobbi_core.prepared_index import document
from bobbi_core.prepared_resolver import PreparedResolver
from bobbi_core.prepared_transport import playback_path
from bobbi_core.resolve_lane import ResolveLane
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.prepared_sessions import PreparedSession


URL = 'http://127.0.0.1:19798/static/file/exact-prepared-file'
ACCOUNT = dict(account_id='115:' + 'a' * 64, epoch=3, authenticated=True)


@pytest.fixture
def flow(prepared):
    queue, resource, root = prepared
    provider = Provider()
    provider.accounts = ['account'] * 10
    addresses = []
    resolver = PreparedResolver(queue, 'account', provider,
        address=lambda p, item: addresses.append(item['file_id']) or URL)
    now = [0.0]
    lane = ResolveLane(resolver, clock=lambda: now[0])
    case = SimpleNamespace(queue=queue, resource=resource, root=root, provider=provider,
        resolver=resolver, lane=lane, now=now, addresses=addresses,
        request=scoped_body(queue, resource))
    try:
        yield case
    finally:
        lane.close()


def finish_io(case, request=None, *, allow_submit=True):
    request = case.request if request is None else request
    assert case.lane.request(request)['state'] == 'pending'
    case.lane.tick()
    proof = case.lane.future.result(timeout=1)
    case.lane.tick(allow_submit=allow_submit)
    return proof, case.lane.records[request['verification_id']]['result']


def test_http_proof_survives_initial_finish_and_every_ready_poll_without_new_io(flow):
    proof, result = finish_io(flow)
    assert proof == {'playback_url': URL}
    assert result['state'] == 'ready' and result['playback_url'] == URL
    # A lost reply can outlast the normal two-second result cache.
    for now in (0.1, 2.2, 2.99):
        flow.now[0] = now
        assert flow.lane.request(flow.request) == result
    with pytest.raises(ValueError, match='retargeted'):
        flow.lane.request(dict(flow.request, account='another'))
    flow.now[0] = 3.0
    flow.lane.tick()
    assert not flow.lane.records
    assert flow.addresses == ['cloud-file']
    assert not flow.queue.ledger.get(flow.resource)['active_lease']
    assert URL not in str(document(flow.queue, 'account'))


@pytest.mark.parametrize('failure,reason', [('16', 'auth_required'), ('http-401', 'auth_required'),
    ('http-503', 'offline'), ('timeout', 'offline'), ('secret 401', 'unavailable')])
def test_resolve_failure_preserves_only_known_codes_after_releasing_the_file(flow, failure, reason):
    from bobbi_core.cd2 import CD2Error
    def read(_):
        if failure == 'timeout':
            raise TimeoutError('secret')
        raise CD2Error(failure)
    flow.provider.identified_files = read
    lane = flow.lane
    assert lane.request(flow.request)['state'] == 'pending'
    lane.tick()
    assert lane.future.exception(timeout=1)
    lane.tick()
    result = lane.request(flow.request)
    assert result.get('reason', 'unavailable') == reason
    assert result['state'] == 'unavailable' and 'secret' not in repr(result)
    assert not flow.queue.ledger.get(flow.resource)['active_lease'] and not flow.addresses


@pytest.mark.parametrize('outcome', [True, False])
def test_real_mounted_bool_contract_still_works(flow, outcome):
    flow.resolver.address = None
    if not outcome:
        flow.provider.rows[0]['bytes'] += 1
    proof, result = finish_io(flow)
    assert proof is outcome
    assert result['state'] == ('ready' if outcome else 'unavailable')
    assert 'playback_url' not in result
    assert flow.lane.request(flow.request) == result
    assert flow.addresses == []


@pytest.mark.parametrize('mode', ['http', 'mount', 'probe'])
@pytest.mark.parametrize('other', [dict(file_id='another'), dict(bytes=999), dict(directory=True), dict(forbidden=True)])
def test_path_must_be_unique_before_other_file_filters(flow, mode, other):
    if mode == 'mount':
        flow.resolver.address = None
    if mode == 'probe':
        flow.request['probe_only'] = True
    flow.provider.rows.append(dict(flow.provider.rows[0], **other))
    proof, result = finish_io(flow)
    assert proof is False and result == {'state': 'unavailable'}
    assert not flow.addresses and not flow.queue.ledger.get(flow.resource)['active_lease']


@pytest.mark.parametrize('value', [True, 1, 'yes', {'ready': True}, {},
    {'playback_url': URL, 'extra': True}, {'playback_url': None},
    {'playback_url': 'https://example.com/file'},
    {'playback_url': 'http://127.0.0.1:1/file|Authorization=bad'}])
def test_malformed_worker_results_are_rejected_by_real_owner_finish(flow, value):
    # Substitute only the IO reply, retaining the actual lane and resolver plan/finish.
    flow.resolver.perform = lambda plan: value
    _, result = finish_io(flow)
    assert result['state'] == 'unavailable'
    assert flow.lane.request(flow.request)['state'] == 'unavailable'
    assert not flow.queue.ledger.get(flow.resource)['active_lease']


def test_http_dict_is_not_authority_when_transport_has_no_address_adapter(flow):
    flow.resolver.address = None
    flow.resolver.perform = lambda plan: {'playback_url': URL}
    _, result = finish_io(flow)
    assert result['state'] == 'unavailable'


@pytest.mark.parametrize('stage', ['before_io', 'after_address'])
def test_account_drift_rejects_real_http_worker_result(flow, stage):
    flow.provider.accounts = ['other'] if stage == 'before_io' else ['account', 'account', 'other']
    proof, result = finish_io(flow)
    assert proof is False and result['state'] == 'unavailable'
    assert len(flow.addresses) == (0 if stage == 'before_io' else 1)


@pytest.mark.parametrize('at_poll', [False, True])
def test_exact_resource_drift_rejects_late_or_cached_http_proof(flow, at_poll):
    assert flow.lane.request(flow.request)['state'] == 'pending'
    flow.lane.tick()
    assert flow.lane.future.result(timeout=1) == {'playback_url': URL}
    if at_poll:
        flow.lane.tick()
        assert flow.lane.records[flow.request['verification_id']]['result']['playback_url'] == URL
        flow.now[0] = 2.2
    item = flow.queue.ledger._get(flow.resource)
    item['suppressed'] = True
    flow.queue.ledger._save(item)
    if not at_poll:
        flow.lane.tick()
    assert flow.lane.request(flow.request)['state'] == 'unavailable'
    assert flow.addresses == ['cloud-file']


@pytest.mark.parametrize('reason', ['deadline', 'dependency'])
def test_completed_http_io_cannot_cross_deadline_or_dependency_loss(flow, reason):
    flow.lane.request(flow.request)
    flow.lane.tick()
    assert flow.lane.future.result(timeout=1) == {'playback_url': URL}
    if reason == 'deadline':
        flow.now[0] = 3.0
    flow.lane.tick(allow_submit=reason != 'dependency')
    assert flow.lane.request(flow.request)['state'] == 'unavailable'
    assert not flow.queue.ledger.get(flow.resource)['active_lease']


def session_flow(flow, change=None):
    current, live, cancelled = ['a'], [dict(ACCOUNT)], [False]
    binding = ProfileBinding(lambda addon: flow.root / current[0] / addon)
    root = binding.root('plugin.video.bobbi')
    snapshot = document(flow.queue, 'account')
    entry = snapshot['titles'][0]['sources'][0]
    data = dict(request_id='f' * 32, mode='tv', ids={'tmdb_id': 1},
        tv_data={'season': 1, 'episode': 1}, _account=dict(ACCOUNT))
    calls = []

    def transport(action, envelope, timeout):
        if action == 'account_status':
            return dict(live[0])
        assert action == 'preparation' and envelope['account'] == ACCOUNT
        assert envelope['method'] == 'resolve'
        request = envelope['body']
        calls.append(deepcopy(request))
        result = flow.lane.request(request)
        if result['state'] == 'pending':
            flow.lane.tick()
            flow.lane.future.result(timeout=1)
            flow.lane.tick()
            # Actual service polls re-run owner finish before delivering ready.
            result = flow.lane.request(request)
        if request.get('probe_only'):
            assert result['state'] == 'verified' and 'playback_url' not in result
        else:
            assert result['state'] == 'ready' and result['playback_url'] == URL
        if change == 'profile':
            current[0] = 'b'
        elif change == 'account':
            live[0] = dict(ACCOUNT, epoch=4)
        elif change == 'cancel':
            cancelled[0] = True
        return dict(component=descriptor(), **result)

    session = PreparedSession(root, transport, ACCOUNT, binding.is_current)
    return session, data, snapshot, entry, cancelled, calls


def test_real_session_client_lane_resolver_delivers_only_ephemeral_http_url(flow):
    session, data, snapshot, entry, cancelled, calls = session_flow(flow)
    original = deepcopy(snapshot)
    resolved = session.resolve_entry(data, snapshot, entry, lambda: cancelled[0])
    assert resolved is not None
    assert playback_path(snapshot['mount_root'], resolved) == URL
    assert snapshot == original and '_playback_url' not in entry
    assert len(calls) == 1 and flow.addresses == ['cloud-file']


def test_prepared_picker_registers_subtitle_context_without_an_extra_owner_call(flow, monkeypatch):
    from bobbi_platform.playback import Handoff, compact_subtitle_data
    from bobbi_platform.standard_session import StandardSession
    from lib import portable
    from lib.clients.bobbi_library import to_source
    from lib.gui.base_window import BaseWindow

    session, data, snapshot, entry, _, calls = session_flow(flow)
    session.load_index = lambda: deepcopy(snapshot)
    session.prepare_fonts = lambda *_: {}
    source = to_source(snapshot, entry)
    window = BaseWindow('source_select.xml', '', playback_client=None)
    window.item_information = dict(data, direct_playback_handoff=True)
    window.prepared_session, window.position = session, 0
    owner = StandardSession(SimpleNamespace(require_current=lambda *a, **k: None,
                                           is_current=lambda account: account == ACCOUNT))
    operations, opened, props = [], [], {}

    def control(action, body):
        if action == 'account_status':
            return dict(ACCOUNT)
        operations.append(body['operation'])
        if body['operation'] == 'subtitle_start':
            raise OSError('Local service temporarily unavailable')
        return owner.dispatch(body)

    window._picker_transport = (SimpleNamespace(is_current=lambda: True), None, control)
    monkeypatch.setattr(portable.xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(portable.xbmcgui, 'Window', lambda _: SimpleNamespace(
        setProperty=props.__setitem__, getProperty=lambda key: props.get(key, '')))
    monkeypatch.setattr(portable, 'standard_handoff', lambda identity, handle, ready:
        Handoff(identity, handle, None, lambda url, item: opened.append(url), lambda url, data: data, ready))
    assert portable.manual_modal(window, lambda: not operations and portable.queue_selected(window, source)), operations
    assert operations == ['select', 'register', 'current']
    assert len(calls) == 1 and flow.addresses == ['cloud-file'] and opened == [URL]
    context = compact_subtitle_data(owner.current.data)
    expected = compact_subtitle_data(dict(data, source_title=source.title))
    assert {k: context[k] for k in expected} == expected
    assert context['_torrent']['file']['id'] == 7


@pytest.mark.parametrize('defer', [True, False])
@pytest.mark.parametrize('restricted', [True, False])
def test_prepared_episode_from_a_season_pack_registers_only_the_verified_file(flow, defer, restricted):
    from bobbi_platform.standard_session import StandardSession
    from lib.domain.torrent import TorrentStream
    from lib.gui.base_window import BaseWindow
    from lib.services.standard_playback import resolve_selected

    session, data, snapshot, entry, _, calls = session_flow(flow)
    session.load_index = lambda: deepcopy(snapshot)
    session.prepare_fonts = lambda *_: {}
    window = BaseWindow('source_select.xml', '', playback_client=None)
    window.item_information = dict(data, selection_policy='exact')
    window.prepared_session = session
    digest = entry['prepared_source_info_hash']
    source = TorrentStream(type='Torrent', title='Series S01', infoHash=digest,
        url='magnet:?xt=urn:btih:' + digest, isPack=True, requiresCatalogEpisodeProof=restricted)

    # The same card still needs its pack/episode checks on the local path.
    raw = window.prepare_source_data(source, '', source.url, True, offline_115=True)
    assert raw['is_pack'] and bool(raw.get('require_catalog_episode_binding')) is restricted
    assert not calls

    result = window._ensure_playback_info(source, defer_prepared=defer)
    result.update(window.item_information)
    if defer:
        assert calls[0]['probe_only'] and not flow.addresses and not result['url']
        result = resolve_selected(result, lambda: False, session=session)
    resident = StandardSession(SimpleNamespace(require_current=lambda *a, **k: None,
                                               is_current=lambda account: account == ACCOUNT))
    resident.select(data['request_id'], ACCOUNT)
    assert resident.register(data['request_id'], result)['accepted']
    assert result['url'] == URL and flow.addresses == ['cloud-file']
    assert result['_torrent']['file'] == dict(id=7, path='Series S01E01.mkv', length=1000)
    assert result['prepared_resource_id'] == entry['key']


@pytest.mark.parametrize('source_kind', ['prepared', 'magnet', 'deferred', 'deferred_magnet', 'legacy'])
def test_picker_and_magnet_keep_the_same_verified_file_for_subtitles(flow, source_kind):
    from lib.clients.bobbi_library import to_source
    from lib.domain.torrent import TorrentStream
    from lib.gui.base_window import BaseWindow
    session, data, snapshot, entry, _, calls = session_flow(flow)
    entry['subtitles'] = ['/115open/inbox/Series S01E01.tc.ass', '/115open/inbox/Series S01E01.sc.ass']
    if source_kind == 'legacy':
        entry.pop('state')
    session.load_index = lambda: deepcopy(snapshot)
    window = SimpleNamespace(item_information=dict(data, selection_policy='exact'), prepared_session=session)
    source = to_source(snapshot, entry)
    assert source.localSubtitles[0].endswith('.sc.ass')
    magnet = source_kind in ('magnet', 'deferred_magnet')
    if magnet:
        source = TorrentStream(type='Torrent', title=entry['title'], infoHash=entry['prepared_source_info_hash'])
    result = BaseWindow.prepare_source_data(window, source, source.url, '', magnet,
                                            defer_prepared=source_kind in ('deferred', 'deferred_magnet'))
    if source_kind == 'legacy':
        assert not calls and result['subtitles_path'] == source.localSubtitles
        assert result['_auto_subtitles'] is True
        return
    assert result['prepared_resource_id'] == entry['key'] and not result.get('subtitles_path')
    if source_kind == 'deferred':
        assert not calls and '_torrent' not in result
        return
    if source_kind == 'deferred_magnet':
        from lib.services.standard_playback import resolve_selected
        assert calls[0]['probe_only'] and not result['url'] and not flow.addresses
        session.prepare_fonts = lambda *_: {}
        result = resolve_selected(result, lambda: False, session=session)
        assert len(calls) == 2 and calls[0]['verification_id'] != calls[1]['verification_id']
        assert '_probe_qualification' not in result and flow.addresses == ['cloud-file']
    else:
        assert len(calls) == 1
    assert result['url'] == URL
    assert result['video_context'] == entry['video_context']
    assert result['_torrent'] == dict(info_hash='a' * 40, file=dict(id=7, path='Series S01E01.mkv', length=1000))


@pytest.mark.parametrize('change', ['profile', 'account', 'cancel'])
def test_ready_http_result_cannot_escape_changed_session_or_cancelled_consumer(flow, change):
    session, data, snapshot, entry, cancelled, calls = session_flow(flow, change)
    if change == 'profile':
        with pytest.raises(RuntimeError, match='REVOKED'):
            session.resolve_entry(data, snapshot, entry, lambda: cancelled[0])
    else:
        assert session.resolve_entry(data, snapshot, entry, lambda: cancelled[0]) is None
    assert len(calls) == 1 and flow.addresses == ['cloud-file']


def test_cancelled_before_admission_does_not_start_http_io(flow):
    session, data, snapshot, entry, cancelled, calls = session_flow(flow)
    cancelled[0] = True
    assert session.resolve_entry(data, snapshot, entry, lambda: cancelled[0]) is None
    assert not calls and not flow.addresses and not flow.lane.records


def test_pending_client_timeout_does_not_consume_or_replay_late_http_proof(flow, monkeypatch):
    snapshot = document(flow.queue, 'account')
    entry = snapshot['titles'][0]['sources'][0]
    data = dict(request_id='f' * 32, mode='tv', ids={'tmdb_id': 1},
        tv_data={'season': 1, 'episode': 1}, _account=dict(ACCOUNT))
    clock, calls = [0.0], []
    monkeypatch.setattr(preparation_client, 'time', SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))

    def transport(action, envelope, timeout):
        assert action == 'preparation'
        calls.append(envelope['body'])
        return dict(component=descriptor(), **flow.lane.request(envelope['body']))

    assert preparation_client.resolve_entry(data, snapshot, entry, budget=.2,
        host_call=transport) is None
    assert len({call['verification_id'] for call in calls}) == 1
    assert flow.lane.future is None and not flow.addresses
    flow.now[0] = 3.0
    flow.lane.tick()
    assert not flow.lane.records and flow.lane.future is None
