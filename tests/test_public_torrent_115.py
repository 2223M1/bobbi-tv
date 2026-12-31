"""Selected public metainfo through the stock resolver, owner and 115 preparation queue."""
import hashlib
import json
import sys
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import requests

from test_bobbi_torrent_adapter import Clock, Response, config, producer
from test_cold_magnet_115 import TOTAL, cold
from test_ce2077_search_completion import garden
from test_ce2089_anime_query_cache import garden_row
from test_portable_picker import picker, source
from test_provider_streaming import LIB, chain
from test_selected_115_preparation import ACCOUNT, DEST, FILES, RID, scene
from episode_request_fixture import produced_request
from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.episode_identity import bind_selected_episode, resolve_episode_binding
from bobbi_core.preparation_worker import PreparationWorker
from bobbi_core.public_torrent import source_origin
from bobbi_core.prepared_index import publish
from bobbi_core.prepared_resolver import PreparedResolver
from bobbi_core.resolve_lane import ResolveLane
from bobbi_platform.runtime import _ownership_request
from bobbi_torrent import entry
from bobbi_torrent.backend import BackendError
from bobbi_torrent.stock import selected_source
from bobbi_torrent.torrent_identity import TorrentPolicy, torrent_hash


DIRECT = 'https://acg.rip/t/366665.torrent'
RELAY = 'http://127.0.0.1:9117/dl/acgrip/?apikey=local-secret&path=encrypted-one'
FEED = 'http://127.0.0.1:9117/api/v2.0/indexers/acgrip/results/torznab/api'


def value(raw):
    return str(len(raw)).encode() + b':' + raw


def metainfo(extra=b'', root=b''):
    files = b''.join(b'd6:lengthi%de4:pathl' % f['length']
        + value(f['path'].split('/')[-1].encode()) + b'ee' for f in FILES)
    info = (b'd5:filesl' + files + b'e4:name6:Series12:piece lengthi65536e6:pieces20:'
            + b'x' * 20 + extra + b'e')
    return b'd' + root + b'4:info' + info + b'e', hashlib.sha1(info).hexdigest()


@pytest.mark.parametrize('extra,root,allowed', [
    (b'', b'', True), (b'7:privatei0e', b'', True),
    (b'7:privatei1e', b'', False), (b'7:private1:0', b'', False),
    (b'', b'7:privatei1e', False),
    (b'', b'8:announce' + value(b'udp://tracker.opentrackr.org:1337/announce'), True),
    (b'', b'8:announce' + value(b'https://private.test/passkey/announce'), False),
    (b'', b'13:announce-listll' + value(b'https://tracker.test/announce?passkey=secret') + b'ee', False),
    (b'', b'8:url-list' + value(b'https://files.test/private'), False),
])
def test_public_policy_reads_exact_bencoded_fields_without_changing_local_identity(extra, root, allowed):
    body, expected = metainfo(extra, root)
    policy = TorrentPolicy('acgrip')
    assert torrent_hash(body, torrent_policy=policy) == torrent_hash(body) == expected
    assert policy.verified == (expected if allowed else None)
    assert policy.release_bytes == (TOTAL if allowed else 0)
    policy = TorrentPolicy('acgrip')
    torrent_hash(b'd4:infod4:name1:aee', torrent_policy=policy)
    assert policy.verified is None


@pytest.mark.parametrize('files,allowed', [
    (b'6:lengthi16384e', 16384),
    (b'6:lengthi0e', 0),
    (b'6:lengthi16385e', 0),  # Two pieces required.
    (b'6:lengthi9223372036854775808e', 0),
    (b'5:filesld6:lengthi12e4:pathl1:a1:bee' + b'd6:lengthi0e4:pathl1:ceee', 12),
    (b'5:filesld6:lengthi12e4:pathl1:aee' + b'd4:pathl1:beee', 0),
    (b'5:filesld6:lengthi12e4:pathl1:aee' + b'd6:lengthi-4e4:pathl1:beee', 0),
    (b'5:filesld6:lengthi12e4:pathl2:..eee', 0),
    (b'5:filesld6:lengthi12e4:pathleee', 0),
    (b'5:filesld6:lengthi12e4:pathl1:aeee6:lengthi1e', 0),
    (b'5:filesld6:lengthi12e4:pathl1:aee1:xe', 0),
])
def test_only_a_complete_v1_size_can_authorize_a_cloud_download(files, allowed):
    info = b'd' + files + b'4:name1:a12:piece lengthi16384e6:pieces20:' + b'x' * 20 + b'e'
    policy = TorrentPolicy('acgrip')
    actual = torrent_hash(b'd4:info' + info + b'e', torrent_policy=policy)
    assert actual == hashlib.sha1(info).hexdigest()
    assert policy.verified == (actual if allowed else None) and policy.release_bytes == allowed


@pytest.mark.parametrize('case', ['existing', 'new', 'lost', 'lost_ipc', 'cancel', 'switch', 'private', 'outage'])
def test_verified_metainfo_uses_the_stock_cloud_grant_before_any_engine(scene, picker, cold, monkeypatch, case):
    from test_cold_magnet_115 import choose
    body, actual = metainfo(b'7:privatei1e' if case == 'private' else b'')
    advertised = actual.upper() if case == 'new' else ''
    call, choice = choose(scene, picker, source(type='Torrent', url=RELAY, guid=DIRECT, infoHash=advertised,
        title='Series [Group]', size=1, indexer='Jackett', publicBtOrigin=source_origin('acgrip', RELAY)))
    service, calls, downloads, local = scene.service, [], [], []
    cold.ready.update(info_hash=actual)
    if case in ('new', 'lost', 'cancel'):
        cold.jobs.clear()
    payload = produced_request(RID, advertised, 1, 2, 'Series [Group]', locator=RELAY, action='play_url')
    payload.pop('action')
    data = dict(scene.media, tv_data=dict(season=1, episode=2), _offline_choice=choice, info_hash=advertised,
                url='plugin://plugin.video.bobbi.torrent/play_url?' + urlencode(payload))

    def fetch(session, url, **kwargs):
        assert not session.trust_env and not calls and not local
        downloads.append(url)
        response = Response(body, 200)
        response.raise_for_status = lambda: None
        return response

    original = scene.client.call
    def prepare(method, intent):
        assert downloads == [RELAY] and not local and method in ('manual_magnet', 'magnet_status')
        assert intent['source_info_hash'] == actual and intent['release_bytes'] == TOTAL
        assert 'local-secret' not in str(intent) and 'http' not in str(intent)
        calls.append(method)
        if case == 'outage':
            raise TimeoutError()
        result = original(method, intent)
        if case == 'lost_ipc' and method == 'manual_magnet':
            raise TimeoutError()
        return result
    scene.client.call = prepare
    if case == 'lost':
        submit = cold.provider.add_offline
        def lost(*args):
            submit(*args)
            raise TimeoutError()
        cold.provider.add_offline = lost

    def tick(delay):
        cold.clock.now += delay
        scene.clock[0] += 1
        if case == 'switch':
            scene.accounts.logout(scene.scope)
            return
        action = service.magnet.take()
        if action:
            service._complete('magnet', action, service.magnet.perform(action))
        action = service.worker.next_action()
        if action:
            service.worker.complete(action, service.worker.perform(action))
    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    xbmc.LOGINFO, xbmc.log = 1, lambda *_: None
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=tick)
    gui.DialogProgress = lambda: SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
        iscanceled=lambda: case == 'cancel' and bool(cold.sent), close=lambda: None)
    monkeypatch.setattr(requests.Session, 'get', fetch)
    def configure(**kwargs):
        assert case in ('outage', 'private')
        assert downloads == [RELAY]
        return config(buffering_seconds=6)
    monkeypatch.setattr(entry, 'playback_config', configure)
    monkeypatch.setattr(entry, 'Backend', lambda settings: SimpleNamespace(config=settings, ready=lambda *_: None,
        close=lambda: None, add=lambda h, m, raw, *_: local.append((h, m, raw)), preload=lambda *_: None,
        opening_readable=lambda *_: True, stream_url=lambda *_: 'http://127.0.0.1:8090/stream/selected',
        status=lambda *_: dict(hash=actual, name='Series S01', file_stats=FILES, preloaded_bytes=1, preload_size=1)))
    def resolve():
        return entry.resolve_for_stock(data, call, lambda: False, scene.client, offline_115=True)
    if case in ('switch', 'cancel'):
        with pytest.raises(BackendError) as error:
            resolve()
        assert error.value.category == ('cancelled' if case == 'cancel' else 'superseded')
    elif case in ('outage', 'private'):
        assert resolve()['resolved_backend'] == 'local_torrserver'
        assert local == [(actual, '', body)]
        assert calls == ([] if case == 'private' else ['manual_magnet', 'magnet_status', 'magnet_status'])
    else:
        hit = resolve()
        assert hit['info_hash'] == actual and hit['url'] == 'http://127.0.0.1:19798/fixture/2'
        assert calls.count('manual_magnet') == 1 and not local
        row = scene.player.session.current
        assert row.source.ticket == choice.selection_identity and row.source.info_hash == actual
        assert row.source.target['release_bytes'] == TOTAL
        rebind = dict(operation='torrent_bind', request_id=RID, generation=row.generation,
                      selection_identity=choice.selection_identity, info_hash=actual)
        for size in (True, 0, -1, TOTAL + 1, 2**63):
            assert not scene.player.dispatch(dict(rebind, release_bytes=size))
        assert not scene.player.dispatch(rebind)
        data.update(hit)
        data.pop('is_torrent')
        register = dict(operation='register', request_id=RID, data=data)
        assert scene.player.dispatch(register)['accepted'] is True
        assert scene.player.dispatch(register)['accepted'] is False
    assert downloads == [RELAY]
    assert cold.sent == ([('magnet:?xt=urn:btih:' + actual, DEST)] if case in ('new', 'lost', 'cancel') else [])


@pytest.mark.parametrize('station,link,attrs,eligible', [
    ('acgrip', RELAY, [], True), ('acgrip', DIRECT, [], True),
    ('unknown', RELAY, [], False), ('acgrip', RELAY.replace('9117', '9118'), [], False),
    ('acgrip', RELAY.replace('/acgrip/', '/private/'), [], False),
    ('acgrip', RELAY + '&passkey=secret', [], False),
    ('acgrip', RELAY, [{'@name': 'infohash', '@value': c * 40} for c in 'ab'], False),
    ('acgrip', RELAY, [{'@name': 'private', '@value': '1'}], False),
])
def test_real_jackett_feed_identity_is_distinct_from_public_display_labels(chain, picker, station, link, attrs, eligible):
    client = chain.jackett.Jackett('http://127.0.0.1', '', '9117', None)
    item = dict(guid=DIRECT, link=link, title='Series S01', jackettindexer={'@id': station, '#text': 'ACG.RIP'})
    item['torznab:attr'] = attrs
    card, = client.parse_response(SimpleNamespace(_am6b_items=[item], _bobbi_query_url=FEED))
    if eligible:
        assert picker.module.offline_115_source(card) == ('', '', link, 'acgrip')
        card.url += 'changed'
        with pytest.raises(ValueError):
            picker.module.offline_115_source(card)
    else:
        with pytest.raises(ValueError):
            picker.module.offline_115_source(card)


@pytest.mark.parametrize('link', [DIRECT, RELAY])
def test_magnet_guid_only_pins_a_download_hash_and_cannot_skip_the_body(picker, link):
    from bobbi_platform.torrserver import TorrServerError
    _, btih = metainfo(b'7:privatei1e')
    card = source(type='Torrent', url=link, guid='magnet:?xt=urn:btih:' + btih,
                  indexer='Jackett', publicBtOrigin=source_origin('acgrip', link))
    assert picker.module.offline_115_source(card) == (btih, '', link, 'acgrip')
    card.infoHash = 'f' * 40
    with pytest.raises(TorrServerError, match='MAGNET_HASH_MISMATCH'):
        picker.module.offline_115_source(card)


def test_known_public_feed_allows_mixed_announce_formats_but_never_credentials(picker):
    from urllib.parse import quote
    _, btih = metainfo()
    urls = ['https://t-115.rhcloud.com/only_for_ylbud', 'wss://open.example.org/announce',
            'http://open.example.org/annonce', 'http://open.example.org/announce.php',
            'udp://1.1.1.1:80/announce', 'http://[2606:4700:4700::1111]:2710/announce']
    def card(trackers):
        magnet = 'magnet:?xt=urn:btih:' + btih + ''.join('&tr=' + quote(url, safe='') for url in trackers)
        return source(type='Torrent', url=magnet, guid='', infoHash=btih, indexer='Jackett',
                      publicBtOrigin=source_origin('dmhy', magnet))
    assert picker.module.offline_115_source(card(urls))[0] == btih
    for invalid in ('http://127.0.0.1:80/announce', 'http://[::1]:80/announce', 'https://host.invalid/announce',
                    'http://private.example.org/announce.php?passkey=hidden',
                    'https://other.example.org/only_for_ylbud'):
        with pytest.raises(ValueError):
            picker.module.offline_115_source(card(urls + [invalid]))


def test_private_garden_rows_stay_local_even_after_removing_all_tracker_fields(garden, picker):
    direct = garden_row(garden)
    assert picker.module.offline_115_source(direct)[:2] == (direct.infoHash, direct.url)
    for unsafe in (garden_row(garden, private=True), garden_row(garden, provider='unknown'),
                   garden_row(garden, '&tr=https://tracker.test/secret/announce')):
        with pytest.raises(ValueError):
            picker.module.offline_115_source(unsafe)


@pytest.mark.parametrize('advertised', ['', 'b' * 40])
def test_stock_window_keeps_the_original_relay_even_with_a_reported_hash(chain, picker, monkeypatch, advertised):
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
    window.item_information = dict(mode='movies', request_id=RID, selection_policy='exact', title='Movie')
    window.playback_client = None
    card = chain.jackett.TorrentStream(type='Torrent', title='Movie 2026', indexer='Jackett',
        url=RELAY, guid=DIRECT, publicBtOrigin=source_origin('acgrip', RELAY), infoHash=advertised)
    data = window._ensure_playback_info(card, offline_115=True)
    path, _, query = data['url'].partition('?')
    request = entry.parse_request([path, '-1', '?' + query])
    assert request['action'] == 'play_url' and request['url'] == card.url == RELAY
    assert 'magnet' not in request and data['info_hash'] == advertised and data['is_torrent'] is True


@pytest.mark.parametrize('changes', [
    dict(url=DIRECT + '?token=secret'), dict(url=DIRECT.replace('acg.rip', 'user:key@acg.rip')),
    dict(url=DIRECT.replace('acg.rip', 'acg.rip.example')), dict(url=DIRECT.replace('acg.rip', '10.0.0.1')),
    dict(url='magnet:?xt=urn:btih:' + 'a'*40 + '&tr=https://host/key/announce'),
    dict(url='magnet:?xt=urn:btih:' + 'a'*40, stremioMetadata={'private': True}),
    dict(url='magnet:?xt=urn:btih:' + 'a'*40, indexer='Jackett', provider='Nyaa.si'),
    dict(url=DIRECT, private=True), dict(url=DIRECT, infoHash='invalid'),
])
def test_unsafe_source_never_pings_or_later_auto_prepares(scene, picker, changes):
    card = source(type='Torrent', **changes)
    window = picker.window([])
    window._picker_account, window.prepared_session = scene.scope, scene.client
    scene.client.call = lambda *a: pytest.fail('private source ping')
    picker.module.call = lambda name, body: scene.scope if name == 'account_status' else scene.player.dispatch(body)
    assert not picker.module.offline_115_available(window, card)
    picker.module.queue_selected(window, card)
    assert window._standard_options['local_bt'] and scene.player.session.current.preparation.state == 'closed'


def test_autoplay_without_a_prepared_session_cannot_prepare_an_unchecked_url(scene, picker):
    window = picker.window([])
    picker.module.call = lambda name, body: scene.scope if name == 'account_status' else scene.player.dispatch(body)
    picker.module.queue_selected(window, source(type='Torrent', url=DIRECT, infoHash='e' * 40))
    row = scene.player.session.current
    assert row.source.mode == 'local_bt' and row.preparation.state == 'closed' and row.source.mode != 'offline_115'


def test_known_hash_numbering_is_also_bound_to_the_original_url(monkeypatch):
    make = producer(monkeypatch)
    make.__globals__.update(_jacktorr_cached_tv_identity=lambda *a: dict(
        tmdb_id=67710, aliases=['Flip Flappers'], year=2016), _log_jacktorr_episode_binding=lambda *a: None)
    ids, tv, info_hash = {'tmdb_id': '67710'}, {'season': 1, 'episode': 1}, 'f' * 40
    numbering = bind_selected_episode(ids, tv, info_hash)
    assert numbering
    data = dict(selection_policy='exact', request_id=RID, mode='tv', ids=ids, tv_data=tv,
                info_hash=info_hash, title='Flip Flappers', episode_binding=numbering)
    url = make('', DIRECT, data, require_backend=False)
    request = entry.parse_request([url.partition('?')[0], '-1', '?' + url.partition('?')[2]])
    envelope = request['episode_binding']
    assert json.loads(envelope)['selection_identity'] == selected_source(DIRECT)
    assert json.loads(resolve_episode_binding(envelope, RID, selected_source(DIRECT), info_hash, 1, 1)) == numbering
    with pytest.raises(ValueError):
        resolve_episode_binding(envelope, RID, selected_source(RELAY), info_hash, 1, 1)


@pytest.mark.parametrize('case', ['no_target', 'ordinary', 'wrong_hash', 'other_url', 'generation', 'coercion',
                                  'extra', 'cancel', 'other_account'])
def test_unverified_transport_cannot_be_promoted_to_an_offline_hash(scene, case):
    chosen, player = selected_source(DIRECT), scene.player
    request = dict(operation='select', request_id=RID, account=scene.scope)
    if case != 'ordinary':
        request['offline_115'] = True
    if case not in ('no_target', 'ordinary'):
        request['offline_target'] = dict(selection_identity=chosen, info_hash='e' * 40)
    assert _ownership_request('standard_playback', request)
    generation = player.dispatch(request)['generation']
    reserve = dict(operation='torrent_reserve', request_id=RID, selection_identity=chosen)
    assert player.dispatch(reserve)
    claim = dict(reserve, operation='torrent_bind', generation=generation, info_hash='e' * 40)
    if case == 'wrong_hash':
        claim['info_hash'] = 'f' * 40
    if case == 'other_url':
        claim['selection_identity'] = selected_source(RELAY)
    if case == 'generation':
        claim['generation'] += 1
    if case == 'coercion':
        claim['generation'] = True
    if case == 'extra':
        claim['url'] = RELAY
    if case == 'cancel':
        player.session.retire()
    if case == 'other_account':
        scene.accounts.logout(scene.scope)
    assert _ownership_request('standard_playback', claim) == (case not in ('extra', 'coercion'))
    assert player.dispatch(claim) == {}
    assert player.session.current.source.info_hash is None and scene.service.intake.take() is None


def finish_transfer(scene, info_hash, sent):
    """Use the real validation, submission, qualification and read-back with fake provider IO."""
    service = scene.service
    def metadata(url, **options):
        assert options['json'] == dict(action='get', hash=info_hash)
        return service.torrent_session.response(json.dumps(
            dict(hash=info_hash, title='Series', file_stats=FILES)).encode())
    service.torrent_session.post = metadata
    intent = service.intake.take()
    assert 'local-secret' not in str(intent) and 'http' not in str(intent)
    assert intent['selected']['source_info_hash'] == info_hash
    service._complete('intent', intent, service._validate(intent))
    root = DEST + '/Series'
    dirs = {'/115open': [dict(file_id='dest', path=DEST, directory=True)],
            DEST: [dict(file_id='root', path=root, name='Series', directory=True)],
            root: [dict(file_id='video', name=FILES[0]['path'].split('/')[-1],
                        path=DEST + '/' + FILES[0]['path'], bytes=FILES[0]['length'], directory=False)]}
    provider = SimpleNamespace(account_scope=lambda: ACCOUNT, session=None, identified_files=dirs.__getitem__,
        add_offline=lambda *args: sent.append(args) or dict(status='ACCEPTED_NOT_VERIFIED'),
        space=lambda _: dict(total=1000000, free=900000), offline_tasks=lambda _:
        [dict(status=2, info_hash=info_hash, file_id='root', parent_id='dest')] if sent else [])
    qualifier = CloudQualifier('fixture', 'http://127.0.0.1:19798', 'GetDownloadUrlPath',
        inspect=lambda *a: dict(duration=1900, read_bytes=200, probe_sha256='f' * 64,
                               streams=[dict(codec_type='video', codec_name='hevc')]))
    qualifier.download_url = lambda *a: 'http://127.0.0.1:19798/fixture'
    worker = PreparationWorker(service.queue, provider, qualifier)
    for step in ('capacity', 'submit', 'poll', 'qualify'):
        scene.clock[0] += 5
        action = worker.next_action()
        assert action.kind == step
        assert worker.complete(action, worker.perform(action))
    publish(service.queue, scene.client.index_path, ACCOUNT, account_scope=scene.scope)
    service.resolve_lane = ResolveLane(PreparedResolver(service.queue, ACCOUNT, provider))


@pytest.mark.parametrize('case', ['relay', 'direct', 'private', 'wrong_hash', 'changed_url', 'cancel',
                                  'changed_profile', 'changed_request', 'private_redirect', 'rejected',
                                  'relay_redirect', 'wrong_release', 'magnet_redirect', 'late'])
def test_selected_url_never_replaces_the_transport_or_sends_the_locator(scene, picker, monkeypatch, case):
    body, actual = metainfo(b'7:privatei1e' if case == 'private' else b'')
    address = RELAY if case in ('relay', 'relay_redirect', 'wrong_release') else DIRECT
    advertised = {'wrong_hash': 'f' * 40, 'direct': actual.upper()}.get(case, '')
    card = source(type='Torrent', url=address, guid=DIRECT, infoHash=advertised, title='Series [Group]',
                  indexer='Jackett', publicBtOrigin=source_origin('acgrip', address))
    window = picker.window([])
    window._picker_account, window.prepared_session = scene.scope, scene.client
    clock, requests_made, local, sent, actions = Clock(), [], [], [], []
    def call(action, message, **kw):
        if action == 'account_status':
            return scene.scope
        assert action == 'standard_playback' and 'local-secret' not in str(message)
        actions.append(message['operation'])
        return scene.player.dispatch(message)
    picker.module.call = call
    picker.module.uuid4 = lambda: SimpleNamespace(hex=RID)
    picker.module.queue_selected(window, card, offline_115=True)
    assert not requests_made and window._standard_options['offline_115']
    url = DIRECT.replace('665', '666') if case == 'changed_url' else address
    payload = produced_request(RID, advertised, 1, 1, card.title, locator=url, action='play_url')
    payload.pop('action')
    data = dict(scene.media, url='plugin://plugin.video.bobbi.torrent/play_url?' + urlencode(payload),
                info_hash=advertised, _offline_choice=window._standard_options['offline_choice'])
    xbmc, gui = sys.modules['xbmc'], sys.modules['xbmcgui']
    logs = []
    xbmc.LOGINFO, xbmc.log = 1, lambda message, level: logs.append(message)
    xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False,
        waitForAbort=lambda delay: setattr(clock, 'now', clock.now + delay))
    gui.DialogProgress = lambda: SimpleNamespace(create=lambda *_: None, update=lambda *_: None,
        iscanceled=lambda: case == 'cancel' and bool(requests_made), close=lambda: None)
    redirect = {'private_redirect': 'https://private.test/download?token=secret',
                'wrong_release': DIRECT.replace('665', '666'), 'relay_redirect': DIRECT,
                'magnet_redirect': 'magnet:?xt=urn:btih:' + actual}.get(case)
    def download(session, url, **kw):
        assert url == (DIRECT if requests_made else address) and not session.trust_env and not kw['allow_redirects']
        requests_made.append(url)
        if case == 'changed_request':
            scene.select(request='c' * 32)
        if case == 'changed_profile':
            scene.player.host.check_profile = lambda: False
        response = Response(body, 302 if redirect and len(requests_made) == 1 else 200)
        response.raise_for_status = lambda: None
        response.headers = {'Location': redirect}
        return response
    monkeypatch.setattr(requests.Session, 'get', download)
    def preload(*_):
        local.append('preload')
        if case == 'late':
            assert clock() == 100
            finish_transfer(scene, actual, sent)
            clock.now += 2
    backend = SimpleNamespace(config=config(buffering_seconds=6), ready=lambda *_: None, close=lambda: None,
        add=lambda h, m, raw, *_: local.append((h, m, raw)), preload=preload,
        opening_readable=lambda *_: True, stream_url=lambda *_: 'http://127.0.0.1:8090/stream/selected',
        status=lambda *_: dict(hash=actual, name='Series S01', file_stats=FILES, preloaded_bytes=1, preload_size=1))
    monkeypatch.setattr(entry, 'playback_config', lambda **kw: {})
    monkeypatch.setattr(entry, 'Backend', lambda *_: backend)
    resolver = entry.Resolver
    monkeypatch.setattr(entry, 'Resolver', lambda *args: resolver(*args, clock=clock))
    original = scene.client.call
    def prepare(method, intent):
        if method == 'manual_magnet':
            # A previously removed mapping requires a live BT table before
            # the existing exact-file path can consider a new transfer.
            assert case in ('relay', 'direct', 'relay_redirect', 'late', 'rejected')
            assert not local and intent['release_bytes'] == TOTAL
            assert 'local-secret' not in str(intent) and 'http' not in str(intent)
            return dict(request_id=RID, source_info_hash=actual, state='retired')
        if case == 'late' and method == 'status':
            return dict(request_id=RID, state='validating')
        assert method == 'prepare_selected'
        if case == 'rejected':
            return dict(state='failed', request_id=RID)
        assert case in ('relay', 'direct', 'relay_redirect', 'late')
        reply = original(method, intent)
        assert reply['state'] == 'queued'
        if case != 'late':
            finish_transfer(scene, actual, sent)
        return reply
    scene.client.call = prepare
    def resolve():
        return entry.resolve_for_stock(data, call, lambda: False, scene.client, offline_115=True)
    if case not in ('relay', 'direct', 'private', 'rejected', 'relay_redirect', 'magnet_redirect', 'late'):
        with pytest.raises(BackendError):
            resolve()
        assert not local and not sent
        assert requests_made == ([] if case == 'changed_url' else [address])
        return
    result = resolve()
    assert result['_torrent'] == dict(info_hash=actual, file=FILES[0])
    assert requests_made == ([address, DIRECT] if case == 'relay_redirect' else [address])
    assert actions.count('torrent_reserve') == 1
    row = scene.player.session.current
    assert row.source.ticket == selected_source(address) and row.preparation.state == 'closed'
    if case in ('private', 'rejected', 'magnet_redirect'):
        added = (actual, redirect, None) if case == 'magnet_redirect' else (actual, '', body)
        assert not sent and local == [added, 'preload']
        assert result['resolved_backend'] == 'local_torrserver'
        assert actions.count('torrent_bind') == int(case == 'rejected')
        reason = 'offline_unavailable' if case == 'rejected' else 'unverified_download'
        assert any('"offline_115":"' + reason + '"' in line for line in logs)
        assert 'local-secret' not in repr(logs) and actual not in repr(logs)
    else:
        assert local == [(actual, '', body)] + (['preload'] if case == 'late' else [])
        assert actions.count('torrent_bind') == 1
        assert result['prepared_source_info_hash'] == row.source.info_hash == actual
        assert sent == [('magnet:?xt=urn:btih:' + actual, DEST)]
        changed = dict(operation='torrent_bind', request_id=RID, generation=row.generation,
                       selection_identity=selected_source(address), info_hash='e' * 40)
        assert scene.player.dispatch(changed) == {} and row.source.info_hash == actual


def test_public_torrent_routes_still_require_public_address_and_complete_file_table(picker):
    from bobbi_core.public_torrent import download_origin,jackett_origin,selected_origin
    from bobbi_torrent.torrent_identity import TorrentPolicy
    link = 'https://cdn.example.org/releases/season.torrent?id=817'
    marker = download_origin(link)
    assert marker and marker == 'web-cdn.example.org'
    item = dict(jackettindexer={'@id':'other','@type':'public'})
    proof = jackett_origin('other',FEED,link,[],item)
    assert selected_origin(proof,link)=='other'
    assert not selected_origin(proof,link+'1')
    assert not jackett_origin('other',FEED,link,[{'@name':'private','@value':'1'}],item)
    policy = TorrentPolicy(marker,selected_source(link))
    assert not policy.verified
    for unsafe in ('https://127.0.0.1/a.torrent','https://192.168.1.3/a.torrent',
                   'http://169.254.169.254/test.torrent','https://user:pass@example.org/a.torrent',
                   'https://cdn.example.org/secret.torrent?passkey=abc'):
        assert not download_origin(unsafe)
        with pytest.raises(ValueError):
            policy.redirect(unsafe)
    with pytest.raises(ValueError):
        policy.redirect(link+'1')
    body,btih = metainfo(b'7:privatei1e')
    assert torrent_hash(body,torrent_policy=policy)==btih and not policy.verified


@pytest.mark.parametrize('index,magnet_index,allowed',[(0,0,True),(1,None,True),(True,None,False),
                                                        (-1,None,False),(2,1,False),(4096,None,False)])
def test_public_magnet_metadata_preserves_one_exact_file_index(scene,picker,index,magnet_index,allowed):
    btih='a'*40
    magnet='magnet:?xt=urn:btih:'+btih+'&dn=Film&kt=HD&xl=120000'
    if magnet_index is not None:
        magnet+='&so='+str(magnet_index)
    card=source(type='Torrent',url=magnet,guid='',infoHash=btih,stremioMetadata={'fileIdx':index})
    window=picker.window([])
    window._picker_account,window.prepared_session=scene.scope,scene.client
    choice=picker.module._offline_candidate(window,card)
    assert bool(choice) is allowed
    if allowed:
        assert choice.file_index == index
    card.url += '&tr=https://private.example.org/announce?passkey=demo'
    assert picker.module._offline_candidate(window,card) is None
