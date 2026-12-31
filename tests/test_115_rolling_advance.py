"""One opt-in admission from stock Kodi to the account's prepared-file ledger."""
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core import preparation_client
from bobbi_core.capabilities import descriptor
from bobbi_core.ledger import Ledger
from bobbi_core.preparation_client import call as bound_call, submit_verified
from bobbi_core.preparation_intake import Intake
from bobbi_platform.host import Host
from bobbi_platform.prepared_sessions import from_host
from test_preav_prepared_retry import HASH, RID, credentials, ready
from test_prepared_cd2_subtitles import replay
from test_same_pack_preparation import rig
from test_standard_product import handoff, product


@pytest.fixture
def rolling(product, ready, replay, tmp_path, monkeypatch, request):
    """Resolve through the real lane, then cross the real resident owner queue."""
    actor = product.actor
    actor.session.accounts = ready.accounts
    actor.session.next_loader = None
    actor.host.preparation = replay.host
    actor.host.check_profile = lambda: replay.profile_ok
    product.account.update(ready.account)
    product.state.total = 1400.
    queue = ready.lane.resolver.queue
    playback = replay.resolve()
    # The resolver fixture substitutes only its own transport. Restore the
    # actual prepared client before starting the post-AV worker.
    monkeypatch.setattr(preparation_client, 'call', bound_call)
    monkeypatch.setattr('bobbi_platform.host.Runtime', lambda *_: SimpleNamespace(close=lambda: None))
    bridge = Host(tmp_path / 'bridge', plugin_root=tmp_path, profile_current=actor.host.check_profile)
    request.addfinalizer(bridge.runtime.close)
    bridge.accounts = ready.accounts
    bridge.bind_owner(actor.dispatch)
    state = SimpleNamespace(enabled=True, continuity=False, calls=[], actor=actor, bridge=bridge,
                            playback=playback, intake=Intake(queue.ledger), queue=queue, product=product)
    actor.session.next_policy = lambda prefetch: state.enabled if prefetch else state.continuity

    def accept(method, message, scope):
        ready.accounts.require_current(scope)
        state.calls.append((method, deepcopy(message)))
        assert method in ('advance', 'prepare')
        # The preparation owner uses a dedicated SQLite connection.
        with Ledger(queue.ledger.path) as ledger:
            intake = Intake(ledger)
            reply = intake.accept_advance(message) if method == 'advance' else intake.accept(message)
            return dict(component=descriptor(), **reply)

    bridge.bind_preparation(SimpleNamespace(request=accept))
    actor.prepared_session = from_host(bridge, ready.account)
    actor.prepared_request = RID

    def start(route='replay', *, other_file=False):
        if route == 'successor':
            # The handoff itself requires continuity. Disable it afterwards
            # to verify that post-start preparation has its own permission.
            state.continuity = True
            proof = EpisodeProof('bt', selected=playback['video_context']['selected']) if playback.get('resolved_backend') == 'local_torrserver' else None
            actor.open_next(playback, proof=proof)
            state.continuity = False
            product.state.url, product.state.item = product.state.opened[-1]
            product.state.playing = True
            actor.tick()
        else:
            offline = route in ('manual', 'cached', 'transport', 'unbound')
            selection = dict(operation='select', request_id=RID, account=ready.account,
                             offline_115=offline, local_bt=route == 'local')
            identity = 'bt:' + HASH
            if route in ('transport', 'unbound'):
                identity = 'transport:' + 'a' * 64
                selection['offline_target'] = dict(selection_identity=identity, info_hash='')
            generation = actor.session.dispatch(selection)['generation']
            if offline or route in ('bt', 'local'):
                assert actor.dispatch(dict(operation='torrent_reserve', request_id=RID, selection_identity=identity))
            if route == 'transport':
                assert actor.dispatch(dict(operation='torrent_bind', request_id=RID, selection_identity=identity,
                                           generation=generation, info_hash=HASH))
            if route in ('manual', 'transport'):
                original = dict(request_id=RID, purpose='manual', selected=deepcopy(ready.intent['selected']),
                    media=dict(kind='tv', tmdb_id=1, season=1, episode=1, anime=False,
                               title='Series', release_title='Series [S1 Fin]'))
                if other_file:
                    original['selected']['torrent_file_id'] += 1
                assert actor.dispatch(dict(operation='preparation_current', method='prepare_selected',
                                           account=ready.account, intent=original))
                state.intake.accept(original)
                assert state.intake.take() == original
                assert state.intake.advance_context(original) is None
                task, media, version = queue.db.execute('SELECT task,media_id,version_key FROM prepared_bindings').fetchone()
                result = dict(tasks=[dict(task_id=task, media_id=media, version_key=version, state='ready')])
                assert state.intake.finish(RID, result, True)
            handoff(product, playback)
        state.row = actor.session.current
        assert state.row.state == ('submitted' if route == 'successor' else 'playing')
        if route == 'successor':
            assert not state.row.clock.has_progress
        assert not actor.prepare_worker and not state.calls

    def sample(step=1.25, *, position=None):
        product.clock[0] += step
        product.state.position = product.state.position + step if position is None else position
        actor.tick()

    def av():
        actor.player.onAVStarted()
        sample(.1)
        assert state.row.state == 'playing' and state.row.clock.av_started
        assert not actor.prepare_worker and not state.calls

    def drain():
        assert actor.prepare_worker and bridge._owner_wake.wait(1)
        bridge.tick()
        actor.prepare_worker.join(2)
        assert not actor.prepare_worker.is_alive()

    state.start, state.sample, state.av, state.drain = start, sample, av, drain
    return state


@pytest.mark.parametrize('route', ['manual', 'transport', 'cached', 'replay', 'successor'])
def test_real_start_advances_once_with_a_distinct_resident_id(rolling, route):
    p = rolling
    p.playback.update(_continuation_request_id='f' * 32, advance_request_id='e' * 32)
    p.start(route)
    p.sample()
    assert not p.actor.prepare_worker  # Matching URL and position alone are insufficient.
    p.av()
    p.sample()
    p.drain()
    for _ in range(5):
        p.sample()
    (method, message), = p.calls
    assert method == 'advance' and message['request_id'] == p.row.preparation.advance_request
    assert message['request_id'] not in (RID, 'e' * 32, 'f' * 32)
    assert message['qualification'] == p.row.preparation.binding.qualification
    assert 'url' not in message and 'selected' not in message
    assert p.row.request_id == p.row.data['request_id'] == RID
    assert p.actor.session.admitted_rolling(p.row) == message
    assert not p.actor.dispatch(dict(operation='preparation_current', method='advance',
                                     account=p.row.account, intent=message))
    assert p.intake.status(message['request_id'])['result'] == {}
    intent = p.intake.take()
    assert intent['purpose'] == 'current' and intent['selected'] == p.playback['video_context']['selected']
    assert p.intake.advance_context(intent)['task_id'] == p.queue.db.execute('SELECT id FROM tasks').fetchone()[0]
    assert p.intake.take() is None
    if route in ('manual', 'transport'):
        original = p.intake.status(RID)
        assert original['state'] == 'accepted' and len(original['result']['tasks']) == 1


def test_ordinary_playback_id_and_client_fields_cannot_spend_the_resident_grant(rolling):
    p = rolling
    p.start('manual')
    p.av()
    p.sample()
    grant = deepcopy(p.row.preparation.intent)
    assert preparation_client.playback_intent(p.row.data) is None
    assert preparation_client.advance_intent(p.row.data) is None
    assert preparation_client.advance_intent(p.row.data, request_id=RID, qualification=grant['qualification']) is None
    for delta in (dict(request_id=RID), dict(qualification='0' * 64), dict(media_id='tmdb:tv:1:s1:e2'),
                  dict(resource_id='0' * 64), dict(url=p.playback['url'])):
        assert not p.actor.dispatch(dict(operation='preparation_current', method='advance',
                                         account=p.row.account, intent=dict(grant, **delta)))
    p.drain()
    assert p.calls == [('advance', grant)]


@pytest.mark.parametrize('fault', [
    'off', 'no_av', 'stalled', 'paused', 'seek', 'stop', 'profile', 'account', 'account_return',
    'no_receipt', 'other_file', 'other_request', 'manual', 'sole', 'wrong_path', 'local', 'unbound',
    'manual_off', 'cached_off',
])
def test_no_background_authority_from_a_click_or_unconfirmed_playback(rolling, replay, ready, fault):
    p = rolling
    if fault == 'no_receipt':
        p.playback.update(file_evidence='AUTO_VERIFIED_FILE', prepared_binding='claimed')
        p.actor.host.preparation = SimpleNamespace()
    elif fault == 'manual':
        p.playback['file_evidence'] = 'USER_CONFIRMED_FILE'
    elif fault == 'sole':
        p.playback['file_evidence'] = 'SOLE_ELIGIBLE_FILE'
    elif fault == 'wrong_path':
        p.playback['url'] += '?another'
    elif fault == 'other_request':
        p.actor.prepared_request = 'f' * 32
    route = {'other_file': 'manual', 'manual_off': 'manual', 'cached_off': 'cached',
             'local': 'local', 'unbound': 'unbound'}.get(fault, 'replay')
    p.start(route, other_file=fault == 'other_file')
    p.actor.host.preparation = replay.host
    if fault != 'no_av':
        p.av()
    if fault == 'paused':
        p.product.state.paused = True
    elif fault == 'stop':
        p.actor.player.onPlayBackStopped()
    elif fault == 'profile':
        replay.profile_ok = False
    elif fault == 'account':
        ready.accounts.install(credentials('456'), ready.account)
    elif fault == 'account_return':
        ready.accounts.install(credentials(), ready.accounts.logout(ready.account))
    elif fault in ('off', 'manual_off', 'cached_off'):
        p.enabled, p.continuity = False, True
    p.sample(position={'stalled': p.product.state.position, 'seek': 600.}.get(fault))
    assert not p.actor.prepare_worker and not p.calls and p.row.preparation.advance_request is None
    assert p.intake.take() is None


@pytest.mark.parametrize('interruption', ['stall', 'pause', 'clock_gap', 'rewind', 'seek'])
def test_interrupted_clock_needs_a_new_advancing_window(rolling, interruption):
    p = rolling
    p.start('manual')
    p.av()
    p.sample(.8, position=.9)
    if interruption == 'stall':
        for _ in range(9):
            p.sample(.1, position=.9)
    else:
        p.product.state.paused = interruption == 'pause'
        if interruption == 'clock_gap':
            p.product.state.total = 0.
        p.sample(.1, position={'seek': 600., 'rewind': .2}.get(interruption, 1.0))
        p.product.state.paused, p.product.state.total = False, 1400.
    for _ in range(3):
        p.sample(.1)
    assert not p.actor.prepare_worker and not p.calls
    p.sample()
    p.drain()
    assert len(p.calls) == 1 and p.calls[0][0] == 'advance'


@pytest.mark.parametrize('condition', ['Player.Caching', 'Player.Seeking'])
def test_a_busy_first_clock_does_not_spend_the_only_admission(rolling, monkeypatch, condition):
    import xbmc
    p = rolling
    p.start('manual')
    p.av()
    busy = True
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda key: busy and condition in key)
    p.sample()
    assert p.row.clock.confirmed and not p.actor.prepare_worker
    busy = False
    p.sample()
    p.drain()
    p.sample()
    assert len(p.calls) == 1 and p.calls[0][0] == 'advance'


def test_failed_final_check_spends_grant_even_if_playback_recovers(rolling):
    p = rolling
    p.start()
    p.av()
    p.sample()
    assert p.bridge._owner_wake.wait(1)
    request = dict(operation='preparation_current', method='advance', account=p.row.account,
                   intent=deepcopy(p.row.preparation.intent))
    assert request['intent'] and p.row.preparation.state == 'reserved'
    p.product.state.paused = True
    p.drain()
    p.product.state.paused = False
    p.sample()
    assert not p.actor.dispatch(request)
    assert not p.actor.session.reserve_preparation(p.row)
    assert not p.calls and p.intake.take() is None


@pytest.mark.parametrize('change', ['policy', 'selection', 'account', 'file', 'stop', 'profile', 'pause',
                                    'native_stop', 'native_item', 'native_url', 'native_seek', 'buffering'])
def test_resident_rechecks_while_the_advance_waits_for_admission(rolling, ready, change, monkeypatch):
    p = rolling
    p.start()
    p.av()
    p.sample()
    assert p.bridge._owner_wake.wait(1)
    assert p.actor.session.admitted_rolling(p.row) is None
    if change == 'policy':
        p.enabled = False
    elif change == 'selection':
        p.actor.session.select('f' * 32, ready.account)
    elif change == 'account':
        ready.accounts.install(credentials('456'), ready.account)
    elif change == 'file':
        p.row.data['video_context']['selected']['torrent_file_bytes'] += 1
    elif change == 'profile':
        p.actor.host.check_profile = lambda: False
    elif change == 'pause':
        p.product.state.paused = True
    elif change == 'native_stop':
        p.product.state.playing = False
    elif change == 'native_item':
        p.product.state.item.setProperty('bobbi.standard.request', 'e' * 32)
    elif change == 'native_url':
        p.product.state.url += '?different'
    elif change == 'native_seek':
        p.actor.player.onPlayBackSeek(500000, 490000)
    elif change == 'buffering':
        import xbmc
        monkeypatch.setattr(xbmc, 'getCondVisibility', lambda condition: 'Player.Caching' in condition)
    else:
        p.actor.session.terminal(RID, 'STOPPED')
    p.drain()
    assert not p.calls and p.intake.take() is None


@pytest.mark.parametrize('route', [
    'bt', 'successor', 'no_av', 'disabled', 'local', 'unreserved', 'forged_successor', 'manual_file',
    'remote_address', 'wrong_index'])
def test_rolling_from_local_bt_needs_separate_opt_in_and_verified_playback(rolling, route, monkeypatch):
    p = rolling
    monkeypatch.setattr(p.actor, '_attach_seek_gate', lambda *_: None)
    video, torrent = p.playback['video_context'], p.playback['_torrent']
    file = torrent['file']
    url = f'http://127.0.0.1:8090/stream/{quote(file["path"])}?link={HASH}&index={file["id"]}&play'
    if route == 'remote_address':
        url = url.replace('127.0.0.1', 'media.example')
    elif route == 'wrong_index':
        url = url.replace('&index=', '&index=9')
    p.playback.clear()
    p.playback.update(mode='tv', request_id=RID, ids=dict(tmdb_id=1), title='Series', source_title='Series S01',
        tv_data=dict(season=1, episode=1), _account=deepcopy(p.product.account), selection_policy='exact',
        file_evidence='USER_CONFIRMED_FILE' if route == 'manual_file' else 'AUTO_VERIFIED_FILE',
        url=url, resolved_backend='local_torrserver',
        _torrent=torrent, info_hash=HASH, file_id=file['id'], torrent_path=file['path'])
    if route in ('successor', 'forged_successor'):
        p.playback.update(video_context=video,
                          size=file['length'], torrent_file_bytes=file['length'], verified_bt_successor=True)
    if route == 'disabled':
        p.enabled, p.continuity = False, True
    p.start('replay' if route in ('unreserved', 'forged_successor')
            else route if route in ('successor', 'local') else 'bt')
    if route != 'no_av':
        p.av()
    p.sample()
    assert p.row.state == 'playing' and len(p.product.state.opened) == 1
    if route in ('bt', 'successor'):
        p.drain()
        p.sample()
        (method, intent), = p.calls
        assert method == 'prepare' and intent['request_id'] == RID and intent['purpose'] == 'current'
        assert intent['selected'] == video['selected'] and p.intake.take() == intent
        assert p.actor.session.admitted_rolling(p.row) == intent
        assert p.intake.advance_context(intent) is None
    else:
        assert not p.actor.prepare_worker and not p.calls and p.intake.take() is None


@pytest.mark.parametrize('method', ['advance', 'prepare'])
@pytest.mark.parametrize('outcome', ['queued', 'absent', 'unknown', 'wrong_request'])
def test_lost_rolling_reply_can_only_poll_its_own_operation(outcome, method):
    calls = []
    def send(method, body):
        calls.append(method)
        if method != 'status':
            raise TimeoutError('lost write reply')
        assert method == 'status' and body == {'request_id': RID}
        if outcome == 'wrong_request':
            return dict(request_id='f' * 32, state='accepted')
        return dict(request_id=RID, state=outcome)
    cancel = SimpleNamespace(wait=lambda delay: False, is_set=lambda: False)
    intent = dict(request_id=RID, resource_id='c' * 64) if method == 'advance' else dict(
        request_id=RID, media=dict(kind='tv'))
    assert submit_verified(SimpleNamespace(call=send), intent, cancel) is (outcome == 'queued')
    assert calls[0] == method and calls[1:] and all(op == 'status' for op in calls[1:])


@pytest.mark.parametrize('group,backend', [
    ('kamigami', 'MatriX.144.1'), ('kamigami', 'MatriX.147'), ('dbd', 'MatriX.147')])
def test_manual_pack_member_advances_into_real_specials_on_the_same_transfer(rig, group, backend, monkeypatch):
    from bobbi_core import torrent_metadata
    if backend == 'MatriX.144.1':
        def registered(*args, **kwargs):
            info = rig.registered(*args, **kwargs)
            info.pop('backend')
            return info
        monkeypatch.setattr(torrent_metadata, 'registered_metadata', registered)
    task, source, videos, original = rig.select(group, 12)
    rig.drain()
    assert rig.count() == 3
    assert bool(rig.service.metadata_cache.load(source)) == (backend == 'MatriX.144.1')
    assert len(rig.lookups) == 1
    window = [(1, 13), (0, 1), (0, 2), (0, 3)]
    identities = ['tmdb:tv:34121:s{}:e{}'.format(*pair) for pair in window]
    for offset, pair in enumerate(window):
        entry, = [row for row in rig.published() if (row['season'], row['episode']) == pair]
        message = dict(request_id=format(offset + 1, '032x'), resource_id=entry['key'],
            media_id=identities[offset], version_key=entry['prepared_version_key'],
            source_info_hash=source, qualification=entry['prepared_qualification'])
        assert rig.service.dispatch('advance', message)['state'] == 'queued'
        if offset == 1:
            rig.restart()  # The manual receipt admitted only S1E12.
        s = rig.service
        rig.until(lambda: s.owner and s.owner[0] == 'intent')
        intent = s.owner[1]
        context = s.intake.advance_context(intent)
        assert context['task_id'] == task and context['manual'] and context['origin_id'] == original['request_id']
        assert intent['media']['release_title'] == original['media']['release_title']
        assert intent['selected']['torrent_file_id'] == videos[12 + offset]['id']
        assert (intent['media']['season'], intent['media']['episode']) == pair
        rig.drain()
        receipt = s.intake.status(message['request_id'])
        assert receipt['state'] == 'accepted'
        tasks = receipt['result']['tasks']
        assert [item['media_id'] for item in tasks] == identities[offset:offset + 3]
        assert all(item['task_id'] == task and item['existing'] for item in tasks)
        assert len(s.intake.status(original['request_id'])['result']['tasks']) == 1
    assert rig.queue.status(task)['attempts'] == 0 and rig.queue.status(task)['state'] == 'ready'
    assert rig.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 1
    assert not rig.cloud.adds and len(rig.lookups) == 1 and not rig.reports
    assert all(not item['managed'] for item in rig.queue.ledger.records())
