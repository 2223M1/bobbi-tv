"""Stock Kodi reopens an exact CD2 episode with only the RPC query missing."""
from copy import deepcopy
import json
from pathlib import Path
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from bobbi_core.prepared_index import MOUNT_ROOT, document
from bobbi_core.prepared_transport import project_verified, verified_playback
from bobbi_platform import kodi
from bobbi_platform.standard_subtitle_ui import SubtitleVisit
from fake_kodi_host import ListItem
from test_manual_subtitle_ui import context
from test_prepared_cd2_subtitles import ASS, ENDPOINT, ROOT, file_row, prepare_export, ready, replay
from test_startup_track_preferences import AUDIO, SUBTITLE, handoff, pad, product, tracks


def _episode(ready, replay):
    """Real preparation ledger and resolve lane with a synthetic 9.54 GB episode."""
    queue = ready.lane.resolver.queue
    prefix = ENDPOINT + '/static/http/127.0.0.1:19798/False/'
    name = 'Series.S01E02.' + 'x' * (257 - len(prefix + quote(ROOT + 'Series.S01E02..mkv', safe=''))) + '.mkv'
    video = file_row(name, file_id='episode-2', bytes=9_540_000_000)
    source, request = '3' * 40, '2' * 32
    account, release = replay.entry['prepared_account'], replay.entry['prepared_version_key']
    intent = dict(provider='115', account=account, destination=ROOT.rstrip('/'), source_info_hash=source,
                  media_id='tmdb:tv:1:s1:e2', version_key=release, bytes_required=video['bytes'], purpose='current')
    selection = dict(file=dict(id=7, path=name, length=video['bytes']), title='Series', release_title=name,
                     anime=False, request_id=request, metadata_sha256='c' * 64, work_identity={'provider': 'tmdb'})
    task = queue.request(intent, selection)['task_id']
    assert queue.begin_submission(task, 100_000_000_000, 90_000_000_000)
    queue.submitted(task, True)
    queue.observe(task, dict(account=account, destination=intent['destination'], source_info_hash=source,
                             state='finished', file_id='root', parent_id='dest'))
    resource = queue.ledger.register(dict(provider='115', account=account, file_id=video['file_id'],
        cloud_path=video['path'], bytes=video['bytes'], kind='video', media_id=intent['media_id'], version_key=release),
        managed=True, identity_verified=True)
    queue.ledger.mark_ready(resource, dict(file_id=video['file_id'], bytes=video['bytes'], version_key=release,
        source_binding=True, read_bytes=500, probe_sha256='d' * 64, duration=3765, video_codec='hevc'))
    queue.publish(task, resource, dict(source_info_hash=source, cloud_root_id='root', cloud_file_id=video['file_id'],
        cloud_path=video['path'], torrent_path=name, torrent_file_id=7, bytes=video['bytes']))
    ready.projection = dict(document(queue, account), account_scope=ready.account)
    replay.rows.append(video)
    replay.data.update(type='Direct', request_id=request, tv_data=dict(season=1, episode=2), info_hash='',
                       prepared_resource_id=resource, prepared_source_info_hash=source)
    base = prefix + quote(video['path'], safe='')
    url = base + '?fixture=' + 'd' * 57
    assert len(base) == 257 and len(url) == 323
    ready.lane.resolver.address = lambda *_: url
    return base


@pytest.fixture
def episode(tracks, product, replay, ready, monkeypatch):
    from lib.services import standard_playback
    p = tracks
    p.base = p.label = _episode(ready, replay)
    p.state.playing = False
    product.account.clear()
    product.account.update(ready.account)
    p.actor.host.preparation, p.actor.host.subtitle_root = replay.host, replay.root
    p.actor.session.next_loader = None
    p.dialog.notification = lambda *a, **kw: None
    monkeypatch.setattr(product.module, 'discover', standard_playback.discover)
    monkeypatch.setattr(ListItem, 'getPath', lambda item: item.path, raising=False)
    original = kodi.rpc

    def rpc(method, params):
        if method == 'Player.GetItem':
            return dict(item=dict(file=p.label, type='unknown', season=-1, episode=-1, uniqueid={}))
        return original(method, params)

    p.osd.rpc = rpc
    monkeypatch.setattr(kodi, 'rpc', rpc)

    def play(data, *, successor=False):
        if successor:
            assert p.actor.open_next(data) == 'submitted'
            p.state.url, p.state.item = p.state.opened[-1]
            p.state.playing = True
            row = p.actor.session.current
            saved = len(p.state.saved)
            p.state.position = 72.  # New item, old decoder clock.
            p.actor.tick()
            assert row.state == 'submitted' and not row.clock.has_progress
            assert len(p.state.saved) == saved and not p.changes()
            p.state.position = 1.25
            p.actor.player.onAVStarted()
            p.actor.tick()
            assert row.state == 'playing' and row.clock.av_started and row.clock.position == 1.25
        else:
            p.actor.session.select(data['request_id'], product.account)
            handoff(product, data)
        p.row = p.actor.session.current
        return p.state.item

    p.play = play
    p.context = lambda: p.actor.dispatch(dict(operation='video_context'))
    p.call = lambda action, body, **kwargs: p.actor.dispatch(body)
    return p


@pytest.mark.parametrize('successor', [False, True])
def test_registered_cd2_replay_recovers_hidden_english_table_and_series_metadata(episode, product, replay, successor):
    p = episode
    p.sub_rows = [dict(index=i, language='eng', isdefault=i == 0) for i in range(46)]
    p.visible = False
    caption = file_row(replay.rows[0]['name'][:-4] + '.sc.ass', ASS.encode('utf-16'))
    replay.rows.append(caption)
    replay.bodies[caption['path']] = ASS.encode('utf-16')
    data = replay.resolve()
    item = p.play(data, successor=successor)
    assert item.getPath() == p.state.url == data['url'] and (item.season, item.episode) == (1, 2)
    assert p.actor.dispatch({'operation': 'snapshot'})['desired']['file_evidence'] == 'AUTO_VERIFIED_FILE'
    assert verified_playback(p.row)
    assert p.changes() == [AUDIO]
    product.clock[0] += 1.6
    p.actor.tick()
    p.actor.subtitle_worker.join(2)
    p.actor.tick()
    assert len(p.state.subtitles) == 1 and Path(p.state.subtitles[0]).read_bytes() == ASS.encode()
    assert len(replay.http) == 1 and len(replay.checks) == 1
    video = p.context()
    visit = SubtitleVisit(p.actor.player, p.call)
    found = context.capture(kodi.rpc, visit)
    assert (found['mode'], found['showtitle'], found['tmdb'], found['season'], found['episode']) == (
        'tv', 'Series', 1, 1, 2)
    assert list(video) == ['proof'] and 'http:' not in json.dumps([video, visit.metadata])
    assert 'prepared_binding' not in p.state.saved[-1] and 'SUBTITLE_STARTUP_ValueError' not in p.state.reports
    assert visit.load('manual.ass') and p.state.subtitles[-1] == 'manual.ass'


@pytest.mark.parametrize('kind', ['audio', 'subtitle'])
def test_prepared_receipt_without_sidecars_supports_both_panels(episode, replay, kind):
    p = episode
    data = replay.resolve()
    p.play(data)
    assert p.changes() == [AUDIO, SUBTITLE]
    p.actions.clear()
    p.open()
    p.panel(kind)
    p.pick('1')
    expected = ('Player.SetAudioStream', dict(playerid=1, stream=1)) if kind == 'audio' else (
        'Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))
    assert p.changes() == [expected] and getattr(p.row.tracks, 'manual_' + kind)
    assert replay.read(replay.key(data)) is None and not replay.http


@pytest.mark.parametrize('embedded', [2, 46])
def test_replay_restores_the_same_automatic_caption_when_kodi_moves_it_to_the_front(
        episode, product, replay, ready, monkeypatch, embedded):
    import xbmc
    p = episode
    p.settings['auto_audio'] = False
    entry = replay.entry
    replay.data.update(request_id='3' * 32, tv_data=dict(season=1, episode=1), prepared_resource_id=entry['key'],
                       prepared_source_info_hash=entry['prepared_source_info_hash'])
    base = ENDPOINT + '/static/http/127.0.0.1:19798/False/'
    base += 'x' * (380 - len(base) - 4) + '.mkv'
    p.label = url = base + '?fixture=' + 'f' * 57
    assert len(url) == 446
    ready.lane.resolver.address = lambda *_: url
    header, text = ASS.split('Dialogue:')
    raw = (header + ('Dialogue:' + text) * 458).encode('utf-16')
    replay.add('.sc.ass', raw)
    p.sub_rows = [dict(index=i, language='eng' if i else 'jpn', isdefault=i == 0) for i in range(embedded)]
    p.play(replay.resolve())
    product.clock[0] += 1.6
    p.actor.tick()
    p.actor.subtitle_worker.join(2)
    p.actor.tick()
    path, = p.state.subtitles
    assert Path(path).read_bytes().count(b'Dialogue:') == 458

    # The cached copy is now on the ListItem, ahead of every embedded track.
    prepare_export(replay, ready, '.ass', raw)
    replay.data['request_id'] = '4' * 32
    data = replay.resolve()
    assert data['_auto_subtitles'] and data['subtitles_path'] == [path]
    monkeypatch.setattr(xbmc, 'getLocalizedString', lambda _: '（外挂）', raising=False)
    p.label, p.sub, p.visible = base, embedded, True
    p.sub_rows = [dict(index=0, language='chi', name=Path(path).name[:32] + ' （外挂）')] + [
        dict(track, index=track['index'] + 1) for track in p.sub_rows]
    p.actor.player.onAVStarted()
    p.play(data)
    assert verified_playback(p.row) and p.state.item.episode == 1
    assert p.changes() == [('Player.SetSubtitle', dict(playerid=1, subtitle=0, enable=True))]
    p.visible = False
    p.actor.player.onAVChange()
    p.actor.tick()
    assert len(p.changes()) == 1 and p.state.subtitles == [path] and len(replay.http) == 1


@pytest.mark.parametrize('case', ['hidden', 'manual', 'other_chinese', 'another_full', 'foreign_preference',
                                  'middle', 'different_file', 'multiple', 'forced', 'unverified', 'no_default',
                                  'off_during_read', 'switch_during_read', 'pick_last', 'replace_caption'])
def test_a_preloaded_caption_cannot_displace_a_choice_or_an_unproven_track(episode, replay, monkeypatch, case):
    from lib.services import startup_tracks
    p = episode
    p.settings['auto_audio'] = False
    digest = 'a' * 32
    data = replay.resolve()
    data.update(_auto_subtitles=True, subtitles_path=['/profile/' + digest + '.zh.ass'])
    p.sub_rows = [dict(index=0, language='chi', name=digest + ' (External)'),
                  dict(index=1, language='jpn', isdefault=True), dict(index=2, language='eng')]
    p.sub, p.visible = 2, case != 'hidden'
    if case == 'manual':
        data['_manual_subtitles'] = True
    if case == 'other_chinese':
        p.sub_rows[2].update(language='cht', name='繁体')
    if case == 'another_full':
        p.sub_rows[1]['language'] = 'zh-cn'
    if case == 'unverified':
        p.label, p.actor.host.preparation = data['url'], None
    if case == 'no_default':
        p.sub_rows[1]['isdefault'] = False
    if case == 'foreign_preference':
        monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: 'eng')
    if case == 'middle':
        p.sub_rows.append(dict(index=3, language='fra'))
    if case == 'different_file':
        p.sub_rows[0]['name'] = 'b' * 32 + ' (External)'
    if case == 'multiple':
        data['subtitles_path'].append('/profile/other.zh.ass')
    if case == 'forced':
        p.sub_rows[0]['isforced'] = True
    if case == 'pick_last':
        p.sub = 1
    if case in ('off_during_read', 'switch_during_read', 'pick_last', 'replace_caption'):
        original, reads = kodi.rpc, []

        def change(method, params):
            if method == 'Player.GetProperties':
                reads.append(True)
                if len(reads) == 2:
                    if case == 'off_during_read':
                        p.visible = False
                    elif case == 'replace_caption':
                        p.actor.session.current.data['subtitles_path'] = ['/profile/' + 'b' * 32 + '.zh.ass']
                    else:
                        p.sub = 2 if case == 'pick_last' else 1
            return original(method, params)

        monkeypatch.setattr(kodi, 'rpc', change)
    p.play(data)
    p.start()
    assert not p.changes() and not p.state.subtitles and p.actor.subtitle_worker is None


@pytest.mark.parametrize('fault', [
    'missing_host', 'expired', 'revoked', 'unqualified', 'resource', 'request', 'release', 'episode',
    'torrent', 'context', 'query', 'origin', 'path', 'other_host', 'mixed', 'manual', 'sole',
])
def test_a_bare_label_and_a_self_declared_registration_are_insufficient(episode, replay, ready, monkeypatch, fault):
    from bobbi_core import prepared_subtitles
    from bobbi_core.video_context import video_identity
    p = episode
    if fault == 'unqualified':
        for title in ready.projection['titles']:
            for entry in title['sources']:
                entry.pop('prepared_qualification')
    data = replay.resolve()
    if fault == 'missing_host':
        p.actor.host.preparation = None
        data.update(file_evidence='AUTO_VERIFIED_FILE', prepared_binding=('claimed',), prepared_qualification='e' * 64)
    elif fault == 'expired':
        monkeypatch.setattr(prepared_subtitles, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + 91))
    elif fault == 'revoked':
        replay.lease.revoked.set()
    elif fault == 'resource':
        data['prepared_resource_id'] = 'f' * 64
    elif fault == 'request':
        data['request_id'] = 'e' * 32
    elif fault == 'release':
        data['prepared_version_key'] = 'e' * 64
    elif fault == 'episode':
        data['tv_data']['episode'] = 1
    elif fault in ('torrent', 'context'):
        data['_torrent']['file']['id'] += 1
        if fault == 'context':
            video = data['video_context']
            data['video_context'] = video_identity(video['media_id'], video['release_key'],
                dict(video['selected'], torrent_file_id=data['_torrent']['file']['id']))
    elif fault == 'query':
        data['url'] += 'different'
    elif fault == 'origin':
        data['url'] = data['url'].replace('19798', '19799')
    elif fault == 'path':
        data['url'] = data['url'].replace('S01E02', 'S01E01')
    elif fault == 'other_host':
        data['url'] = data['url'].replace('127.0.0.1', 'media.invalid')
    elif fault == 'mixed':
        data['_pan_file'] = True
    elif fault in ('manual', 'sole'):
        data['file_evidence'] = 'USER_CONFIRMED_FILE' if fault == 'manual' else 'SOLE_ELIGIBLE_FILE'
    p.label = data['url'].partition('?')[0]
    p.play(data)
    assert not verified_playback(p.row) and not p.changes() and p.actor.subtitle_worker is None
    evidence = data['file_evidence'] if fault in ('manual', 'sole') else 'UNVERIFIED'
    assert p.actor.dispatch({'operation': 'snapshot'})['desired']['file_evidence'] == evidence
    assert 'prepared_binding' not in p.state.saved[-1]
    with pytest.raises(ValueError):
        p.context()


def test_registration_cannot_copy_a_receipt_to_a_later_generation(episode, replay):
    p = episode
    data = replay.resolve()
    p.play(data)
    assert verified_playback(p.row)
    copied = deepcopy(p.row.preparation.binding)
    data.update(prepared_binding=copied, file_evidence='AUTO_VERIFIED_FILE')
    p.actions.clear()
    p.play(data)
    assert p.actor.dispatch({'operation': 'resource_snapshot'})['state'] == 'playing'
    assert p.actor.dispatch({'operation': 'snapshot'})['desired']['file_evidence'] == 'UNVERIFIED'
    assert not verified_playback(p.row) and not p.changes()
    with pytest.raises(ValueError):
        p.context()


@pytest.mark.parametrize('fault', ['rpc_port', 'rpc_query', 'rpc_path', 'player', 'item', 'property',
                                   'tag', 'player_tag', 'account', 'profile', 'generation', 'binding', 'file'])
def test_controls_and_manual_subtitles_recheck_live_file_evidence(episode, replay, monkeypatch, fault):
    p = episode
    item = p.play(replay.resolve())
    visit = SubtitleVisit(p.actor.player, p.call)
    p.open()
    p.panel('audio')
    p.actions.clear()
    if fault == 'rpc_port':
        p.label = p.base.replace('19798', '19799')
    elif fault == 'rpc_query':
        p.label += '?changed'
    elif fault == 'rpc_path':
        p.label = p.base.replace('%2F', '/')
    elif fault == 'player':
        p.state.url += 'different'
    elif fault == 'item':
        item.path = p.base
    elif fault == 'property':
        item.setProperty('bobbi.standard.request', '')  # The tag fallback is insufficient.
    elif fault == 'tag':
        item.ids.clear()
    elif fault == 'player_tag':
        monkeypatch.setattr(p.actor.player, 'getVideoInfoTag', lambda: SimpleNamespace(getUniqueID=lambda _: ''))
    elif fault == 'account':
        p.actor.session.accounts.is_current = lambda _: False
    elif fault == 'profile':
        p.profile = False
    elif fault == 'generation':
        p.row.generation += 1
    elif fault == 'binding':
        p.row.preparation.binding = tuple(p.row.preparation.binding)
    elif fault == 'file':
        p.row.data['_torrent']['file']['length'] += 1
    p.pick('1')
    assert not p.changes() and not visit.load('late.ass') and not p.state.subtitles


def test_switch_during_queryless_table_read_does_not_select_or_discover(episode, replay, monkeypatch):
    p = episode
    original = kodi.rpc

    def replace(method, params):
        result = original(method, params)
        if method == 'Player.GetProperties':
            p.state.item.path = p.base + '?different'
        return result

    monkeypatch.setattr(kodi, 'rpc', replace)
    p.play(replay.resolve())
    assert not p.changes() and p.actor.subtitle_worker is None


@pytest.mark.parametrize('mount', [True, False])
def test_qualified_binding_survives_natural_end_only_for_this_file(episode, replay, ready, mount):
    p = episode
    if mount:
        ready.lane.resolver.address = None
    data = replay.resolve()
    if mount:
        p.label = data['url']
        assert p.label.startswith(MOUNT_ROOT + '/115open/')
    p.play(data)
    assert verified_playback(p.row)
    p.state.position = p.state.total - 1
    p.actor.tick()
    p.state.playing = False
    p.actor.player.onPlayBackEnded()
    p.actor.tick()
    assert p.row.state == 'ended' and verified_playback(p.row)
    with pytest.raises(ValueError):
        p.context()
    p.row.data['url'] += 'other'
    assert not verified_playback(p.row)
    p.row.data['url'] = data['url']
    p.row.cancel.set()
    assert not verified_playback(p.row)


@pytest.fixture
def mounted_pair(episode, replay, ready, monkeypatch):
    from lib.services import osd_tracks, startup_tracks
    import xbmc
    p = episode
    p.settings['auto_audio'] = False
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: 'zho' if p.settings['subtitle_automation'] else None)
    monkeypatch.setattr(osd_tracks, 'is_english', lambda: False)
    monkeypatch.setattr(xbmc, 'getLocalizedString', lambda _: '（外挂）', raising=False)
    p.sub_rows = [dict(index=0, language='srd', name='（外挂）'),
                  dict(index=1, language='', name='tc （外挂）'),
                  dict(index=2, language='jpn', name='Main Subtitle')]
    stem = replay.rows[0]['name'][:-4]
    replay.rows.extend(file_row(stem + suffix) for suffix in ('.sc.ass', '.tc.ass'))
    ready.lane.resolver.address = None

    def start():
        data = replay.resolve()
        p.label = data['url']
        p.play(data)
        p.open()
        p.panel('subtitle')
        return p.osd.tracks

    p.start_pair = start
    return p


@pytest.fixture
def preflight(mounted_pair, replay, ready):
    from concurrent.futures import ThreadPoolExecutor
    from bobbi_core.preparation_host import Session
    with ThreadPoolExecutor(max_workers=1) as executor:
        runtime = SimpleNamespace(resolve_lane=ready.lane, lease=replay.lease,
            font_preflight=SimpleNamespace(executor=executor), snapshot_path=replay.profile / 'index',
            readiness=SimpleNamespace(ready=True))
        calls = []
        def request(method, body, timeout):
            assert set(body) == {'verification_id', 'resource_id', 'request_id', 'source_info_hash'}
            assert method == 'subtitle_preflight' and 0 < timeout <= .3
            calls.append(body)
            reply = Session.dispatch(runtime, method, body)
            assert 'path' not in reply and 'file_id' not in reply
            return reply
        replay.session.call = request
        yield calls


@pytest.mark.parametrize('case', ['browser', 'store', 'cloud', 'late'])
def test_missing_mounted_export_recovers_the_same_script_over_srd_even_with_a_default_japanese_track(
        mounted_pair, replay, preflight, ready, product, case):
    from threading import Event
    p = mounted_pair
    p.sub_rows[2]['isdefault'] = True
    p.sub_rows.append(dict(index=3, language='eng'))
    raw = ASS.encode('utf-16')
    sc = replay.rows[1] = file_row(replay.rows[1]['name'], raw)
    replay.bodies[sc['path']] = raw
    replay.entry = next(s for t in ready.projection['titles'] for s in t['sources']
                        if s['key'] == replay.data['prepared_resource_id'])
    store, record = prepare_export(replay, ready, '.ass', raw)
    if case != 'browser':
        path = replay.root / (record['subtitle_sha256'][:32] + '.ass')
        path.chmod(0o600)
        path.unlink()
    if case == 'store':
        replay.lease.playback_subtitles.store = store
    release = Event()
    if case == 'late':
        replay.after_get = lambda: release.wait(4)
    data = replay.resolve()
    p.label = data['url']
    if case == 'late':
        release.set()
        assert not data['subtitles_path']
        p.play(data)
        product.clock[0] += 1.6
        p.actor.tick()
        p.actor.subtitle_worker.join(2)
        p.actor.tick()
        path = Path(p.state.subtitles[0])
    else:
        path = Path(data['subtitles_path'][0])
        p.sub_rows.append(dict(index=4, name=path.name[:32] + ' （外挂）', language='chi'))
        p.play(data)
        assert p.changes() == [('Player.SetSubtitle', dict(playerid=1, subtitle=4, enable=True))]
    assert path.name.endswith('.zh.ass') and path.read_bytes() == ASS.encode()
    assert len(replay.http) == int(case in ('cloud', 'late'))


@pytest.mark.parametrize('tags', [('sc', 'tc'), ('GB', 'BIG5')])
@pytest.mark.parametrize('case', ['simplified_first', 'traditional_first', 'resume_off', 'phone', 'disabled'])
def test_mounted_playback_stages_normalized_simplified_track_and_selects_its_actual_hash(
        mounted_pair, replay, preflight, tags, case):
    p = mounted_pair
    raw = ASS.encode('utf-16')
    stem = replay.rows[0]['name'][:-4]
    sc = file_row(stem + '.' + tags[0] + '.ass', raw)
    replay.rows[1:] = [sc, file_row(stem + '.' + tags[1] + '.ass')]
    replay.bodies[sc['path']] = raw
    if tags[0] == 'GB':
        for row, tag in zip(p.sub_rows, tags):
            row.update(name=tag + ' （外挂）', language='')
    if case == 'disabled':
        p.settings['subtitle_automation'] = False
    if case == 'resume_off':
        p.visible = False
        replay.data['_resume_offset_seconds'] = 75
    if case == 'phone':
        p.sub = 1
    if case == 'traditional_first':
        p.sub_rows[:2] = [dict(row, index=i) for i, row in enumerate(reversed(p.sub_rows[:2]))]
    data = replay.resolve()
    p.label = data['url']
    if case == 'disabled':
        assert not preflight and not replay.http and not data['subtitles_path']
    else:
        path = Path(data['subtitles_path'][0])
        assert path.parent == replay.root and path.name.endswith('.zh.ass')
        assert path.read_bytes() == ASS.encode() and len(replay.http) == 1
        assert replay.http[0][0] == sc['path']
        p.sub_rows.extend([dict(index=3, name='1' * 32 + ' （外挂）', language='chi'),
                           dict(index=4, name=path.name[:32] + ' （外挂）', language='chi')])
    item = p.play(data)
    assert item.subs == data['subtitles_path']
    assert verified_playback(p.row)
    assert p.changes() == ([('Player.SetSubtitle', dict(playerid=1, subtitle=4, enable=True))]
                           if case in ('simplified_first', 'traditional_first') else [])


@pytest.mark.parametrize('fault', ['sha1', 'replaced', 'stale', 'disabled', 'mismatched', 'html'])
def test_mounted_preflight_rejects_unconfirmed_bytes_or_stale_request_without_vetoing_video(
        mounted_pair, replay, preflight, fault):
    raw = b'<html>' if fault == 'html' else ASS.encode('utf-16')
    item = replay.rows[1] = file_row(replay.rows[1]['name'], raw)
    replay.bodies[item['path']] = raw
    if fault == 'sha1':
        item['hashes']['sha1'] = 'f' * 40
    if fault == 'replaced':
        item['hashes'] = {}
        replay.after_get = lambda: item.update(file_id='new')
    if fault == 'disabled':
        replay.after_get = lambda: mounted_pair.settings.update(subtitle_automation=False)
    request = replay.session.call
    def forged(method, body, timeout):
        if fault == 'stale':
            body = dict(body, request_id='f' * 32)
        reply = request(method, body, timeout)
        if fault == 'mismatched':
            reply['verification_id'] = '1' * 32
        return reply
    replay.session.call = forged
    data = replay.resolve()
    assert not data['subtitles_path'] and data['url'].startswith(MOUNT_ROOT)
    assert preflight and len(replay.http) == int(fault != 'stale')


@pytest.mark.parametrize('case', ['simplified', 'traditional_first', 'off', 'resume_off', 'manual'])
def test_mounted_ass_pair_projects_scripts_without_changing_kodi_proof(mounted_pair, replay, product, case):
    p = mounted_pair
    if case == 'traditional_first':
        p.sub_rows[:2] = [dict(row, index=i) for i, row in enumerate(reversed(p.sub_rows[:2]))]
    if case == 'off':
        p.settings['subtitle_automation'] = p.visible = False
    if case == 'resume_off':
        replay.data['_resume_offset_seconds'] = 100
        p.visible = False
    if case == 'manual':
        p.sub = 1
    raw = deepcopy(p.sub_rows)
    tracks = p.start_pair()
    assert verified_playback(p.row)
    labels = ['简体中文', '繁体中文']
    if case == 'traditional_first':
        labels.reverse()
    assert [r.language for r in tracks.visible] == ['1   ' + labels[0], '2   ' + labels[1], '3   日语']
    assert all(r.detail == '外挂字幕 · ASS' for r in tracks.visible[:2])
    assert tracks.seen['rows'] == raw == p.sub_rows
    product.clock[0] += 2
    p.actor.tick()
    assert p.changes() == ([('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))]
                           if case == 'traditional_first' else [])
    assert not p.actor.subtitle_worker and not replay.http and len(replay.checks) == 1
    p.pick('toggle')
    assert p.changes()[-1] == ('Player.SetSubtitle', dict(playerid=1, subtitle='off' if p.visible else 'on'))


def test_mounted_ass_pair_requires_the_same_receipt_at_the_automatic_switch(mounted_pair, monkeypatch):
    p = mounted_pair
    p.sub_rows[:2] = [dict(row, index=i) for i, row in enumerate(reversed(p.sub_rows[:2]))]
    original, reads = kodi.rpc, []

    def revoke(method, params):
        result = original(method, params)
        if method == 'Player.GetProperties' and 'subtitles' in params['properties']:
            reads.append(method)
            if len(reads) == 2:
                p.actor.session.current.preparation.binding = None
        return result

    monkeypatch.setattr(kodi, 'rpc', revoke)
    p.start_pair()
    assert len(reads) == 2 and not p.changes()


def test_mounted_ass_pair_rechecks_evidence_before_osd_pick_but_allows_off(mounted_pair):
    p = mounted_pair
    tracks = p.start_pair()
    p.row.preparation.binding = None
    p.pick('1')
    assert not p.changes() and tracks.visible[0].language == '1   srd'
    p.pick('toggle')
    assert p.changes() == [('Player.SetSubtitle', dict(playerid=1, subtitle='off'))]


@pytest.mark.parametrize('traditional_first', [False, True])
def test_unproven_mounted_pair_does_not_switch_in_either_direction(mounted_pair, replay, traditional_first):
    p = mounted_pair
    replay.rows.pop()
    if traditional_first:
        p.sub_rows[:2] = [dict(row, index=i) for i, row in enumerate(reversed(p.sub_rows[:2]))]
    p.start_pair()
    assert not p.changes() and not p.actor.subtitle_worker and not replay.http


@pytest.mark.parametrize('fault', ['missing', 'unverified', 'other_episode', 'duplicate_file', 'same_id',
                                   'duplicate_stream', 'foreign', 'embedded', 'codec', 'http'])
def test_mounted_ass_pair_requires_both_exact_files_and_unambiguous_kodi_rows(mounted_pair, replay, ready, fault):
    p = mounted_pair
    p.settings['subtitle_automation'] = False
    if fault == 'missing':
        replay.rows.pop()
    if fault == 'unverified':
        p.actor.host.preparation = None
    if fault == 'other_episode':
        replay.rows[-1] = file_row(replay.rows[-1]['name'].replace('S01E02', 'S01E03'))
    if fault == 'duplicate_file':
        replay.rows.append(dict(replay.rows[-1], file_id='another'))
    if fault == 'same_id':
        replay.rows[-1]['file_id'] = replay.rows[-2]['file_id']
    if fault == 'duplicate_stream':
        p.sub_rows.append(dict(p.sub_rows[1], index=3))
    if fault == 'foreign':
        p.sub_rows[1]['language'] = 'eng'
    if fault == 'embedded':
        p.sub_rows[0]['name'] = 'Sardinian'
    if fault == 'codec':
        p.sub_rows[1]['codec'] = 'srt'
    if fault == 'http':
        ready.lane.resolver.address = lambda *_: ENDPOINT + '/static/exact/selected.mkv'
    tracks = p.start_pair()
    assert tracks.visible[0].language == '1   srd'
    assert tracks.visible[1].language == ('2   英语' if fault == 'foreign' else '2   UND')
    assert not p.changes() and not replay.http and len(replay.checks) == 1


@pytest.mark.parametrize('changed', ['missing', 'file', 'episode'])
def test_pending_next_resolve_cannot_retarget_the_selected_video(replay, changed):
    from bobbi_core.video_context import video_identity
    entry = deepcopy(replay.entry)
    context = entry.pop('video_context')
    data = dict(replay.data, video_context=deepcopy(context))
    if changed == 'file':
        entry['video_context'] = video_identity(context['media_id'], context['release_key'],
                                                dict(context['selected'], torrent_file_id=99))
    elif changed == 'episode':
        entry['video_context'] = video_identity('tmdb:tv:1:s1:e2', context['release_key'], context['selected'])
    with pytest.raises(ValueError, match='SELECTED_CLOUD_FILE_CHANGED'):
        project_verified(data, MOUNT_ROOT, entry, recheck=True)
    assert data['video_context'] == context and '_torrent' not in data
    entry['video_context'] = context
    project_verified(data, MOUNT_ROOT, entry, recheck=True)
    assert data['_torrent']['file']['id'] == context['selected']['torrent_file_id']
