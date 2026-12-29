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
from test_prepared_cd2_subtitles import ASS, ENDPOINT, ROOT, file_row, ready, replay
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
            p.actor.open_next(data)
            p.state.url, p.state.item = p.state.opened[-1]
            p.state.playing = True
            p.actor.tick()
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
    assert p.changes() == [expected] and p.row['manual_' + kind]
    assert replay.read(replay.key(data)) is None and not replay.http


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
    copied = deepcopy(p.row['prepared_binding'])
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
        p.row['generation'] += 1
    elif fault == 'binding':
        p.row['prepared_binding'] = tuple(p.row['prepared_binding'])
    elif fault == 'file':
        p.row['data']['_torrent']['file']['length'] += 1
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
    assert p.row['state'] == 'ended' and verified_playback(p.row)
    with pytest.raises(ValueError):
        p.context()
    p.row['data']['url'] += 'other'
    assert not verified_playback(p.row)
    p.row['data']['url'] = data['url']
    p.row['cancel'].set()
    assert not verified_playback(p.row)


@pytest.mark.parametrize('changed', ['missing', 'file', 'episode'])
def test_pending_next_resolve_cannot_retarget_the_selected_video(replay, changed):
    from bobbi_core.video_context import video_identity
    entry = deepcopy(replay.entry)
    context = entry.pop('video_context')
    data = dict(replay.data, video_context=deepcopy(context), _next_recheck=True)
    if changed == 'file':
        entry['video_context'] = video_identity(context['media_id'], context['release_key'],
                                                dict(context['selected'], torrent_file_id=99))
    elif changed == 'episode':
        entry['video_context'] = video_identity('tmdb:tv:1:s1:e2', context['release_key'], context['selected'])
    with pytest.raises(ValueError, match='SELECTED_CLOUD_FILE_CHANGED'):
        project_verified(data, MOUNT_ROOT, entry)
    assert data['video_context'] == context and '_torrent' not in data
    entry['video_context'] = context
    project_verified(data, MOUNT_ROOT, entry)
    assert data['_torrent']['file']['id'] == context['selected']['torrent_file_id']
