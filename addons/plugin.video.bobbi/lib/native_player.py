"""Lean Kodi native player facade delegating domain workflows to `lib.playback`.

Owns the `xbmc.Player` lifecycle (`run`, `play_video`, `monitor`, `set_constants`,
and Kodi callbacks) while delegating scrobblers (`scrobble_sync`), subtitle/audio
automation (`subtitle_automation`), continuation & play-next (`next_episode`), and
session/startup/handoff/terminal reconciliation (`handoff_reconciler`) under `lib/playback/`.
"""
from json import dumps as json_dumps
import re
from threading import Event, Thread
from time import monotonic
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import xbmc
from xbmcplugin import setResolvedUrl

from lib.utils.general.utils import make_listing, set_watched_file
from lib.utils.kodi.settings import subtitle_automation_enabled
from lib.utils.kodi.utils import (
    PLAYLIST,
    action_url_run,
    clear_property,
    close_all_dialog,
    close_busy_dialog,
    get_addon_handle,
    get_property,
    get_setting,
    kodilog,
    notification,
    sleep,
)

AUTOPLAY_CONTEXT_NEXT_EPISODE = 1
ACTIVE_PLAYER_SESSION_PROPERTY = "bobbi_active_player_session"
PLAYNEXT_ACTION_PROPERTY = "bobbi_next_dialog_action"
PLAYBACK_START_TIMEOUT_SECONDS = 90.0
HANDOFF_CONFIRMATION_TIMEOUT_SECONDS = 1.0
HANDOFF_CONFIRMATION_POLL_MS = 50
TERMINAL_RECONCILIATION_SECONDS = 3.0
total_time_errors = ("0.0", "", 0.0, None)
video_fullscreen_check = "Window.IsActive(fullscreenvideo)"
_CAPTURE_PREPARED = object()
_CAPTURE_PLAYBACK = object()


class JacktookPLayer(xbmc.Player):
    _nextep_queue: list = []

    def __init__(self, on_started=None, on_error=None, cancel_event=None, on_progress=None,
                 on_handoff=None, on_presentation_deferred=None, prepared_session=_CAPTURE_PREPARED,
                 playback_client=_CAPTURE_PLAYBACK, history_binding=None):
        xbmc.Player.__init__(self)
        if playback_client is _CAPTURE_PLAYBACK:
            from bobbi_platform.playback_client import capture
            playback_client = capture()
        from bobbi_core.playback_request import unavailable
        self.playback_client = unavailable() if playback_client is None else playback_client
        self._file_history_binding = history_binding
        if prepared_session is _CAPTURE_PREPARED:
            from bobbi_platform.prepared_sessions import capture
            prepared_session = capture()
        self.prepared_session = prepared_session
        self.url, self.playback_percent, self.playing_filename = None, 0.0, ""
        self.media_marked = self.cancel_all_playback = False
        from lib.utils.player.kodi_end_drain import VideoEndMonitor
        self.kodi_monitor = VideoEndMonitor()
        self.next_dialog = get_setting("playnext_dialog_enabled")
        self.playing_next_time = int(get_setting("playnext_time", 50))
        self.PLAYLIST, self.data, self.notification = PLAYLIST, {}, notification
        self.lang_code, self.subtitles_found = "en", False
        self.on_started, self.on_error, self.on_progress = on_started, on_error, on_progress
        self.on_handoff, self.on_presentation_deferred = on_handoff, on_presentation_deferred
        self._provided_cancel_event = cancel_event
        self._handoff_confirmed = self._start_notified = self._resolution_answered = False
        self._is_trakt_scrobble_active = self._is_simkl_scrobble_active = self._playback_was_paused = False
        self._yamtrack_stop_attempted = False
        self._simkl_resume_applied = self._simkl_resume_playback_observed = self._simkl_playback_delete_attempted = False
        self._trakt_resume_applied = self._trakt_resume_playback_observed = self._trakt_playback_delete_attempted = False
        self.playback_session_id, self._was_superseded = "", False
        self._cinema_subtitle_attempts, self._cinema_subtitle_done, self._cinema_subtitle_due = 0, False, 0.0
        self._cinema_subtitle_manual, self._cinema_subtitle_observed = False, None
        self._manual_subtitle_consumed = self._manual_subtitle_pending = self._manual_subtitle_done = False
        self._manual_subtitle_attempts, self._manual_subtitle_due = 0, 0.0
        self._monitor_wake = Event()

    def run(self, data=None):
        data = dict(data or {})
        self._bobbi_start_over = bool(data.pop('_bobbi_start_over', False))
        self._startup_failed_for_reselect = False
        self._preav_control_error = ''
        self.set_constants(data)
        data = self.data
        if data.get('selection_policy') == 'exact' and not data.get('_pan_file'):
            try:
                session = getattr(self, 'prepared_session', None)
                if session is None:
                    data.setdefault('_account', None)
                    raise RuntimeError('PREPARATION_ACCOUNT_SCOPE_UNAVAILABLE')
                session.capture_account(data, allow_capture=not (
                    data.get('_parent_request_id') or data.get('playnext_context') or data.get('autoplay')))
            except (OSError, ValueError, TypeError, RuntimeError):
                kodilog('[CINEMA-PREPARE] ACCOUNT_CAPTURE_UNAVAILABLE', level=xbmc.LOGWARNING)
            from bobbi_core.prepared_retry import attach_context
            self.url = data['url'] = attach_context(self.url, data)
        if self._activate_playback_session() is False or self._cinema_cancel.is_set():
            return
        self._cinema_phase('SESSION_ACTIVATED')
        self.clear_playback_properties()
        if not self._is_trakt_tracking_excluded():
            self.add_external_trakt_scrolling()
        self._cinema_history_pending = data.get('selection_policy') == 'exact'
        if not self._cinema_history_pending:
            self.mark_watched(data)
        close_busy_dialog()
        kodilog(
            f"[PLAYER] run() started: url_type={'plugin' if self.url.startswith('plugin://') else 'direct'}, "
            f"mode={data.get('mode')}, url_start={'[personal file]' if data.get('_pan_file') else self.url[:80]}"
        )
        try:
            from lib.playback.handoff_reconciler import resolve_run_media_url
            resolve_run_media_url(self, data)
            self.list_item = make_listing(data)
            self._cinema_phase('LIST_ITEM_READY')
            if data.get("selection_policy") != "exact":
                self.PLAYLIST.add(self.url, self.list_item)
            self.play_video(self.list_item)
        except Exception as e:
            self.run_error(e)

        if self._was_superseded or self._cinema_cancel.is_set():
            from lib.utils.player.next_source_picker import discard
            discard(self, JacktookPLayer._nextep_queue)
            kodilog("[PLAYER] run() superseded; skipping PlayNext queue drain")
            return
        had_nextep = False if data.get('_queue_drained_by_parent') else self._drain_nextep_queue()
        kodilog(f"[PLAYER] _drain_nextep_queue returned had_nextep={had_nextep}")
        kodilog("[PLAYER] run() completed")

    def _cinema_phase(self, phase):
        """Sparse exact-session timing only; no URLs, credentials or polling log."""
        if getattr(self, 'data', {}).get('selection_policy') == 'exact':
            kodilog('[CINEMA-PHASE] ' + json_dumps(dict(request=self.playback_session_id,
                    phase=phase, monotonic=round(monotonic(), 6))), level=xbmc.LOGINFO)

    def play_video(self, list_item):
        if self._cinema_cancel.is_set():
            return
        close_busy_dialog()
        self._cinema_phase('VOLUME_GATE_BEGIN')
        if not getattr(self, '_transport_recovery_child', False) and not self._check_volume():
            self.cancel_playback()
            return
        self._cinema_phase('VOLUME_GATE_END')
        try:
            self._cinema_phase('PRE_AV_TRACKING_BEGIN')
            if not getattr(self, '_transport_recovery_child', False):
                self._handle_trakt_scrobble(list_item)
                self._handle_simkl_scrobble()
            self._cinema_phase('PRE_AV_TRACKING_END')
            self._cinema_phase('PRE_AV_SUBTITLES_BEGIN')
            if not getattr(self, '_transport_recovery_child', False) and self.data.get('selection_policy') != 'exact':
                self.handle_subtitles(list_item)
            self._cinema_phase('PRE_AV_SUBTITLES_END')
            from lib.playback.handoff_reconciler import prepare_play_item_hints
            original_audio_hint, handoff = prepare_play_item_hints(self, list_item)
            if self.data.get('selection_policy') == 'exact':
                list_item.setProperty('bobitv.request_id', self.playback_session_id)
                list_item.setProperty('no-ext-subs-scan', 'true')
                if not self.url.startswith('plugin://plugin.video.bobbi.torrent/'):
                    from bobbi_core.playback_request import digest
                    owned_state = self.playback_client.owned_state
                    bind_and_claim = self.playback_client.bind_and_claim
                    selected = owned_state(self.playback_session_id)['desired']['selection_identity']
                    identity = handoff['file_identity'] if handoff else selected + '|transport:' + digest(self.url)
                    self._cinema_phase('BIND_AND_CLAIM_BEGIN')
                    self._owner_context = bind_and_claim(
                        self.playback_session_id, identity, self.url, self._cinema_cancel.is_set,
                        'player_play' if self.data.get('direct_playback_handoff') else 'resolved_url',
                        **({'reconcile_eof_claim': True} if getattr(self, '_reconcile_eof_claim', False) else {}),
                        **({'file_evidence': 'USER_CONFIRMED_FILE'} if self.data.get('_pan_file') else {}))
                    self._cinema_phase('BIND_AND_CLAIM_END')
                    if not getattr(self, '_transport_recovery_child', False):
                        self._cinema_phase('FONT_PREFLIGHT_BEGIN')
                        prepared_session = getattr(self, 'prepared_session', None)
                        font_result = (prepared_session.prepare_fonts(self.data, self._owner_context, self._cinema_cancel.is_set)
                            if prepared_session else dict(state='unavailable', reason='FONT_PREFLIGHT_ACCOUNT_UNAVAILABLE'))
                        self._cinema_phase('FONT_PREFLIGHT_END')
                        kodilog('[CINEMA-FONTS] request={} state={} reason={}'.format(
                            self.playback_session_id, font_result.get('state'), font_result.get('reason', '')))
                    list_item.setProperty('bobitv.file_identity', identity)
                    try:
                        from time import time
                        from bobbi_core.original_audio import attach
                        if not getattr(self, '_transport_recovery_child', False):
                            attach(list_item, original_audio_hint, self._owner_context, self.url, time())
                    except Exception:
                        pass
                if not getattr(self, '_transport_recovery_child', False) and not self._cinema_cancel.is_set():
                    self.handle_subtitles(list_item)
            if self._cinema_cancel.is_set():
                return
            if self.data.get("direct_playback_handoff"):
                kodilog("[PLAYER] play_video: calling Player.play for internal PlayNext handoff")
                self._cinema_phase('PLAY_ISSUED')
                if self._cinema_cancel.is_set():
                    return
                self._resolution_answered = True
                self.play(self.url, list_item)
            else:
                self._cinema_phase('RESOLUTION_ISSUED')
                if self._cinema_cancel.is_set():
                    return
                self._resolution_answered = True
                setResolvedUrl(get_addon_handle(), True, list_item)
                kodilog("[PLAYER] play_video: calling setResolvedUrl only", level=xbmc.LOGINFO)
            self.monitor()
            kodilog("[PLAYER] play_video: monitor() returned")
        except Exception as e:
            kodilog(f"Error during play_video: {e}")
            self.run_error(e)

    def monitor(self):
        ensure_dialog_closed = False
        observation_timed_out = False
        kodilog("[PLAYER] monitor() entered")
        try:
            if not self._wait_for_video_start():
                return
            self._media_started = True
            self._cinema_phase('TARGET_VIDEO_OBSERVED')
            kodilog("[PLAYER] monitor: video started playing, entering main loop")

            started = self.handle_playback_start()
            if self.data.get('selection_policy') == 'exact':
                for _ in range(4):
                    if started is False or self._cinema_cancel.is_set():
                        return
                    deadline = getattr(self, '_presentation_deadline', None)
                    if (deadline is None or getattr(self, '_presentation_finished', False)
                            or not self.isPlayingVideo()):
                        break
                    now = monotonic()
                    delay = min(deadline, getattr(self, '_presentation_next_at', now)) - now
                    if delay > 0:
                        sleep(int(delay * 1000) + 1)
                    started = self.handle_playback_start()
                if started is False:
                    return
            if getattr(self, '_transport_recovery_child', False):
                self.update_playback_progress()
                self._handle_trakt_scrobble(self.list_item)
                self._handle_simkl_scrobble()
                self._transport_handoff = None
            self._record_started_history()
            self.start_cinema_preparation()
            self.select_audio_stream()
            self.handle_subtitle_selection()

            if self.skip_intro_enabled and self.data.get("mode") == "tv":
                Thread(target=self.fetch_introdb_segments, daemon=True).start()
            if get_setting("stinger_notifications_enabled") and self.data.get("mode") == "movies":
                Thread(target=self.fetch_stinger_info, daemon=True).start()

            unknown_deadline = None
            while self.isPlayingVideo():
                if self.data.get('selection_policy') == 'exact':
                    monitor_state = self.playback_client.monitor_state
                    observed_at = monotonic()
                    if self._cinema_cancel.is_set():
                        return
                    budget = .3 if unknown_deadline is None else min(.3, unknown_deadline - observed_at)
                    if budget <= 0:
                        observation_timed_out = True
                        self._cinema_phase('OWNER_OBSERVATION_TIMEOUT')
                        return
                    state = monitor_state(getattr(self, '_owner_context', None),
                                          getattr(self, '_native_instance', None), timeout=budget)
                    if unknown_deadline is not None and monotonic() >= unknown_deadline:
                        observation_timed_out = True
                        self._cinema_phase('OWNER_OBSERVATION_TIMEOUT')
                        return
                    if state == 'TERMINAL':
                        break
                    if state == 'UNKNOWN':
                        recovery = getattr(self, '_transport_recovery', None)
                        if recovery and recovery.state == 'STOPPING':
                            unknown_deadline = recovery.deadline
                        elif recovery:
                            recovery.reset_watch()
                        if unknown_deadline is None:
                            unknown_deadline = observed_at + TERMINAL_RECONCILIATION_SECONDS
                        remaining = unknown_deadline - monotonic()
                        if remaining <= 0:
                            observation_timed_out = True
                            self._terminal_reason = 'UNKNOWN'
                            self._cinema_phase('OWNER_OBSERVATION_TIMEOUT')
                            return
                        sleep(min(50, max(1, int(remaining * 1000))))
                        continue
                    unknown_deadline = None
                    superseded = state == 'SUPERSEDED'
                else:
                    superseded = not self._owns_playback_session() or not self._matches_requested_playback()
                if superseded:
                    self._was_superseded = True
                    kodilog("[PLAYER] monitor superseded by a newer playback session")
                    return
                if getattr(self, '_media_started', False) and not getattr(self, '_presentation_finished', False):
                    self.handle_playback_start()
                self.update_playback_progress()
                self.check_cinema_transport_recovery()
                recovery = getattr(self, '_transport_recovery', None)
                if recovery and recovery.state in ('CAPTURING', 'STOPPING', 'STOPPED'):
                    self._wait_monitor_tick()
                    continue
                if self.check_cinema_stall():
                    break
                self._apply_simkl_resume()
                self._apply_trakt_resume()
                self._apply_nuvio_resume()
                self.check_cinema_subtitles()
                self.start_cinema_preparation()
                self.handle_trakt_pause_resume()
                self.check_cinema_continuity()
                try:
                    self.publish_next_summary()
                except Exception:
                    pass
                self.check_autoscrape_threshold()
                if not ensure_dialog_closed:
                    ensure_dialog_closed = True
                    self.playback_close_dialogs()
                self.check_next_dialog()
                self.check_skip_intro()
                self.check_stinger_notification()
                if self._consume_next_dialog_action():
                    self._handle_next_dialog_action()
                self._wait_monitor_tick()

            self._cinema_phase('TERMINAL_RECONCILIATION_BEGIN')
            remaining = (TERMINAL_RECONCILIATION_SECONDS if unknown_deadline is None
                         else min(TERMINAL_RECONCILIATION_SECONDS, unknown_deadline - monotonic()))
            transition_deadline = monotonic() + max(0, remaining)
            recovered = self.queue_cinema_transport_end(max(0, remaining))
            remaining = min(TERMINAL_RECONCILIATION_SECONDS, transition_deadline - monotonic())
            if not recovered and remaining > 0:
                self.wait_cinema_terminal(budget_seconds=remaining)
            self._cinema_phase('TERMINAL_RECONCILIATION_END')
            if not recovered:
                self.queue_cinema_natural_end()
            self._cinema_phase('STOP_BOOKKEEPING_BEGIN')
            self.handle_playback_stop()
            self._cinema_phase('STOP_BOOKKEEPING_END')
            self.offer_terminal_actions()
            kodilog("[PLAYER] monitor: main loop exited, handle_playback_stop completed")
        except Exception as error:
            kodilog('[PLAYER] monitor failed: ' + type(error).__name__, level=xbmc.LOGERROR)
            self.kill_dialog()
        finally:
            picker = getattr(self, '_cinema_picker_search', None)
            if picker and not getattr(self, '_cinema_picker_queued', False):
                picker.cancel()
            recovery = getattr(self, '_transport_recovery', None)
            if recovery:
                recovery.close()
            if getattr(self, '_startup_failure_category', None) == 'prepared_ready':
                aborted = self.kodi_monitor.abortRequested()
                if (aborted or self._cinema_cancel.is_set()
                        or get_property('bobbi_cinema_cancel') == self.playback_session_id):
                    self._startup_failure_category = 'aborted' if aborted else 'cancelled'
                    self._startup_failed_for_reselect = False
                    self.cancel_playback()
            if (hasattr(self, '_cinema_cancel')
                    and getattr(self, '_startup_failure_category', None) != 'prepared_ready'
                    and not (self.data.get('selection_policy') == 'exact'
                        and (getattr(self, '_cinema_natural_queued', False)
                             or getattr(self, '_transport_parent_queued', False)))):
                self._cinema_cancel.set()
            if not observation_timed_out and self._owns_playback_session():
                kodilog("[PLAYER] monitor: owner cleanup for playback session")
                self.clear_playback_properties()
                self._release_playback_session()
                self._cinema_phase('OWNER_RELEASED')
            else:
                kodilog("[PLAYER] monitor: superseded session; skipping global cleanup")
        kodilog("[PLAYER] monitor: exiting")

    def set_constants(self, data):
        self._cinema_natural_queued = False
        data = dict(data)
        data.pop('_file_start_observation', None)
        from lib.utils.player.transport_recovery import checked_handoff
        handoff = data.pop('_transport_handoff', None)
        self._transport_handoff = checked_handoff(handoff, data) if handoff is not None else None
        self._transport_recovery_child = self._transport_handoff is not None
        self._transport_recovery = self._transport_source_context = self._transport_diagnostics = None
        self._transport_parent_queued = False
        if data.get("selection_policy") == "exact" and not self.on_started:
            if data.get('_ui_reserved_request') != data.get('request_id') or not data.get('request_id'):
                data["request_id"] = uuid4().hex
            parts = urlsplit(str(data.get("url", "")))
            if parts.scheme == "plugin" and parts.netloc == "plugin.video.bobbi.torrent":
                query = [(k, v) for k, v in parse_qsl(parts.query) if k not in {"request_id", "selection_policy"}]
                query.extend([("selection_policy", "exact"), ("request_id", data["request_id"])])
                data["url"] = urlunsplit(parts._replace(query=urlencode(query)))
        self._cinema_subtitle_attempts, self._cinema_subtitle_done, self._cinema_subtitle_due = 0, False, 0.0
        self._cinema_subtitle_manual, self._cinema_subtitle_observed = False, None
        self._manual_subtitle_consumed = self._manual_subtitle_pending = self._manual_subtitle_done = False
        self._manual_subtitle_attempts, self._manual_subtitle_due = 0, 0.0
        if data.get("selection_policy") != "exact":
            self.PLAYLIST.clear()
        if not (data.get("playnext_context") or data.get("autoplay")):
            clear_property("bobbi_consecutive_autoplays")
        self.data = data
        if self.data.get('selection_policy') == 'exact':
            self.data['completed'] = False
            self.data.pop('terminal_reason', None)
        self._terminal_reason = 'UNKNOWN'
        self.data['cinema_continuity'] = bool(
            self.data.get('mode') in ('tv', 'anime', 'episode') and get_setting('cinema_continuity_enabled', False))
        self._cinema_cancel = getattr(self, "_provided_cancel_event", None) or Event()
        self._start_notified = self._handoff_confirmed = self._media_started = False
        self._presentation_finished = self._presentation_loading_retired = self._resolution_answered = False
        self._presentation_note = self._cinema_progress_watchdog = self._cinema_next_status = self._next_summary_sent = None
        self._cinema_end = False
        from lib.utils.player.discovery_gate import DiscoveryGate
        self._cinema_discovery = DiscoveryGate()
        self._cinema_warm_started = self._cinema_picker_queued = False
        self._cinema_warm_job = self._cinema_next_data = self._cinema_picker_search = self._cinema_warm_result = None
        self._cinema_prepare_ticket = self._cinema_prepare_inflight = self._cinema_prepare_intent = self._cinema_prepare_diagnostic = None
        self._cinema_prepare_sent = self._direct_prepare_sent = False
        self._cinema_prepare_attempts = self._direct_prepare_attempts = 0
        self._cinema_prepare_due = self._direct_prepare_due = self._cinema_generation_due = 0.0
        if data.get('selection_policy') == 'exact':
            source_hash = data.get('info_hash')
            kodilog('[CINEMA-PREPARE-CONTEXT] ' + json_dumps(dict(
                request=data.get('request_id'), is_torrent=bool(data.get('is_torrent')),
                info_hash=source_hash if isinstance(source_hash, str) and re.fullmatch('[0-9a-fA-F]{40}', source_hash) else None,
                mode=data.get('mode'), ids_present=bool(data.get('ids')),
                title_present=bool(data.get('title')), release_present=bool(data.get('source_title')))), level=xbmc.LOGINFO)
        self.url = self.data["url"]
        self.watched_percentage = self.data.get("progress", 0.0)
        self.total_time = self.current_time = 0
        self._progress_observed_at = self._file_checkpoint = None
        self.playback_started_properly = self.autoscrape_started = False
        self.next_dialog = get_setting("playnext_dialog_enabled")
        self._is_trakt_scrobble_active = self._is_simkl_scrobble_active = self._playback_was_paused = False
        self._yamtrack_stop_attempted = self._was_superseded = False
        self._simkl_resume_applied = self._simkl_resume_playback_observed = self._simkl_playback_delete_attempted = False
        from lib.utils.general.utils import extract_release_group
        self.preferred_group = extract_release_group(self.data.get("title", ""))
        self.skip_intro_enabled = get_setting("skip_intro_enabled")
        self.skip_intro_auto = get_setting("skip_intro_auto")
        self.skip_intro_segments, self.skip_intro_handled = None, set()
        self._skip_segment_count = self._segment_next_poll = 0
        self.stinger_notified, self.stinger_keywords, self.has_stinger = False, [], False

    def check_skip_intro(self):
        try:
            if not self.skip_intro_enabled or not self.skip_intro_segments or self._cinema_cancel.is_set():
                return
            if monotonic() < self._segment_next_poll or len(self.skip_intro_handled) >= self._skip_segment_count:
                return
            self._segment_next_poll = monotonic() + 2
            status = self.playback_client.call(dict(self.skip_intro_segments, operation='segment_status'))
            if not status.get('available'):
                return
            segment = status['segment']
            if segment['segment_id'] in self.skip_intro_handled:
                return
            self.skip_intro_handled.add(segment['segment_id'])
            xbmc.executebuiltin(action_url_run(name='run_skip_intro_dialog', segment_data=json_dumps(segment),
                segment_context=json_dumps(dict(self.skip_intro_segments, expected=status['expected'])),
                skip_label=segment['label']))
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            pass

    def onPlayBackEnded(self):
        self._wake_monitor()
        if getattr(self, 'data', {}).get('selection_policy') != 'exact':
            self._cinema_end = True

    def onPlayBackStopped(self):
        self._wake_monitor()
        if getattr(self, 'data', {}).get('selection_policy') == 'exact':
            return
        self._cinema_end = False
        if hasattr(self, '_cinema_cancel'):
            self._cinema_cancel.set()

    def onPlayBackError(self):
        if getattr(self, 'data', {}).get('selection_policy') != 'exact' and not getattr(self, '_start_notified', False):
            self._startup_failed_for_reselect = True
        self.onPlayBackStopped()

    def onAVChange(self):
        if getattr(self, 'playback_session_id', ''):
            self.notify_cinema_subtitles_changed(self.playback_session_id)

    def _wake_monitor(self):
        wake = getattr(self, '_monitor_wake', None)
        if wake is not None:
            wake.set()

    def _wait_monitor_tick(self):
        wake = getattr(self, '_monitor_wake', None)
        if wake is None:
            sleep(1000)
            return
        deadline = monotonic() + 1.0
        while not wake.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(1)
            if wake.wait(min(0.1, remaining)):
                break
        wake.clear()
        sleep(1)

    def kill_dialog(self):
        if self.data.get("selection_policy") == "exact":
            if self._owns_playback_session() and self.on_error:
                self.on_error()
            return
        close_all_dialog()

    def playback_close_dialogs(self):
        if self.data.get("selection_policy") == "exact":
            self.handle_playback_start()
            return
        close_all_dialog()

    def handle_playback_failure(self):
        if self.data.get("selection_policy") == "exact":
            self.cancel_playback()
            return
        self.kill_dialog()
        if self.on_error:
            self.on_error()
        self.stop()

    def clear_playback_properties(self):
        clear_property("script.trakt.ids")

    def mark_watched(self, data):
        if not data.get('_pan_file') and self._is_trakt_tracking_excluded():
            return
        from lib.services.playback_history import submit_native
        submit_native(data, deferred=True, reason='STARTED' if data.get('_pan_file') else None, save=set_watched_file,
                      profile_binding=getattr(self, '_file_history_binding', None))

    # --- Delegated domain methods: scrobble_sync ---
    def _handle_trakt_scrobble(self, list_item):
        from lib.playback import scrobble_sync
        return scrobble_sync.handle_trakt_scrobble(self, list_item, env=globals())

    def _is_trakt_scrobble_enabled(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_trakt_scrobble_enabled(self, env=globals())

    def _handle_simkl_scrobble(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.handle_simkl_scrobble(self, env=globals())

    def _is_simkl_scrobble_enabled(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_simkl_scrobble_enabled(self, env=globals())

    def _queue_simkl_scrobble(self, action):
        from lib.playback import scrobble_sync
        return scrobble_sync.queue_simkl_scrobble(self, action, env=globals())

    @staticmethod
    def _send_simkl_scrobble(action, data):
        from lib.playback import scrobble_sync
        return scrobble_sync.send_simkl_scrobble(action, data, env=globals())

    def handle_trakt_pause_resume(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.handle_trakt_pause_resume(self, env=globals())

    def _queue_nuvio_progress_sync(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.queue_nuvio_progress_sync(self, env=globals())

    @staticmethod
    def _send_nuvio_progress(data):
        from lib.playback import scrobble_sync
        return scrobble_sync.send_nuvio_progress(data, env=globals())

    def _apply_nuvio_resume(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.apply_nuvio_resume(self, env=globals())

    def _apply_simkl_resume(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.apply_simkl_resume(self, env=globals())

    def _delete_completed_simkl_playback(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.delete_completed_simkl_playback(self, env=globals())

    @staticmethod
    def _delete_simkl_playback(session_id):
        from lib.playback import scrobble_sync
        return scrobble_sync.delete_simkl_playback(session_id, env=globals())

    def _apply_trakt_resume(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.apply_trakt_resume(self, env=globals())

    def _delete_completed_trakt_playback(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.delete_completed_trakt_playback(self, env=globals())

    @staticmethod
    def _delete_trakt_playback(playback_id):
        from lib.playback import scrobble_sync
        return scrobble_sync.delete_trakt_playback(playback_id, env=globals())

    def _sync_yamtrack_watched(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.sync_yamtrack_watched(self, env=globals())

    def add_external_trakt_scrolling(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.add_external_trakt_scrolling(self, env=globals())

    def fetch_introdb_segments(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.fetch_introdb_segments(self, env=globals())

    def fetch_stinger_info(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.fetch_stinger_info(self, env=globals())

    def check_stinger_notification(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.check_stinger_notification(self, env=globals())

    def _is_live_tv(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_live_tv(self)

    def _is_trakt_tracking_excluded(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_trakt_tracking_excluded(self)

    def _has_trakt_tracking_identity(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.has_trakt_tracking_identity(self)

    def _is_simkl_tracking_excluded(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_simkl_tracking_excluded(self)

    def _has_simkl_tracking_identity(self):
        from lib.playback import scrobble_sync
        return scrobble_sync.has_simkl_tracking_identity(self)

    @staticmethod
    def _is_positive_integer(value):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_positive_integer(value)

    @staticmethod
    def _is_non_negative_integer(value):
        from lib.playback import scrobble_sync
        return scrobble_sync.is_non_negative_integer(value)

    def _log_trakt_playback_failure(self, action, error):
        from lib.playback import scrobble_sync
        return scrobble_sync.log_trakt_playback_failure(self, action, error, env=globals())

    # --- Delegated domain methods: subtitle_automation ---
    def handle_subtitles(self, list_item):
        from lib.playback import subtitle_automation
        return subtitle_automation.handle_subtitles(self, list_item, env=globals())

    def handle_subtitle_selection(self):
        from lib.playback import subtitle_automation
        return subtitle_automation.handle_subtitle_selection(self, env=globals())

    def check_manual_subtitle(self):
        from lib.playback import subtitle_automation
        return subtitle_automation.check_manual_subtitle(self, env=globals())

    def check_cinema_subtitles(self):
        if getattr(self, '_transport_recovery_child', False):
            return
        exact = self.data.get('selection_policy') == 'exact'
        if exact and getattr(self, '_manual_subtitle_pending', False):
            self.check_manual_subtitle()
        if exact and not subtitle_automation_enabled():
            return
        from lib.playback import subtitle_automation
        return subtitle_automation.check_cinema_subtitles(self, env=globals(), _manual_checked=True)

    def notify_cinema_subtitles_changed(self, request_id, manual=False):
        from lib.playback import subtitle_automation
        return subtitle_automation.notify_cinema_subtitles_changed(self, request_id, manual=manual)

    def select_audio_stream(self):
        from lib.playback import subtitle_automation
        return subtitle_automation.select_audio_stream(self, env=globals())

    def get_player_streams(self):
        from lib.playback import subtitle_automation
        return subtitle_automation.get_player_streams(self, env=globals())

    # --- Delegated domain methods: next_episode ---
    def _drain_nextep_queue(self) -> bool:
        from lib.playback import next_episode
        return next_episode.drain_nextep_queue(self, env=globals())

    def check_autoscrape_threshold(self):
        if self.data.get('cinema_continuity') or not get_setting("autoscrape_next_episode", False):
            return
        from lib.playback import next_episode
        return next_episode.check_autoscrape_threshold(self, env=globals())

    def check_next_dialog(self):
        from lib.playback import next_episode
        return next_episode.check_next_dialog(self, env=globals())

    def _open_next_dialog(self):
        from lib.playback import next_episode
        return next_episode.open_next_dialog(self, env=globals())

    def _is_valid_next_tv_data(self, next_tv_data) -> bool:
        from lib.playback import next_episode
        return next_episode.is_valid_next_tv_data(self, next_tv_data)

    def _authoritative_next_tv_data(self):
        from lib.playback import next_episode
        return next_episode.authoritative_next_tv_data(self, env=globals())

    def _check_still_watching_threshold(self) -> bool:
        from lib.playback import next_episode
        return next_episode.check_still_watching_threshold(self, env=globals())

    def _queue_elementum_pack_next(self, next_tv_data: dict) -> bool:
        from lib.playback import next_episode
        return next_episode.queue_elementum_pack_next(self, next_tv_data, env=globals())

    def _queue_from_autoscrape_cache(self, next_tv_data: dict, ids: dict) -> bool:
        from lib.playback import next_episode
        return next_episode.queue_from_autoscrape_cache(self, next_tv_data, ids, env=globals())

    def _handle_next_dialog_action(self):
        from lib.playback import next_episode
        return next_episode.handle_next_dialog_action(self, env=globals())

    def _background_search_and_queue(self, item_data: dict, next_tv_data: dict) -> None:
        from lib.playback import next_episode
        return next_episode.background_search_and_queue(self, item_data, next_tv_data, env=globals())

    def _validate_next_episode_inputs(self):
        from lib.playback import next_episode
        return next_episode.validate_next_episode_inputs(self)

    def _fetch_season_episodes(self, tmdb_id: str, season: int) -> Optional[list]:
        from lib.playback import next_episode
        return next_episode.fetch_season_episodes(tmdb_id, season, env=globals())

    def _advance_across_season_boundary(self, tmdb_id: str, season: int, episode: int, episodes: list, tv_details) -> Optional[tuple]:
        from lib.playback import next_episode
        return next_episode.advance_across_season_boundary(self, tmdb_id, season, episode, episodes, tv_details)

    def _find_next_episode_by_number(self, episodes: list, target_episode: int):
        from lib.playback import next_episode
        return next_episode.find_next_episode_by_number(episodes, target_episode, env=globals())

    def _get_next_episode_data(self):
        from lib.playback import next_episode
        return next_episode.get_next_episode_data(self, env=globals())

    def build_playlist(self):
        from lib.playback import next_episode
        return next_episode.build_playlist(self, env=globals())

    def check_cinema_continuity(self):
        from lib.playback import next_episode
        return next_episode.check_cinema_continuity(self, env=globals())

    def publish_next_summary(self):
        from lib.playback import next_episode
        return next_episode.publish_next_summary(self)

    def notify_cinema_resources_changed(self, request_id, generation):
        from lib.playback import next_episode
        return next_episode.notify_cinema_resources_changed(self, request_id, generation)

    def _cinema_fresh_next(self):
        from lib.playback import next_episode
        return next_episode.cinema_fresh_next(self, env=globals())

    def queue_cinema_natural_end(self):
        from lib.playback import next_episode
        return next_episode.queue_cinema_natural_end(self, env=globals())

    def queue_cinema_transport_end(self, budget_seconds):
        from lib.playback import next_episode
        return next_episode.queue_cinema_transport_end(self, budget_seconds, env=globals())

    # --- Delegated domain methods: handoff_reconciler ---
    def _activate_playback_session(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.activate_playback_session(self, env=globals())

    def _owns_playback_session(self) -> bool:
        from lib.playback import handoff_reconciler
        return handoff_reconciler.owns_playback_session(self, env=globals())

    def _consume_next_dialog_action(self) -> bool:
        from lib.playback import handoff_reconciler
        return handoff_reconciler.consume_next_dialog_action(self, env=globals())

    def _release_playback_session(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.release_playback_session(self, env=globals())

    def _check_volume(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.check_volume(self, env=globals())

    def _startup_timeout_seconds(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.startup_timeout_seconds(self, env=globals())

    def _wait_for_video_start(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.wait_for_video_start(self, env=globals())

    def _read_startup_failure(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.read_startup_failure(self)

    def _matches_requested_playback(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.matches_requested_playback(self)

    def handle_playback_start(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.handle_playback_start(self, env=globals())

    def _record_cinema_handoff(self, phase):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.record_cinema_handoff(self, phase, env=globals())

    def _confirm_cinema_fullscreen(self, session, cancel_event):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.confirm_cinema_fullscreen(self, session, cancel_event, env=globals())

    def update_playback_progress(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.update_playback_progress(self, env=globals())

    def handle_playback_stop(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.handle_playback_stop(self, env=globals())

    def offer_terminal_actions(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.offer_terminal_actions(self, env=globals())

    def _record_started_history(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.record_started_history(self)

    def start_cinema_preparation(self, pre_start=False):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.start_cinema_preparation(self, pre_start=pre_start, env=globals())

    def _preparation_diagnostic(self, code):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.preparation_diagnostic(self, code, env=globals())

    def _transport_note(self, event, state=None, error=None, elapsed_ms=None):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.transport_note(self, event, state=state, error=error, elapsed_ms=elapsed_ms, env=globals())

    def check_cinema_transport_recovery(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.check_cinema_transport_recovery(self, env=globals())

    def check_cinema_stall(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.check_cinema_stall(self, env=globals())

    def wait_cinema_terminal(self, budget_seconds=0.5):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.wait_cinema_terminal(self, budget_seconds=budget_seconds, env=globals())

    def ask_user_retry(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.ask_user_retry(self, env=globals())

    def cancel_playback(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.cancel_playback(self, env=globals())

    def _cleanup_playback_session(self):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.cleanup_playback_session(self, env=globals())

    def run_error(self, e: Exception):
        from lib.playback import handoff_reconciler
        return handoff_reconciler.run_error(self, e, env=globals())
