"""Manual replacement is a single opportunity, never a playback poll."""
from threading import Event, current_thread
from unittest.mock import Mock

import pytest

from bobbi_platform import ce_memory, kodi
from test_standard_product import handoff, product, selected, track_table


def replace(product, monkeypatch):
    actor = product.actor
    actor.session.next_loader = None
    old = selected(product)
    handoff(product, old)
    monkeypatch.setattr(kodi, 'rpc', lambda method, params: 'OK')
    actor.dispatch(dict(operation='select', request_id='b' * 32,
                        account=product.account, replace_request=old['request_id']))
    return dict(old, request_id='b' * 32, url='https://media.example/b.mkv')


@pytest.mark.parametrize('change', ['submitted', 'cancel', 'new_selection', 'new_av',
                                    'playing', 'profile', 'stopping', 'closed'])
def test_switch_needs_the_old_stop_and_rechecks_the_gap_after_io(product, track_table, monkeypatch, change):
    actor, state = product.actor, product.state
    new = replace(product, monkeypatch)
    state.playing = False
    actor.events.put_nowait((actor.bound, actor.bound_epoch + 1, 'STOPPED'))
    actor.tick()
    assert not state.switch_checks
    state.playing = True
    actor.player.onPlayBackStopped()
    actor.tick()
    assert not state.switch_checks
    state.playing = False
    actor.tick()
    actor.player.onPlayBackStopped()
    actor.tick()
    idle, = state.switch_checks
    assert idle()
    if change == 'submitted':
        assert actor.dispatch(dict(operation='register', request_id=new['request_id'], data=new))['accepted']
    elif change == 'cancel':
        actor.session.current['cancel'].set()
    elif change == 'new_selection':
        selected(product, 'c')
    elif change == 'new_av':
        actor.player.onAVStarted()
    elif change == 'playing':
        state.playing = True
    elif change == 'profile':
        actor.host.check_profile = lambda: False
    elif change == 'stopping':
        actor.host.stopping.set()
    elif change == 'closed':
        actor.closed = True
    assert not idle()


def test_reclaim_uses_existing_writer_outside_admission_and_after_history(product, track_table, monkeypatch, tmp_path):
    from lib.services.standard_playback import HistoryWriter
    actor, state = product.actor, product.state
    entered, resume, timed_out = Event(), Event(), Event()
    workers = []

    def release():
        workers.append(current_thread())
        entered.set()
        if not resume.wait(3):
            timed_out.set()

    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: 408 * 1024)
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    writer = actor.history = HistoryWriter(state.reports.append, profile_root=tmp_path)
    writer._persist = state.saved.append
    actor.session.history = writer.save
    writer.trim_after_switch(lambda: True)
    assert not writer.started
    new = replace(product, monkeypatch)
    state.playing = False
    actor.player.onPlayBackStopped()
    try:
        actor.tick()
        assert entered.wait(1) and workers == [writer.worker]
        assert [row['terminal_reason'] for row in state.saved] == ['STARTED', 'SUPERSEDED']
        assert writer.completed == writer.accepted == 2
        assert writer.admission.acquire(blocking=False)
        writer.admission.release()
        assert actor.dispatch(dict(operation='register', request_id=new['request_id'], data=new))['accepted']
        assert not timed_out.is_set()
    finally:
        resume.set()
    writer.close()
    assert not writer.worker.is_alive() and not state.reports


def test_housekeeping_cannot_delay_or_displace_a_write(product, monkeypatch, tmp_path):
    from lib.services.standard_playback import HistoryWriter
    writer = HistoryWriter(product.state.reports.append, profile_root=tmp_path)
    entered = Event()
    checks, writes = [], []

    def persist(data):
        writes.append(data)
        entered.set()
        writer.done.wait(3)

    writer._persist = persist
    monkeypatch.setattr(ce_memory.SwitchHeap, 'check', lambda self, idle: checks.append(idle))
    try:
        assert writer.save(1) and entered.wait(1)
        with writer.admission:
            writer.trim_after_switch(lambda: True)
            assert writer._switch_idle is None
        writer.trim_after_switch(lambda: True)
        assert writer.save(2)
    finally:
        # Shutdown discards the optional check while draining both saves.
        writer.close()
    assert writes == [1, 2] and not checks
    assert writer.accepted == writer.completed == 2


def test_switch_only_trims_large_anon_bursts_and_home_never_waits(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    sizes = iter([140, 224, 408, 260, 280])
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: next(sizes) * 1024)
    home, switch = ce_memory.IdleHeap(), ce_memory.SwitchHeap()
    release = Mock(side_effect=lambda: home.check(lambda: pytest.fail('overlapping trim')))
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    idle = Mock(return_value=True)
    for _ in range(4):
        switch.check(idle)
    idle.assert_called_once_with()
    release.assert_called_once_with()
