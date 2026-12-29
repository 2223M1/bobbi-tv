"""Live admission goes to the actual resident player and stays read-only."""
import sys
from urllib.parse import quote

import pytest

from bobbi_core import discovery_playback
from test_115_rolling_advance import HASH, RID, rolling, ready, replay, product


def job_for(anchor, version):
    work = dict(provider='tmdb', id=1, kind='tv', following=[[2, 1]])
    return dict(media_id='tmdb:tv:1:s2:e1', version_key=version,
                payload=dict(anchor=anchor, selection=dict(work_identity=work)))


@pytest.fixture
def torrent(rolling, monkeypatch):
    p = rolling
    monkeypatch.setattr(p.actor, '_attach_seek_gate', lambda *_: None)
    metadata = p.playback['_torrent']
    file = metadata['file']
    p.playback.clear()
    p.playback.update(mode='tv', request_id=RID, ids=dict(tmdb_id=1), title='Series', source_title='Series S01',
        tv_data=dict(season=1, episode=1), _account=dict(p.product.account), selection_policy='exact',
        file_evidence='AUTO_VERIFIED_FILE',
        url=f'http://127.0.0.1:8090/stream/{quote(file["path"])}?link={HASH}&index={file["id"]}&play',
        resolved_backend='local_torrserver', _torrent=metadata, info_hash=HASH,
        file_id=file['id'], torrent_path=file['path'])
    p.start('bt')
    p.av()
    p.sample()
    p.drain()
    return job_for(p.intake.take(), 'b' * 64)


def test_healthy_torrent_asks_the_owner_once_without_exposing_a_locator(product, torrent):
    job = torrent
    calls = []
    def read(body):
        calls.append(body)
        return product.actor.dispatch(body)
    assert discovery_playback.owner_allows(job, read, product.account)
    assert len(calls) == 1
    assert 'Series' not in str(calls) and product.state.url not in str(calls)
    assert len(product.state.opened) == 1
    job['payload']['anchor']['selected']['torrent_file_bytes'] += 1
    assert not discovery_playback.owner_allows(job, read, product.account)


@pytest.mark.parametrize('change', ['no_advance', 'not_submitted', 'version', 'file', 'binding', 'disabled'])
def test_prepared_guard_needs_the_resident_advance_and_its_exact_resolved_file(rolling, change):
    p = rolling
    p.start('manual')
    p.av()
    p.sample()
    p.drain()
    job = job_for(p.intake.take(), p.playback['prepared_version_key'])
    assert discovery_playback.owner_allows(job, p.actor.dispatch, p.row['account'])
    if change == 'no_advance':
        p.row.pop('advance_request_id')
    elif change == 'not_submitted':
        p.row.pop('rolling_submitted')
    elif change == 'version':
        job['version_key'] = '0' * 64
    elif change == 'file':
        job['payload']['anchor']['selected']['torrent_file_bytes'] += 1
    elif change == 'binding':
        p.row.pop('prepared_binding')
    else:
        p.enabled = False
    assert not discovery_playback.owner_allows(job, p.actor.dispatch, p.row['account'])
    assert len(p.calls) == 1 and len(p.product.state.opened) == 1


@pytest.mark.parametrize('change', [
    'disabled', 'paused', 'buffering', 'stop', 'request', 'wrong_file', 'epoch',
    'new_item', 'unobserved', 'account', 'profile', 'other_show', 'other_source', 'other_target',
    'unreserved', 'no_av', 'seek',
])
def test_stale_or_unhealthy_playback_cannot_authorize_a_discovery(product, torrent, change, monkeypatch):
    job = torrent
    actor = product.actor
    row = actor.session.current
    anchor = job['payload']['anchor']
    assert discovery_playback.owner_allows(job, actor.dispatch, product.account)
    if change == 'disabled':
        actor.session.next_policy = lambda prefetch: not prefetch
    elif change == 'paused':
        product.state.paused = True
    elif change == 'buffering':
        monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility', lambda expr: 'Player.Caching' in expr)
    elif change == 'stop':
        product.state.playing = False
    elif change == 'request':
        anchor['request_id'] = '1' * 32
    elif change == 'wrong_file':
        product.state.url += '.new'
    elif change == 'epoch':
        actor.bound_epoch += 1
    elif change == 'new_item':
        product.state.item.setProperty('bobbi.standard.request', '1' * 32)
    elif change == 'unobserved':
        row['progress_observed'] = None
    elif change == 'account':
        product.account['epoch'] += 1
    elif change == 'profile':
        actor.host.check_profile = lambda: False
    elif change == 'other_show':
        anchor['media']['tmdb_id'] = 2
    elif change == 'other_source':
        anchor['selected']['source_info_hash'] = '2' * 40
    elif change == 'unreserved':
        row.pop('torrent_selection')
    elif change == 'no_av':
        row.pop('av_reported')
    elif change == 'seek':
        actor.player.onPlayBackSeek(500000, 490000)
    else:
        job['media_id'] = 'tmdb:tv:1:s2:e3'
    assert not discovery_playback.owner_allows(job, actor.dispatch, product.account)
    assert len(product.state.opened) == 1
