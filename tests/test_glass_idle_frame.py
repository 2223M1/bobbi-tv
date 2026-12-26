"""A stationary frame is evidence only for the surface that observed it fresh."""
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from bobbi_platform import glass_settings as gs


DRAW_MODE = 'Bobbi.Glass.DrawMode'


@pytest.fixture
def renderer(tmp_path, monkeypatch):
    proc, runtime = tmp_path / 'proc', tmp_path / 'run'
    pid = os.getpid()
    current = proc / str(pid)
    current.mkdir(parents=True)
    runtime.mkdir()
    library = runtime / 'libbobbi_liquid_glass.so'
    library.write_bytes((Path(__file__).resolve().parents[1] /
                         'addons' / gs.boot.PACKAGED_FILE).read_bytes())
    (current / 'maps').write_text(f'001-002 r-xp 000 00:01 1 {library}\n')
    (current / 'stat').write_text(f'{pid} (kodi.bin) S ' +
                                 ' '.join(['0'] * 18 + ['10000', '0']))
    (proc / 'stat').write_text('btime 1700000000\n')
    monkeypatch.setattr(gs.HostOptics, 'proc_root', proc)
    monkeypatch.setattr(gs.boot, 'RUNTIME', runtime)
    monkeypatch.setattr(gs, 'coreelec', lambda: True)
    state = SimpleNamespace(runtime=runtime, stats=runtime / 'stats.json',
                            properties={}, surface=[12000, 0], requested=True)
    def read(key):
        if key == gs.PROP_REQUESTED:
            return 'true' if state.requested else ''
        return state.properties.get(key)
    window = SimpleNamespace(getProperty=read,
                             setProperty=state.properties.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.bobbi.cinema',
        getCondVisibility=lambda _: state.requested,
        getInfoLabel=lambda _: 'resource.language.en_gb'))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda _: window,
        getCurrentWindowId=lambda: state.surface[0],
        getCurrentWindowDialogId=lambda: state.surface[1]))
    state.watch = gs.RendererWatch()

    def publish(swaps, **fields):
        state.stats.write_text(json.dumps(dict(
            dict(enabled=1, total_swaps=swaps, tags_registered=2, blur_runs=4,
                 glass_quads_last_frame=1, pid=pid, starttime_ticks=10000), **fields)))

    def tick():
        state.watch.tick()
        return state.properties[DRAW_MODE]

    def live():
        publish(10)
        assert tick() == 'probe'
        publish(11)
        assert tick() == 'live'

    def status(**kwargs):
        return gs.glass_host.inspect_runtime_status(
            opted_in=True, is_coreelec=True, host_available=False,
            owned_86_present=False, runtime_dir=runtime, process=state.watch.process,
            **kwargs)

    def let_sample_expire():
        # Advance real wall/monotonic time without changing either stats or mtime.
        raw, before = state.stats.read_bytes(), state.stats.stat()
        # File age is wall time. A host clock adjustment during monotonic
        # sleep can leave a sample fresh; keep the original expiry criterion.
        deadline = time.monotonic() + 15
        while time.time() - before.st_mtime <= 4:
            remaining = deadline - time.monotonic()
            assert remaining > 0, 'wall clock did not reach the sample expiry'
            time.sleep(min(remaining, max(0.05, before.st_mtime + 4.05 - time.time())))
        assert time.time() - before.st_mtime > 4
        after = state.stats.stat()
        assert (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size) == (
            before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size)
        assert state.stats.read_bytes() == raw

    state.publish, state.tick, state.live = publish, tick, live
    state.status, state.let_sample_expire = status, let_sample_expire
    yield state
    state.watch.close()
    assert state.properties[DRAW_MODE] == 'classic'
    assert state.requested is True


def test_stationary_live_frame_survives_real_time_and_settings_query(renderer):
    s = renderer
    s.live()
    s.let_sample_expire()
    assert s.status()['detail'] == 'STATS_EXPIRED'
    assert s.tick() == 'live'
    assert s.properties['Bobbi.Glass.State'] == 'live_active'
    assert s.tick() == 'live'
    queried = gs.sync_runtime_property(SimpleNamespace(runtime_status=s.status))
    assert queried['detail'] == 'STATS_EXPIRED'
    assert s.properties[DRAW_MODE] == 'live'
    assert s.properties['Bobbi.Glass.Observer'] == 'service'


@pytest.mark.parametrize('surface_index', [0, 1], ids=['window', 'dialog'])
def test_new_surface_cannot_inherit_an_expired_live_frame(renderer, surface_index):
    s = renderer
    s.live()
    s.let_sample_expire()
    assert s.tick() == 'live'
    old_surface = s.surface[surface_index]
    s.surface[surface_index] = 10111
    assert s.tick() in ('probe', 'classic')
    s.surface[surface_index] = old_surface
    assert s.tick() in ('probe', 'classic')
    s.publish(12)
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'


def test_new_window_requires_its_own_sample_even_before_old_stats_expire(renderer):
    s = renderer
    s.live()
    s.surface[0] = 10111
    assert s.tick() in ('probe', 'classic')
    assert s.tick() in ('probe', 'classic')
    s.publish(12)
    assert s.tick() in ('probe', 'live')
    s.publish(13)
    assert s.tick() == 'live'


@pytest.mark.parametrize('changed', ['contents', 'inode'])
def test_rewritten_old_stats_cannot_inherit_stationary_live_frame(renderer, changed):
    s = renderer
    s.live()
    s.let_sample_expire()
    assert s.tick() == 'live'
    raw, old = s.stats.read_bytes(), s.stats.stat()
    old_sample = s.status()['sample']
    if changed == 'contents':
        data = json.loads(raw)
        data['total_swaps'] += 1
        s.stats.write_text(json.dumps(data))
    else:
        replacement = s.runtime / 'stats.next'
        replacement.write_bytes(raw)
        replacement.replace(s.stats)
        assert s.stats.stat().st_ino != old.st_ino
    # Replaying old timestamps must not make a different file/sample eligible.
    os.utime(s.stats, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert s.status()['sample'] != old_sample
    assert s.tick() in ('probe', 'classic')
    assert s.tick() in ('probe', 'classic')
    s.publish(20)
    assert s.tick() == 'probe'
    s.publish(21)
    assert s.tick() == 'live'


@pytest.mark.parametrize('expired', [False, True], ids=['fresh-old-stats', 'expired-old-stats'])
def test_mode_switch_alone_cannot_resurrect_live_without_fresh_positive_sample(renderer, expired):
    s = renderer
    s.live()
    if expired:
        s.let_sample_expire()
        assert s.tick() == 'live'
    raw, before = s.stats.read_bytes(), s.stats.stat()
    mode = s.runtime / 'mode'
    mode.write_text('0\n')
    assert s.tick() == 'classic'
    assert s.properties['Bobbi.Glass.State'] == 'fallback_unavailable'
    mode.write_text('1\n')
    assert s.tick() in ('probe', 'classic')
    assert s.tick() in ('probe', 'classic')
    assert s.stats.read_bytes() == raw
    assert s.stats.stat().st_mtime_ns == before.st_mtime_ns
    s.publish(12, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'


def test_new_observer_cannot_promote_an_expired_positive_sample(renderer):
    s = renderer
    s.live()
    s.let_sample_expire()
    s.watch.close()
    s.watch = gs.RendererWatch()
    assert s.tick() in ('probe', 'classic')
    assert s.tick() in ('probe', 'classic')
    queried = gs.sync_runtime_property(SimpleNamespace(runtime_status=s.status))
    assert queried['detail'] == 'STATS_EXPIRED'
    assert s.properties[DRAW_MODE] in ('probe', 'classic')
    s.publish(12)
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'


def test_expired_idle_frame_needs_a_renderer_that_is_still_present(renderer):
    renderer.live()
    renderer.let_sample_expire()
    # A stationary live frame survives within the same PID (LD_PRELOAD is immutable),
    # while explicit runtime shutdown (mode=0) or a new unmapped observer revokes it.
    maps = gs.HostOptics.proc_root / str(os.getpid()) / 'maps'
    maps.write_text('')
    gs.glass_host.clear_renderer_process_cache()
    renderer.watch.process = None
    assert renderer.tick() == 'classic'
    assert renderer.properties['Bobbi.Glass.State'] == 'classic'
    assert not renderer.properties['Bobbi.Glass.LiveSurface']
    assert renderer.requested


def test_expired_frame_on_new_surface_arms_only_a_bounded_probe(renderer):
    s = renderer
    s.live()
    s.let_sample_expire()
    s.surface[1] = 10111
    assert s.tick() == 'probe'
    assert not s.properties.get('Bobbi.Glass.LiveSurface')
    s.publish(12)
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'
