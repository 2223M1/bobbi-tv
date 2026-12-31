"""Public magnet selection through the stock owner and the real preparation ledger."""
from copy import deepcopy
from pathlib import Path
import sys
from threading import Event, Lock, get_ident
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.manual_magnet import ManualMagnet
from bobbi_core.magnet_file import resolve_file
from bobbi_core.preparation_host import PreparationHost
from bobbi_core.preparation_worker import PreparationWorker
from bobbi_core.public_torrent import source_origin
from bobbi_platform.runtime import _ownership_request
from episode_request_fixture import produced_request
from test_bobbi_torrent_adapter import BackendError, Clock, producer
from test_ce2077_search_completion import garden
from test_ce2089_anime_query_cache import garden_row
from test_portable_picker import picker, source
from test_provider_streaming import LIB, chain
from test_same_pack_preparation import edition, rig
from test_selected_115_preparation import ACCOUNT, DEST, FILES, HASH, RID, scene
from bobbi_torrent import entry


MAGNET = 'magnet:?xt=urn:btih:' + HASH
TOTAL = sum(row['length'] for row in FILES)


@pytest.fixture
def cold(scene):
    service = scene.service
    queue = service.queue
    queue.account, queue.destination = ACCOUNT, DEST
    directory = DEST + '/Series'
    files = [dict(name=f['path'].split('/')[-1], bytes=f['length'], path=DEST + '/' + f['path'],
                  directory=False, file_id=str(f['id'])) for f in FILES]
    folders = {'/115open': [dict(file_id='dest', path=DEST, directory=True)],
               DEST: [dict(file_id='root', path=directory, name='Series', directory=True)],
               directory: files}
    complete = dict(file_id='root', parent_id='dest', status=2, info_hash=HASH)
    state = SimpleNamespace(folders=folders, files=files, jobs=[complete], sent=[], ready=complete,
                            capacity=dict(total=1000000, free=900000), clock=Clock())

    def add(magnet, destination):
        state.sent.append((magnet, destination))
        state.jobs.append(complete)
        return dict(status='ACCEPTED_NOT_VERIFIED')

    provider = SimpleNamespace(account_scope=lambda: ACCOUNT, session=None, identified_files=lambda p: deepcopy(folders[p]),
        space=lambda _: state.capacity, offline_tasks=lambda _: deepcopy(state.jobs), add_offline=add)
    qualifier = CloudQualifier(None, 'http://127.0.0.1:19798', 'GetDownloadUrlPath',
        inspect=lambda *a: dict(duration=1900, read_bytes=200, probe_sha256='f' * 64,
                               streams=[dict(codec_type='video', codec_name='hevc')]))
    qualifier.download_url = lambda _, item: 'http://127.0.0.1:19798/fixture/' + item['file_id']
    state.qualifier, state.provider = qualifier, provider
    service.worker = PreparationWorker(queue, provider, qualifier)
    service.owner_call = scene.player.dispatch
    service.magnet = ManualMagnet(queue, service.worker, service.catalog, service._magnet_current, state.clock)
    service.lease.magnet = service.magnet
    service.lease.playback_subtitles = SimpleNamespace()
    host = scene.player.host
    bridge = PreparationHost.__new__(PreparationHost)
    bridge.stop, bridge.lock, bridge.state, bridge.lease = Event(), Lock(), 'RUNNING', service.lease
    bridge.root = host.plugin_root
    host.subtitle_root = bridge.root / 'subtitle-browser'
    host.preparation.playback_subtitle = bridge.playback_subtitle
    host.preparation.claim_magnet = bridge.claim_magnet
    host.preparation.next_magnet = bridge.next_magnet
    host.preparation.claim_next_magnet = bridge.claim_next_magnet
    scene.player.subtitle_worker = None
    service.torrent_session = None
    return state


@pytest.mark.parametrize('case', ['handoff', 'unknown_size', 'wrong_path', 'wrong_episode', 'wrong_hash',
                                  'other_file', 'expired', 'removed', 'revoked', 'no_grant'])
def test_cloud_grant_consumed_only_by_real_stock_registration(scene, picker, cold, monkeypatch, case):
    """Real selector, stock player, preparation actor, Handoff and register guard."""
    window = picker.window([])
    window._picker_account, window.prepared_session = scene.scope, scene.client
    window.item_information = dict(mode='tv', ids=dict(tmdb_id=1), tv_data=dict(season=1, episode=2), title='Series')
    selected = card(0 if case == 'unknown_size' else TOTAL)
    payload = produced_request(RID, HASH, 1, 2, selected.title)
    payload.pop('action')
    url = 'plugin://plugin.video.bobbi.torrent/play_magnet?' + urlencode(payload)
    service = scene.service
    def ensure(chosen, *, offline_115):
        assert chosen is selected and offline_115
        return dict(scene.media, tv_data=window.item_information['tv_data'], url=url, magnet=MAGNET)
    window._ensure_playback_info = ensure
    monkeypatch.setattr(entry, 'playback_config', lambda **_: pytest.fail('unexpected BT startup'))
    picker.module.uuid4 = lambda: SimpleNamespace(hex=RID)
    def tick(delay):
        cold.clock.now += delay
        action = service.magnet.take()
        if action:
            service._complete('magnet', action, service.magnet.perform(action))
    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=tick)
    xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.log = 1, 2, lambda *_: None
    gui.DialogProgress = lambda: SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
        iscanceled=lambda: False, close=lambda: None)
    gui.Dialog = lambda: SimpleNamespace(ok=lambda *args: None, notification=lambda *args, **kwargs: None)
    registered, modal = [], []
    def call(action, body, **kwargs):
        if action == 'account_status':
            return scene.scope
        assert action == 'standard_playback'
        if body['operation'] == 'register':
            data = body['data']
            assert '_torrent' not in data and 'magnet' not in data
            if case == 'wrong_path':
                data['url'] += '?other'
            elif case == 'wrong_episode':
                data['tv_data'] = dict(season=1, episode=1)
            elif case == 'wrong_hash':
                data['info_hash'] = 'f' * 40
            elif case == 'other_file':
                data['filename'] = cold.files[0]['name']
            elif case == 'expired':
                cold.clock.now += 11
            elif case == 'removed':
                service.magnet.retire(HASH)
            elif case == 'revoked':
                service.lease.revoked.set()
            elif case == 'no_grant':
                service.lease.magnet = None
            result = scene.player.dispatch(body)
            registered.append((body, result))
            return result
        return scene.player.dispatch(body)
    picker.module.call = call
    def select():
        modal.append(True)
        if len(modal) == 1:
            picker.module.queue_selected(window, selected, offline_115=True)
    success = case in ('handoff', 'unknown_size')
    assert picker.module.manual_modal(window, select) is success
    (body, reply), = registered
    assert reply['accepted'] is success
    if success:
        assert len(picker.opened) == 1 and picker.opened[0][-1][0] == 'http://127.0.0.1:19798/fixture/2'
        assert scene.player.dispatch(body) == dict(accepted=False)
        assert scene.player.session.current.state == 'submitted'
        history = []
        scene.player.session.history = history.append
        row = scene.player.session.current
        assert scene.player.session.observe(row.request_id, row.data['url'], 25, 2000)
        scene.player.session._save(row, 'STOP')
        assert [item['terminal_reason'] for item in history] == ['STARTED', 'STOP']
        assert all('url' not in item and item['transient_url'] and item['current_time'] == 25 for item in history)
        assert row.data['url'].startswith('http://127.0.0.1:')
    else:
        assert not picker.opened


def choose(scene, picker, card):
    window = picker.window([])
    window._picker_account, window.prepared_session = scene.scope, scene.client
    picker.module.uuid4 = lambda: SimpleNamespace(hex=RID)

    def call(action, message, **_):
        if action == 'account_status':
            return scene.scope
        assert action == 'standard_playback' and _ownership_request(action, message)
        return scene.player.dispatch(message)

    picker.module.call = call
    picker.module.queue_selected(window, card, offline_115=True)
    return call, window._standard_options['offline_choice']


def card(size=TOTAL):
    return source(type='Torrent', url=MAGNET, infoHash=HASH, title='Series [Group]', indexer='Jackett',
                  publicBtOrigin=source_origin('acgrip', MAGNET), size=size)


@pytest.mark.parametrize('case', ['existing', 'new', 'unknown_size', 'lost', 'lost_ipc', 'down', 'cancel', 'switched'])
def test_cold_picker_does_not_wait_for_torrserver(scene, picker, cold, monkeypatch, case):
    c, service = cold, scene.service
    if case in ('new', 'lost', 'cancel'):
        c.jobs.clear()
    call, choice = choose(scene, picker, card(0 if case == 'unknown_size' else str(TOTAL)))
    payload = produced_request(RID, HASH, 1, 2, 'Series [Group]')
    payload.pop('action')
    data = dict(scene.media, tv_data=dict(season=1, episode=2), _offline_choice=choice,
                url='plugin://plugin.video.bobbi.torrent/play_magnet?' + urlencode(payload))
    calls, local = [], []
    original = scene.client.call

    def prepare(method, intent):
        calls.append(method)
        if case == 'down':
            raise TimeoutError()
        reply = original(method, intent)
        if case == 'lost_ipc' and method == 'manual_magnet':
            raise TimeoutError()
        return reply

    scene.client.call = prepare
    if case == 'lost':
        send = c.provider.add_offline
        def lost(*args):
            send(*args)
            raise TimeoutError()
        c.provider.add_offline = lost

    def tick(delay):
        c.clock.now += delay
        scene.clock[0] += 1
        if case == 'switched':
            scene.select(request='f' * 32)
            return
        action = service.magnet.take()
        if action:
            service._complete('magnet', action, service.magnet.perform(action))
        action = service.worker.next_action()
        if action:
            service.worker.complete(action, service.worker.perform(action))

    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=tick)
    gui.DialogProgress = lambda: SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
        iscanceled=lambda: case == 'cancel' and bool(c.sent), close=lambda: None)
    def fallback(**_):
        local.append(True)
        raise BackendError('LOCAL_FALLBACK', 'metadata_timeout')
    monkeypatch.setattr(entry, 'playback_config', fallback)
    def resolve():
        return entry.resolve_for_stock(data, call, lambda: False, scene.client, offline_115=True)
    if case in ('cancel', 'switched', 'down'):
        with pytest.raises(BackendError) as error:
            resolve()
        assert error.value.category == dict(cancel='cancelled', switched='superseded', down='metadata_timeout')[case]
        assert bool(local) == (case == 'down')
        if case == 'down':
            assert calls == ['manual_magnet', 'magnet_status', 'magnet_status'] and c.clock() < 1
    else:
        result = resolve()
        assert result == dict(url='http://127.0.0.1:19798/fixture/2', filename=c.files[1]['name'],
                              size=c.files[1]['bytes'], transient_url=True)
        assert not local and c.clock() < 20
    assert c.sent == ([(MAGNET, DEST)] if case in ('new', 'lost', 'cancel') else [])
    assert calls.count('manual_magnet') == 1 and set(calls) <= {'manual_magnet', 'magnet_status'}
    assert not service.queue.db.execute('SELECT 1 FROM prepared_bindings').fetchall()
    assert not service.queue.db.execute('SELECT 1 FROM preparation_targets').fetchall()


@pytest.mark.parametrize('change', ['no_opt_in', 'other_hash', 'other_epoch', 'other_generation', 'other_size',
                                    'no_origin', 'changed_episode', 'extra_key', 'status_first'])
def test_no_retarget_or_write_grant_from_an_ordinary_reservation(scene, picker, cold, change):
    if change == 'no_opt_in':
        scene.select(consent=None)
    elif change == 'no_origin':
        scene.select()
    else:
        choose(scene, picker, card())
        scene.player.dispatch(dict(operation='torrent_reserve', request_id=RID, selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=scene.player.session.current.generation, release_bytes=TOTAL)
    if change == 'other_hash':
        intent['source_info_hash'] = 'a' * 40
    elif change == 'other_epoch':
        scene.accounts.logout(scene.scope)
    elif change == 'other_generation':
        intent['generation'] += 1
    elif change == 'other_size':
        intent['release_bytes'] += 1
    elif change == 'extra_key':
        intent['url'] = MAGNET
    elif change == 'changed_episode':
        assert scene.client.magnet(intent, status=False)['state'] == 'pending'
        intent = dict(intent, media=dict(intent['media'], episode=2))
    with pytest.raises((ValueError, RuntimeError)):
        scene.client.magnet(intent, status=change == 'status_first')
    assert not cold.sent and not scene.service.queue.due()


@pytest.mark.parametrize('size', ['9007199254740993', 32768, '12.5', 1.5, True, -1, 2**63, '1 GiB'])
def test_picker_only_accepts_the_complete_public_feed_integer_size(scene, chain, garden, picker, size):
    feed = 'http://127.0.0.1:9117/api/v2.0/indexers/acgrip/results/torznab/api'
    client = chain.jackett.Jackett('http://127.0.0.1', '', '9117', None)
    item = dict(guid=MAGNET, link=MAGNET, size=size, title='Series S01',
                jackettindexer={'@id': 'acgrip', '#text': 'ACG.RIP'})
    actual, = client.parse_response(SimpleNamespace(_am6b_items=[item], _bobbi_query_url=feed))
    window = picker.window([])
    window._picker_account, window.prepared_session = scene.scope, scene.client
    expected = int(size) if size in ('9007199254740993', 32768) else 0
    assert picker.module._offline_candidate(window, actual).release_bytes == expected
    if expected:
        assert picker.module._offline_candidate(window, garden_row(garden, size=expected)).release_bytes == expected
    other = source(type='Torrent', url=MAGNET, infoHash=HASH, size=TOTAL, stremioMetadata=dict(videoSize=TOTAL))
    assert picker.module._offline_candidate(window, other).release_bytes == 0


@pytest.mark.parametrize('case', ['another_cut', 'wrong_episode', 'wrong_title', 'duplicate_path', 'wrong_parent',
                                  'wrong_root', 'forbidden', 'swapped', 'added', 'removed', 'not_video', 'cancelled'])
def test_no_partial_or_ambiguous_cloud_identity(scene, cold, case):
    media = scene.intent['media']
    files = cold.files
    if case == 'another_cut':
        other = 'Series S01E01 [Another].mkv'
        files.append(dict(files[0], name=other, path=DEST + '/Series/' + other, file_id='other'))
    if case == 'wrong_episode':
        files.pop(0)
    if case == 'wrong_title':
        files[0].update(name='Other S01E01.mkv', path=DEST + '/Series/Other S01E01.mkv')
    if case == 'duplicate_path':
        files.append(dict(files[0], file_id='copy'))
    if case in ('wrong_parent', 'wrong_root'):
        cold.ready['parent_id' if case == 'wrong_parent' else 'file_id'] = 'other'
    if case == 'forbidden':
        files[1]['forbidden'] = True
    inspect = cold.qualifier.inspect

    def probe(*args):
        if case == 'swapped':
            files[0]['file_id'] = 'replacement'
        if case == 'removed':
            cold.jobs.clear()
        if case == 'added':
            other = 'Series S01E01 [Another].mkv'
            files.append(dict(files[0], name=other, path=DEST + '/Series/' + other, file_id='other'))
        result = inspect(*args)
        if case == 'not_video':
            result['streams'] = []
        return result
    cold.qualifier.inspect = probe
    with pytest.raises(ValueError):
        resolve_file(cold.provider, DEST, cold.ready, media, scene.service.catalog.lookup(media),
                     cold.qualifier, lambda: case == 'cancelled')


@pytest.mark.parametrize('existing,group', [(True, 'kamigami'), (False, 'dbd')])
def test_session_tick_verifies_real_pack_layout_and_corrects_the_estimate(rig, existing, group):
    manual, table, videos, rig.catalog = edition(group, 2)
    rig.metadata[table['hash']] = table
    s = rig.service
    s.owner_call = lambda _: True
    s.magnet.worker, s.magnet.clock = s.worker, lambda: rig.now
    size = sum(f['length'] for f in table['file_stats'])
    intent = dict(request_id=manual['request_id'], generation=1, source_info_hash=table['hash'],
                  release_bytes=size - 1, media=manual['media'])
    if existing:
        rig.cloud.add(table)
    else:
        def add(*args):
            rig.cloud.adds.append(args)
            rig.cloud.add(table)
            return dict(status='ACCEPTED_NOT_VERIFIED')
        rig.cloud.add_offline = add
        rig.cloud.space = lambda _: dict(total=10 * size, free=5 * size)
    assert s.dispatch('manual_magnet', intent)['state'] == 'pending'
    rig.until(lambda: s.dispatch('magnet_status', intent)['state'] != 'pending')
    response = s.dispatch('magnet_status', intent)
    assert response['state'] == 'ready', rig.reports
    assert response['filename'] == videos[1]['path'].split('/')[-1]
    assert not rig.lookups and rig.count() == 0 and len(rig.cloud.adds) == int(not existing)
    if not existing:
        (request, selection), = s._validate(manual)
        receipt = rig.queue.request(request, selection)
        assert receipt['existing'] and rig.queue.status(receipt['task_id'])['reserved_bytes'] == size
        with pytest.raises(ValueError, match='changed size'):
            rig.queue.request(dict(request, bytes_required=size + 1), selection)
        assert len(rig.cloud.adds) == 1


@pytest.mark.parametrize('case', ['movie','opaque','disc_file','wrong_year', 'wrong_release', 'two_cuts', 'short_film', 'missing_identity'])
def test_one_movie_at_task_root_requires_real_catalogue_year_and_media(scene, cold, case):
    media = dict(scene.intent['media'], kind='movie', season=0, episode=0, title='Film', release_title='Film 2026')
    if case == 'wrong_release':
        media.update(release_title='Film 2004')
    catalog = dict(scene.service.catalog.lookup(media), kind='movie', aliases=['Film'])
    name = 'Film.2025.1080p.mkv' if case == 'wrong_year' else 'Film.2026.1080p.mkv'
    name = {'opaque':'movie.mkv','disc_file':'00001.m2ts'}.get(case,name)
    item = dict(name=name, path=DEST + '/' + name, directory=False, file_id='root', bytes=100000)
    if case == 'two_cuts':
        cold.files.clear()
        cold.files.extend(dict(item, file_id=str(n), name=f'Film.2026.{n}p.mkv',
            path=DEST + f'/Series/Film.2026.{n}p.mkv') for n in (720, 1080))
    else:
        cold.folders[DEST] = [item]
    if case == 'short_film':
        cold.qualifier.inspect = lambda *_: dict(duration=75)
    if case == 'missing_identity':
        catalog['id'] = 17
    def resolve():
        return resolve_file(cold.provider, DEST, cold.ready, media, catalog, cold.qualifier, lambda: False)
    if case in ('movie','opaque','disc_file'):
        assert resolve() == dict(path='http://127.0.0.1:19798/fixture/root', bytes=item['bytes'], filename=name)
    else:
        with pytest.raises(ValueError):
            resolve()


@pytest.mark.parametrize('case', ['no_size', 'no_space', 'uncertain', 'duplicate', 'retire',
                                  'existing_download', 'after_cancel', 'account_changed', 'restarted', 'delayed'])
def test_inspection_never_replays_mutations_or_outlives_its_picker(scene, picker, cold, case):
    size = 0 if case == 'no_size' else TOTAL
    call, _ = choose(scene, picker, card(size))
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=size)
    service = scene.service
    queue = service.queue
    if case == 'duplicate':
        cold.jobs.append(dict(cold.ready))
    elif case == 'existing_download':
        cold.jobs[0]['status'] = 1
    else:
        cold.jobs.clear()
    if case == 'no_space':
        cold.capacity['free'] = TOTAL
    if case == 'account_changed':
        cold.provider.account_scope = lambda: 'different'
    if case == 'uncertain':
        assert queue.begin_submission('7' * 32, 1000000, 900000, magnet=(HASH, TOTAL))
        queue.submitted('7' * 32, False)
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    action = service.magnet.take()
    if case == 'uncertain':
        assert action is None and service.worker.followup is None
        return
    if case == 'after_cancel':
        scene.player.session.retire('CANCELLED')
    reply = service.magnet.perform(action)
    if case == 'retire':
        service.magnet.retire(HASH)
    if case == 'delayed':
        cold.clock.now += 31
    service._complete('magnet', action, reply)
    if case == 'restarted':
        assert service.worker.followup
        worker = PreparationWorker(queue, cold.provider, cold.qualifier)
        assert not queue.begin_submission('8' * 32, 1000000, 900000, magnet=(HASH, TOTAL))
        assert worker.next_action().kind == 'poll'
        return
    if case == 'existing_download':
        cold.clock.now += 2
        cold.jobs.clear()
        action = service.magnet.take()
        assert action[1] is False
        service._complete('magnet', action, service.magnet.perform(action))
    assert service.magnet.reply['state'] in ('missing', 'unavailable')
    assert not cold.sent and not service.worker.followup and not queue.due()


def test_real_picker_and_adapter_preserve_the_whole_pack_choice(chain, garden, picker, monkeypatch, scene):
    sys.modules['xbmcgui'].WindowXMLDialog = object
    monkeypatch.setitem(sys.modules, 'lib.portable', picker.module)
    chain.stub('lib.clients.catalog_providers', provider_for=lambda _: '', resolve_source=None)
    chain.stub('lib.clients.stremio.playback', resolve_stremio_playback_url=None)
    chain.stub('lib.utils.general.utils', Indexer=None, IndexerType=None, truncate_text=None)
    chain.stub('lib.utils.general.cinema_source_rank', uses_anime_groups=lambda *_: False)
    chain.stub('lib.utils.player.direct_continuity', attach_source=lambda *_: None)
    chain.stub('lib.utils.debrid.debrid_utils', _is_torrent_ready_in_debrid=None, get_magnet_from_uri=None)
    chain.stub('lib.utils.kodi.utils', ADDON=None, kodilog=lambda *_: None, translation=str)
    chain.stub('lib.utils.player.utils', get_jacktorr_url=producer(monkeypatch))
    base = chain.load('lib.gui.base_window', LIB/'gui/base_window.py').BaseWindow
    window = object.__new__(base)
    window.item_information = dict(mode='movies', request_id=RID, selection_policy='exact',
                                   title='Film', ids={'tmdb_id': 1})
    window.playback_client = None
    actual = garden_row(garden, size=TOTAL, title='Film.2026.1080p', magnet=MAGNET)
    data = window._ensure_playback_info(actual, offline_115=True)
    assert data['is_torrent'] and data['info_hash'] == HASH and 'filename' not in data
    call, choice = choose(scene, picker, actual)
    assert choice.release_bytes == TOTAL
    sys.modules['xbmcgui'].DialogProgress = lambda: SimpleNamespace(
        create=lambda *_: None, update=lambda *_: None, iscanceled=lambda: False, close=lambda: None)
    data.update(_offline_choice=choice, _account=scene.scope)
    def check(intent, *, status):
        assert not status and intent['source_info_hash'] == HASH and intent['release_bytes'] == TOTAL
        assert intent['media']['release_title'] == actual.title and 'magnet:' not in str(intent)
        return dict(state='ready', request_id=RID, source_info_hash=HASH, bytes=TOTAL,
                    path='http://127.0.0.1:19798/fixture', filename=actual.title + '.mkv')
    scene.client.magnet = check
    monkeypatch.setattr(entry, 'playback_config', lambda **kw: pytest.fail('unexpected BT startup'))
    assert entry.resolve_for_stock(data, call, lambda: False, scene.client, offline_115=True)['size'] == TOTAL


@pytest.mark.parametrize('case', ['cancelled', 'expired', 'different_picker'])
def test_cancellation_after_capacity_read_cannot_start_a_transfer(scene, picker, cold, case):
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    service = scene.service
    cold.jobs.clear()
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    inspect = service.magnet.take()
    response = service.magnet.perform(inspect)
    assert response['state'] == 'capacity'
    if case == 'cancelled':
        scene.player.session.retire('CANCELLED')
    service._complete('magnet', inspect, response)
    action = service.worker.next_action()
    assert action.kind == 'submit'
    if case == 'expired':
        cold.clock.now += 31
    elif case == 'different_picker':
        scene.select(request='a' * 32)
    assert service.worker.complete(action, service.worker.perform(action))
    assert not cold.sent and not service.queue.db.execute('SELECT 1 FROM tasks').fetchone()


def test_busy_lane_and_slow_cd2_reads_have_distinct_budgets(scene, picker, cold):
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    service = scene.service
    cold.jobs.clear()
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    cold.clock.now += 12
    operation = service.magnet.take()
    cold.clock.now += 14
    assert scene.client.magnet(intent, status=True)['task']['state'] == 'lookup'
    response = service.magnet.perform(operation)
    cold.clock.now += 6
    service._complete('magnet', operation, response)
    for expected in ('submit', 'poll'):
        scene.clock[0] += 2
        action = service.worker.next_action()
        assert action.kind == expected
        service.worker.complete(action, service.worker.perform(action))
    cold.clock.now += 18
    inspect = service.magnet.take()
    assert inspect[2]['file_id'] == 'root'
    calls = []
    cold.provider.offline_tasks = lambda folder: calls.append(folder) or cold.jobs
    service._complete('magnet', inspect, service.magnet.perform(inspect))
    assert calls == [DEST]
    assert scene.client.magnet(intent, status=True)['state'] == 'ready'


def test_reselecting_an_inflight_pack_can_finish_after_the_initial_lookup_window(scene, picker, cold):
    service, task = scene.service, '7' * 32
    queue = service.queue
    assert queue.begin_submission(task, 1000000, 900000, magnet=(HASH, TOTAL), click='1' * 32)
    queue.submitted(task, True)
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    assert scene.client.magnet(intent, status=False)['task']['state'] == 'submitted'
    assert service.magnet.take() is None
    cold.clock.now += 40
    scene.clock[0] += 40
    poll = service.worker.next_action()
    assert poll.kind == 'poll'
    service.worker.complete(poll, service.worker.perform(poll))
    inspect = service.magnet.take()
    assert inspect and not inspect[1]
    service._complete('magnet', inspect, service.magnet.perform(inspect))
    assert scene.client.magnet(intent, status=True)['state'] == 'ready'
    assert not cold.sent


@pytest.mark.parametrize('case', ['new', 'old', 'no_capacity', 'cancel', 'automatic', 'retained_bt'])
def test_only_a_fresh_manual_click_can_reopen_an_explicitly_removed_transfer(scene, picker, cold, case):
    service = scene.service
    queue = service.queue
    original = RID if case == 'old' else 'a' * 32
    assert queue.begin_submission('7' * 32, 1000000, 900000, magnet=(HASH, TOTAL), click=original)
    queue.submitted('7' * 32, True)
    if case == 'retained_bt':
        from test_selected_115_preparation import LocalTorrent
        service.torrent_session = LocalTorrent()
        (request, selection), = service._validate(scene.intent)
        queue.request(request, dict(selection, request_id=original))
    queue.retire_offline(ACCOUNT, DEST, HASH, True)
    cold.jobs.clear()
    if case == 'no_capacity':
        cold.capacity['free'] = 0
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    if case == 'automatic':
        with pytest.raises(ValueError):
            scene.client.call('prepare', dict(scene.intent, purpose='current'))
        return
    state = scene.client.magnet(intent, status=False)['state']
    if case == 'retained_bt':
        assert state == 'retired'
        assert scene.client.call('prepare_selected', scene.intent)['state'] == 'queued'
        checked = service.intake.take()
        service._complete('intent', checked, service._validate(checked))
        assert queue.db.execute("SELECT 1 FROM tasks WHERE state='queued'").fetchone()
        return
    if case == 'old':
        assert state == 'retired' and not service.magnet.take()
        return
    inspect = service.magnet.take()
    service._complete('magnet', inspect, service.magnet.perform(inspect))
    if case == 'cancel':
        scene.player.session.retire('CANCELLED')
    action = service.worker.next_action()
    if action:
        service.worker.complete(action, service.worker.perform(action))
    assert cold.sent == ([(MAGNET, DEST)] if case == 'new' else [])
    old = queue.status('7' * 32)
    assert old['state'] == 'suppressed' and old['dedup_key'].startswith('removed:') == (case == 'new')


@pytest.mark.parametrize('case', ['previous', 'next', 'missing_order', 'missing_forward_order', 'swapped',
                                  'cancelled', 'retired', 'pending_stop', 'expired', 'auto'])
def test_explicit_cloud_pack_change_rechecks_the_member_before_consuming_its_grant(scene, picker, cold, case):
    from test_episode_sequence import series, catalog
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    service, player = scene.service, scene.player
    lookup = service.catalog.lookup
    if case not in ('missing_order', 'missing_forward_order'):
        order = catalog(*series(identifier=1, counts=(3,)))['episode_sequence']
        service.catalog.lookup = lambda media: dict(lookup(media), episode_sequence=order)
    service.lease.playback_subtitles = SimpleNamespace(qualifier=cold.qualifier,
        provider_factory=lambda: SimpleNamespace(**dict(vars(cold.provider), session=SimpleNamespace(close=lambda: None))))
    intent = dict(request_id=RID, source_info_hash=HASH, media=dict(scene.intent['media'], episode=2),
                  generation=ticket['generation'], release_bytes=TOTAL)
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    for _ in range(2):
        step = service.magnet.take()
        service._complete('magnet', step, service.magnet.perform(step))
    result = scene.client.magnet(intent, status=True)
    data = dict(scene.media, tv_data=dict(season=1, episode=2), url=result['path'], size=result['bytes'],
                filename=result['filename'], transient_url=True)
    data.pop('is_torrent')
    assert player.dispatch(dict(operation='register', data=data, request_id=RID))['accepted']
    assert player.session.observe(RID, result['path'], 120, 1400)
    row = player.session.current
    if case == 'swapped':
        cold.files[0]['file_id'] = 'other'
    direction = None if case == 'auto' else 1 if case in ('next', 'missing_forward_order') else -1
    manual = EpisodeHandoff.start(row.data, final=True, direction=direction)
    target = player.next_with_subtitle(manual, lambda: False)
    assert row.state == 'playing' and not cold.sent and not service.queue.due()
    if case in ('missing_order', 'missing_forward_order', 'swapped'):
        assert target is None and manual.reply.failure.outcome == 'error'
        return
    expected = 3 if case in ('next', 'auto') else 1
    assert target['tv_data'] == dict(season=1, episode=expected)
    assert target['url'].endswith('/fixture/' + str(expected))
    if case == 'cancelled':
        row.cancel.set()
    if case == 'retired':
        row.state = 'retired'
    if case == 'expired':
        cold.clock.now += 11
    if case == 'pending_stop':
        row.pending_stop = ('STOPPED', cold.clock())
    claim = player.host.preparation.claim_next_magnet
    assert not claim(row, dict(target, url=target['url'] + 'x'))
    assert claim(row, target) == (case in ('previous', 'next'))
    assert not claim(row, target)


@pytest.mark.parametrize('case', ['continue', 'no_prefetch', 'policy_off', 'manual_stop', 'early_end',
                                  'gone', 'swapped', 'changed_edition', 'gap', 'lost_account'])
def test_only_natural_eof_can_open_an_unchanged_sibling_in_the_same_cloud_directory(
        scene, picker, cold, monkeypatch, case):
    from bobbi_platform import kodi
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                              selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=scene.intent['media'],
                  generation=ticket['generation'], release_bytes=TOTAL)
    service, player = scene.service, scene.player
    actor = player.session
    closed = []
    def factory():
        return SimpleNamespace(**dict(vars(cold.provider), session=SimpleNamespace(close=lambda: closed.append(True))))
    service.lease.playback_subtitles = SimpleNamespace(provider_factory=factory, qualifier=cold.qualifier)
    if case == 'changed_edition':
        name = 'Series S01E02 [Other].mkv'
        cold.files[1].update(name=name, path=DEST + '/Series/' + name)
    if case == 'gap':
        cold.files.pop(1)
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    for _ in range(2):
        step = service.magnet.take()
        service._complete('magnet', step, service.magnet.perform(step))
    result = scene.client.magnet(intent, status=True)
    assert result['state'] == 'ready' and 'pack' not in result
    data = dict(scene.media, url=result['path'], size=result['bytes'], filename=result['filename'], transient_url=True)
    data.pop('is_torrent')
    actor.clock = cold.clock
    assert player.dispatch(dict(operation='register', data=data, request_id=RID))['accepted']
    monkeypatch.setattr(kodi, 'standard_handoff', picker.module.standard_handoff)
    player.player = SimpleNamespace(isPlaying=lambda: False)
    player.av_generation = 0
    actor.next_loader, actor.open_next = player.next_with_subtitle, player.open_next
    actor.next_policy = lambda prefetch: (case != 'no_prefetch' if prefetch else case != 'policy_off')
    def tick(playing):
        actor.tick(playing)
        if actor.worker:
            actor.worker.join(2)
            assert not actor.worker.is_alive()
            actor.tick(playing)
    def playing():
        row = actor.current
        player.av_generation += 1
        assert actor.observe(row.request_id, row.data['url'], 1955, 2000,
                             av_started_at=cold.clock(), av_generation=player.av_generation)
        assert row.clock.av_started
        tick(True)
        return row
    def end(row):
        request = row.request_id
        assert actor.observe(request, row.data['url'], 1999, 2000)
        assert actor.terminal(request, 'ENDED')
        cold.clock.now += 1
        tick(False)
    row = playing()
    assert not cold.sent and not closed and not picker.opened
    preview = actor.current.next_episode.candidate
    if case in ('changed_edition', 'gap'):
        assert not preview
    else:
        assert preview and preview['tv_data']['episode'] == 2
        assert actor.current.next_episode.proof.recheck and 'url' not in preview
    if case == 'gone':
        cold.jobs.clear()
    if case == 'swapped':
        cold.files[1]['file_id'] = 'replacement'
    if case == 'lost_account':
        service.lease.revoked.set()
    if case in ('manual_stop', 'early_end'):
        assert not actor.terminal(RID, 'STOPPED' if case == 'manual_stop' else 'ENDED')
        tick(False)
    else:
        end(row)
    if case in ('continue', 'no_prefetch'):
        assert len(picker.opened) == 1 and picker.opened[-1][1].endswith('/fixture/2')
        child = playing()
        assert child.data['tv_data']['episode'] == 2 and '_torrent' not in child.data
        assert actor.current.next_episode.candidate['tv_data']['episode'] == 3
        end(child)
        assert len(picker.opened) == 2 and picker.opened[-1][1].endswith('/fixture/3')
        assert len(closed) == 2
    else:
        assert not picker.opened
    assert not cold.sent and not service.queue.due()


@pytest.mark.parametrize('queryless', [False, True])
@pytest.mark.parametrize('initial_visibility', ['empty', 'before_read', 'during_read'])
def test_cold_magnet_and_continuation_read_only_the_current_episodes_simplified_sibling(
        scene, picker, cold, monkeypatch, initial_visibility, queryless):
    from bobbi_core.prepared_subtitles import PreparedSubtitles, magnet_lookup
    from bobbi_platform import kodi
    from lib.services import startup_tracks
    from test_bobbi_torrent_adapter import Response
    from test_prepared_cd2_subtitles import ASS
    service, player = scene.service, scene.player
    actor = player.session
    reads, bodies, history, online, attached = [], {}, [], [], []
    requested, release = Event(), Event()
    reports = []
    monkeypatch.setattr(player.host, 'report', reports.append)
    if queryless:
        download = cold.qualifier.download_url
        cold.qualifier.download_url = lambda provider, item: (download(provider, item)
            if item['path'].endswith('.ass') else
            'http://127.0.0.1:19798/static/http/127.0.0.1:19798/False/' + item['file_id'] + '?fixture=1')
    for video in cold.files[:]:
        for script in ('tc', 'sc'):
            key = video['file_id'] + '-' + script
            name = video['name'][:-4] + '.' + script + '.ass'
            bodies[key] = ASS.replace('English', key).encode('utf-16')
            cold.files.append(dict(video, file_id=key, name=name, path=DEST + '/Series/' + name,
                                   bytes=len(bodies[key])))

    def get(url, **options):
        key = url.rsplit('/', 1)[1]
        reads.append((key, get_ident()))
        if initial_visibility == 'during_read' and key == '3-sc':
            requested.set()
            assert release.wait(3)
        raw = bodies[key]
        response = Response(raw, status=206)
        response.headers = {'Content-Range': f'bytes 0-{len(raw)-1}/{len(raw)}'}
        return response

    def factory():
        session = SimpleNamespace(get=get, close=lambda: None)
        return SimpleNamespace(**dict(vars(cold.provider), session=session))

    def rpc(method, params):
        if method == 'Player.GetActivePlayers':
            return [dict(playerid=1, type='video')]
        if method == 'Player.GetItem':
            return dict(item=dict(file=data['url'].partition('?')[0] if queryless else data['url']))
        assert method == 'Player.GetProperties'
        if initial_visibility != 'empty' and episode == 3:
            return dict(subtitles=[dict(index=0, language='jpn', isdefault=True), dict(index=1, language='jpn')],
                        currentsubtitle=dict(index=0), subtitleenabled=visible)
        return dict(subtitles=[], currentsubtitle={}, subtitleenabled=False)

    reader = service.lease.playback_subtitles = PreparedSubtitles(factory, cold.qualifier)
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: 'zho')
    monkeypatch.setattr(startup_tracks, '_audio', lambda: None)
    monkeypatch.setattr(kodi, 'standard_handoff', picker.module.standard_handoff)
    monkeypatch.setattr(kodi, 'rpc', rpc)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(notification=lambda *a, **k: None))
    player.host.subtitle_candidates = lambda: online.append(True)
    tag = SimpleNamespace(getUniqueID=lambda _: request)
    player.player = SimpleNamespace(isPlaying=lambda: False, isPlayingVideo=lambda: True, setSubtitles=attached.append,
        getPlayingFile=lambda: data['url'], getVideoInfoTag=lambda: tag, getPlayingItem=lambda: SimpleNamespace(
            getProperty=lambda _: request, getPath=lambda: data['url'], getVideoInfoTag=lambda: tag))
    player.av_generation = player.stream_revision = 0
    actor.history, actor.clock = history.append, cold.clock
    actor.next_loader, actor.open_next = player.next_with_subtitle, player.open_next
    actor.next_policy = lambda prefetch: not prefetch
    call, _ = choose(scene, picker, card())
    ticket = call('standard_playback', dict(operation='torrent_reserve', request_id=RID,
                                             selection_identity='bt:' + HASH))
    intent = dict(request_id=RID, source_info_hash=HASH, media=dict(scene.intent['media'], episode=2),
                  generation=ticket['generation'], release_bytes=TOTAL)
    assert scene.client.magnet(intent, status=False)['state'] == 'pending'
    for _ in range(2):
        step = service.magnet.take()
        service._complete('magnet', step, service.magnet.perform(step))
    result = scene.client.magnet(intent, status=True)
    assert result['state'] == 'ready' and not {'pack', 'capture', 'siblings'}.intersection(result)
    data = dict(scene.media, tv_data=dict(season=1, episode=2), url=result['path'], size=result['bytes'],
                filename=result['filename'], transient_url=True)
    data.pop('is_torrent')
    assert player.dispatch(dict(operation='register', data=data, request_id=RID))['accepted']

    for episode in (2, 3):
        row = actor.current
        request, data = row.request_id, row.data
        assert data['tv_data']['episode'] == episode and data['resolved_backend'] == 'cloud_magnet_115'
        assert not {'_torrent', 'prepared_resource_id', 'siblings', '_cd2_lookup'}.intersection(data)
        assert not reads and list(reader.pending) == [magnet_lookup(data)]
        player.av_generation += 1
        opening = initial_visibility != 'empty' and episode == 3
        visible = False
        assert actor.observe(request, data['url'], 0 if opening else 1955, 2000, av_started_at=cold.clock(),
                             av_generation=player.av_generation)
        player.dispatch(dict(operation='subtitle_start', request_id=request,
                             data=dict(_account=scene.scope, _cd2_lookup=('wrong',))))
        player.bound, player.bound_epoch = request, row.generation
        if queryless:
            from lib.services.native_streams import LocalProjection
            label = data['url'].partition('?')[0]
            view = LocalProjection.capture(row, label)
            assert view and view.current(player, row)
            assert LocalProjection.capture(row, label + 'other') is None
            proof, row.source.magnet_projection = row.source.magnet_projection, None
            assert not view.current(player, row)
            row.source.magnet_projection = proof
            data['size'] += 1
            assert not view.current(player, row)
            data['size'] -= 1
            data['url'] += 'other'
            assert not view.current(player, row)
            data['url'] = view.path
            tag.getUniqueID = lambda _: 'other'
            assert not view.current(player, row)
            tag.getUniqueID = lambda _: request
        tracks = startup_tracks.PlaybackSubtitleController(cold.clock())
        tracks.observe(player, row)
        if opening and initial_visibility == 'during_read':
            # CE2286: fullscreen enabled the same default at 1.053 s while
            # CD2 was returning this episode's single verified ASS range.
            try:
                for elapsed, position in ((.350, 0), (.553, -.064), (.374, .135), (.377, .677)):
                    cold.clock.now += elapsed
                    assert actor.observe(request, data['url'], position, 2000)
                    tracks.observe(player, row)
                assert requested.wait(1)
                visible = True
                cold.clock.now += .376
                assert actor.observe(request, data['url'], 1.053, 2000)
                tracks.observe(player, row)
            finally:
                release.set()
            player.subtitle_worker.join(2)
            assert 'SUBTITLE_CD2_UNAVAILABLE' not in reports
            assert not tracks.stop.is_set()
        elif opening:
            # CE2285: the first normal video frame followed the same Japanese
            # default becoming visible at -132 ms. No remote action intervened.
            for elapsed, position, visible in ((.38, 0, False), (.523, -.132, True), (.373, .094, True),
                                               (.374, .295, True)):
                cold.clock.now += elapsed
                assert actor.observe(request, data['url'], position, 2000)
                tracks.observe(player, row)
            assert player.subtitle_worker is not None
        player.subtitle_worker.join(2)
        player._subtitles()
        cold.clock.now += 2
        tracks.observe(player, row)
        key = f'{episode}-sc'
        chosen, thread = reads.pop()
        assert chosen == key and thread != get_ident() and not reads and not online and not reader.pending
        local = Path(attached.pop())
        assert not attached and str(local) == row.tracks.candidate['file']
        assert local.parent == player.host.subtitle_root and local.name.endswith('.zh.ass')
        assert local.read_bytes() == bodies[key].decode('utf-16').encode()
        if episode == 2:
            assert actor.observe(request, data['url'], 1999, 2000)
            assert actor.terminal(request, 'ENDED')
            cold.clock.now += 1
            actor.tick(False)
            actor.worker.join(2)
            actor.tick(False)
            assert len(picker.opened) == 1
    assert history and all('url' not in item and '_cd2_lookup' not in item and '.ass' not in str(item)
                           for item in history)
