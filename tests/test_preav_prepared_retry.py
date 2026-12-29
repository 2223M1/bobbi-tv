"""Exact prepared-file preference before stock Kodi opens the selected BT file."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from threading import Event
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit, urlencode

import pytest

from test_bobbi_torrent_adapter import (
    ROOT, RID, HASH, MAGNET, FILE, Clock, Session, Response, Item, FakeOwner,
    config, request, status, Backend, BackendError, Resolver)

sys.path.insert(0, str(ROOT / 'addons/plugin.video.bobbi'))
sys.path.insert(0, str(ROOT / 'tests/private_baseline'))
from bobbi_core import prepared_retry as retry, preparation_client as client
from bobbi_core.ledger import Ledger
from bobbi_core.preparation import PreparationQueue
from bobbi_core.prepared_index import document
from bobbi_core.prepared_resolver import PreparedResolver
from bobbi_core.resolve_lane import ResolveLane
from bobbi_platform.account_manager import AccountManager, AccountError
from bobbi_torrent import entry
from bobbi_torrent.owner import Owner


def credentials(uid='123'):
    return dict(app='os_linux', cookies=dict(UID=uid + '_fixture', CID='fixture', SEID='fixture'))


@pytest.fixture
def ready(tmp_path, monkeypatch):
    accounts = AccountManager(tmp_path/'account.json')
    account = accounts.install(credentials(), accounts.snapshot())
    owner = dict(request_id=RID, generation=1, selection_identity='bt:' + HASH,
                 state='selected', account=deepcopy(account))
    data = dict(request_id=RID, selection_policy='exact', is_torrent=True, info_hash=HASH,
        mode='tv', ids={'tmdb_id': '1'}, tv_data={'season': 1, 'episode': 1}, _account=account)
    selected = dict(source_info_hash=HASH, torrent_file_id=FILE['id'], torrent_path=FILE['path'],
                    torrent_file_bytes=FILE['length'])
    state = SimpleNamespace(account=account, accounts=accounts, owner=owner, data=data,
        intent=dict(request_id=RID, selected=selected), calls=[], provider_calls=0,
        hold=None, owner_reads=0)
    with Ledger(tmp_path/'ledger.db') as ledger:
        q = PreparationQueue(ledger)
        body = dict(provider='115', account=account['account_id'], destination='/115open/inbox',
            source_info_hash=HASH, media_id='tmdb:tv:1:s1:e1', version_key='b' * 64,
            bytes_required=FILE['length'], purpose='current')
        selection = dict(file=FILE, title='Series', release_title=FILE['path'], anime=False,
            request_id=RID, metadata_sha256='c' * 64, work_identity={'provider': 'tmdb'})
        task = q.request(body, selection)['task_id']
        q.begin_submission(task, 10000000, 9000000)
        q.submitted(task, True)
        q.observe(task, dict(account=account['account_id'], destination='/115open/inbox',
            source_info_hash=HASH, state='finished', file_id='root', parent_id='dest'))
        cloud = dict(provider='115', account=account['account_id'], file_id='cloud-file',
            cloud_path='/115open/inbox/' + FILE['path'], bytes=FILE['length'], kind='video',
            media_id=body['media_id'], version_key=body['version_key'])
        resource = ledger.register(cloud, managed=True, identity_verified=True)
        ledger.mark_ready(resource, dict(file_id='cloud-file', bytes=FILE['length'],
            version_key=body['version_key'], source_binding=True, read_bytes=500,
            probe_sha256='d' * 64, duration=1400, video_codec='hevc'))
        q.publish(task, resource, dict(source_info_hash=HASH, cloud_root_id='root',
            cloud_file_id='cloud-file', cloud_path=cloud['cloud_path'],
            torrent_path=FILE['path'], torrent_file_id=FILE['id'], bytes=FILE['length']))
        state.projection = dict(document(q, account['account_id']), account_scope=account)
        class Provider:
            def account_scope(self): return state.accounts.snapshot()['account_id']
            def identified_files(self, path):
                state.provider_calls += 1
                if state.hold is not None:
                    assert state.hold.wait(2)
                return [dict(file_id=cloud['file_id'], path=cloud['cloud_path'], bytes=FILE['length'],
                             directory=False, forbidden=False)]
        state.lane = ResolveLane(PreparedResolver(q, account['account_id'], Provider()))
        def service(method, body, timeout=.3, expected_account=None, **kwargs):
            assert method == 'resolve' and 0 < timeout <= .3
            state.accounts.require_current(expected_account)
            state.calls.append(deepcopy(body))
            state.lane.tick()
            result = state.lane.request(body)
            state.lane.tick()
            return result
        monkeypatch.setattr(client, 'call', service)
        def observe(message):
            assert message.get('operation') == 'torrent_current'
            return deepcopy(owner)
        state.verify = lambda *args, **kwargs: retry.verified_entry(*args,
            owner_call=observe,
            index_loader=lambda: deepcopy(state.projection),
            resolver=lambda *a, **kw: client.resolve_entry(*a, **kw),
            account_current=state.accounts.is_current, **kwargs)
        try:
            yield state
        finally:
            if state.hold is not None:
                state.hold.set()
            state.lane.close()


def test_real_qualified_ledger_and_fresh_identity_resolver_produce_same_file_only(ready):
    result = ready.verify(ready.data, None, ready.intent)
    assert result and result[1]['video_context']['selected'] == ready.intent['selected']
    assert ready.provider_calls == 1 and len({x['verification_id'] for x in ready.calls}) == 1
    assert ready.owner['state'] == 'selected'


def test_readiness_never_arms_playback_or_fonts_and_a_cached_poll_still_checks_the_file(ready):
    from bobbi_core.prepared_protection import PreparedProtection
    lane = ready.lane
    resolver = lane.resolver
    resolver.address = lambda *_: pytest.fail('Readiness cannot issue a playback address')
    resolver.protection = PreparedProtection(resolver.queue.ledger)
    resolver.subtitles = SimpleNamespace(remember=lambda *_: pytest.fail('No subtitle authority from a probe'))
    assert ready.verify(ready.data, None, ready.intent)
    body = ready.calls[-1]
    assert body.get('probe_only') is True
    receipt = lane.request(body)
    assert receipt['state'] == 'verified' and not {'playback_url', 'caption'} & receipt.keys()
    assert not lane.confirms(body) and not resolver.queue.ledger.get(body['resource_id'])['active_lease']
    assert not resolver.queue.db.execute('SELECT 1 FROM prepared_playback_protection').fetchone()
    with pytest.raises(ValueError, match='retargeted'):
        lane.request({key: value for key, value in body.items() if key != 'probe_only'})
    item = resolver.queue.ledger._get(body['resource_id'])
    item['suppressed'] = True
    resolver.queue.ledger._save(item)
    assert lane.request(body)['state'] == 'unavailable' and ready.provider_calls == 1


@pytest.mark.parametrize('change', ['qualification', 'flag', 'resource', 'media'])
def test_readiness_needs_an_exact_qualified_file_and_a_boolean_flag(ready, change):
    resolver = ready.lane.resolver
    assert ready.verify(ready.data, None, ready.intent)
    body = dict(ready.calls[-1], verification_id='c' * 32)
    if change == 'qualification':
        body.pop('qualification')
    if change == 'flag':
        body['probe_only'] = 1
    if change == 'resource':
        body['resource_id'] = 'f' * 64
    if change == 'media':
        body['media_id'] = 'tmdb:tv:1:s1:e2'
    with pytest.raises((ValueError, KeyError)):
        resolver.plan(body)


@pytest.mark.parametrize('change', ['file_id', 'path', 'bytes', 'hash', 'account_epoch', 'qualification',
                                   'claimed', 'observed', 'cancelled', 'new_request', 'no_scope'])
def test_not_exact_or_not_preav_never_authorizes_preference(ready, change):
    if change in ('file_id', 'path', 'bytes', 'hash'):
        key = dict(file_id='torrent_file_id', path='torrent_path', bytes='torrent_file_bytes', hash='source_info_hash')[change]
        ready.intent['selected'][key] = 'wrong' if change in ('path', 'hash') else 99
    elif change == 'account_epoch': ready.projection['account_scope'] = dict(ready.account, epoch=999)
    elif change == 'qualification': ready.projection['titles'][0]['sources'][0].pop('prepared_qualification')
    elif change == 'claimed': ready.owner['state'] = 'submitted'
    elif change == 'observed': ready.owner['state'] = 'playing'
    elif change == 'cancelled': ready.owner['state'] = 'retired'
    elif change == 'new_request': ready.owner['request_id'] = 'f' * 32
    else: ready.data.pop('_account')
    assert ready.verify(ready.data, None, ready.intent) is None
    assert not ready.calls and ready.provider_calls == 0


@pytest.mark.parametrize('mutation', ['logout', 'switch', 'logout_login'])
def test_original_account_epoch_cannot_be_recaptured_by_poll(ready, mutation):
    if mutation == 'switch': ready.accounts.install(credentials('456'), ready.account)
    else:
        out = ready.accounts.logout(ready.account)
        if mutation == 'logout_login': ready.accounts.install(credentials(), out)
    assert ready.verify(ready.data, None, ready.intent) is None
    assert ready.data['_account'] == ready.account and not ready.calls


def test_pending_real_resolve_job_reuses_nonce_and_completes_next_small_poll(ready):
    clock = Clock()
    probe = retry.ReadyProbe(ready.data, clock, verify=ready.verify)
    ready.hold = Event()
    assert probe.poll(HASH, FILE, lambda: False, 90) is False
    first = probe.nonce
    assert first and ready.provider_calls == 1
    ready.hold.set()
    clock.now = .5
    assert probe.poll(HASH, FILE, lambda: False, 90) is True
    assert {row['verification_id'] for row in ready.calls} == {first}
    assert ready.provider_calls == 1 and clock.now < 90


@pytest.mark.parametrize('change', ['generation', 'qualification', 'account', 'path'])
def test_pending_nonce_is_not_retargeted_when_candidate_changes(ready, change):
    clock = Clock()
    probe = retry.ReadyProbe(ready.data, clock, verify=ready.verify)
    ready.hold = Event()
    assert probe.poll(HASH, FILE, lambda: False, 90) is False
    count = len(ready.calls)
    if change == 'generation': ready.projection['generation'] += 1
    elif change == 'account': ready.projection['account_scope'] = dict(ready.account, epoch=999)
    elif change == 'path': ready.projection['titles'][0]['sources'][0]['path'] += '.other'
    else: ready.projection['titles'][0]['sources'][0]['prepared_qualification'] = 'f' * 64
    clock.now = .5
    assert probe.poll(HASH, FILE, lambda: False, 90) is False
    assert len(ready.calls) == count and probe.nonce is None


def test_late_owner_change_or_cancel_cannot_consume_ready_result(ready, monkeypatch):
    original = client.call
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        if result.get('state') == 'verified':
            ready.owner['state'] = 'submitted'
        return result
    monkeypatch.setattr(client, 'call', changed)
    assert ready.verify(ready.data, None, ready.intent) is None


def test_optional_context_is_bounded_account_scoped_and_request_specific(ready):
    url = 'plugin://plugin.video.bobbi.torrent/play_magnet?' + urlencode(
        dict(request_id=RID, selection_policy='exact', magnet=MAGNET))
    attached = retry.attach_context(url, ready.data)
    raw = parse_qs(urlsplit(attached).query)['ready_context'][0]
    context = retry.decode_context(raw, RID)
    assert context['_account'] == ready.account and len(raw.encode()) <= 1024
    assert not {'cookies', 'UID', 'CID', 'SEID'} & set(context)
    with pytest.raises(ValueError): retry.decode_context(raw, 'f' * 32)
    with pytest.raises(ValueError): retry.decode_context(' ' * 1025, RID)
    request_value = entry.parse_request(['plugin://plugin.video.bobbi.torrent/play_magnet', '7',
                                        '?' + urlsplit(attached).query])
    assert request_value['ready_context'] == raw
    assert retry.attach_context(url, dict(ready.data, _account=None)) == url


def test_resolver_ready_exit_is_before_preload_and_does_not_claim_or_delete():
    clock = Clock()
    owner = FakeOwner(clock)
    owner.prepared_source_ready = lambda *args: True
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(status())])
    backend = Backend(config(), session, clock)
    with pytest.raises(BackendError) as error:
        Resolver(backend, owner, Session([]), clock).resolve(request())
    assert error.value.category == 'prepared_ready' and not backend.preload_attempted
    assert not owner.bindings and not owner.failures and clock.now == 0
    assert all(call[2].get('json', {}).get('action') not in ('drop', 'rem', 'set') for call in session.calls)


def test_pending_probe_does_not_extend_original_bt_buffer_deadline():
    clock = Clock()
    owner = FakeOwner(clock)
    deadlines = []
    def pending(req, source_hash, file, deadline):
        deadlines.append(deadline)
        clock.now += .3
        return False
    owner.prepared_source_ready = pending
    owner.wait_for_buffer = lambda detail: False
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(status()), Response(b'')]
                      + [Response(status(ready=False)) for _ in range(10)])
    with pytest.raises(BackendError) as error:
        Resolver(Backend(config(), session, clock), owner, Session([]), clock).resolve(request())
    assert error.value.category == 'buffer_timeout'
    assert len(set(deadlines)) == 1 and deadlines[0] == 2
    assert clock.now < 2.8  # No new 90-second budget or 30-second wait added by a probe.


@pytest.mark.parametrize('multiple', [True, False])
def test_unverified_file_never_enters_auto_ready_lane(multiple):
    file = dict(id=4, path='video.mkv', length=1000000)
    info, clock = status(file), Clock()
    if multiple:
        info['file_stats'].append(dict(file, id=2, path='main.mkv'))
    owner = FakeOwner(clock)
    def choose(files):
        assert multiple and len(files) == 2
        return files[0]
    owner.choose_file = choose
    owner.prepared_source_ready = lambda *args: pytest.fail('A manual file is not automatic provenance')
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(info),
                       Response(info), Response(b''), Response(info)])
    result = Resolver(Backend(config(), session, clock), owner, Session([]), clock).resolve(request())
    assert result['file_evidence'] == ('USER_CONFIRMED_FILE' if multiple else 'SOLE_ELIGIBLE_FILE')
    assert not owner.targets


@pytest.mark.parametrize('failure', ['pending', 'unavailable', 'exception'])
def test_optional_lookup_failure_preserves_ordinary_bt_open(ready, monkeypatch, failure):
    clock = Clock()
    owner = FakeOwner(clock)
    probe = retry.ReadyProbe(ready.data, clock, verify=ready.verify)
    def lookup(*args, **kwargs):
        if failure == 'pending': raise TimeoutError('synthetic pending')
        return None
    monkeypatch.setattr(retry, 'verified_entry', lookup)
    owner.prepared_source_ready = lambda req, source_hash, file, deadline: probe.poll(
        source_hash, file, lambda: False, deadline)
    if failure == 'exception':
        # The real Owner catches an unavailable optional dependency, not the Resolver.
        real = Owner(RID, protocol=SimpleNamespace(owned_state=lambda rid: deepcopy(ready.owner)),
            window=SimpleNamespace(getProperty=lambda key: RID if key == 'bobbi_active_player_session' else ''),
            monitor=SimpleNamespace(abortRequested=lambda: False))
        context = dict(schema=1, **{k: ready.data[k] for k in
            ('request_id', 'info_hash', 'mode', 'ids', 'tv_data', '_account')})
        def unavailable(*args, **kwargs): raise RuntimeError('optional unavailable')
        monkeypatch.setattr(retry.ReadyProbe, 'poll', unavailable)
        owner.prepared_source_ready = lambda req, source_hash, file, deadline: real.prepared_source_ready(
            dict(req, ready_context=json.dumps(context)), source_hash, file, deadline)
    session = Session([Response(b'MatriX.144.1'), Response({'hash': HASH}), Response(status()),
                       Response(b''), Response(status())])
    result = Resolver(Backend(config(), session, clock), owner, Session([]), clock).resolve(request())
    assert result['file'] == FILE and result['file_evidence'] == 'AUTO_VERIFIED_FILE'
    assert not owner.failures
