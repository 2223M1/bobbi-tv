"""Pressure is measured on the guest. These tests never touch the real allocator."""
import ctypes
from io import BytesIO
import sys
from unittest.mock import Mock

import pytest

from bobbi_platform import ce_memory
from test_widget_local_revisions import widgets


def test_no_probe_on_other_kodi_hosts(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: False)
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: pytest.fail('procfs accessed'))
    ce_memory.IdleHeap().check(lambda: pytest.fail('GUI queried'))


def test_short_burst_can_release_before_a_third_start(monkeypatch):
    # Anonymous KiB observations on the 20-start AM6B+ run. The large file
    # cache is independent of this decision.
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    sizes = iter([70, 118, 157, 80, 110])
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: next(sizes)*1024)
    release = Mock()
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    heap = ce_memory.IdleHeap()
    for _ in range(4):
        heap.check(lambda: True)
    release.assert_called_once_with()
    assert heap.threshold == heap.HIGH_KIB


def test_post_playback_floor_leaves_room_for_another_home_refresh(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    sizes = iter([254, 148, 154, 171, 181, 152])
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: next(sizes)*1024)
    release = Mock()
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    heap = ce_memory.IdleHeap()
    heap.check(lambda: True)
    for _ in range(2):
        heap.check(lambda: pytest.fail('no new burst'))
    heap.check(lambda: True)
    assert release.call_count == 2
    assert heap.threshold == 184 * 1024


def test_late_release_rearms_the_next_burst_without_polling_the_gui(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    sizes = iter([240, 225, 224, 90, 170, 120])
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: next(sizes)*1024)
    release = Mock()
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    heap = ce_memory.IdleHeap()
    heap.check(lambda: True)
    assert heap.threshold == 257 * 1024
    for _ in range(2):
        heap.check(lambda: pytest.fail('falling pressure'))
    assert heap.threshold == heap.HIGH_KIB
    heap.check(lambda: True)
    assert release.call_count == 2


def test_only_anon_pages_trigger_and_a_large_live_set_does_not_keep_triggering(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    sizes = iter([108, 467, 241, 241, 251, 311, 110])
    monkeypatch.setattr(ce_memory, '_anonymous_kib', lambda: next(sizes)*1024)
    release = Mock()
    monkeypatch.setattr(ce_memory, '_release_pages', release)
    heap = ce_memory.IdleHeap()
    heap.check(lambda: pytest.fail('low memory pressure'))
    heap.check(lambda: False)
    release.assert_not_called()
    heap.check(lambda: True)
    heap.check(lambda: pytest.fail('no new burst'))
    release.assert_called_once_with()
    heap.check(lambda: True)
    assert release.call_count == 2
    assert heap.threshold == heap.HIGH_KIB  # 110 + 32 is below the floor


def test_unavailable_statistics_or_allocator_disables_only_this_visit(monkeypatch):
    monkeypatch.setattr(ce_memory, 'coreelec', lambda: True)
    state = b'VmRSS: 580800 kB\nRssFile: 360100 kB\n'
    monkeypatch.setattr(ce_memory.Path, 'open', lambda *_: BytesIO(state))
    unsupported = ce_memory.IdleHeap()
    unsupported.check(lambda: pytest.fail('no anonymous counter'))
    assert unsupported.threshold is None
    state += b'RssAnon: 220700 kB\n'
    assert ce_memory._anonymous_kib() == 220700
    monkeypatch.setattr(ctypes, 'CDLL', lambda name: object())
    heap = ce_memory.IdleHeap()
    heap.check(lambda: True)
    assert heap.threshold is None


def test_only_current_idle_home_can_release_pages(widgets, monkeypatch):
    ui = widgets.module.xbmc
    svc = widgets.service
    svc.monitor = Mock(abortRequested=lambda: False)
    svc.player = Mock(isPlaying=lambda: False)
    monkeypatch.setattr(widgets.module, '_on_home', lambda: True)
    monkeypatch.setattr(ui, 'getGlobalIdleTime', lambda: 10, raising=False)
    assert svc._home_idle()
    for target, name, value in (
            (svc.monitor, 'abortRequested', True), (svc.player, 'isPlaying', True),
            (svc, '_profile_current', False), (ui, 'getGlobalIdleTime', 2),
            (ui, 'getCondVisibility', True), (ui, 'getSkinDir', 'skin.estuary'),
            (widgets.module, '_on_home', False)):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, lambda *args: value)
            assert not svc._home_idle()
    svc.stop.set()
    assert not svc._home_idle()


@pytest.mark.parametrize('change', ['none', 'loading', 'foreign', 'no_path', 'input', 'switched',
                                    'playing', 'skin', 'closed', 'profile'])
def test_idle_picker_requires_finished_search_in_our_own_window(widgets, monkeypatch, change):
    svc, ui = widgets.service, widgets.module.xbmc
    svc.monitor = Mock(abortRequested=lambda: False)
    svc.player = Mock(isPlaying=lambda: change == 'playing')
    if change == 'profile':
        widgets.host.check_profile = lambda: False
    if change == 'closed':
        svc.stop.set()
    if change == 'skin':
        ui.getSkinDir = lambda: 'skin.estuary'
    ui.getGlobalIdleTime = lambda: 1 if change == 'input' else 2
    name = 'other' if change == 'foreign' else 'plugin.video.bobbi'
    props = {'Window(13001).Property(source_loading)': 'true' if change == 'loading' else 'false',
             'Window(13001).Property(xmlfile)': '' if change == 'no_path' else
                f'/storage/.kodi/addons/{name}/resources/skins/Default/1080i/source_select.xml'}
    ui.getInfoLabel = props.get
    gui = Mock()
    gui.getCurrentWindowDialogId.side_effect = [13001, 13002 if change == 'switched' else 13001]
    monkeypatch.setitem(sys.modules, 'xbmcgui', gui)
    assert svc._picker_idle() is (change == 'none')
