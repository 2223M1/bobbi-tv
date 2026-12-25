"""Unit tests for Wave 4 playback decomposition, unified coalescing writer, and tick-scoped profile checks."""
import ast
from datetime import date, timedelta
from pathlib import Path
import sys
from threading import Event, Lock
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


def test_native_player_facade_is_under_1000_lines_and_drops_eager_tracker_imports():
    path = ROOT / 'addons/plugin.video.bobbi/lib/native_player.py'
    src = path.read_text(encoding='utf-8')
    lines = src.splitlines()
    assert len(lines) < 1000, f'Expected lean facade < 1000L, got {len(lines)}L'
    tree = ast.parse(src)
    imported = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            for alias in node.names:
                imported.add(alias.name)
    for forbidden in ('lib.api.trakt.trakt', 'lib.api.simkl', 'lib.api.nuvio',
                      'lib.db.cached', 'lib.clients.tmdb.utils.utils', 'TraktAPI', 'SimklClient', 'NuvioClient'):
        assert forbidden not in imported, f'Heavy dependency {forbidden} should be lazy inside lib.playback'
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'JacktookPLayer')
    methods = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}
    for required in (
        'run', 'play_video', 'monitor', 'set_constants', 'check_skip_intro',
        'handle_subtitles', 'handle_subtitle_selection', 'check_manual_subtitle', 'check_cinema_subtitles',
        '_handle_trakt_scrobble', 'handle_trakt_pause_resume', '_sync_yamtrack_watched',
        '_drain_nextep_queue', 'check_autoscrape_threshold', 'check_next_dialog', 'check_cinema_continuity',
        '_wait_for_video_start', 'handle_playback_start', 'handle_playback_stop', 'wait_cinema_terminal',
    ):
        assert required in methods


def test_scrobble_sync_identity_resume_and_stop_observers():
    from lib.playback import scrobble_sync

    assert scrobble_sync.is_positive_integer(3) is True
    assert scrobble_sync.is_positive_integer(' 42 ') is True
    assert scrobble_sync.is_positive_integer(0) is False
    assert scrobble_sync.is_positive_integer(True) is False
    assert scrobble_sync.is_non_negative_integer(0) is True
    assert scrobble_sync.is_non_negative_integer(-1) is False

    seeks = []
    player = SimpleNamespace(
        data=dict(mode='tv', ids={'tmdb_id': 101}, tv_data={'season': 1, 'episode': 2},
                  trakt_resume_progress=40, simkl_resume_progress=55, nuvio_resume_percent=30,
                  completed=False),
        _is_live_tv=lambda: False,
        _is_positive_integer=scrobble_sync.is_positive_integer,
        _is_non_negative_integer=scrobble_sync.is_non_negative_integer,
        getTotalTime=lambda: 1000.0,
        seekTime=lambda pos: seeks.append(pos),
        _playback_was_paused=False,
        _is_trakt_scrobble_active=True,
        _is_simkl_scrobble_active=True,
    )
    player._has_trakt_tracking_identity = lambda: scrobble_sync.has_trakt_tracking_identity(player)
    player._has_simkl_tracking_identity = lambda: scrobble_sync.has_simkl_tracking_identity(player)
    assert scrobble_sync.is_trakt_tracking_excluded(player) is False
    assert scrobble_sync.is_simkl_tracking_excluded(player) is False

    scrobble_sync.apply_trakt_resume(player, env={'kodilog': lambda *a, **k: None})
    scrobble_sync.apply_simkl_resume(player, env={'kodilog': lambda *a, **k: None})
    scrobble_sync.apply_nuvio_resume(player, env={'kodilog': lambda *a, **k: None})
    assert seeks == [400.0, 550.0, 300.0]

    # Second call is a no-op once applied.
    scrobble_sync.apply_trakt_resume(player, env={'kodilog': lambda *a, **k: None})
    assert len(seeks) == 3

    # Stop observers send pause (not stop) when completed=False.
    events = []
    player._cinema_phase = lambda p: events.append(('phase', p))
    player._sync_yamtrack_watched = lambda: events.append(('yamtrack',))
    player._queue_nuvio_progress_sync = lambda: events.append(('nuvio',))
    player._is_trakt_scrobble_enabled = lambda: True
    player._is_simkl_scrobble_enabled = lambda: True
    player._queue_simkl_scrobble = lambda act: events.append(('simkl', act))
    player._delete_completed_simkl_playback = lambda: events.append(('del_simkl',))
    player._delete_completed_trakt_playback = lambda: events.append(('del_trakt',))
    player._log_trakt_playback_failure = lambda a, e: events.append(('trakt_err', a))
    trakt_cls = lambda: SimpleNamespace(scrobble=SimpleNamespace(
        trakt_pause_scrobble=lambda d: events.append(('trakt', 'pause')),
        trakt_stop_scrobble=lambda d: events.append(('trakt', 'stop')),
    ))
    scrobble_sync.stop_scrobblers(player, env={'TraktAPI': trakt_cls})
    assert ('trakt', 'pause') in events and ('simkl', 'pause') in events
    assert player._is_trakt_scrobble_active is False and player._is_simkl_scrobble_active is False


def test_subtitle_automation_manual_freeze_and_backoff():
    from lib.playback import subtitle_automation

    calls = []
    now = [100.0]
    player = SimpleNamespace(
        playback_session_id='a' * 32,
        data=dict(selection_policy='exact'),
        _cinema_cancel=Event(),
        _owns_playback_session=lambda: True,
        _matches_requested_playback=lambda: True,
        _owner_context=dict(boot_id='b', epoch=1, request_id='a' * 32),
        _native_instance='inst-1',
        _manual_subtitle_pending=True,
        _manual_subtitle_done=False,
        _manual_subtitle_attempts=0,
        _manual_subtitle_due=0.0,
        playback_client=SimpleNamespace(call=lambda msg: (calls.append(msg), {'status': 'MANUAL_SUBTITLE_CONFIRMED'})[1]),
    )
    subtitle_automation.check_manual_subtitle(player, env={'monotonic': lambda: now[0], 'kodilog': lambda *a, **k: None})
    assert len(calls) == 1 and calls[0]['operation'] == 'apply_manual_subtitle'
    assert player._manual_subtitle_done is True and player._manual_subtitle_pending is False

    # notify_cinema_subtitles_changed freezes on manual=True and resets attempts otherwise.
    player._cinema_subtitle_attempts = 5
    player._cinema_subtitle_due = 200.0
    player._cinema_subtitle_manual = False
    assert subtitle_automation.notify_cinema_subtitles_changed(player, 'a' * 32, manual=False) is True
    assert player._cinema_subtitle_attempts == 0 and player._cinema_subtitle_due == 0.0
    assert subtitle_automation.notify_cinema_subtitles_changed(player, 'a' * 32, manual=True) is True
    assert player._cinema_subtitle_manual is True


def test_next_episode_boundary_air_date_and_queue_helpers():
    from lib.playback import next_episode

    player = SimpleNamespace(
        data=dict(mode='tv', ids={'tmdb_id': 77}, tv_data={'season': 1, 'episode': 2}),
    )
    assert next_episode.validate_next_episode_inputs(player) == (77, 1, 2)
    assert next_episode.is_valid_next_tv_data(player, {'season': 1, 'episode': 3}) is True
    assert next_episode.is_valid_next_tv_data(player, {'season': 1, 'episode': 2}) is False
    assert next_episode.is_valid_next_tv_data(player, {'season': 0, 'episode': 1}) is False

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    ep_aired = SimpleNamespace(episode_number=1, name='Aired', air_date=yesterday)
    ep_future = SimpleNamespace(episode_number=2, name='Future', air_date=tomorrow)
    assert next_episode.find_next_episode_by_number([ep_aired, ep_future], 1) is ep_aired
    assert next_episode.find_next_episode_by_number([ep_aired, ep_future], 2) is None

    # Season boundary ignores season 0 (specials) and advances S1E2 -> S2E1.
    s1_eps = [SimpleNamespace(episode_number=1), SimpleNamespace(episode_number=2)]
    s2_eps = [ep_aired]
    tv_details = SimpleNamespace(seasons=[
        SimpleNamespace(season_number=0),
        SimpleNamespace(season_number=1),
        SimpleNamespace(season_number=2),
    ])
    player._fetch_season_episodes = lambda tid, s: s2_eps if s == 2 else None
    assert next_episode.advance_across_season_boundary(player, 77, 1, 2, s1_eps, tv_details) == (2, 1, s2_eps)
    assert next_episode.advance_across_season_boundary(player, 77, 2, 1, s2_eps, tv_details) is None


def test_handoff_reconciler_action_consumption_and_terminal_budget():
    from lib.playback import handoff_reconciler

    props = {'bobbi_next_dialog_action': '{"action":"next_episode","session_id":"sess-1"}'}
    env = {
        'get_property': lambda k: props.get(k, ''),
        'clear_property': lambda k: props.pop(k, None),
        'kodilog': lambda *a, **k: None,
    }
    p_wrong = SimpleNamespace(playback_session_id='sess-2')
    assert handoff_reconciler.consume_next_dialog_action(p_wrong, env=env) is False
    assert 'bobbi_next_dialog_action' in props

    p_right = SimpleNamespace(playback_session_id='sess-1')
    assert handoff_reconciler.consume_next_dialog_action(p_right, env=env) is True
    assert 'bobbi_next_dialog_action' not in props

    p_term = SimpleNamespace(data={'selection_policy': 'exact'})
    with pytest.raises(ValueError, match='Bounded terminal reconciliation required'):
        handoff_reconciler.wait_cinema_terminal(p_term, budget_seconds=10.0)


def test_unified_coalescing_history_helpers_merge_revisions_and_strip_legacy_seq():
    from lib.db import deferred_history

    admission = Lock()
    job = dict(key=('legacy', '/p', 'a' * 32),
               latest={'request_id': 'a' * 32, '_legacy_history_sequence': 1, 'progress': 10},
               revision=1)
    assert deferred_history.try_coalesce_jobs(
        (job,), ('legacy', '/p', 'a' * 32),
        {'request_id': 'a' * 32, '_legacy_history_sequence': 2, 'progress': 95},
        seq_field='_legacy_history_sequence',
    ) is True
    assert job['revision'] == 2 and job['latest']['progress'] == 95
    # Out-of-order / older sequence is rejected.
    assert deferred_history.try_coalesce_jobs(
        (job,), ('legacy', '/p', 'a' * 32),
        {'request_id': 'a' * 32, '_legacy_history_sequence': 1, 'progress': 5},
        seq_field='_legacy_history_sequence',
    ) is False

    seen, attempts, finished = [], [], []
    def persist(snap):
        seen.append(dict(snap))
        if len(seen) == 1:
            # Simulate a newer revision arriving while revision 2 is persisting.
            with admission:
                job.update(latest={'request_id': 'a' * 32, '_legacy_history_sequence': 3, 'progress': 99}, revision=3)
        return True

    deferred_history.drain_coalescing_job(
        admission, job, persist, lambda j: finished.append(j['revision']),
        on_attempt=attempts.append,
    )
    assert [s['progress'] for s in seen] == [95, 99]
    assert all('_legacy_history_sequence' not in s for s in seen)
    assert attempts == [2, 1]
    assert finished == [3, 3]


def test_profile_binding_tick_scope_deduplicates_within_tick_and_resets_for_ipc(tmp_path):
    from bobbi_platform.paths import ProfileBinding

    active = [tmp_path / 'profile_a']
    active[0].mkdir()
    calls = []

    def resolver(addon_id):
        calls.append(addon_id)
        return active[0] / addon_id

    binding = ProfileBinding(resolver=resolver)
    calls.clear()

    # Outside tick_scope: every is_current() performs a live check.
    assert binding.is_current() is True
    assert binding.is_current() is True
    assert len(calls) == 4  # 2 addons x 2 calls

    # Inside one tick_scope: back-to-back calls share one live check.
    calls.clear()
    with binding.tick_scope():
        assert binding.is_current() is True
        assert binding.is_current() is True
        assert binding.is_current() is True
        assert len(calls) == 2  # Only 1 live read across 3 back-to-back checks!
        # Explicit IPC reset forces a fresh live check even inside the same tick.
        binding.reset_tick_scope()
        assert binding.is_current() is True
        assert len(calls) == 4

    # After tick_scope exits: live check resumes immediately and detects a profile switch.
    active[0] = tmp_path / 'profile_b'
    active[0].mkdir()
    with binding.tick_scope():
        assert binding.is_current() is False
    # Switching back A -> B -> A must never revive a revoked binding.
    active[0] = tmp_path / 'profile_a'
    assert binding.is_current() is False


def test_auxiliary_thread_poll_intervals_are_relaxed():
    for rel, needle in (
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/runtime.py', "'poll_interval': .5"),
        ('addons/script.module.bobbi.core/lib/bobbi_core/image_cache.py', "'poll_interval':.5"),
        ('addons/script.module.bobbi.core/lib/bobbi_core/share_stream.py', "'poll_interval': .5"),
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/vod_hls.py', "'poll_interval':.5"),
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/emby_session_reporter.py', 'self._queue.get(timeout=1.0)'),
        ('addons/script.module.bobbi.platform/lib/bobbi_platform/emby_ws_client.py', 'select.select([raw_sock], [], [raw_sock], 1.0)'),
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
        'addons/plugin.video.bobbi/lib/services/playback_control.py': (
            (
                'PlaybackProperties.AUDIO_STATE',
                'PlaybackProperties.PLAYBACK_STATE_OWNER',
                'PlaybackProperties.SUBTITLE_STATE',
                'PlaybackProperties.SUBTITLE_STATE_OWNER',
                'PlaybackProperties.RESOLVER_TOKEN',
            ),
            (
                PlaybackProperties.AUDIO_STATE,
                PlaybackProperties.PLAYBACK_STATE_OWNER,
                PlaybackProperties.SUBTITLE_STATE,
                PlaybackProperties.SUBTITLE_STATE_OWNER,
                PlaybackProperties.RESOLVER_TOKEN,
            ),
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
        'addons/plugin.video.bobbi/lib/playback/handoff_reconciler.py': (
            (
                'PlaybackProperties.SELECTION',
                'PlaybackProperties.TERMINAL',
                'PlaybackProperties.CANCEL',
                'PlaybackProperties.PRESENTATION_STATUS',
                'PlaybackProperties.STARTED',
                'PlaybackProperties.HANDOFF',
                'PlaybackProperties.NEXT_DIALOG_ACTION',
                'PlaybackProperties.PREPARATION_TARGET',
                'PlaybackProperties.TARGET',
            ),
            (
                PlaybackProperties.SELECTION,
                PlaybackProperties.TERMINAL,
                PlaybackProperties.CANCEL,
                PlaybackProperties.PRESENTATION_STATUS,
                PlaybackProperties.STARTED,
                PlaybackProperties.HANDOFF,
                PlaybackProperties.NEXT_DIALOG_ACTION,
                PlaybackProperties.PREPARATION_TARGET,
                PlaybackProperties.TARGET,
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

