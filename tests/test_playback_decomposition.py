"""Stock playback startup, handoff and tick-scoped profile checks."""
import ast
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for rel in (
    'addons/plugin.video.bobbi',
    'addons/script.module.bobbi.core/lib',
    'addons/script.module.bobbi.platform/lib',
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)


def test_stock_startup_does_not_import_another_player_or_probe_private_methods():
    path = ROOT / 'addons/plugin.video.bobbi'
    startup = (path / 'service.py').read_text(encoding='utf-8')
    imports = {n.module for n in ast.walk(ast.parse(startup)) if isinstance(n, ast.ImportFrom)}
    assert imports == {'lib.boot_gate', 'lib.portable_runtime'}
    assert not (path / 'lib/native_player.py').exists()
    assert not (path / 'lib/services/playback_control.py').exists()
    assert 'Player.Bobi' not in startup


@pytest.mark.parametrize('stop', ['before_ready', 'active'])
def test_service_owns_abort_from_first_import_through_skin_visits(stop, monkeypatch):
    import runpy
    log = []
    class Monitor:
        def __init__(self):
            log.append('registered')

        def abortRequested(self):
            return stop == 'before_ready'

    def ready():
        assert log == ['registered']
        log.append('gated')
        return True

    def start(monitor):
        assert stop == "active" and isinstance(monitor, Monitor)
        monitor.maintenance = SimpleNamespace(notify=log.append, pause=lambda: log.append('pause'),
            resume=lambda: log.append('resume'), settings_changed=lambda: log.append('settings'))
        monitor.bind_input(lambda sender, method: log.append(sender))
        monitor.onScreensaverActivated()
        monitor.onScreensaverDeactivated()
        monitor.onSettingsChanged()
        monitor.onNotification('kodi', 'tap', '')
        monitor.maintenance = None
        monitor.bind_input(None)
        monitor.onNotification('old', 'stale', '')
        monitor.onSettingsChanged()
        from threading import Event
        changed = monitor.home_history_changed = Event()
        monitor.onNotification('other', 'Other.BobbiHistoryChanged', '')
        monitor.onNotification('xbmc', 'Player.OnStop', '')
        assert not changed.is_set()
        monitor.onNotification('bobbi.history', 'Other.BobbiHistoryChanged', '')
        assert changed.is_set()

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=Monitor))
    monkeypatch.setitem(sys.modules, 'lib.boot_gate', SimpleNamespace(ready=ready))
    monkeypatch.setitem(sys.modules, 'lib.portable_runtime', SimpleNamespace(main=start))
    runpy.run_path(str(ROOT / 'addons/plugin.video.bobbi/service.py'))
    assert log == ['registered', 'gated'] + (
        ['pause', 'resume', 'settings', 'kodi', 'tap'] if stop == 'active' else [])


def test_handoff_cannot_reuse_profile_check_after_building_item(tmp_path):
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.playback import Handoff, selected_identity

    active = [tmp_path / 'A']
    binding = ProfileBinding(lambda addon: active[0] / addon)
    opened = []
    data = dict(url='https://media.example/a.mkv', title='Film')
    identity = selected_identity(data['url'])

    def make_item(url, data):
        active[0] = tmp_path / 'B'
        return object()

    assert binding.is_current()
    player = Handoff(identity, -1, resolve=None, play=lambda *args: opened.append(args), make_item=make_item,
                     ready=binding.is_current)
    assert player.submit(identity, data)['status'] == 'cancelled'
    assert opened == []
    active[0] = tmp_path / 'A'
    assert not binding.is_current()


def test_auxiliary_thread_poll_intervals_are_relaxed():
    for rel, needle in (
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/runtime.py', "'poll_interval': .5"),
        ('addons/script.module.bobbi.core/lib/bobbi_core/image_cache.py', "'poll_interval':.5"),
        ('addons/script.module.bobbi.core/lib/bobbi_core/share_stream.py', "'poll_interval': .5"),
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/vod_hls.py', "'poll_interval':.5"),
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/emby_session_reporter.py', 'self._queue.get(timeout=1.0)'),
    ):
        text = (ROOT / rel).read_text(encoding='utf-8')
        assert needle in text, f'Missing relaxed idle poll interval {needle!r} in {rel}'


def test_emby_session_decomposition_exports_and_import_orders(monkeypatch):
    from bobbi_platform import emby_session, emby_session_reporter, emby_ws_client

    facade_lines = (
        ROOT / 'addons/script.module.bobbi.platform/lib/bobbi_platform/emby_session.py'
    ).read_text(encoding='utf-8').splitlines()
    assert len(facade_lines) < 750, f'emby_session.py should stay a slim facade+resolver, got {len(facade_lines)} lines'

    for name in (
        'WS_GUID', 'WS_MAX_CONTROL_BYTES', 'WS_MAX_FRAME_BYTES', 'WS_MAX_MESSAGE_BYTES',
        'WS_MAX_FRAGMENTS', 'ws_accept_digest', 'verify_ws_handshake', 'build_ws_client_frame',
        '_WSProtocolError', '_WSFrameStream', '_ws_send_frame', '_close_ws_resources',
        'EmbyInvalidationHub',
    ):
        assert getattr(emby_session, name) is getattr(emby_ws_client, name)

    for name in (
        'TICKS_PER_SECOND', 'PENDING_STOP_TTL_SECONDS', 'ALLOWED_EVENT_NAMES',
        'seconds_to_ticks', 'ticks_to_seconds', '_scope_key', '_server_progress_key',
        '_ShutdownAbort', '_SessionSuperseded', 'EmbySessionReporter',
    ):
        assert getattr(emby_session, name) is getattr(emby_session_reporter, name)

    # Monkeypatching emby_session._load_emby_client must propagate to both extracted modules.
    seen = []
    monkeypatch.setattr(emby_session, '_load_emby_client', lambda root, sid, gen: (seen.append((root, sid, gen)) or None, {}))
    emby_ws_client._load_client(ROOT, 's1', 'g1')
    emby_session_reporter._load_client(ROOT, 's2', 'g2')
    assert seen == [(ROOT, 's1', 'g1'), (ROOT, 's2', 'g2')]

    # Direct isolated import in any order must never raise circular ImportError.
    import subprocess
    for target in (
        'import bobbi_platform.emby_ws_client as m; assert hasattr(m, "EmbyInvalidationHub")',
        'import bobbi_platform.emby_session_reporter as m; assert hasattr(m, "EmbySessionReporter")',
        'import bobbi_platform.emby_session as m; assert hasattr(m, "EmbyInvalidationHub") and hasattr(m, "EmbySessionReporter")',
    ):
        proc = subprocess.run(
            [
                sys.executable, '-I', '-c',
                f'import sys; sys.path[:0] = sys.argv[1:3]; {target}',
                str(ROOT / 'addons/script.module.bobbi.core/lib'),
                str(ROOT / 'addons/script.module.bobbi.platform/lib'),
            ],
            capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 0, proc.stderr


def test_runtime_services_adopt_canonical_ui_properties():
    from bobbi_core.ui_properties import OsdProperties, PlaybackProperties, ServiceProperties

    checked = {
        'addons/plugin.video.bobbi/lib/services/widget_refresh.py': (
            ('ServiceProperties.PAUSE_SERVICES',),
            (ServiceProperties.PAUSE_SERVICES,),
        ),
        'addons/plugin.video.bobbi/lib/services/standard_osd.py': (
            ('Keys.RESIDENT', 'Keys.STOCK', 'Keys.TAP_SCOPE'),
            (OsdProperties.RESIDENT, OsdProperties.STOCK, OsdProperties.TAP_SCOPE),
        ),
        'addons/plugin.video.bobbi/lib/services/next_episode_summary.py': (
            (
                'OsdProperties.NEXT_ADAPTER',
                'OsdProperties.NEXT_STATE',
                'OsdProperties.NEXT_LABEL',
                'OsdProperties.NEXT_REVISION',
            ),
            (
                OsdProperties.NEXT_ADAPTER,
                OsdProperties.NEXT_STATE,
                OsdProperties.NEXT_LABEL,
                OsdProperties.NEXT_REVISION,
                'Bobbi.Next.',
            ),
        ),
    }

    for rel, (expected_refs, forbidden_literals) in checked.items():
        src = (ROOT / rel).read_text(encoding='utf-8')
        for ref in expected_refs:
            assert ref in src, f'{rel} must reference {ref}'
        tree = ast.parse(src)
        string_literals = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        leaked = string_literals & set(forbidden_literals)
        assert not leaked, f'{rel} still contains raw property string literals: {sorted(leaked)}'

    # Verify runtime publish/clear of next_episode_summary.Display uses exact canonical keys.
    props = {}

    class _FakeWin:
        def getProperty(self, key):
            return props.get(key, '')

        def setProperty(self, key, value):
            props[key] = value

        def clearProperty(self, key):
            props.pop(key, None)

    old_xbmcgui = sys.modules.get('xbmcgui')
    sys.modules['xbmcgui'] = SimpleNamespace(Window=lambda wid: _FakeWin())
    try:
        from bobbi_core.next_episode_summary import NextResolution, project
        from lib.services.next_episode_summary import Display
        summary = project(
            {'mode': 'tv', 'selection_policy': 'exact', '_emby_season_ref': '0' * 16, 'tv_data': {'season': 1, 'episode': 1}},
            resolution=NextResolution('confirmed_end'),
        )
        assert summary['state'] == 'complete'
        disp = Display('owned')
        disp.publish(summary)
        assert props[OsdProperties.NEXT_ADAPTER] == 'owned'
        assert props[OsdProperties.NEXT_STATE] == 'complete'
        assert props[OsdProperties.NEXT_REVISION] == '1'
        assert props[OsdProperties.NEXT_LABEL]
        disp.clear()
        assert props == {}
    finally:
        if old_xbmcgui is None:
            sys.modules.pop('xbmcgui', None)
        else:
            sys.modules['xbmcgui'] = old_xbmcgui

