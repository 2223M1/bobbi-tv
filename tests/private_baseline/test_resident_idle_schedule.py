"""Exercise the real resident loop through its monitor and playback adapter."""
import importlib.util
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
import sys


def test_idle_ticks_are_sparse_but_queued_work_runs_within_one_monitor_slice(monkeypatch):
    now, ticks, waits, posted = [0.0], [], [], []
    host = SimpleNamespace(stopping=SimpleNamespace(is_set=lambda: False),
        accounts=object(), root=None, playback_accounts=object(),
        calls=Queue(), tick=lambda: None, bind_owner=lambda *a:None,
        check_profile=lambda: True, sidecar_candidate=lambda *a:None)
    host.owner_work_pending = lambda: not host.calls.empty()
    def tick():
        ticks.append(round(now[0], 4))
        while not host.calls.empty():
            host.calls.get_nowait()
    control = SimpleNamespace(authority=SimpleNamespace(dispatch=lambda value:None,
        configure_accounts=lambda value:None, account_changed=lambda:None),
        native=SimpleNamespace(subtitle_fallback=SimpleNamespace()),
        tick=tick, poll_interval=lambda:.25, close=lambda:None)
    class Monitor:
        def __init__(self): pass
        def abortRequested(self): return now[0] >= 1.0
        def waitForAbort(self, seconds):
            assert 0 < seconds <= .10
            waits.append(seconds)
            now[0] += seconds
            if not posted and now[0] >= .1:
                posted.append(now[0])
                host.calls.put('request')
            return self.abortRequested()
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', Monitor)
    monkeypatch.setitem(sys.modules, 'lib.services.playback_control',
                        SimpleNamespace(PlaybackControlServer=lambda **kwargs:control))
    path=Path(__file__).resolve().parents[2]/'addons/plugin.video.bobbi/lib/services/background_service.py'
    spec=importlib.util.spec_from_file_location('idle_resident',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:now[0]))
    actor=module.NativePlaybackMonitor()
    monkeypatch.setattr(actor, '_start_auxiliary_services', lambda:None)
    actor.run_owner_loop(host=host)
    assert 4 <= len(ticks) <= 6
    assert 9 <= len(waits) <= 14
    assert any(0 <= value-posted[0] <= .10 for value in ticks)
    assert actor._owner_stopped.is_set()


def test_playback_adapter_uses_fast_ticks_only_for_live_work():
    # The scheduling decision reads captured owner state, never Kodi or a profile.
    from lib.services.playback_control import PlaybackControlServer
    control=PlaybackControlServer.__new__(PlaybackControlServer)
    owner=SimpleNamespace(desired=None,observed=None,terminal=None)
    control.authority=SimpleNamespace(owner=owner)
    control.selector=None
    control.refresh_pending=False
    control.clients={}
    assert control.poll_interval()==.25
    owner.desired=dict(request_id='a',cancelled=False)
    assert control.poll_interval()==.01
    owner.terminal=dict(request_id='a')
    assert control.poll_interval()==.25
    owner.desired=dict(request_id='b',cancelled=False)
    assert control.poll_interval()==.01
    owner.desired['resolver_failure']=dict(request_id='b',category='buffer_timeout')
    assert control.poll_interval()==.25
    owner.desired=dict(request_id='b',cancelled=False)
    assert control.poll_interval()==.01
    owner.desired['cancelled']=True
    assert control.poll_interval()==.25
    owner.observed={'request_id':'a'}
    assert control.poll_interval()==.01
    owner.observed=None
    control.selector=object()
    assert control.poll_interval()==.01

