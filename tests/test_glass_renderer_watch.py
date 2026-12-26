"""The existing Kodi service samples real runtime files without arming the host."""
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                       'addons/script.module.bobbi.platform/lib'))
from bobbi_platform import glass_settings as gs


def test_runtime_loss_and_recovery_leave_preference_alone(tmp_path, monkeypatch):
    proc, runtime = tmp_path/'proc', tmp_path/'run'
    pid = os.getpid()
    current = proc/str(pid)
    current.mkdir(parents=True)
    runtime.mkdir()
    renderer = runtime/'libbobbi_liquid_glass.so'
    renderer.write_bytes((Path(__file__).resolve().parents[1]/'addons'/gs.boot.PACKAGED_FILE).read_bytes())
    (current/'maps').write_text(f'001-002 r-xp 000 00:01 1 {renderer}\n')
    (current/'stat').write_text(f'{pid} (kodi.bin) S ' + ' '.join(['0']*18 + ['10000','0']))
    (proc/'stat').write_text('btime 1700000000\n')
    monkeypatch.setattr(gs.HostOptics, 'proc_root', proc)
    monkeypatch.setattr(gs.boot, 'RUNTIME', runtime)
    monkeypatch.setattr(gs, 'coreelec', lambda: True)
    def unavailable(*args):
        raise AssertionError('The service must not scan signed assets or change startup configuration')
    monkeypatch.setattr(gs.HostOptics, 'available', unavailable)
    monkeypatch.setattr(gs.HostOptics, 'enable', unavailable)
    window = {gs.PROP_REQUESTED: 'true'}
    kodi = {'skin':'skin.bobbi.cinema', 'requested':True}
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda:kodi['skin'], getCondVisibility=lambda expr:kodi['requested'],
        getInfoLabel=lambda key:'resource.language.en_gb'))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda wid:
        SimpleNamespace(getProperty=window.get, setProperty=window.__setitem__),
        getCurrentWindowId=lambda: 10000,
        getCurrentWindowDialogId=lambda: 12000))
    watch = gs.RendererWatch()
    stats = runtime/'stats.json'
    def tick(expected, **fields):
        if fields:
            stats.write_text(json.dumps(dict(dict(enabled=1, total_swaps=35, tags_registered=2,
                blur_runs=4, glass_quads_last_frame=1), **fields)))
        watch.tick()
        assert window['Bobbi.Glass.DrawMode'] == expected
    tick('classic')                         # No heartbeat after startup.
    tick('probe', glass_quads_last_frame=0) # Allow a first draw on a classic face.
    tick('live', total_swaps=65)
    tick('classic', enabled=0)
    tick('classic', total_swaps=0)
    tick('classic', pid=pid+1)
    tick('classic', starttime_ticks=1)
    tick('probe', blur_runs=0)
    tick('live', total_swaps=78)
    stale = time.time()-10
    os.utime(stats, (stale,stale))
    tick('classic')
    stats.write_bytes(b'{')
    tick('classic')
    tick('probe', total_swaps=97)
    tick('probe', total_swaps=97)
    tick('live', total_swaps=98)
    kodi['skin']='skin.other'
    tick('classic')
    kodi['skin']='skin.bobbi.cinema'
    tick('probe')
    tick('live', total_swaps=99)
    # Shutdown can run inside Kodi's profile/skin switch. GUI label calls
    # block until the service has exited, even though Window properties work.
    monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility', unavailable)
    tick('live', total_swaps=101)
    monkeypatch.setattr(sys.modules['xbmc'], 'getInfoLabel', unavailable)
    watch.close()
    assert window['Bobbi.Glass.DrawMode'] == 'classic'
    assert window[gs.PROP_STATE] == 'classic'
    assert window[gs.PROP_LABEL] == 'Classic appearance'
    assert not window[gs.PROP_LIVE_SURFACE]
    assert kodi['requested'] is True
