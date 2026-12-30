"""A single playback opportunity uses matched AV samples and the idle writer."""
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bobbi_platform import ce_memory
from test_standard_product import handoff, product, selected, track_table


def advance(product, seconds, position=None):
    product.clock[0] += seconds
    state = product.state
    state.position = state.position + seconds if position is None else position
    product.actor.tick()


def start(product, letter='a'):
    actor = product.actor
    actor.session.next_loader = None
    handoff(product, selected(product, letter))
    actor.player.onAVStarted()
    actor.tick()


def test_one_offer_after_matched_av_and_real_motion_per_request(product, track_table):
    actor, state = product.actor, product.state
    actor.session.next_loader = None
    handoff(product, selected(product))
    advance(product, 4)
    assert not state.playback_checks  # No AV callback.
    actor.player.onAVStarted()
    actor.tick()
    advance(product, 4, state.position)  # Stalled.
    advance(product, 1)
    advance(product, 3, 50)  # Jump without a seek callback.
    advance(product, 1)
    state.paused = True
    advance(product, 4)
    state.paused = False
    advance(product, 1)
    actor.player.onPlayBackSeek(60000, 5000)
    advance(product, 4, 60)
    advance(product, 2)
    assert not state.playback_checks
    advance(product, 1)
    check, = state.playback_checks
    assert check()
    actor.player.onAVChange()
    for _ in range(6):
        advance(product, 4)
    assert len(state.playback_checks) == 1 and not state.switch_checks
    start(product, 'b')
    advance(product, 3)
    assert len(state.playback_checks) == 2 and not check()


@pytest.mark.parametrize('change', ['stopped', 'new_item', 'path', 'cancel', 'replace', 'seek',
                                    'new_av', 'busy', 'profile', 'shutdown', 'gap', 'pending_stop'])
def test_stale_playback_check_after_slow_history_write(product, track_table, monkeypatch, change):
    import xbmc
    actor, state = product.actor, product.state
    actor.host.images = SimpleNamespace(cache=Mock())
    start(product)
    advance(product, 3)
    check, = state.playback_checks
    if change == 'stopped':
        state.playing = False
    elif change == 'new_item':
        state.item.setProperty('bobbi.standard.request', 'c' * 32)
    elif change == 'path':
        state.url += '.replacement'
    elif change == 'cancel':
        actor.session.current.cancel.set()
    elif change == 'replace':
        selected(product, 'b')
    elif change == 'seek':
        actor.player.onPlayBackSeek(60000, 57000)
    elif change == 'new_av':
        actor.player.onAVStarted()
    elif change == 'busy':
        monkeypatch.setattr(xbmc, 'getCondVisibility', lambda condition: 'Player.Caching' in condition)
    elif change == 'profile':
        actor.host.check_profile = lambda: False
    elif change == 'shutdown':
        actor.host.stopping.set()
    elif change == 'gap':
        actor.session.current.clock.gap()
    elif change == 'pending_stop':
        actor.player.onPlayBackStopped()
        actor.tick()
    assert not check()
    actor.host.images.cache.release_hot.assert_not_called()


@pytest.mark.parametrize('anonymous', [159, 160, 224, 270])
def test_worker_returns_only_free_pages_above_playback_floor(product, track_table, monkeypatch, tmp_path, anonymous):
    from lib.services import startup_tracks
    from lib.services.standard_playback import HistoryWriter
    actor, state = product.actor, product.state
    writer = actor.history = HistoryWriter(state.reports.append, profile_root=tmp_path)
    writer._persist = state.saved.append
    actor.session.history = writer.save
    completed = Event()
    actions = []
    actor.host.images = SimpleNamespace(cache=SimpleNamespace(release_hot=lambda: actions.append('art')))
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: None)
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)

    def measure():
        assert current_thread() is writer.worker
        return anonymous * 1024

    monkeypatch.setattr(ce_memory, '_anonymous_kib', measure)
    monkeypatch.setattr(ce_memory, '_release_pages', lambda: actions.append('trim'))
    check = ce_memory.PlaybackHeap.check

    def checked(heap, eligible):
        check(heap, eligible)
        completed.set()

    monkeypatch.setattr(ce_memory.PlaybackHeap, 'check', checked)
    start(product)
    writer.queue.join()
    advance(product, 3)
    assert completed.wait(2)
    advance(product, 10)
    assert writer.accepted == writer.completed == 1 and not state.reports
    assert actions == (['art', 'trim'] if anonymous >= 160 else [])
