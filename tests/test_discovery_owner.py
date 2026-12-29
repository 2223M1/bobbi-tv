"""Live admission goes to the actual resident player and stays read-only."""
import sys

import pytest

from bobbi_core import discovery_playback
from test_standard_product import product, selected, handoff


def playing(product, *, prepared=True):
    product.account.update(account_id='115:' + '7' * 64, authenticated=True)
    product.actor.session.next_loader = None
    data = selected(product)
    version, source = 'b' * 64, 'c' * 40
    file = dict(path='Series S01E01.mkv', id=7, length=1000)
    data.update(ids=dict(tmdb_id=1), source_title=file['path'])
    if prepared:
        data.update(prepared_resource_id='e' * 64, prepared_source_info_hash=source,
                    prepared_version_key=version)
    else:
        data.update(resolved_backend='local_torrserver', info_hash=source, file_id=file['id'],
                    torrent_path=file['path'], _torrent=dict(file=file, info_hash=source))
    handoff(product, data)
    request = data['request_id']
    if prepared:
        # advance is a separate authorized write, distinct from the manual receipt.
        request = 'f' * 32
        product.actor.session.current['advance_request_id'] = request
    anchor = dict(request_id=request, purpose='current', media=dict(tmdb_id=1, kind='tv',
        season=1, episode=1, anime=False, title='Series', release_title=file['path']),
        selected=dict(source_info_hash=source, torrent_file_id=file['id'],
                      torrent_path=file['path'], torrent_file_bytes=file['length']))
    work = dict(provider='tmdb', id=1, kind='tv', following=[[2, 1]])
    return dict(media_id='tmdb:tv:1:s2:e1', version_key=version,
                payload=dict(anchor=anchor, selection=dict(work_identity=work)))


@pytest.mark.parametrize('prepared', [True, False])
def test_observed_opted_in_owner_allows_only_a_matching_bounded_search(product, prepared):
    job = playing(product, prepared=prepared)
    calls = []
    def read(body):
        calls.append(body)
        return product.actor.dispatch(body)
    assert discovery_playback.owner_allows(job, read, product.account)
    assert len(calls) == 1
    assert 'Series' not in str(calls) and product.state.url not in str(calls)
    assert len(product.state.opened) == 1
    if prepared:
        job['version_key'] = '0' * 64
    else:
        job['payload']['anchor']['selected']['torrent_file_bytes'] += 1
    assert not discovery_playback.owner_allows(job, read, product.account)


@pytest.mark.parametrize('change', [
    'no_advance', 'disabled', 'paused', 'buffering', 'stop', 'request', 'wrong_file', 'epoch',
    'new_item', 'unobserved', 'account', 'profile', 'other_show', 'other_source', 'other_target',
])
def test_stale_or_unhealthy_playback_cannot_authorize_a_discovery(product, change, monkeypatch):
    job = playing(product)
    actor = product.actor
    row = actor.session.current
    anchor = job['payload']['anchor']
    if change == 'no_advance':
        row.pop('advance_request_id')
    elif change == 'disabled':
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
    else:
        job['media_id'] = 'tmdb:tv:1:s2:e3'
    assert not discovery_playback.owner_allows(job, actor.dispatch, product.account)
    assert len(product.state.opened) == 1
