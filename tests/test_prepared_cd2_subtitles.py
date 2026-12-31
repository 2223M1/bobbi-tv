"""A qualified replay reuses the CD2 listing without a mount or a live BT session."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
from threading import Event, Lock, get_ident
import time
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeIntent, EpisodeProof

from bobbi_core import preparation_client
from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.preparation_host import Lease, PreparationHost, ScopedProvider
from bobbi_core.prepared_index import MOUNT_ROOT, document
from bobbi_core.fonts import subtitle_utf8
from bobbi_core.prepared_subtitles import PreparedSubtitles, siblings
from bobbi_core.subtitle_export import export
from bobbi_core.subtitle_preparation import SubtitlePreparation
from bobbi_core.subtitle_store import SubtitleStore
from test_preav_prepared_retry import ready, FILE, HASH, RID, Response
from test_standard_product import product, handoff, track_table


ENDPOINT = 'http://127.0.0.1:19798'
VIDEO = ENDPOINT + '/static/exact/selected.mkv'
ROOT = '/115open/inbox/'
ASS = ('[Script Info]\r\nScriptType: v4.00+\r\n[V4+ Styles]\r\n'
       'Format: Name,Fontname,Bold,Italic\r\nStyle: Default,测试字体,0,0\r\n'
       '[Events]\r\nFormat: Start, End, Style, Text\r\n'
       'Dialogue: 0:00:02.00,0:00:05.00,Default,{\\b1}简体对白\\NEnglish\r\n')
SRT = '1\r\n00:00:02,000 --> 00:00:05,000\r\n繁體對白\r\n'


def file_row(name, raw=b'fixture', **extra):
    row = dict(name=name, path=ROOT + name, bytes=len(raw), file_id='id-' + name,
               directory=False, forbidden=False, hashes={'sha1': hashlib.sha1(raw).hexdigest()})
    row.update(extra)
    return row


@pytest.mark.parametrize('stem,sc,tc', [
    ('[Kamigami] Series - 04 [BD 1920x1080]', 'GB.ass', 'BIG5.ass'),
    ('[DBD-Raws] Series - 04 (BDRip 1080P)', 'sc.ass', 'tc.ass'),
    ('[SweetSub&Other] Series - 04', 'SweetSub-SC.srt', 'SweetSub-TC.ass'),
    ('Series.S01E04', 'zh-Hans.ssa', 'zh-Hant.vtt'),
])
def test_exact_sibling_language_order_and_unrelated_files(stem, sc, tc):
    video = file_row(stem + '.mkv')
    preferred, second = file_row(stem + '.' + sc), file_row(stem + '.' + tc)
    rows = [video, file_row('.ttf', directory=True), second, file_row(stem + '.srt'),
            file_row(stem + '.commentary.sc.ass'), file_row(stem.replace('04', '05') + '.sc.ass'),
            file_row(stem + '-extra.sc.ass'), preferred]
    assert [row['path'] for row in siblings(video, rows)] == [preferred['path'], second['path']]
    assert siblings(video, rows + [dict(preferred, file_id='other')]) == []
    assert siblings(video, [file_row(stem + '.srt')])[0]['path'].endswith(stem + '.srt')


@pytest.mark.parametrize('changes', [
    dict(path='/115open/other/Series.sc.ass'), dict(name='../Series.sc.ass'),
    dict(name='Series.sc.ass|Authorization=x'), dict(directory=True), dict(forbidden=True),
    dict(file_id=''), dict(file_id='id-Series.mkv'), dict(bytes=0), dict(bytes=2 * 1024**2 + 1),
])
def test_invalid_or_unrelated_siblings_are_ineligible(changes):
    assert not siblings(file_row('Series.mkv'), [dict(file_row('Series.sc.ass'), **changes)])


@pytest.mark.parametrize('encoding,text,traditional', [
    ('utf-16', ASS, False), ('utf-16-be', ASS, True), ('utf-16-le', SRT, True),
    ('utf-8-sig', ASS, True), ('utf-8', SRT, False), ('gb18030', ASS, False), ('big5', SRT, True),
])
def test_unicode_precedes_release_language_and_preserves_styles(encoding, text, traditional):
    assert subtitle_utf8(text.encode(encoding), traditional=traditional) == text.encode()


@pytest.mark.parametrize('suffix,encoding,text', [
    ('GB.ass', 'utf-16', ASS), ('sc.ass', 'gb18030', ASS), ('BIG5.srt', 'big5', SRT), ('tc.srt', 'utf-16', SRT),
])
def test_same_torrent_playback_publishes_only_a_utf8_copy(tmp_path, monkeypatch, suffix, encoding, text):
    from bobbi_core import subtitle_io
    from bobbi_core.playback_request import torrent_file_identity
    from bobbi_torrent import backend
    from lib.services.subtitle_fallback import discover_candidate
    raw = text.encode(encoding)
    subtitle = dict(id=4, path=FILE['path'][:-3] + suffix, length=len(raw))
    metadata = dict(info_hash=HASH, file=FILE)
    receipt = dict(file_identity=torrent_file_identity(HASH, FILE['id'], FILE['path'], FILE['length']))
    def fetch(url, *args, **kwargs):
        if url.endswith('/torrents'):
            return json.dumps(dict(hash=HASH, file_stats=[FILE, subtitle])).encode()
        assert url.endswith('&index=4&play')
        return raw
    monkeypatch.setattr(subtitle_io, 'read_http', fetch)
    monkeypatch.setattr(backend, 'subtitle_connection', lambda: ('http://127.0.0.1:8090', None))
    result = discover_candidate(dict(_torrent=metadata, duration=None), time.monotonic() + 8,
        lambda: False, SimpleNamespace(), torrent_receipt=receipt, root=tmp_path)
    published = Path(result['file']['path'])
    assert list(tmp_path.iterdir()) == [published] and published.read_bytes() == text.encode()
    assert result['file']['sha256'] == hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize('raw', [b'\xff\xfe\x00', b'\xff\xfe' + b'\x00' * 72, b'<html>oops'])
def test_conversion_rejects_damaged_or_oversized_payloads(raw):
    with pytest.raises(ValueError):
        subtitle_utf8(raw)


def test_conversion_checks_both_input_and_utf8_output_budget():
    with pytest.raises(ValueError):
        subtitle_utf8(b'x' * (2 * 1024**2 + 1))
    with pytest.raises(ValueError):
        subtitle_utf8(('中' * 750000).encode('utf-16'))


@pytest.fixture
def replay(ready, tmp_path, monkeypatch):
    from lib.services import standard_playback, startup_tracks
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: 'zho')
    entry = ready.projection['titles'][0]['sources'][0]
    data = dict(ready.data, is_torrent=False, indexer='115 · CD2', title='Series',
                prepared_resource_id=entry['key'], prepared_source_info_hash=HASH,
                prepared_version_key=entry['prepared_version_key'])
    p = SimpleNamespace(profile=tmp_path / 'profile', entry=entry, data=data, rows=[],
                        http=[], closed=[], bodies={}, checks=[], after_get=lambda: None, profile_ok=True,
                        status={})
    p.root = p.profile / 'subtitle-browser'
    p.lease = Lease(ready.accounts, ready.account, lambda: p.profile_ok)
    def listed(parent):
        assert parent == ROOT.rstrip('/')
        p.checks.append(get_ident())
        return [file_row(FILE['path'], file_id=entry['prepared_file_id'], bytes=FILE['length'])] + p.rows
    def get(url, **opts):
        path = unquote(url.rsplit('/', 1)[1])
        p.http.append((path, get_ident()))
        raw = p.bodies[path]
        assert opts['headers'] == {'Range': 'bytes=0-{}'.format(len(raw) - 1), 'Accept-Encoding': 'identity'}
        assert not opts['allow_redirects'] and opts['stream']
        p.after_get()
        response = Response(raw, status=p.status.get(path, 206))
        response.headers = {'Content-Range': 'bytes 0-{}/{}'.format(len(raw) - 1, len(raw))}
        return response
    def provider():
        client = SimpleNamespace(
            provider_identity=lambda: dict(account_id=ready.account['account_id'], legacy_scope=entry['prepared_account']),
            runtime_info=lambda: {'version': '0.8.20 fixture'}, identified_files=listed,
            session=SimpleNamespace(get=get, close=lambda: p.closed.append(True)))
        return ScopedProvider(client, p.lease, entry['prepared_account'])
    reader = PreparedSubtitles(provider, CloudQualifier(None, ENDPOINT, 'observed-0.8.20'))
    p.lease.playback_subtitles = reader
    p.host = PreparationHost.__new__(PreparationHost)
    p.host.root = p.profile
    p.host.lock, p.host.stop, p.host.lease, p.host.state = Lock(), Event(), p.lease, 'RUNNING'
    resolver = ready.lane.resolver
    resolver.provider, resolver.address, resolver.subtitles = provider(), lambda *_: VIDEO, reader
    p.session = SimpleNamespace(root=p.profile, account_current=ready.accounts.is_current,
        load_index=lambda: deepcopy(ready.projection), resolve_entry=preparation_client.resolve_entry,
        prepare_fonts=lambda *_: dict(state='unavailable', reason='FONT_CACHE_DISABLED'))
    p.resolve = lambda: standard_playback.resolve_selected(deepcopy(data), lambda: False, session=p.session)
    def add(suffix, raw):
        row = file_row(FILE['path'][:-4] + suffix, raw)
        p.bodies[row['path']] = raw
        p.rows.append(row)
        return row
    p.add = add
    def key(resolved):
        return (resolved['request_id'], resolved['prepared_resource_id'], hashlib.sha256(resolved['url'].encode()).hexdigest())
    p.key = key
    p.read = lambda key: p.host.playback_subtitle(ready.account, key, time.monotonic() + 10, lambda: False)
    return p


@pytest.mark.parametrize('sc,tc', [('.GB.ass', '.BIG5.ass'), ('.sc.ass', '.tc.ass')])
def test_cd2_http_replay_attaches_once_on_owner_after_worker_read(
        replay, product, track_table, monkeypatch, sc, tc):
    from lib.services import standard_playback
    p = replay
    p.add(tc, ASS.replace('简体对白', '繁體對白').encode('utf-16'))
    chosen = p.add(sc, ASS.encode('utf-16'))
    data = p.resolve()
    assert data['url'] == VIDEO and data['_torrent'] == dict(file=FILE, info_hash=HASH)
    assert not data['subtitles_path'] and not p.http and len(p.checks) == 1
    product.account.update(data['_account'])
    actor = product.actor
    actor.session.next_loader = None
    actor.host.preparation, actor.host.subtitle_root = p.host, p.root
    monkeypatch.setattr(product.module, 'discover', standard_playback.discover)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(notification=lambda *a, **k: None),
                        raising=False)
    actor.session.select(RID, product.account)
    actor.dispatch(dict(operation='subtitle_start', request_id=RID,
                        data=dict(_account=product.account, _prepared_lookup=('wrong',))))
    item = handoff(product, data)
    assert not item.subs and item.getProperty('inputstream') == 'inputstream.ffmpeg'
    product.clock[0] += 2
    actor.tick()
    actor.subtitle_worker.join(2)
    assert len(p.http) == 1 and p.http[0][0] == chosen['path'] and p.http[0][1] != get_ident()
    assert not product.state.subtitles and len(p.checks) == 1
    actor.tick()
    product.clock[0] += 1
    actor.tick()
    assert len(product.state.subtitles) == 1
    actual = Path(product.state.subtitles[0])
    assert actual.parent == p.root and actual.name.endswith('.zh.ass')
    assert actual.read_bytes() == ASS.encode('utf-8')
    assert p.closed == [True] and p.read(p.key(data)) is None


@pytest.mark.parametrize('invalid', ['foreign', 'damaged', 'missing'])
def test_traditional_fallback_requires_valid_chinese_content(replay, invalid):
    p = replay
    if invalid != 'missing':
        p.add('.sc.srt', SRT.replace('繁體對白', 'English').encode() if invalid == 'foreign' else b'<html>oops')
    tc = p.add('.tc.srt', SRT.encode('utf-16'))
    result = p.read(p.key(p.resolve()))
    assert p.http[-1][0] == tc['path']
    assert Path(result['path']).read_bytes() == SRT.encode()


@pytest.mark.parametrize('change', ['request', 'resource', 'video', 'scope', 'account', 'profile',
                                    'cancel', 'changed_digest', 'changed_file', 'expired'])
def test_wrong_or_late_identity_never_publishes_a_cloud_file(replay, ready, change):
    p = replay
    row = p.add('.GB.ass', ASS.encode('utf-16'))
    if change == 'changed_digest':
        row['hashes']['sha1'] = '0' * 40
    if change == 'changed_file':
        row['hashes'] = {}
        p.after_get = lambda: row.update(file_id='replacement')
    key = list(p.key(p.resolve()))
    scope, deadline = ready.account, time.monotonic() + 10
    if change in ('request', 'resource', 'video'):
        key[('request', 'resource', 'video').index(change)] = 'other'
    if change == 'scope':
        scope = dict(scope, epoch=scope['epoch'] + 1)
    if change == 'expired':
        deadline = 0
    if change == 'account':
        p.after_get = lambda: ready.accounts.logout(ready.account)
    if change == 'profile':
        p.after_get = lambda: setattr(p, 'profile_ok', False)
    try:
        result = p.host.playback_subtitle(scope, tuple(key), deadline, lambda: change == 'cancel')
    except (RuntimeError, ValueError):
        assert change in ('account', 'profile', 'changed_digest', 'changed_file')
    else:
        assert not result
    assert not p.root.exists()
    if change not in ('account', 'profile', 'changed_digest', 'changed_file'):
        assert not p.http


def prepare_export(p, ready, extension, raw, language='zh'):
    queue = ready.lane.resolver.queue
    store = SubtitleStore(queue.ledger, p.profile / 'subtitles')
    worker = SubtitlePreparation(queue, store, None, None, None, None,
                                 exporter=lambda store, record: export(store, record, root=p.root))
    video = p.entry['video_context']
    record = store.put(video, raw, extension, language, True, False, dict(kind='provider', id='test:1'))
    worker._publish(p.entry['key'], video['key'], record, 1,
                    dict(binding_key=record['key'], subtitle_sha256=record['subtitle_sha256']))
    return store, record


@pytest.mark.parametrize('subdir,suffix', [('', '.BIG5'), ('BIG5/', ''), ('Subtitles/BIG5/', '')])
def test_prepared_big5_export_keeps_the_matched_release_directory(replay, ready, subdir, suffix):
    from bobbi_core import subtitle_pack
    from bobbi_core.metadata_cache import MetadataCache
    from bobbi_core.torrent_subtitles import matching_chinese_sidecars
    p, queue = replay, ready.lane.resolver.queue
    p.profile.mkdir(parents=True, exist_ok=True)
    cache = MetadataCache(p.profile / 'torrent-file-metadata')
    store = SubtitleStore(queue.ledger, p.profile / 'subtitles', metadata_cache=cache,
                          release_matcher=matching_chinese_sidecars)
    worker = SubtitlePreparation(queue, store, cache, matching_chinese_sidecars, None, None,
                                 exporter=lambda store, record: export(store, record, root=p.root))
    raw = SRT.encode('big5')
    subtitle = dict(id=4, path=subdir + FILE['path'][:-4] + suffix + '.srt', length=len(raw))
    meta = dict(hash=HASH, title='Series', file_stats=[FILE, subtitle])
    assert cache.store(meta)
    video = p.entry['video_context']
    selection = subtitle_pack.select(video, meta, matching_chinese_sidecars)
    proof = subtitle_pack.timing(video, raw, selection, 1400)
    record = store.put(video, raw, '.srt', 'zh', True, False,
                       dict(kind='same_release_pack', id='torrent:4'), timing=proof)
    worker._publish(p.entry['key'], video['key'], record, 1,
                    dict(binding_key=record['key'], subtitle_sha256=record['subtitle_sha256']))
    assert Path(p.resolve()['subtitles_path'][0]).read_bytes() == SRT.encode()
    simplified = dict(id=5, path=FILE['path'][:-4] + '.sc.ass', length=100)
    assert matching_chinese_sidecars(FILE['path'], [subtitle, simplified]) == [simplified]


@pytest.mark.parametrize('extension,content', [('.ass', ASS), ('.srt', SRT)])
@pytest.mark.parametrize('encoding', ['utf-8', 'utf-16'])
def test_exact_ready_export_works_without_font_cache_and_preserves_original(
        replay, ready, product, extension, content, encoding):
    p = replay
    raw = content.encode(encoding)
    store, record = prepare_export(p, ready, extension, raw)
    # An untrusted disk projection cannot override the current owner's receipt.
    p.entry['_caption'] = dict(sha256='e' * 64, bytes=1, extension=extension)
    data = p.resolve()
    path = Path(data['subtitles_path'][0])
    assert data['_auto_subtitles'] is True and path.parent == p.root and path.name.endswith('.zh' + extension)
    assert path.read_bytes() == content.encode() and store._read(record) == raw
    assert (p.root / (record['subtitle_sha256'][:32] + extension)).read_bytes() == raw
    assert not p.http
    from bobbi_platform.kodi import make_item
    assert make_item(data['url'], data).subs == [str(path)]
    assert p.read(p.key(data))['path'] == str(path)
    assert len(list(p.root.iterdir())) == 2
    store.put(record['video'], raw, extension, 'zh', True, False, record['origin'], manual_intent=1)
    assert not p.resolve()['subtitles_path']


@pytest.mark.parametrize('outcome', ['valid', 'invalid', 'http500'])
def test_new_simplified_sibling_takes_priority_without_losing_ready_traditional(replay, ready, outcome):
    p = replay
    prepare_export(p, ready, '.srt', SRT.encode('utf-16'), language='cht')
    choice = p.add('.sc.ass', b'<html>invalid' if outcome == 'invalid' else ASS.encode('utf-16'))
    if outcome == 'http500':
        p.status[choice['path']] = 500
    data = p.resolve()
    assert not data['subtitles_path'] and not p.http
    result = p.read(p.key(data))
    assert Path(result['path']).read_bytes() == (ASS if outcome == 'valid' else SRT).encode()
    assert len(p.http) == 1


def test_optional_simplified_read_expiring_during_uid_check_keeps_verified_track(replay, ready, monkeypatch):
    from bobbi_core import prepared_subtitles
    prepare_export(replay, ready, '.srt', SRT.encode('utf-16'), language='cht')
    replay.add('.sc.ass', ASS.encode('utf-16'))
    key = replay.key(replay.resolve())
    clock = [time.monotonic()]
    monkeypatch.setattr(prepared_subtitles, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    reader = replay.lease.playback_subtitles
    client = reader.provider_factory()
    monkeypatch.setattr(reader, 'provider_factory', lambda: client)
    identity = client.provider.provider_identity
    checks = []
    def late():
        checks.append(1)
        if len(checks) == 2:
            clock[0] += 8.1
        return identity()
    monkeypatch.setattr(client.provider, 'provider_identity', late)
    result = replay.read(key)
    assert len(checks) == 2 and Path(result['path']).read_bytes() == SRT.encode()


@pytest.mark.parametrize('lines,accepted', [
    ('今日はいい天気ですね。明日も学校へ行きます。', False),
    ('あの日はもう戻らない', False),
    ('A single 字 amid English', False),
    ('今天的天气真好。', True),
    ('今天的天气真好。\r\n今日はいい天気ですね。', True),
    ('今日はいい天気ですね。 / 今天的天气真好。', True),
    ('两行对白\r\nA second language', True),
])
def test_unlabelled_sibling_requires_independent_chinese_dialogue(replay, lines, accepted):
    p = replay
    raw = SRT.replace('繁體對白', lines).encode('utf-8')
    p.add('.srt', raw)
    result = p.read(p.key(p.resolve()))
    assert bool(result) is accepted
    if accepted:
        assert Path(result['path']).read_bytes() == raw
    else:
        assert not p.root.exists()


def test_explicit_manual_path_is_not_replaced_by_the_automatic_export(replay, ready):
    p = replay
    prepare_export(p, ready, '.ass', ASS.encode('utf-16'))
    p.data.update(_manual_subtitles=True, subtitles_path=['manual.srt'])
    data = p.resolve()
    assert data['subtitles_path'] == ['manual.srt'] and not data.get('_auto_subtitles')
    assert not p.http


def test_untrusted_index_cannot_supply_a_subtitle_or_a_transport(replay):
    from bobbi_core.subtitle_candidates import publish
    p = replay
    old = publish(SRT.encode(), '.srt', p.root)
    p.entry.update(_caption=old, _playback_url='http://127.0.0.1:1234/forged',
                   subtitles=['/115open/inbox/Series.S01E01.1080p.sc.ass'])
    p.data.update(subtitles_path=[old['path']], _auto_subtitles=True)
    data = p.resolve()
    assert data['url'] == VIDEO and not data['subtitles_path'] and '_auto_subtitles' not in data
    assert p.read(p.key(data)) is None and not p.http


def test_prepared_lookup_and_language_tagged_copy_share_bounded_budgets(tmp_path, monkeypatch):
    from bobbi_core.prepared_subtitles import playback_copy
    from bobbi_core.subtitle_candidates import publish, LookupStopped
    reader = PreparedSubtitles(None, None)
    for number in range(48):
        reader.remember(dict(request_id=format(number, '032x'), resource_id='b' * 64,
                             account='fixture', playback_url=VIDEO), [dict(path='Series.sc.ass')])
    assert len(reader.pending) == 32 and VIDEO not in repr(reader.pending)
    original = publish(SRT.encode(), '.srt', tmp_path)
    file = SimpleNamespace(name='a' * 32 + '.zh.srt', lstat=lambda: SimpleNamespace(st_size=256 * 1024**2))
    monkeypatch.setattr(Path, 'iterdir', lambda self: iter([file]))
    with pytest.raises(LookupStopped, match='SUBTITLE_CACHE_CAPACITY'):
        publish(SRT.encode(), '.srt', tmp_path, chinese=True)
    assert playback_copy(tmp_path, original, lambda: True) == original


def test_legacy_index_requires_exact_parent_and_orders_before_limiting():
    from lib.clients.bobbi_library import mounted_subtitles
    prefix = MOUNT_ROOT + ROOT
    video = prefix + 'Series.01.mkv'
    paths = [prefix + 'Series.02.sc.ass'] * 4 + [prefix + 'Series.01.tc.ass', prefix + 'Series.01.sc.ass',
        prefix + '../Series.01.GB.ass', prefix + 'Other/Series.01.sc.ass', prefix + 'Series.01.Forced.sc.ass']
    assert mounted_subtitles(video, paths) == [paths[5], paths[4]]


@pytest.mark.parametrize('mounted', [False, True])
def test_final_continuation_keeps_the_verified_address_request_and_next_file(replay, ready, product, mounted):
    from lib.services.standard_playback import next_data
    p = replay
    queue = ready.lane.resolver.queue
    account, release = p.entry['prepared_account'], p.entry['prepared_version_key']
    file = dict(FILE, id=6, path='Series.S01E02.1080p.mkv')
    intent = dict(provider='115', account=account, destination=ROOT.rstrip('/'), source_info_hash=HASH,
                  media_id='tmdb:tv:1:s1:e2', version_key=release, bytes_required=FILE['length'], purpose='next')
    selection = dict(file=file, title='Series', release_title=file['path'], anime=False,
                     request_id=RID, metadata_sha256='c' * 64, work_identity={'provider': 'tmdb'})
    task = queue.request(intent, selection)['task_id']
    video = file_row(file['path'], file_id='episode-2', bytes=file['length'])
    rid = queue.ledger.register(dict(provider='115', account=account, file_id=video['file_id'],
        cloud_path=video['path'], bytes=video['bytes'], kind='video', media_id=intent['media_id'],
        version_key=release), managed=True, identity_verified=True)
    queue.ledger.mark_ready(rid, dict(file_id=video['file_id'], bytes=video['bytes'], version_key=release,
        source_binding=True, read_bytes=500, probe_sha256='d' * 64, duration=1400, video_codec='hevc'))
    queue.publish(task, rid, dict(source_info_hash=HASH, cloud_root_id='root', cloud_file_id=video['file_id'],
        cloud_path=video['path'], torrent_path=file['path'], torrent_file_id=file['id'], bytes=file['length']))
    ready.projection = dict(document(queue, account), account_scope=ready.account)
    p.add('.GB.ass', ASS.encode('utf-16'))
    text, extension = (ASS, '.sc.ass') if mounted else (SRT, '.sc.srt')
    next_caption = file_row('Series.S01E02.1080p' + extension, text.encode('utf-16'))
    p.rows.extend([video, next_caption])
    p.bodies[next_caption['path']] = text.encode('utf-16')
    p.session.capture_account = lambda *_a, **_kw: ready.account
    p.session.call = lambda *_a, **_kw: dict(state='absent')
    current = dict(p.data, video_context=p.entry['video_context'],
                   subtitles_path=['previous.ass'], _manual_subtitles=True)
    if mounted:
        from concurrent.futures import ThreadPoolExecutor
        from bobbi_core.preparation_host import Session
        ready.lane.resolver.address = None
        with ThreadPoolExecutor(max_workers=1) as executor:
            runtime = SimpleNamespace(resolve_lane=ready.lane, lease=p.lease,
                font_preflight=SimpleNamespace(executor=executor), snapshot_path=p.profile / 'index',
                readiness=SimpleNamespace(ready=True))
            p.session.call = lambda method, body, **kw: (Session.dispatch(runtime, method, body)
                if method == 'subtitle_preflight' else dict(state='absent'))
            data = next_data(EpisodeHandoff.start(current, final=True), lambda: False, session=p.session)
        assert data['url'] == MOUNT_ROOT + video['path']
        assert '_verified_caption' not in data and 'verification_id' not in json.dumps(data)
        assert data['request_id'] == ready.calls[-1]['request_id'] != RID
        assert data['prepared_resource_id'] == rid and len(p.checks) == 1
        path = Path(data['subtitles_path'][0])
        assert path.name.endswith('.zh.ass') and path.read_bytes() == ASS.encode()
        assert [path for path, _ in p.http] == [next_caption['path']]
        return
    data = next_data(EpisodeHandoff.start(current, final=True), lambda: False, session=p.session)
    assert data['request_id'] == ready.calls[-1]['request_id'] != RID
    assert data['url'] == VIDEO and data['prepared_resource_id'] == rid
    assert data['_torrent'] == dict(info_hash=HASH, file=file)
    assert not data['subtitles_path'] and '_manual_subtitles' not in data
    assert len(p.checks) == 1 and not p.http
    product.account.update(ready.account)
    product.actor.open_next(data)
    url, item = product.state.opened[-1]
    assert url == VIDEO and item.getProperty('bobbi.standard.request') == data['request_id']
    assert item.getProperty('inputstream') == 'inputstream.ffmpeg'
    assert Path(p.read(p.key(data))['path']).read_bytes() == SRT.encode()
    assert [path for path, _ in p.http] == [next_caption['path']]
