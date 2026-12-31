"""Only observed DialogSelect/ButtonMenu surfaces may qualify for live glass."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import glass_settings as gs


DRAW_MODE = 'Bobbi.Glass.DrawMode'


@pytest.fixture
def qualified_renderer(tmp_path, monkeypatch):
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
    state = SimpleNamespace(properties={}, surface=[10000, 12000],
                            requested=True, nav=False, now=100.0,
                            stats=runtime / 'stats.json', runtime=runtime)
    monkeypatch.setattr(gs, 'time', SimpleNamespace(monotonic=lambda: state.now))
    def read(key):
        if key == gs.PROP_REQUESTED:
            return 'true' if state.requested else ''
        return state.properties.get(key)
    window = SimpleNamespace(getProperty=read,
                             setProperty=state.properties.__setitem__)
    state.gui = SimpleNamespace(
        Window=lambda _: window,
        getCurrentWindowId=lambda: state.surface[0],
        getCurrentWindowDialogId=lambda: state.surface[1])
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.bobbi.cinema',
        getCondVisibility=lambda query: state.nav if query == gs._SETTINGS_NAV else False if query == "Player.HasVideo" else state.requested,
        getInfoLabel=lambda _: 'resource.language.en_gb'))
    monkeypatch.setitem(sys.modules, 'xbmcgui', state.gui)
    state.watch = gs.RendererWatch()

    def publish(swaps, **fields):
        # Match the renderer's atomic rename. Rapid in-place writes can
        # retain the same inode, timestamp and size across two samples.
        pending = runtime / 'stats.json.tmp'
        pending.write_text(json.dumps(dict(
            dict(enabled=1, total_swaps=swaps, tags_registered=2, blur_runs=4,
                 glass_quads_last_frame=1, pid=pid, starttime_ticks=10000), **fields)))
        pending.replace(state.stats)

    def tick():
        state.watch.tick()
        return state.properties[DRAW_MODE]

    def live():
        publish(10)
        assert tick() == 'probe'
        publish(11)
        assert tick() == 'live'
        assert state.properties['Bobbi.Glass.State'] == 'live_active'

    def status(**kwargs):
        return gs.glass_host.inspect_runtime_status(
            opted_in=kwargs.pop('opted_in', state.requested), is_coreelec=True,
            host_available=False, owned_86_present=False,
            runtime_dir=runtime, proc_root=proc, pid=pid,
            process=state.watch.process, **kwargs)

    state.publish, state.tick, state.live = publish, tick, live
    state.query = lambda: gs.sync_runtime_property(SimpleNamespace(runtime_status=status))
    state.summary = lambda: gs.runtime_summary_line(SimpleNamespace(runtime_status=status))
    yield state
    state.watch.close()
    assert state.properties[DRAW_MODE] == 'classic'


def test_playing_cast_has_its_own_native_probe_and_no_helper_or_transport_actions(qualified_renderer):
    from pathlib import Path
    import xml.etree.ElementTree as ET
    from tools.update_glass_assets import CRITICAL_XML_AND_FONT_PATHS
    assert 'skin.bobbi.cinema/1080p/Custom_1142_OSD_Cast.xml' in CRITICAL_XML_AND_FONT_PATHS
    folder = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    source = (folder / 'Custom_1142_OSD_Cast.xml').read_text(encoding='utf-8')
    assert all(term not in source for term in (
        'TMDbHelper', 'embuary', 'plugin://', 'RunScript(', 'Pause', 'PlayMedia(', 'AlarmClock('))
    root = ET.fromstring(source)
    assert root.findtext('defaultcontrol') == '6000'
    assert root.find("controls/include[.='LGBarrierModal']") is not None
    assert root.find(".//texture[@diffuse='bobbi/glass/lg-modal-panel.png']") is not None
    button = root.find(".//control[@id='6000']")
    assert button.findtext('onclick') == button.findtext('onback') == 'Dialog.Close(1142)'
    for ident in (6503, 6504):
        assert button.find(f"onup[.='{ident}']") is not None
        assert root.findtext(f".//control[@id='{ident}']/onback") == '6000'
    cast = ET.parse(folder / 'Includes_Views.xml').find("variable[@name='BobbiPlayingCast']")
    assert [v.text for v in cast] == ['$INFO[VideoPlayer.CastAndRole]', '$INFO[VideoPlayer.Cast]', '$LOCALIZE[31843]']
    assert root.find("onload[.='NotifyAll(bobbi.osd,BobbiCast.$INFO[Window(Home).Property(Bobbi.OSD.TapScope)])']") is not None
    portraits = root.find(".//control[@type='grouplist']")
    assert '$EXP[BoundOSD]' in portraits.findtext('visible') and 'CastArt.0' in portraits.findtext('visible')
    slots = [i.findtext('param') for i in portraits.findall("include[@content='PlayingCastPortrait']")]
    assert slots == ['0', '1', '2', '3']
    assert {i.text for i in root.findall('onunload')} == {
        f'ClearProperty(Bobbi.OSD.CastArt.{slot},Home)' for slot in slots}
    image = ET.parse(folder / 'Includes_OSD.xml').find("include[@name='PlayingCastPortrait']/definition/control")
    assert image.get('type') == 'image' and image.find('texture').get('background') == 'true'
    assert image.findtext('texture') == '$INFO[Window(Home).Property(Bobbi.OSD.CastArt.$PARAM[slot])]'
    assert int(image.findtext('width')) * 4 + 3 * int(portraits.findtext('itemgap')) <= int(portraits.findtext('width'))
    assert int(portraits.findtext('top')) + int(portraits.findtext('height')) <= int(
        root.findtext(".//control[@id='6502']/top"))
    assert root.findtext(".//control[@id='6502']/label") == '$VAR[BobbiPlayingCast]'
    assert root.findtext(".//control[@id='6502']/pagecontrol") == '6504'
    qualified_renderer.surface[:] = 12005, 11142
    qualified_renderer.live()


@pytest.mark.parametrize('base', [10004, 10035])
@pytest.mark.parametrize('dialog', [-1, 0, 9999])
def test_settings_glass_follows_only_visible_navigation(qualified_renderer, base, dialog):
    s = qualified_renderer
    s.surface[:] = base, dialog
    s.publish(9)
    assert s.tick() == 'classic'
    s.nav = True
    s.live()
    s.nav = False
    assert s.tick() == 'classic'
    s.nav = True
    assert s.tick() == 'probe'
    s.publish(12)
    assert s.tick() == 'live'
    s.surface[1] = 13001
    assert s.tick() == 'classic'
    assert not gs._qualified((base, 13001, 'navigation'))
    assert not gs._qualified((base, dialog, 'other'))


def test_favourites_and_subtitle_settings_use_kodi_ids_and_topmost_surface():
    # WindowIDs.h: WINDOW_FAVOURITES and WINDOW_DIALOG_SUBTITLE_OSD_SETTINGS.
    for no_dialog in (-1, 0, 9999):
        assert gs._qualified((10060, no_dialog))
        assert not gs._qualified((10164, no_dialog))
    assert gs._qualified((12005, 10159))
    assert not gs._qualified((10060, 10106))
    assert not gs._qualified((10060, 10220))
    assert not gs._qualified((9999, 10159))
    assert gs._GLASS_WINDOWS.isdisjoint({10164, 10220})


@pytest.mark.parametrize('surface', [(10000, 0), (10025, 0), (12003, 0), (12901, 0),
                                     (10060, 0), (12005, 10159),
                                     (11196, 0), (11197, 0), (11198, 0),
                                     (10000, 12000), (13001, 10111),
                                     (12000, 0), (10111, 0),
                                     (12000, -1), (10111, 9999)])
def test_supported_top_window_needs_fresh_advancing_render_evidence(qualified_renderer, surface):
    s = qualified_renderer
    s.surface[:] = surface
    s.live()
    s.query()
    assert s.properties[DRAW_MODE] == 'live'


@pytest.mark.parametrize('surface', [(10004, 0), (10035, 0), (13001, 0),
                                     (10164, 0), (10060, 10220), (10060, 10106),
                                     (10106, 0), (65535, 0), (0, 0),
                                     (0, 12000), (-1, 12000), (9999, 10111),
                                     (12000, -2),
                                     (12000, 13001), (10111, 10004),
                                     (12000, 10106), (10111, 65535)])
def test_other_windows_never_probe_or_report_live(qualified_renderer, surface):
    s = qualified_renderer
    s.surface[:] = surface
    for swaps in (10, 11):
        s.publish(swaps)
        assert s.tick() == 'classic'
        assert s.properties.get('Bobbi.Glass.State') != 'live_active'
        queried = s.query()
        assert s.properties[DRAW_MODE] == 'classic'
        assert queried['state'] != 'live_active'


@pytest.mark.parametrize('api_name', ['getCurrentWindowId', 'getCurrentWindowDialogId'])
@pytest.mark.parametrize('failure', ['missing', 'raises', None, '12000', True, 12000.0])
def test_both_window_apis_must_return_readable_integer_ids(qualified_renderer, monkeypatch,
                                                         api_name, failure):
    s = qualified_renderer
    if failure == 'missing':
        monkeypatch.delattr(s.gui, api_name)
    elif failure == 'raises':
        def unreadable():
            raise RuntimeError('window unavailable')
        monkeypatch.setattr(s.gui, api_name, unreadable)
    else:
        monkeypatch.setattr(s.gui, api_name, lambda: failure)
    s.publish(10)
    assert s.tick() == 'classic'
    s.publish(11)
    assert s.tick() == 'classic'
    queried = s.query()
    assert s.properties[DRAW_MODE] == 'classic'
    assert queried['state'] != 'live_active'


@pytest.mark.parametrize('surface', [(12000, 13001), (10111, 10004), (10004, 0)])
def test_query_revokes_live_on_an_unsupported_surface_before_next_service_tick(qualified_renderer,
                                                                             surface):
    s = qualified_renderer
    s.live()
    s.surface[:] = surface
    # An existing service marker must not bless a different top-level surface.
    assert s.properties['Bobbi.Glass.Observer'] == 'service'
    queried = s.query()
    assert s.properties[DRAW_MODE] == 'classic'
    assert queried['state'] != 'live_active'
    s.publish(12)
    assert s.tick() == 'classic'


def test_returning_from_an_unsupported_window_requires_a_new_live_sample(qualified_renderer):
    s = qualified_renderer
    s.live()
    s.surface[1] = 13001
    assert s.tick() == 'classic'
    s.surface[1] = 12000
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(12)
    assert s.tick() == 'live'


def test_underlying_window_change_cannot_inherit_a_dialogs_live_sample(qualified_renderer):
    s = qualified_renderer
    s.live()
    s.surface[0] = 10004
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(12)
    assert s.tick() == 'live'


def test_one_off_query_cannot_self_promote_first_positive_sample(qualified_renderer):
    s = qualified_renderer
    s.publish(10)
    queried = s.query()
    assert s.properties[DRAW_MODE] == 'probe'
    assert queried['state'] != 'live_active'
    queried = s.query()
    assert s.properties[DRAW_MODE] == 'probe'
    assert queried['state'] != 'live_active'


def test_diagnostics_and_settings_require_progress_on_current_surface(qualified_renderer):
    s = qualified_renderer
    s.publish(10)
    for _ in range(2):
        assert s.tick() == 'probe'
        assert s.query()['state'] == 'loaded_unverified'
        assert 'Liquid Glass · On' not in s.summary()
    s.publish(11)
    assert s.tick() == 'live'
    assert 'Liquid Glass · On' in s.summary()
    s.surface[1] = 10111
    assert 'Liquid Glass · On' not in s.summary()
    assert s.query()['state'] != 'live_active'
    s.publish(12)
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'


def test_same_counter_cannot_upgrade_new_positive_stats(qualified_renderer):
    s = qualified_renderer
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.publish(11, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.publish(11)
    assert s.tick() == 'probe'
    assert s.query()['state'] != 'live_active'
    s.publish(12)
    assert s.tick() == 'live'


def test_one_empty_redraw_does_not_flip_the_face_or_claim_a_draw(qualified_renderer):
    s = qualified_renderer
    s.surface[:] = 10000, 0
    s.live()
    s.now += .25
    s.publish(12, glass_quads_last_frame=0)
    assert s.tick() == 'live'
    assert not s.properties[gs.PROP_LIVE_SURFACE]
    assert s.properties[gs.PROP_STATE] == 'loaded_unverified'
    assert s.query()['state'] == 'loaded_unverified'
    s.now += .25
    s.publish(13)
    assert s.tick() == 'live'
    assert s.properties[gs.PROP_STATE] == 'live_active'
    assert s.properties[gs.PROP_LIVE_SURFACE]


@pytest.mark.parametrize('repeat', [True, False])
def test_empty_redraw_only_holds_one_sample_and_never_extends_timeout(qualified_renderer, repeat):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    s.publish(12, glass_quads_last_frame=0)
    assert s.tick() == 'live'
    s.now += .25
    if not repeat:
        s.publish(13, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.now += 3.75
    assert s.tick() == 'classic'


@pytest.mark.parametrize('change', ['base', 'overlay', 'reveal', 'private_off', 'tags', 'malformed', 'same_swaps'])
def test_empty_draw_hold_needs_the_same_healthy_advancing_base(qualified_renderer, change):
    s = qualified_renderer
    s.surface[:] = 10000, 0
    s.live()
    if change == 'base':
        s.surface[0] = 10025
    if change == 'overlay':
        s.surface[1] = 12000
    if change == 'reveal':
        s.surface[1] = 10138
        assert s.tick() == 'live'
        s.surface[1] = 0
    if change == 'private_off':
        (s.runtime / 'mode').write_bytes(b'0\n')
    s.publish(11 if change == 'same_swaps' else 12,
              glass_quads_last_frame=False if change == 'malformed' else 0,
              tags_registered=0 if change == 'tags' else 2)
    assert s.tick() != 'live'
    assert not s.properties[gs.PROP_LIVE_SURFACE]


def test_probe_timeout_can_recover_on_new_draws_without_reentry(qualified_renderer):
    s = qualified_renderer
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.now += 4.01
    assert s.tick() == 'classic'
    # A stationary counter cannot restart the probe. Require a new pair of draws.
    s.now += 1.1
    s.publish(10)
    assert s.tick() == 'classic'
    s.publish(11)
    assert s.tick() == 'probe'
    assert s.query()['state'] != 'live_active'
    s.publish(12)
    assert s.tick() == 'live'
    s.surface[1] = 13001
    assert s.tick() == 'classic'
    s.surface[1] = 12000
    assert s.tick() == 'probe'
    s.publish(13)
    assert s.tick() == 'live'


@pytest.mark.parametrize('switch', ['preference', 'private-mode'])
def test_explicit_off_then_on_allows_one_new_probe_after_timeout(qualified_renderer, switch):
    s = qualified_renderer
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.now += 4.01
    assert s.tick() == 'classic'
    if switch == 'preference':
        s.requested = False
    else:
        (s.runtime / 'mode').write_bytes(b'0\n')
    assert s.tick() == 'classic'
    if switch == 'preference':
        s.requested = True
    else:
        (s.runtime / 'mode').write_bytes(b'1\n')
    assert s.tick() == 'probe'
    s.publish(11)
    assert s.tick() == 'live'


def test_confirmed_stationary_live_is_not_a_probe_timeout(qualified_renderer):
    s = qualified_renderer
    s.live()
    s.now += 40.0
    assert s.tick() == 'live'
    assert s.query()['state'] == 'live_active'
    assert s.properties[DRAW_MODE] == 'live'


@pytest.mark.parametrize('expired', [False, True], ids=['fresh-disabled', 'expired-disabled'])
def test_resume_uses_disabled_counter_then_accepts_first_new_glass_frame(qualified_renderer, expired):
    s = qualified_renderer
    s.live()
    mode = s.runtime / 'mode'
    mode.write_text('0\n')
    assert s.tick() == 'classic'
    s.publish(12, enabled=0, glass_quads_last_frame=0)
    if expired:
        import time
        old = time.time() - 10
        os.utime(s.stats, (old, old))
    mode.write_text('1\n')
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'  # The switch grants no live permission.
    s.publish(13)
    assert s.tick() == 'live'
    assert s.watch.advancing


def test_resume_does_not_promote_an_unobserved_pre_disable_positive_sample(qualified_renderer):
    s = qualified_renderer
    s.live()
    # This frame arrived before the observer saw mode=0.
    s.publish(12)
    mode = s.runtime / 'mode'
    mode.write_text('0\n')
    assert s.tick() == 'classic'
    mode.write_text('1\n')
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(13, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.publish(14)
    assert s.tick() == 'live'


def test_switch_during_renderer_read_cannot_publish_live_for_previous_window(qualified_renderer, monkeypatch):
    s = qualified_renderer
    s.surface[:] = 10000, 0
    s.publish(10)
    assert s.tick() == 'probe'
    inspect = gs.glass_host.inspect_runtime_status

    def open_dialog(**kwargs):
        result = inspect(**kwargs)
        s.surface[:] = 13001, 0
        return result

    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status', open_dialog)
    s.publish(11)
    assert s.tick() == 'classic'
    assert not s.properties.get('Bobbi.Glass.LiveSurface')


@pytest.mark.parametrize('lang, classic', [('en', 'Classic appearance'), ('zh', '经典外观')])
def test_stopping_observer_clears_live_claim_and_restores_classic(qualified_renderer, monkeypatch, lang, classic):
    kodi = sys.modules['xbmc']
    monkeypatch.setattr(kodi, 'ISO_639_1', 0, raising=False)
    monkeypatch.setattr(kodi, 'getLanguage', lambda fmt: lang, raising=False)
    state = qualified_renderer
    state.surface[:] = 10000, 0
    state.live()
    state.watch.close()
    assert state.properties[DRAW_MODE] == 'classic'
    assert state.properties['Bobbi.Glass.State'] == 'classic'
    assert state.properties['Bobbi.Glass.StateLabel'] == classic
    assert not state.properties['Bobbi.Glass.LiveSurface']


@pytest.mark.parametrize('initially_mapped', [True, False])
def test_mapping_loss_and_recovery_require_new_proof(qualified_renderer, initially_mapped):
    s = qualified_renderer
    maps = gs.HostOptics.proc_root / str(os.getpid()) / 'maps'
    original = maps.read_bytes()
    if initially_mapped:
        s.live()
    maps.write_bytes(b'')
    gs.glass_host.clear_renderer_process_cache()
    s.watch.process = None
    s.now += 4.1
    s.publish(12)
    assert s.tick() == 'classic'
    assert not s.properties.get('Bobbi.Glass.Observer')
    assert not s.properties.get('Bobbi.Glass.LiveSurface')
    assert s.properties.get('Bobbi.Glass.State') != 'live_active'
    maps.write_bytes(original)
    # Within the same PID, /proc/self/maps is cached once (no 4s mmap_lock polling).
    s.now += 60.0
    assert s.tick() == 'classic'
    # After a simulated process restart (cache cleared + fresh watch process), new proof is required.
    gs.glass_host.clear_renderer_process_cache()
    s.watch.process = None
    s.publish(13)
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(14)
    assert s.tick() == 'live'
    assert s.requested


def test_proc_maps_and_so_sha_are_verified_once_per_pid(qualified_renderer, monkeypatch):
    s = qualified_renderer
    gs.glass_host.clear_renderer_process_cache()
    s.watch.process = None
    map_reads = []
    sha_calls = []
    orig_mapped = gs.glass_host.is_renderer_mapped
    orig_sha = gs.boot.sha

    def count_mapped(*args, **kwargs):
        map_reads.append(args[0])
        return orig_mapped(*args, **kwargs)

    def count_sha(path):
        sha_calls.append(path)
        return orig_sha(path)

    monkeypatch.setattr(gs.glass_host, 'is_renderer_mapped', count_mapped)
    monkeypatch.setattr(gs.boot, 'sha', count_sha)

    s.live()
    for step in range(1, 10):
        s.now += 10.0
        s.publish(11 + step)
        assert s.tick() == 'live'
        assert s.query()['state'] == 'live_active'
    assert len(map_reads) == 1
    assert len(sha_calls) == 1


def test_transient_proc_maps_error_is_not_cached_and_retries(qualified_renderer, monkeypatch):
    s = qualified_renderer
    gs.glass_host.clear_renderer_process_cache()
    s.watch.process = None
    attempts = {'n': 0}
    orig_mapped = gs.glass_host.is_renderer_mapped

    def flaky_mapped(*args, **kwargs):
        attempts['n'] += 1
        if attempts['n'] == 1:
            return None
        return orig_mapped(*args, **kwargs)

    monkeypatch.setattr(gs.glass_host, 'is_renderer_mapped', flaky_mapped)
    s.publish(10)
    assert s.tick() == 'classic'
    assert s.watch.process is None
    assert s.tick() == 'probe'
    assert attempts['n'] == 2
    s.publish(11)
    assert s.tick() == 'live'
    assert attempts['n'] == 2


def test_glass_settings_lazy_home_exports_avoid_eager_module_coupling():
    assert 'HOME_RAILS' not in gs.__dict__
    assert 'manage_home_rails' not in gs.__dict__
    assert gs.HOME_RAILS
    assert callable(gs.manage_home_rails)


def test_steady_live_stats_reads_throttled_to_1s_and_revoked_immediately_on_mode_change(
    qualified_renderer, monkeypatch
):
    s = qualified_renderer
    s.live()
    reads = []
    orig_inspect = gs.glass_host.inspect_runtime_status

    def counting_inspect(**kwargs):
        reads.append(s.now)
        return orig_inspect(**kwargs)

    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status', counting_inspect)
    # 4Hz service ticks at +0.25, +0.50, +0.75s reuse the steady live sample (0 extra reads).
    for _ in range(3):
        s.now += 0.25
        assert s.tick() == 'live'
    assert reads == []
    # At +1.00s steady throttle expires -> exactly 1 fresh read.
    s.now += 0.25
    assert s.tick() == 'live'
    assert len(reads) == 1
    # Writing mode=0 inside the 1.0s window is detected immediately on the next tick.
    s.now += 0.25
    (s.runtime / 'mode').write_bytes(b'0\n')
    assert s.tick() == 'classic'
    assert len(reads) == 2


def test_heartbeat_outage_during_probe_does_not_consume_recovery_time(qualified_renderer):
    s = qualified_renderer
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.stats.unlink()
    assert s.tick() == 'classic'
    s.now += 5
    s.publish(11)
    assert s.tick() == 'probe'
    s.publish(12)
    assert s.tick() == 'live'


def test_query_detecting_a_window_change_revokes_previous_evidence(qualified_renderer):
    s = qualified_renderer
    s.live()
    s.surface[1] = 13001
    assert s.query()['state'] != 'live_active'
    assert not s.properties.get('Bobbi.Glass.LiveSurface')
    s.surface[1] = 12000
    assert s.tick() == 'probe'
    s.publish(12)
    assert s.tick() == 'live'


def test_transient_mapped_library_read_failure_retries_without_sticky_negative(qualified_renderer, monkeypatch):
    s = qualified_renderer
    gs.glass_host.clear_renderer_process_cache()
    digest = gs.boot.sha
    attempts = []

    def read(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise OSError('temporary read failure')
        return digest(path)

    monkeypatch.setattr(gs.boot, 'sha', read)
    s.publish(10)
    assert s.tick() == 'classic'
    s.now += .3
    assert s.tick() == 'probe'
    s.publish(11)
    assert s.tick() == 'live'
    assert len(attempts) == 2


def test_recycled_pid_must_prove_new_mapping(qualified_renderer):
    s = qualified_renderer
    s.live()
    proc = gs.HostOptics.proc_root
    pid = os.getpid()
    folder = proc / str(pid)
    (folder / 'stat').write_text(f'{pid} (kodi.bin) S ' + ' '.join(['0'] * 18 + ['10555', '0']))
    (folder / 'maps').write_text('')
    ticks, mapped, _ = gs.glass_host.renderer_process(proc, pid, s.runtime, gs.HostOptics.storage)
    assert ticks == 10555 and mapped is False


@pytest.mark.parametrize('filename', sorted(gs._modal_paths()))
def test_only_manifest_listed_dialog_receives_its_own_modal_frame(qualified_renderer, filename):
    s = qualified_renderer
    s.live()
    s.surface[:] = 10000, 13002
    home = s.gui.Window
    props = {'xmlfile': 'special://home/addons/' + filename}
    dialog = SimpleNamespace(getProperty=props.get, setProperty=props.__setitem__)
    sys.modules['xbmc'].getInfoLabel = lambda key: (
        props['xmlfile'] if key == 'Window(13002).Property(xmlfile)' else 'resource.language.en_gb')
    s.gui.Window = lambda wid: dialog if wid == 13002 else home(wid)
    assert DRAW_MODE not in props
    for count in (12, 13):
        s.publish(count, glass_slots_last_frame=1)
        assert s.tick() == props[DRAW_MODE] == 'probe'
    s.publish(14, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'live'
    s.surface[1] = 0
    assert s.tick() != 'live' and not props[DRAW_MODE]
    # Same transient numeric ID and basename, different add-on.
    props['xmlfile'] = '/storage/.kodi/addons/other/' + filename.split('/', 1)[1]
    s.surface[1] = 13002
    s.publish(15, glass_slots_last_frame=8)
    assert s.tick() == 'classic' and not props[DRAW_MODE]


def test_native_progress_cannot_borrow_the_previous_modal_capture():
    import xml.etree.ElementTree as ET
    from pathlib import Path
    folder = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    condition = ET.parse(folder / 'Variables.xml').findtext("expression[@name='BobbiModalGlass']")
    assert '!Window.IsVisible(progressdialog)' in condition.split(' + ')
    barrier = ET.parse(folder / 'Includes.xml').find("include[@name='LGBarrierModal']/control")
    assert barrier.findtext('visible') == '$EXP[BobbiModalGlass]'
    # A Python modal may remain behind DialogProgress until the next poll.
    for template in folder.parents[1].glob('*/resources/skins/Default/1080i/*.xml'):
        for control in ET.parse(template).iter('control'):
            if (control.findtext('texture') or '').endswith('/lg-barrier-modal.png'):
                assert '!Window.IsVisible(progressdialog)' in control.findtext('visible').split(' + '), template


@pytest.mark.parametrize('dialog,source', [
    (10100, 'DialogConfirm.xml'), (12002, 'DialogConfirm.xml'),
    (10116, 'DialogPlayerProcessInfo.xml'), (10126, 'FileBrowser.xml'),
    (10140, 'DialogAddonSettings.xml'), (10147, 'DialogTextViewer.xml'),
    (11144, 'Includes_OSD.xml'), (11145, 'Includes_OSD.xml'),
    (10125, 'VideoOSDBookmarks.xml'), (11115, 'custom_PlaySpeed.xml'), (10145, 'DialogSlider.xml'),
])
def test_material_and_capture_share_a_layer_and_fallback_is_exclusive(qualified_renderer, dialog, source):
    from pathlib import Path
    import xml.etree.ElementTree as ET
    folder = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    panel = ET.parse(folder / source).getroot()
    parent = panel.find("include[@name='StreamPicker']/definition") if dialog in (11144, 11145) else panel.find("controls")
    assert parent.find("include[.='LGBarrierModal']") is not None
    assert parent.find(".//include[@content='BobbiModalFace']") is not None
    face = ET.parse(folder / 'Includes_Dialogs.xml').find("include[@name='BobbiModalFace']/definition")
    assert face[0].findtext('visible') == '$EXP[BobbiModalGlass]'
    assert face[0].find('texture').get('diffuse') == 'bobbi/glass/lg-modal-panel.png'
    assert face[1].findtext('visible') == '!$EXP[BobbiModalGlass]'
    assert face[1].find(".//texture[@diffuse]") is None
    qualified_renderer.surface[:] = 12005, dialog
    qualified_renderer.live()


def test_video_osd_uses_its_own_scene_instead_of_a_hidden_navigation_bar():
    from pathlib import Path
    import xml.etree.ElementTree as ET
    folder = Path(__file__).resolve().parents[1] / 'addons/skin.bobbi.cinema/1080p'
    screen = ET.parse(folder / 'VideoOSD.xml')
    assert screen.find(".//include[.='LGBarrierScene']") is not None
    chips = screen.findall(".//include[@content='GlassCapsule']")
    assert chips and all(x.findtext("param[@name='optics']") == 'bobbi/glass/lg-osd-pill.png' for x in chips)


def test_disposed_modal_is_never_opened_just_to_clear_its_draw_mode(qualified_renderer):
    s = qualified_renderer
    s.live()
    modal_id = 13001
    s.watch.modal = (10000, modal_id, next(iter(gs._modal_paths())))
    home = s.gui.Window
    s.gui.Window = lambda n: pytest.fail('Kodi logs a stale Window lookup') if n == modal_id else home(n)
    sys.modules['xbmc'].getInfoLabel = lambda _: ''
    s.surface[:] = 10000, 9999
    s.tick()
    assert s.watch.modal is None


def test_background_video_picker_and_busy_never_flip_home_or_probe(qualified_renderer):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    s.watch.video = True
    for dialog in (10138, 13000, 10101, 12000, 13001, 10160):
        s.surface[1] = dialog
        assert s.tick() == 'live' and not s.watch.modal
    assert not any('source_select' in name for name in gs._modal_paths())


_ADD_SOURCE = 'script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml'
_PLUGIN_SKIN = 'plugin.video.bobbi/resources/skins/Default/1080i/'


def _dialog(s, xml, window_id=13002):
    home = s.gui.Window(10000)
    props = {'xmlfile': 'special://home/addons/' + xml}
    dialog = SimpleNamespace(getProperty=props.get, setProperty=props.__setitem__)
    sys.modules['xbmc'].getInfoLabel = lambda key: (
        props['xmlfile'] if key == f'Window({window_id}).Property(xmlfile)' else 'resource.language.en_gb')
    s.gui.Window = lambda wid: dialog if wid == window_id else home
    s.surface[1] = window_id
    return props


@pytest.mark.parametrize('expired', [False, True])
def test_home_can_finish_its_interrupted_probe_after_a_long_source_selection(qualified_renderer, expired):
    s = qualified_renderer
    # Slow-tail prompt -> one short Home observation -> classic file selector.
    s.surface[:] = 10000, 10100
    s.publish(10820, glass_slots_last_frame=13)
    assert s.tick() == 'probe'
    s.publish(10821, glass_slots_last_frame=13)
    assert s.tick() == 'live'
    s.surface[1] = 9999
    s.publish(10850, glass_slots_last_frame=5)
    assert s.tick() == 'probe'
    s.now += .63
    props = _dialog(s, _PLUGIN_SKIN + 'source_select.xml', 13000)
    s.publish(10864, glass_quads_last_frame=0, glass_slots_last_frame=0)
    assert s.tick() == 'classic' and DRAW_MODE not in props
    s.now += 20
    s.publish(11918, glass_quads_last_frame=0, glass_slots_last_frame=0)
    assert s.tick() == 'classic'
    if expired:
        old = s.stats.stat().st_mtime - 10
        os.utime(s.stats, (old, old))
    s.surface[1] = 9999
    assert s.tick() == 'probe'
    assert not s.properties.get(gs.PROP_LIVE_SURFACE)
    s.publish(11948, glass_quads_last_frame=0, glass_slots_last_frame=0)
    assert s.tick() == 'probe'
    s.publish(11949, glass_slots_last_frame=5)
    assert s.tick() == 'live'
    assert s.properties[gs.PROP_LIVE_SURFACE] == str((10000, 9999))


@pytest.mark.parametrize('outcome', ['new_draw', 'timeout', 'other_base', 'other_modal', 'disabled', 'old_counter'])
def test_expired_selector_can_only_reprobe_the_live_base_it_displaced(qualified_renderer, outcome):
    s = qualified_renderer
    s.surface[:] = 10000, 9999
    s.live()
    props = _dialog(s, _PLUGIN_SKIN + 'source_select.xml', 13001)
    s.publish(10 if outcome == 'old_counter' else 19, glass_quads_last_frame=0, glass_slots_last_frame=0)
    assert s.tick() == 'classic' and DRAW_MODE not in props
    old = s.stats.stat().st_mtime - 22
    os.utime(s.stats, (old, old))
    s.now += 22
    assert s.tick() == 'classic'
    s.surface[:] = 10000, 9999
    if outcome == 'other_base':
        s.surface[0] = 10025
    elif outcome == 'other_modal':
        _dialog(s, _ADD_SOURCE, 13001)
    elif outcome == 'disabled':
        (s.runtime / 'mode').write_bytes(b'0\n')
    if outcome not in ('new_draw', 'timeout'):
        assert s.tick() == 'classic'
        assert not s.properties.get(gs.PROP_LIVE_SURFACE)
        return
    assert s.tick() == 'probe'
    assert not s.properties.get(gs.PROP_LIVE_SURFACE)
    if outcome == 'timeout':
        s.now += 4
        assert s.tick() == 'classic'
        s.publish(20, glass_slots_last_frame=5)
        assert s.tick() == 'classic'
        return
    # Expired overlay stats cannot supply even the first fresh swap count.
    s.publish(20, glass_slots_last_frame=5)
    assert s.tick() == s.tick() == 'probe'
    s.publish(21, glass_slots_last_frame=5)
    assert s.tick() == 'live'


def test_repeated_covers_consume_one_base_probe_budget_and_never_lend_a_frame(qualified_renderer, monkeypatch):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    for elapsed, overlay, swaps in ((2, 10138, 11), (1, 10101, 12)):
        s.now += elapsed
        s.surface[1] = overlay
        s.publish(swaps, glass_slots_last_frame=8)
        assert s.tick() == 'classic'
        with monkeypatch.context() as patch:
            patch.setattr(gs.glass_host, 'inspect_runtime_status',
                          lambda **kw: pytest.fail('no active probe on the covered base'))
            s.now += 20
            assert s.tick() == 'classic'
        s.surface[1] = 0
        assert s.tick() == s.tick() == 'probe'
        assert not s.properties.get(gs.PROP_LIVE_SURFACE)
    # 2 + 1 + 1 visible seconds. A late success cannot rescue this visit.
    s.now += 1
    s.publish(13, glass_slots_last_frame=1)
    assert s.tick() == 'classic'
    _dialog(s, _PLUGIN_SKIN + 'source_select_direct.xml')
    assert s.tick() == 'classic'
    s.surface[1] = 0
    s.publish(14, glass_slots_last_frame=1)
    assert s.tick() == 'classic'


def test_cover_first_seen_at_the_deadline_cannot_revive_a_failed_base(qualified_renderer):
    s = qualified_renderer
    s.surface[:] = 10000, 9999
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.now += 4
    _dialog(s, _PLUGIN_SKIN + 'source_pack_select.xml')
    assert s.tick() == 'classic'
    s.surface[1] = 9999
    s.publish(11)
    assert s.tick() == 'classic'
    s.publish(12)
    assert s.tick() == 'classic'


@pytest.mark.parametrize('switch', ['preference', 'private-mode'])
def test_disabled_revealed_base_cannot_reuse_an_interrupted_probe(qualified_renderer, switch):
    s = qualified_renderer
    s.surface[:] = 10000, 9999
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    s.now += 3.5
    _dialog(s, _PLUGIN_SKIN + 'source_select.xml')
    assert s.tick() == 'classic'
    if switch == 'preference':
        s.requested = False
    else:
        (s.runtime / 'mode').write_bytes(b'0\n')
    s.now += 20
    s.surface[1] = 9999
    s.publish(11, glass_slots_last_frame=8)
    assert s.tick() == 'classic'
    s.requested = True
    (s.runtime / 'mode').write_bytes(b'1\n')
    assert s.tick() == 'probe'
    s.now += 1
    assert s.tick() == 'probe'
    s.publish(12, glass_slots_last_frame=5)
    assert s.tick() == 'live'


@pytest.mark.parametrize('overlay', [10101, 10138, 10151, 10160, 'source_select.xml',
                                     'source_select_direct.xml', 'source_pack_select.xml'])
def test_covered_probe_stops_pulsing_and_cannot_promote_overlay_frames(qualified_renderer, overlay):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.publish(10, glass_quads_last_frame=0)
    assert s.tick() == 'probe'
    if isinstance(overlay, str):
        props = _dialog(s, _PLUGIN_SKIN + overlay)
    else:
        s.surface[1] = overlay
    s.now += .25
    s.publish(11, glass_slots_last_frame=8)
    assert s.tick() == 'classic'
    assert not s.properties.get(gs.PROP_LIVE_SURFACE)
    if isinstance(overlay, str):
        assert DRAW_MODE not in props
    s.surface[1] = 0
    s.now += .25
    assert s.tick() == 'probe'
    assert s.tick() == 'probe'
    s.publish(12, glass_slots_last_frame=1)
    assert s.tick() == 'live'


def test_busy_overlay_does_not_extend_modal_probe_or_keep_a_local_pulse(qualified_renderer):
    s = qualified_renderer
    props = _dialog(s, _ADD_SOURCE)
    s.publish(10, glass_slots_last_frame=1)
    assert s.tick() == props[DRAW_MODE] == 'probe'
    s.now += 2
    s.surface[1] = 10138
    assert s.tick() == 'classic' and not props[DRAW_MODE]
    s.surface[1] = 10160
    s.publish(11, glass_slots_last_frame=8)
    s.now += 2
    assert s.tick() == 'classic'
    s.surface[1] = 13002
    assert s.tick() == props[DRAW_MODE] == 'classic'
    s.publish(12, glass_slots_last_frame=8)
    assert s.tick() == 'classic'
    s.requested = False
    assert s.tick() == 'classic'
    s.requested = True
    assert s.tick() == props[DRAW_MODE] == 'probe'
    s.publish(13, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'live'


def test_late_positive_on_probe_deadline_cannot_skip_fallback(qualified_renderer):
    s = qualified_renderer
    s.publish(10)
    assert s.tick() == 'probe'
    s.now += 4.0
    s.publish(11)
    assert s.tick() == 'classic'


@pytest.mark.parametrize('xml', [_ADD_SOURCE, _PLUGIN_SKIN + 'custom_progress_dialog.xml'])
def test_backdrop_video_does_not_replace_own_modal_slot_or_identity(qualified_renderer, xml):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    s.watch.video = True
    props = _dialog(s, xml)
    s.publish(12, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'probe'
    s.publish(13, glass_slots_last_frame=3)
    assert s.tick() == 'probe'
    s.publish(14, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'live'
    s.now += 40
    assert s.tick() == 'live'
    # Kodi recycled both the number and XML between two observer ticks.
    replacement = _dialog(s, xml)
    assert s.tick() == replacement[DRAW_MODE] == 'probe'
    s.publish(15, glass_slots_last_frame=8)
    assert s.tick() == replacement[DRAW_MODE] == 'live'


def test_temporary_overlay_retains_only_the_verified_base_and_honours_disable(qualified_renderer):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    s.surface[1] = 10138
    s.now += 60
    assert s.tick() == 'live'
    assert s.properties[gs.PROP_LIVE_SURFACE] == str((10025, 0))
    (s.runtime / 'mode').write_bytes(b'0\n')
    assert s.tick() == 'classic' and not s.properties[gs.PROP_LIVE_SURFACE]
    (s.runtime / 'mode').write_bytes(b'1\n')
    s.publish(12, glass_slots_last_frame=8)
    assert s.tick() == 'classic'
    s.surface[1] = 0
    assert s.tick() == 'probe'
    s.publish(13, glass_slots_last_frame=1)
    assert s.tick() == 'live'
    s.surface[:] = 10000, 10138
    assert s.tick() == 'classic' and not s.properties[gs.PROP_LIVE_SURFACE]


def test_return_cannot_reuse_an_overlay_swap_on_a_live_modal(qualified_renderer):
    s = qualified_renderer
    props = _dialog(s, _ADD_SOURCE)
    for count, mode in ((10, 'probe'), (11, 'live')):
        s.publish(count, glass_slots_last_frame=8)
        assert s.tick() == props[DRAW_MODE] == mode
    s.surface[1] = 10101
    assert s.tick() == 'classic' and not props[DRAW_MODE]
    s.publish(12, glass_slots_last_frame=8)
    s.surface[1] = 13002
    assert s.tick() == props[DRAW_MODE] == 'probe'
    s.publish(13, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'live'


def test_unrelated_addon_with_a_picker_basename_cannot_hold_the_background(qualified_renderer):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    _dialog(s, 'other/resources/skins/Default/1080i/source_select.xml')
    assert s.tick() == 'classic'
    assert not s.properties[gs.PROP_LIVE_SURFACE]


@pytest.mark.parametrize('slots', [None, True, -1, 0, 7, 24, '8'])
def test_new_modal_sample_must_mark_slot_three_even_in_settings(qualified_renderer, slots):
    s = qualified_renderer
    props = _dialog(s, _ADD_SOURCE)
    for count, mode in ((10, 'probe'), (11, 'live')):
        s.publish(count, glass_slots_last_frame=9)
        assert s.tick() == props[DRAW_MODE] == mode
    s.publish(12, glass_slots_last_frame=slots)
    assert 'Liquid Glass · On' not in s.summary()
    assert s.query()['state'] != 'live_active'
    assert s.tick() == props[DRAW_MODE] == 'probe'


def test_settings_cannot_prove_a_replaced_modal_before_observer_tick(qualified_renderer):
    s = qualified_renderer
    _dialog(s, _ADD_SOURCE)
    for count, mode in ((10, 'probe'), (11, 'live')):
        s.publish(count, glass_slots_last_frame=8)
        assert s.tick() == mode
    replacement = _dialog(s, _ADD_SOURCE)
    assert s.query()['state'] != 'live_active'
    assert s.tick() == replacement[DRAW_MODE] == 'probe'


@pytest.mark.parametrize('when', ['read', 'publish'])
def test_dialog_disappearing_during_observation_revokes_both_claims(qualified_renderer, when):
    s = qualified_renderer
    props = _dialog(s, _ADD_SOURCE)
    s.publish(10, glass_slots_last_frame=8)
    assert s.tick() == props[DRAW_MODE] == 'probe'
    s.publish(11, glass_slots_last_frame=8)
    window = s.gui.Window

    def disposed(*args):
        raise RuntimeError('window was closed')

    if when == 'read':
        s.gui.Window = lambda wid: disposed() if wid == 13002 else window(wid)
    else:
        window(13002).setProperty = disposed
    assert s.tick() == 'classic'
    assert not s.properties.get(gs.PROP_LIVE_SURFACE)
    assert not s.watch.modal


def test_overlay_seen_during_sample_cannot_revalidate_an_advancing_home(qualified_renderer, monkeypatch):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    s.surface[1] = 10138
    s.publish(12, glass_slots_last_frame=8)
    inspect = gs.glass_host.inspect_runtime_status

    def close_overlay(**kwargs):
        status = inspect(**kwargs)
        s.surface[1] = 0
        return status

    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status', close_overlay)
    assert s.tick() == 'probe'
    s.publish(13, glass_slots_last_frame=1)
    assert s.tick() == 'live'


def test_classic_fullscreen_video_never_polls_for_irrelevant_glass(qualified_renderer, monkeypatch):
    s = qualified_renderer
    s.surface[:] = 12005, 0
    s.watch.video = True
    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status',
                        lambda **kwargs: pytest.fail('no pending probe or background to verify'))
    for _ in range(5):
        s.now += 1
        assert s.tick() == 'classic'


def test_modal_replaced_between_sample_and_publication_cannot_receive_live(qualified_renderer):
    s = qualified_renderer
    _dialog(s, _ADD_SOURCE)
    s.publish(10, glass_slots_last_frame=8)
    assert s.tick() == 'probe'
    s.publish(11, glass_slots_last_frame=8)
    old = s.gui.Window
    replacement = {}

    def replace_after_read(wid):
        window = old(wid)
        if wid == 13002:
            replacement.update(xmlfile=window.getProperty('xmlfile'))
            new = SimpleNamespace(getProperty=replacement.get, setProperty=replacement.__setitem__)
            s.gui.Window = lambda n: new if n == 13002 else old(n)
        return window

    s.gui.Window = replace_after_read
    assert s.tick() == 'classic'
    assert replacement.get(DRAW_MODE) != 'live' and not s.properties.get(gs.PROP_LIVE_SURFACE)
    assert s.tick() == replacement[DRAW_MODE] == 'probe'


def test_covered_stationary_background_cannot_absorb_a_last_overlay_swap(qualified_renderer, monkeypatch):
    s = qualified_renderer
    s.surface[:] = 10025, 0
    s.live()
    inspect = gs.glass_host.inspect_runtime_status
    s.now += 60
    s.surface[1] = 10138
    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status',
                        lambda **kwargs: inspect(**kwargs, now=s.stats.stat().st_mtime + 60))
    assert s.tick() == 'live'
    monkeypatch.setattr(gs.glass_host, 'inspect_runtime_status', inspect)
    s.publish(12, glass_slots_last_frame=8)
    s.surface[1] = 0
    assert s.tick() == 'probe'
    s.publish(13, glass_slots_last_frame=1)
    assert s.tick() == 'live'
