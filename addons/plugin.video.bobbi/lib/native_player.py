from datetime import date
from copy import deepcopy
from json import dumps as json_dumps
from json import loads
from threading import Event, Thread
from time import monotonic
from typing import Optional
from uuid import uuid4
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import hashlib
import re

import xbmc
from xbmc import getCondVisibility as get_visibility
from xbmcgui import Dialog, ListItem
from xbmcplugin import setResolvedUrl

from lib.api.nuvio import NuvioClient, is_nuvio_progress_sync_enabled
from lib.api.simkl import SimklClient, is_simkl_scrobbling_enabled
from lib.api.trakt.trakt import TraktAPI, TraktLists, TraktScrobble
from lib.api.trakt.trakt_utils import is_trakt_auth
from lib.clients.subtitle.utils import get_language_code
from lib.clients.tmdb.utils.utils import get_movie_keywords, tmdb_get
from lib.db.cached import cache
from lib.utils.general.utils import (
    make_listing,
    set_watched_file,
)
from lib.utils.kodi.settings import subtitle_automation_enabled
from lib.utils.kodi.utils import (
    get_addon_handle,
    PLAYLIST,
    action_url_run,
    build_url,
    clear_property,
    close_all_dialog,
    close_busy_dialog,
    execute_builtin,
    get_property,
    get_setting,
    kodilog,
    notification,
    set_property,
    sleep,
    translation,
)
from lib.utils.player.utils import (
    autoscrape_next_episode,
    build_elementum_pack_next_playback,
    get_autoscrape_cache_key,
    get_autoscrape_results_cache_key,
)

AUTOPLAY_CONTEXT_NEXT_EPISODE = 1
ACTIVE_PLAYER_SESSION_PROPERTY = "bobbi_active_player_session"
PLAYNEXT_ACTION_PROPERTY = "bobbi_next_dialog_action"
PLAYBACK_START_TIMEOUT_SECONDS = 90.0
# Provisional local window-observation budget, separate from AV startup and
# resolver-owned dialog close. Device timing must validate this before release.
HANDOFF_CONFIRMATION_TIMEOUT_SECONDS = 1.0
HANDOFF_CONFIRMATION_POLL_MS = 50
# A stopped decoder can precede the independently relayed Kodi OnStop event.
# Retain this request while reconciling it, never infer EOF or revive it later.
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
        self.url = None
        self.playback_percent = 0.0
        self.playing_filename = ""
        self.media_marked = False
        self.cancel_all_playback = False
        from lib.utils.player.kodi_end_drain import VideoEndMonitor
        self.kodi_monitor = VideoEndMonitor()
        self.next_dialog = get_setting("playnext_dialog_enabled")
        self.playing_next_time = int(get_setting("playnext_time", 50))
        self.PLAYLIST = PLAYLIST
        self.data = {}
        self.notification = notification
        self.lang_code = "en"
        self.subtitles_found = False
        self.on_started = on_started
        self.on_error = on_error
        self.on_progress = on_progress
        self.on_handoff = on_handoff
        self.on_presentation_deferred = on_presentation_deferred
        self._handoff_confirmed = False
        self._provided_cancel_event = cancel_event
        self._start_notified = False
        self._resolution_answered = False
        self._is_trakt_scrobble_active = False
        self._is_simkl_scrobble_active = False
        self._playback_was_paused = False
        self._yamtrack_stop_attempted = False
        self._simkl_resume_applied = False
        self._simkl_resume_playback_observed = False
        self._simkl_playback_delete_attempted = False
        self._trakt_resume_applied = False
        self._trakt_resume_playback_observed = False
        self._trakt_playback_delete_attempted = False
        self.playback_session_id = ""
        self._was_superseded = False
        self._cinema_subtitle_attempts = 0
        self._cinema_subtitle_done = False
        self._cinema_subtitle_due = 0.0
        self._cinema_subtitle_manual = False
        self._cinema_subtitle_observed = None
        self._manual_subtitle_consumed = False
        self._manual_subtitle_pending = False
        self._manual_subtitle_done = False
        self._manual_subtitle_attempts = 0
        self._manual_subtitle_due = 0.0
        self._monitor_wake = Event()

    def _activate_playback_session(self):
        cancel = getattr(self, '_cinema_cancel', None)
        if cancel is not None and cancel.is_set():
            return False
        request_id = self.data.get("request_id", "")
        self.playback_session_id = (request_id if self.data.get("selection_policy") == "exact"
                                   and isinstance(request_id, str)
                                   and re.fullmatch(r"[0-9a-f]{32}", request_id) else uuid4().hex)
        self.data["playback_session_id"] = self.playback_session_id
        exact = self.data.get("selection_policy") == "exact"
        if exact:
            call = self.playback_client.call
            from bobbi_core.playback_request import context, data_identity, SelectionChanged
            read_snapshot = self.playback_client.read_snapshot
            try:
                snapshot = read_snapshot()
                if cancel is not None and cancel.is_set():
                    return False
                if self.data.get('_parent_request_id'):
                    parent = context(snapshot, self.data['_parent_request_id'], self.data.get('_selection_context'))
                    if cancel is not None and cancel.is_set():
                        return False
                    snapshot = call(dict(parent, operation='reserve_child',
                        token=self.data.get('_continuation_token'), child_request_id=self.playback_session_id,
                        selection_identity=data_identity(self.data),
                        **({'account_scope': self.data.get('_account')} if self.data.get('_next_recheck') else {})))
                    self._owner_context = context(snapshot, self.playback_session_id)
                else:
                    self._owner_context = context(snapshot, self.playback_session_id, self.data.get('_selection_context'))
            except SelectionChanged as error:
                kodilog('[CINEMA-NEXT] SESSION_RESERVATION_REJECTED ' + type(error).__name__, level=xbmc.LOGWARNING)
                self._was_superseded = True
                return False
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                if cancel is not None and cancel.is_set():
                    return False
                # Only snapshot reads may retry. A lost reserve_child reply is
                # unknown, never permission to issue a second reservation/open.
                kodilog('[CINEMA-NEXT] SESSION_CONTROL_UNAVAILABLE ' + type(error).__name__, level=xbmc.LOGWARNING)
                self._preav_control_error = '播放控制暂时不可用，请返回选源重试。'
                notification(self._preav_control_error, time=5000)
                return False
        if cancel is not None and cancel.is_set():
            return False
        if exact:
            # Compatibility labels only. The service above, not these strings,
            # has already accepted this exact request or one-use continuation.
            set_property(ACTIVE_PLAYER_SESSION_PROPERTY, self.playback_session_id)
            set_property("bobbi_cinema_selection", self.playback_session_id)
            return True
        else:
            set_property(ACTIVE_PLAYER_SESSION_PROPERTY, self.playback_session_id)
        clear_property(PLAYNEXT_ACTION_PROPERTY)
        clear_property('bobbi_cinema_terminal')
        kodilog(f"[PLAYER] Activated playback session {self.playback_session_id[:8]}")
        return True

    def _owns_playback_session(self) -> bool:
        if getattr(self, 'data', {}).get('selection_policy') == 'exact':
            owned_state = self.playback_client.owned_state
            try:
                snapshot = owned_state(self.playback_session_id)
                original = getattr(self, '_owner_context', None)
                if original and any(snapshot.get(key) != original.get(key) for key in ('boot_id', 'epoch')):
                    return False
                observed = snapshot.get('observed') or {}
                pinned = getattr(self, '_native_instance', None)
                if pinned and observed and observed.get('native_instance') != pinned:
                    return False
                return True
            except OSError as error:
                kodilog('[CINEMA-OWNER] SNAPSHOT_UNAVAILABLE ' + type(error).__name__, level=xbmc.LOGWARNING)
                return False
            except (ValueError, RuntimeError):
                return False
        return bool(self.playback_session_id) and (
            get_property(ACTIVE_PLAYER_SESSION_PROPERTY) == self.playback_session_id
        )

    def _consume_next_dialog_action(self) -> bool:
        raw_action = get_property(PLAYNEXT_ACTION_PROPERTY)
        if not raw_action:
            return False
        try:
            payload = loads(raw_action)
        except (TypeError, ValueError):
            kodilog(f"[PLAYNEXT] Ignoring unscoped action payload: {raw_action!r}")
            return False
        if not isinstance(payload, dict):
            return False
        if payload.get("action") != "next_episode":
            return False
        if payload.get("session_id") != self.playback_session_id:
            return False
        clear_property(PLAYNEXT_ACTION_PROPERTY)
        return True

    def _release_playback_session(self):
        if not self._owns_playback_session():
            return
        clear_property(PLAYNEXT_ACTION_PROPERTY)
        clear_property(ACTIVE_PLAYER_SESSION_PROPERTY)

    def run(self, data=None):
        if data is None:
            data = {}
        data = dict(data)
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
                # Cloud side work may be unavailable; independent BT/public
                # HTTP playback still owns its ordinary native session.
                kodilog('[CINEMA-PREPARE] ACCOUNT_CAPTURE_UNAVAILABLE', level=xbmc.LOGWARNING)
            from bobbi_core.prepared_retry import attach_context
            self.url = data['url'] = attach_context(self.url, data)
        if self._activate_playback_session() is False:
            return
        if self._cinema_cancel.is_set():
            return
        self._cinema_phase('SESSION_ACTIVATED')
        # Subtitle presentation belongs to the resident AV receipt observer.
        # PRE_AV failure/cancellation must not create an owner with no observer.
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
            if self.url.startswith('plugin://plugin.video.jacktorr/'):
                raise RuntimeError('BT 播放地址已失效，请返回重新选源。')
            if data.get('_catalog_next'):
                from lib.utils.player.direct_continuity import resolve_direct
                self.url = data['url'] = resolve_direct(data, lambda: self._cinema_cancel.is_set()
                    or not self._owns_playback_session())
            if data.get('direct_cloud_required') or data.get('direct_cloud_key'):
                # Existing history may explicitly select a particular personal
                # file. Verify it under the original account; never substitute it.
                from lib.services.standard_playback import resolve_selected_cloud
                resolve_selected_cloud(data, lambda: self._cinema_cancel.is_set() or not self._owns_playback_session(),
                                       getattr(self, 'prepared_session', None))
                self.url = data['url']
                self._cinema_phase('DIRECT_CLOUD_VERIFIED')
            if data.get('prepared_resource_id'):
                self._cinema_phase('PREPARED_VERIFY_BEGIN')
                from lib.clients.bobbi_library import load_prepared_index
                from bobbi_core.prepared_transport import playback_path
                session = getattr(self, 'prepared_session', None)
                snapshot = load_prepared_index(session=session)
                entries = [entry for title in snapshot['titles'] for entry in title['sources']
                           if entry['key'] == data['prepared_resource_id']]
                entry = session.resolve_entry(data, snapshot, entries[0], self._cinema_cancel.is_set) if session and len(entries) == 1 else None
                if not entry:
                    raise RuntimeError('无法确认网盘文件是否正确，请重新选源')
                self.url = data['url'] = playback_path(snapshot['mount_root'], entry)
                data['source_title'] = entry['title']
                data['video_context'] = entry.get('video_context')
                if entry.get('_playback_url'):
                    data['subtitles_path'] = []  # Prepared subtitle RPC supplies the local copy.
                self._cinema_phase('PREPARED_VERIFY_END')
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

    def _drain_nextep_queue(self) -> bool:
        """Process queued next episodes after current video has stopped"""
        if not JacktookPLayer._nextep_queue:
            return False

        while JacktookPLayer._nextep_queue:
            if self._cinema_cancel.is_set() or self.kodi_monitor.abortRequested():
                from lib.utils.player.next_source_picker import discard
                discard(self, JacktookPLayer._nextep_queue)
                return False
            entry = JacktookPLayer._nextep_queue.pop(0)
            data = entry.get("data", {})
            results = entry.get("results")
            if 'next_picker' in entry:
                # UI-only EOF reservation. No candidate is an autoplay payload,
                # and cancelling this picker must not close a newer user's UI.
                from lib.search import show_next_sources
                from lib.utils.player.next_source_picker import release
                job = entry['next_picker']
                try:
                    show_next_sources(data, next_picker=job, playback_client=self.playback_client)
                finally:
                    if job:
                        job.cancel()
                    release(data, playback_client=self.playback_client)
                return True
            kodilog(
                f"[PLAYNEXT] _drain_nextep_queue: "
                f"title={data.get('title', '')}, "
                f"has_results={results is not None}, "
                f"queue_remaining={len(JacktookPLayer._nextep_queue)}"
            )

            if 'kodi_end_wait' in entry:
                wait_end, reserved_at = entry['kodi_end_wait']
                outcome = wait_end(reserved_at, self._cinema_cancel.is_set)
                self._cinema_phase('KODI_EOF_DRAIN_' + outcome.upper())
                if (outcome == 'cancelled' or self._cinema_cancel.is_set()
                        or self.kodi_monitor.abortRequested() or self.isPlaying()):
                    # Release only this still-unopened reservation. A new user selection may
                    # already own the service; its boot, epoch and request ID will not match.
                    try:
                        self.playback_client.call(dict(data['_selection_context'], operation='cancel'))
                    except (KeyError, ValueError, OSError, RuntimeError):
                        pass
                    return True
                # Hosts missing the optional application announcement retain their one
                # authorized open after the bounded timeout, provided no player took over.
            if results is None:
                # This is an internal handoff after the previous plugin action
                # has already finished resolving. setResolvedUrl() no longer has
                # a pending Kodi request to answer, so mark the new playback for
                # an explicit Player.play() call.
                handoff_data = dict(data)
                handoff_data["direct_playback_handoff"] = True
                handoff_data['_queue_drained_by_parent'] = True
                self._cinema_phase('NEXT_CONSTRUCT_BEGIN')
                player = JacktookPLayer(prepared_session=getattr(self, 'prepared_session', None),
                    playback_client=self.playback_client)
                player._reconcile_eof_claim = True
                self._cinema_phase('NEXT_CONSTRUCT_END')
                player.run(data=handoff_data)
                stopped = (player._was_superseded or player._cinema_cancel.is_set()
                           or player.kodi_monitor.abortRequested())
                del player
                if stopped:
                    return True  # Child cancellation is not the parent's Event.
            else:
                # Manual: show source select (safe context — no video playing)
                from lib.search import show_next_sources

                resolved = show_next_sources(data, playback_client=self.playback_client)
                kodilog(f"[PLAYNEXT] source_select returned resolved={resolved}")
                if not resolved:
                    kodilog("[PLAYNEXT] source_select cancelled; cleanup only")
                    close_busy_dialog()
                    close_all_dialog()
                    clear_property("bobbi_next_dialog_action")
                    try:
                        self.PLAYLIST.clear()
                    except Exception as e:
                        kodilog(f"[PLAYNEXT] failed clearing playlist after cancel: {e}")
                    return True

        return True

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
            original_audio_hint = None
            if self.data.get('selection_policy') == 'exact' and not getattr(self, '_transport_recovery_child', False):
                try:
                    from time import time
                    from lib.clients.tmdb.original_audio import cached_hint
                    from bobbi_core.original_audio import handoff_url
                    original_audio_hint = cached_hint(self.data, self.playback_session_id)
                    self.url = handoff_url(self.url, original_audio_hint, self.playback_session_id, time())
                except Exception:
                    original_audio_hint = None  # Optional preference, no video admission rights.
                if isinstance(self.url, str) and self.url.startswith('plugin://plugin.video.bobbi.torrent/'):
                    raw_manual_sub = self.data.pop('_manual_subtitle_intent', None)
                    try:
                        from time import time
                        from bobbi_core.manual_subtitle import handoff_url as manual_subtitle_handoff_url
                        prepared = getattr(self, 'prepared_session', None)
                        acct_check = prepared.account_current if prepared is not None else None
                        allowed_sub = (
                            raw_manual_sub
                            if (
                                raw_manual_sub
                                and not getattr(self, '_manual_subtitle_consumed', False)
                                and not self._cinema_cancel.is_set()
                                and self._owns_playback_session()
                            )
                            else None
                        )
                        updated_url = manual_subtitle_handoff_url(
                            self.url, allowed_sub, self.playback_session_id, time(),
                            account_current=acct_check,
                        )
                        if allowed_sub is not None and 'manual_subtitle=' in updated_url:
                            self._manual_subtitle_consumed = True
                            self._manual_subtitle_pending = True
                            self._cinema_subtitle_manual = True
                        self.url = updated_url
                    except Exception:
                        pass  # Optional explicit subtitle handoff must never fail video open.
            # A resolved item always needs an explicit path. Previously adding
            # it to the global playlist incidentally supplied plugin/native
            # paths; exact requests intentionally do not mutate that playlist.
            list_item.setPath(self.url)
            from lib.cinema.frontend_contract import progress
            # One-shot position for this work; never persist it or carry it to
            # the next episode's playback payload.
            resume_percent = progress({'progress': self.data.pop('_bobbi_resume_percent', None)})
            handoff = getattr(self, '_transport_handoff', None)
            if handoff:
                list_item.setProperty('StartPercent', '0')
                list_item.getVideoInfoTag().setResumePoint(0, 0)
                list_item.setProperty('bobitv.handoff_token', handoff['capsule'])
            elif getattr(self, '_bobbi_start_over', False):
                list_item.setProperty('StartOffset', '0')
                list_item.setProperty('StartPercent', '0')
                list_item.getVideoInfoTag().setResumePoint(0, 0)
            elif self.data.get('_pan_file') and self.data.get('_file_resume_position', 0) > 0:
                list_item.setProperty('StartOffset', str(self.data.pop('_file_resume_position')))
            elif 0 < resume_percent < 100:
                list_item.setProperty('StartPercent', str(resume_percent))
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
                    # Only the already cached, exact ASS font working set is
                    # installed here. Extraction/download stays on the idle lane.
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
                        pass  # Never fail an accepted video open for an audio hint.
                if not getattr(self, '_transport_recovery_child', False) and not self._cinema_cancel.is_set():
                    self.handle_subtitles(list_item)
            # Back is a local terminal intent even if its IPC cancellation
            # could not be delivered. Neither BT plugin dispatch nor direct
            # play may cross this final boundary after optional pre-AV IO.
            if self._cinema_cancel.is_set():
                return
            if self.data.get("direct_playback_handoff"):
                # The original plugin resolution has already completed. Start
                # the queued external-plugin URL explicitly instead of trying
                # to resolve a stale addon handle.
                kodilog("[PLAYER] play_video: calling Player.play for internal PlayNext handoff")
                self._cinema_phase('PLAY_ISSUED')
                if self._cinema_cancel.is_set():
                    return
                self._resolution_answered = True
                self.play(self.url, list_item)
            else:
                # Normal plugin entry point: answer Kodi's pending resolution.
                # Calling Player.play() here as well would open the stream twice.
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

    def _check_volume(self):
        try:
            if not get_setting("volume_check_enabled") or get_visibility("Player.Muted"):
                return True

            threshold = int(get_setting("volume_check_threshold", 50))

            request = {
                "jsonrpc": "2.0",
                "method": "Application.GetProperties",
                "params": {"properties": ["volume"]},
                "id": 1,
            }
            json_query = xbmc.executeJSONRPC(json_dumps(request))
            response = loads(json_query)

            volume = response.get("result", {}).get("volume", 0)
            if volume > threshold:
                execute_builtin(f"SetVolume({threshold})")
                notification(
                    translation(90221) % threshold,
                    heading=translation(90220),
                    time=3000,
                )

            return True
        except Exception as e:
            kodilog(f"Error checking volume: {e}")
            return True

    def _handle_trakt_scrobble(self, list_item):
        if self._is_trakt_tracking_excluded():
            return
        if is_trakt_auth() and get_setting("trakt_scrobbling_enabled") and self.data.get("ids"):
            last_position = 0
            if not getattr(self, '_transport_recovery_child', False):
                try:
                    last_position = TraktAPI().scrobble.trakt_get_last_tracked_position(self.data)
                except Exception as e:
                    self._log_trakt_playback_failure("resume lookup", e)
            if last_position > 0 and not getattr(self, '_bobbi_start_over', False):
                list_item.setProperty("StartPercent", str(last_position))
                self.playback_started_properly = True
            try:
                TraktAPI().scrobble.trakt_start_scrobble(self.data)
                self._is_trakt_scrobble_active = True
            except Exception as e:
                self._log_trakt_playback_failure("start scrobble", e)

    def _is_trakt_scrobble_enabled(self):
        return (
            not self._is_trakt_tracking_excluded()
            and self._is_trakt_scrobble_active
            and is_trakt_auth()
            and get_setting("trakt_scrobbling_enabled")
        )

    def _handle_simkl_scrobble(self):
        try:
            if self._is_simkl_tracking_excluded() or not is_simkl_scrobbling_enabled():
                return
            self._is_simkl_scrobble_active = self._queue_simkl_scrobble("start")
        except Exception as error:
            self._is_simkl_scrobble_active = False
            kodilog(f"[SIMKL] start setup failed; continuing playback ({type(error).__name__})")

    def _is_simkl_scrobble_enabled(self):
        try:
            return (
                getattr(self, "_is_simkl_scrobble_active", False)
                and not self._is_simkl_tracking_excluded()
                and is_simkl_scrobbling_enabled()
            )
        except Exception as error:
            kodilog(f"[SIMKL] state check failed; continuing playback ({type(error).__name__})")
            return False

    def _queue_simkl_scrobble(self, action):
        try:
            data = {
                "mode": self.data.get("mode"),
                "ids": dict(self.data.get("ids") or {}),
                "tv_data": dict(self.data.get("tv_data") or {}),
                "progress": self.data.get("progress", 0),
            }
            thread = Thread(target=self._send_simkl_scrobble, args=(action, data))
            thread.daemon = True
            thread.start()
            return True
        except Exception as error:
            kodilog(f"[SIMKL] {action} queue failed; continuing playback ({type(error).__name__})")
            return False

    @staticmethod
    def _send_simkl_scrobble(action, data):
        try:
            SimklClient().scrobble(action, data)
        except Exception as error:
            kodilog(f"[SIMKL] {action} failed; continuing playback ({type(error).__name__})")

    def handle_trakt_pause_resume(self):
        is_paused = bool(get_visibility("Player.Paused"))
        if is_paused and not self._playback_was_paused:
            if self._is_trakt_scrobble_enabled():
                try:
                    TraktAPI().scrobble.trakt_pause_scrobble(self.data)
                except Exception as e:
                    self._log_trakt_playback_failure("pause scrobble", e)
            if self._is_simkl_scrobble_enabled():
                self._queue_simkl_scrobble("pause")
        elif self._playback_was_paused and not is_paused:
            if self._is_trakt_scrobble_enabled():
                try:
                    TraktAPI().scrobble.trakt_start_scrobble(self.data)
                except Exception as e:
                    self._log_trakt_playback_failure("resume scrobble", e)
            if self._is_simkl_scrobble_enabled():
                self._queue_simkl_scrobble("start")

        self._playback_was_paused = is_paused

    def _startup_timeout_seconds(self):
        if (self.data.get('selection_policy') == 'exact' and self.data.get('is_torrent')
                and urlsplit(self.url or '').netloc == 'plugin.video.bobbi.torrent'):
            from bobbi_core.torrent_startup import budgets
            from bobbi_torrent.backend import load_config
            settings = load_config()
            return budgets(settings['metadata_seconds'], settings['buffering_seconds'])['total']
        return PLAYBACK_START_TIMEOUT_SECONDS

    def _wait_for_video_start(self):
        """Wait for this session only; failed child resolvers must not spin forever."""
        deadline = monotonic() + self._startup_timeout_seconds()
        while True:
            if not self._owns_playback_session():
                if self.data.get('selection_policy') == 'exact' and monotonic() < deadline:
                    owned_state = self.playback_client.owned_state
                    try:
                        receipt = self._read_startup_failure()
                        if receipt and not self._cinema_cancel.is_set():
                            self._startup_failure_receipt = receipt
                            self._startup_failed_for_reselect = True
                            self._startup_failure_category = 'native_startup_error'
                            if self.on_error:
                                self.on_error()
                            return False
                        owned_state(self.playback_session_id)
                    except OSError:
                        sleep(100)
                        continue  # Unknown is not superseded; keep bounded startup observation alive.
                    except (ValueError, RuntimeError):
                        pass
                    else:
                        kodilog('[CINEMA-OWNER] STARTUP_OBSERVATION_RECONCILED', level=xbmc.LOGINFO)
                        continue
                kodilog('[CINEMA-OWNER] STARTUP_SELECTION_REPLACED_OR_UNAVAILABLE', level=xbmc.LOGWARNING)
                self._was_superseded = True
                return False
            cancelled = getattr(self, '_cinema_cancel', None)
            failed = bool(cancelled and cancelled.is_set())
            failed = failed or (self.data.get("selection_policy") == "exact" and
                                get_property("bobbi_cinema_cancel") == self.playback_session_id)
            try:
                if self.data.get('selection_policy') == 'exact':
                    owned_state = self.playback_client.owned_state
                    owner_snapshot = owned_state(self.playback_session_id)
                    terminal = owner_snapshot.get('terminal') or {}
                    resolver_failure = (owner_snapshot.get('desired') or {}).get('resolver_failure') or {}
                    if resolver_failure.get('request_id') == self.playback_session_id:
                        self._startup_failure_category = resolver_failure.get('category')
                        self._startup_failed_for_reselect = self._startup_failure_category not in ('cancelled', 'aborted')
                        failed = True
                    if terminal.get('request_id') == self.playback_session_id and terminal.get('reason') == 'ERROR':
                        self._startup_failed_for_reselect = True
                    failed = failed or (terminal.get('request_id') == self.playback_session_id
                                        and terminal.get('reason') in ('STOP', 'ERROR', 'CANCEL', 'SUPERSEDED'))
                else:
                    terminal = loads(get_property('bobbi_cinema_terminal') or '{}')
                    failed = failed or (isinstance(terminal, dict)
                                        and terminal.get('session') == self.playback_session_id
                                        and terminal.get('end') is False)
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
            if getattr(self, '_startup_failure_category', None) == 'prepared_ready':
                # The child already answered its handle and closed both IO
                # sessions. Its resolver_failure blocks any late BT claim;
                # this is not a user cancellation or a native terminal.
                aborted = self.kodi_monitor.abortRequested()
                user_cancelled = bool(cancelled and cancelled.is_set()) or (
                    get_property('bobbi_cinema_cancel') == self.playback_session_id)
                if not aborted and not user_cancelled:
                    kodilog('[PLAYER] same-file 115 ready; BT resolver closed', level=xbmc.LOGINFO)
                    if self.on_error:
                        self.on_error()  # Retire only this request's loading UI.
                    # A Back/Stop/abort delivered while retiring the UI wins.
                    aborted = self.kodi_monitor.abortRequested()
                    user_cancelled = bool(cancelled and cancelled.is_set()) or (
                        get_property('bobbi_cinema_cancel') == self.playback_session_id)
                    if not aborted and not user_cancelled:
                        return False
                self._startup_failure_category = 'aborted' if aborted else 'cancelled'
                self._startup_failed_for_reselect = False
                failed = True
            if failed or self.kodi_monitor.abortRequested() or monotonic() >= deadline:
                if not failed and monotonic() >= deadline:
                    self._startup_failure_category = 'startup_timeout'
                    self._startup_failed_for_reselect = not self.kodi_monitor.abortRequested()
                    kodilog('[PLAYER] bounded startup budget exhausted', level=xbmc.LOGWARNING)
                if cancelled:
                    cancelled.set()
                kodilog('[PLAYER] startup failed or cancelled; closing own resolver', level=xbmc.LOGWARNING)
                if self.on_error:
                    self.on_error()
                if self.data.get("selection_policy") == "exact":
                    self.cancel_playback()
                # Do not Stop a different player or close unrelated dialogs.
                return False
            if self.isPlayingVideo() and self._matches_requested_playback():
                return True
            if self.data.get('selection_policy') == 'exact' and self.data.get('is_torrent'):
                self.start_cinema_preparation(pre_start=True)
            if getattr(self, "on_progress", None):
                self.on_progress()
            sleep(100)

    def _read_startup_failure(self):
        """Recover a child-bound PRE_AV error without restoring control rights."""
        call = self.playback_client.call
        startup_failure = self.playback_client.startup_failure
        original = getattr(self, '_owner_context', None)
        if not isinstance(original, dict) or not all(k in original for k in ('boot_id', 'epoch', 'request_id')):
            return None
        query = dict(original)
        if not query.get('file_identity'):
            # The BT child bound the actual file. The parent must not guess it
            # from a window property, nor use owned_state after terminal cancel.
            snapshot = call({'operation': 'snapshot'})
            desired = snapshot.get('desired') if isinstance(snapshot, dict) else None
            if (not isinstance(desired, dict)
                    or snapshot.get('boot_id') != query['boot_id']
                    or snapshot.get('epoch') != query['epoch']
                    or desired.get('epoch') != query['epoch']
                    or desired.get('request_id') != query['request_id']
                    or desired.get('file_bound') is not True
                    or desired.get('start_claimed') is not True):
                return None
            identity, selection = desired.get('file_identity'), desired.get('selection_identity')
            if (not isinstance(identity, str) or not 0 < len(identity) <= 1024
                    or not isinstance(selection, str) or not selection
                    or not identity.startswith(selection + '|')):
                return None
            query['file_identity'] = identity
        # A read/terminal race still has to pass the service's precise ERROR,
        # native-instance and pre-AV receipt checks. Never assign query to self.
        scope = getattr(self, 'data', {}).get('_account')
        return startup_failure(query, account_scope=scope) if scope is not None else startup_failure(query)

    def _matches_requested_playback(self):
        """Do not confuse another video with the selected request's stream."""
        if self.data.get("selection_policy") != "exact":
            return True
        try:
            owned_state = self.playback_client.owned_state
            snapshot = owned_state(self.playback_session_id)
            observed = snapshot.get('observed')
            if (not observed or observed['request_id'] != self.playback_session_id
                    or not observed.get('av_started')):
                return False
            instance = observed['native_instance']
            pinned = getattr(self, '_native_instance', None)
            if pinned is not None and pinned != instance:
                return False
            self._native_instance = instance
            return True
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return False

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

            # UI handoff must precede optional stream/resume work, and must not
            # depend on already being fullscreen or on a known stream duration.
            started = self.handle_playback_start()
            if self.data.get('selection_policy') == 'exact':
                # History, preparation and subtitle setup can block for seconds.
                # Give a pending handoff its existing bounded attempts before doing
                # that work; each attempt still checks the owner and native instance.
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

            # Once playing, initialize streams and subtitles
            self.select_audio_stream()
            self.handle_subtitle_selection()

            # Fetch IntroDB segments in background if enabled
            if self.skip_intro_enabled and self.data.get("mode") == "tv":
                introdb_thread = Thread(target=self.fetch_introdb_segments)
                introdb_thread.daemon = True
                introdb_thread.start()

            # Fetch stinger info in background if enabled
            if get_setting("stinger_notifications_enabled") and self.data.get("mode") == "movies":
                stinger_thread = Thread(target=self.fetch_stinger_info)
                stinger_thread.daemon = True
                stinger_thread.start()

            # Monitor loop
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
                        break  # Same-instance EOF may clear observed after isPlayingVideo.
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
                            return  # No cleanup/control authority from a cached snapshot.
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
                if (getattr(self, '_media_started', False)
                        and not getattr(self, '_presentation_finished', False)):
                    self.handle_playback_start()
                self.update_playback_progress()
                self.check_cinema_transport_recovery()
                recovery = getattr(self, '_transport_recovery', None)
                if recovery and recovery.state in ('CAPTURING', 'STOPPING', 'STOPPED'):
                    self._wait_monitor_tick()
                    continue  # Do not race captured presentation with auto-subtitle/seek work.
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
                    pass  # Optional OSD projection must never stop the player.
                self.check_autoscrape_threshold()

                if not ensure_dialog_closed:
                    ensure_dialog_closed = True
                    self.playback_close_dialogs()

                self.check_next_dialog()
                self.check_skip_intro()
                self.check_stinger_notification()

                # Handle pending next-episode action from dialog
                if self._consume_next_dialog_action():
                    self._handle_next_dialog_action()

                self._wait_monitor_tick()

            self._cinema_phase('TERMINAL_RECONCILIATION_BEGIN')
            # A read gap and subsequent terminal reconciliation share one
            # absolute transition window; do not turn 3 seconds into 3+3.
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
                # An exact handoff has already reserved a new owner generation.
                # Old workers recheck that owner and cannot publish/apply again.
                # Do not turn ordinary parent retirement into a user cancel:
                # run/drain still observe the unchanged resolver Event, and the
                # child must pass its own current-owner bind/start checks.
                self._cinema_cancel.set()
            if not observation_timed_out and self._owns_playback_session():
                kodilog("[PLAYER] monitor: owner cleanup for playback session")
                self.clear_playback_properties()
                self._release_playback_session()
                self._cinema_phase('OWNER_RELEASED')
            else:
                kodilog("[PLAYER] monitor: superseded session; skipping global cleanup")
        kodilog("[PLAYER] monitor: exiting")

    def handle_subtitles(self, list_item):
        if getattr(self, '_transport_recovery_child', False):
            return  # Native capsule restores Off/external tracks before AV.
        exact = self.data.get('selection_policy') == 'exact'
        if exact:
            # Ordinary owned playback uses the preparation ledger and native
            # actor after AVStart. A legacy path/provider URL is not a verified
            # binding and must not cause synchronous fetch or setSubtitles here.
            # Only an explicit request-bound manual pre-selected subtitle may
            # attach once to the final direct ListItem.
            # Explicit native browsing/track selection remains available in OSD.
            self.subtitles_found = False
            if getattr(self, '_manual_subtitle_consumed', False):
                return
            raw_intent = self.data.pop('_manual_subtitle_intent', None)
            if not raw_intent:
                return
            url = getattr(self, 'url', None) or self.data.get('url') or ''
            if isinstance(url, str) and url.startswith('plugin://'):
                return
            cancel = getattr(self, '_cinema_cancel', None)
            if cancel is not None and cancel.is_set():
                return
            owns = getattr(self, '_owns_playback_session', None)
            if owns is not None and not owns():
                return
            request_id = getattr(self, 'playback_session_id', '') or self.data.get('request_id', '')
            ctx = getattr(self, '_owner_context', None)
            if ctx is None and hasattr(self, 'playback_client'):
                return
            from time import time
            from bobbi_core.manual_subtitle import attach as attach_manual_subtitle, checked as checked_manual_subtitle
            prepared = getattr(self, 'prepared_session', None)
            acct_check = prepared.account_current if prepared is not None else None
            now = time()
            if ctx is not None:
                if not isinstance(ctx, dict) or ctx.get('request_id') != request_id:
                    return
                staged_path = None
                registered = False
                pclient = getattr(self, 'playback_client', None)
                if pclient is not None and hasattr(pclient, 'call'):
                    try:
                        reg = pclient.call(dict(
                            boot_id=ctx['boot_id'],
                            epoch=ctx['epoch'],
                            request_id=request_id,
                            file_identity=ctx['file_identity'],
                            operation='register_manual_subtitle',
                            manual_subtitle=raw_intent,
                        ))
                        if isinstance(reg, dict) and reg.get('registered') is True and reg.get('path'):
                            staged_path = reg['path']
                            registered = True
                    except Exception:
                        staged_path = None
                        registered = False
                if not attach_manual_subtitle(
                    list_item, raw_intent, ctx, url, now,
                    account_current=acct_check, subtitle_path=staged_path,
                ):
                    if staged_path is None or not attach_manual_subtitle(
                        list_item, raw_intent, ctx, url, now, account_current=acct_check,
                    ):
                        return
                    registered = False
                self._manual_subtitle_pending = registered
            else:
                proof = checked_manual_subtitle(raw_intent, request_id, now, account_current=acct_check)
                if not proof:
                    return
                list_item.setSubtitles([proof['path']])
            self._manual_subtitle_consumed = True
            self._cinema_subtitle_manual = True
            self.subtitles_found = True
            return
        session = getattr(self, 'playback_session_id', None)
        cancel = getattr(self, '_cinema_cancel', None)

        def cancelled():
            # This is checked for every download chunk: only local state here,
            # never an IPC round trip or a Kodi query for every 8 KiB.
            return (not session or getattr(self, 'playback_session_id', None) != session
                    or getattr(self, '_cinema_cancel', None) is not cancel
                    or cancel is None or cancel.is_set())

        # Skip subtitle handling during autoplay unless subtitles can be handled without dialogs.
        if (self.data.get("autoplay") and not self.data.get("stream_subtitles")
                and not self.data.get("subtitles_path")):
            kodilog("Autoplay mode: skipping subtitle handling")
            return

        self.subtitles_found = False
        subtitles_path = self.data.get("subtitles_path", [])
        if subtitles_path or get_property("search_subtitles"):
            list_item.setSubtitles(subtitles_path)
            if self.data.get('selection_policy') != 'exact':
                self.setSubtitleStream(0)
            self.subtitles_found = True
        elif get_setting("stremio_subtitle_enabled"):
            try:
                from lib.clients.subtitle.submanager import SubtitleManager

                auto_select = self.data.get("autoplay") or subtitle_automation_enabled()
                options = {'cancelled': cancelled} if exact else {}
                subtitle_manager = SubtitleManager(self.data, self.notification, **options)
                subs_paths = subtitle_manager.fetch_subtitles(auto_select=auto_select)
                if exact and (cancelled() or not self._owns_playback_session()):
                    self.subtitles_found = False
                    return
                if not subs_paths:
                    kodilog("No subtitles found, skipping subtitle loading")
                    self.subtitles_found = False
                    return
                list_item.setSubtitles(subs_paths)
                if self.data.get('selection_policy') != 'exact':
                    self.setSubtitleStream(0)
                self.subtitles_found = True
            except Exception as e:
                kodilog(f"Error loading subtitles: {e}")
                self.subtitles_found = False
        elif subtitle_automation_enabled():
            sub_language = str(get_setting("subtitle_language"))
            if sub_language and sub_language.lower() != "None":
                self.lang_code = get_language_code(sub_language)
        else:
            kodilog("No subtitle handling method selected, skipping subtitle loading")

    def handle_subtitle_selection(self):
        """
        Handles subtitle activation and selection logic after playback starts.
        """
        if getattr(self, '_transport_recovery_child', False):
            return
        if self.data.get('selection_policy') == 'exact':
            self.check_cinema_subtitles()
            return  # Prepared sidecars also need instance-scoped native selection.
        if (self.data.get('selection_policy') == 'exact' or xbmc.getSkinDir() == 'skin.bobbi.cinema') and not getattr(self, 'subtitles_found', False):
            self.check_cinema_subtitles()
            # Do not enable an arbitrary foreign track when Chinese is absent.
            # The short startup retry also handles late same-release sidecars.
            return
        auto_select_enabled = subtitle_automation_enabled()
        stremio_subtitle_enabled = get_setting("stremio_subtitle_enabled")
        search_subtitles = get_property("search_subtitles")
        if self.subtitles_found or stremio_subtitle_enabled or search_subtitles:
            self.showSubtitles(True)
            if self.subtitles_found:
                self.notification(translation(90257), time=2000)
                clear_property("search_subtitles")

                # Auto-select subtitle by language if enabled (runs BEFORE return)
                if auto_select_enabled:
                    _, _, subtitles = self.get_player_streams()
                    kodilog(f"Available subtitles: {subtitles}", level=xbmc.LOGDEBUG)
                    for sub in subtitles:
                        if self.lang_code == sub.get("language") and sub.get("isforced") is False:
                            self.setSubtitleStream(sub["index"])
                            self.showSubtitles(True)
                            break

            return

        if auto_select_enabled:
            _, _, subtitles = self.get_player_streams()
            kodilog(f"Available subtitles: {subtitles}", level=xbmc.LOGDEBUG)
            for sub in subtitles:
                if self.lang_code == sub.get("language") and sub.get("isforced") is False:
                    self.setSubtitleStream(sub["index"])
                    self.showSubtitles(True)
                    break

        elif not (stremio_subtitle_enabled or auto_select_enabled):
            kodilog("Auto subtitle selection disabled")
            self.showSubtitles(False)

    def check_manual_subtitle(self):
        """Apply one registered explicit pre-selected subtitle once at AV_STARTED."""
        if (getattr(self, '_transport_recovery_child', False)
                or self.data.get('selection_policy') != 'exact'
                or not getattr(self, '_manual_subtitle_pending', False)
                or getattr(self, '_manual_subtitle_done', False)):
            return
        cancel = getattr(self, '_cinema_cancel', None)
        if ((cancel is not None and cancel.is_set()) or not self._owns_playback_session()
                or not self._matches_requested_playback()):
            return
        ctx = getattr(self, '_owner_context', None)
        native_instance = getattr(self, '_native_instance', None)
        if not isinstance(ctx, dict) or not native_instance:
            return
        session = self.playback_session_id
        now = monotonic()
        attempts = getattr(self, '_manual_subtitle_attempts', 0)
        if attempts >= 10 or now < getattr(self, '_manual_subtitle_due', 0.0):
            return
        self._manual_subtitle_attempts = attempts + 1
        self._manual_subtitle_due = now + 0.4
        try:
            call = self.playback_client.call
            result = call(dict(
                ctx,
                operation='apply_manual_subtitle',
                native_instance=native_instance,
                subtitle_final_attempt=(attempts == 9),
            ))
            if (self.playback_session_id != session or not self._owns_playback_session()
                    or not self._matches_requested_playback()
                    or getattr(self, '_cinema_cancel', None) is not cancel
                    or (cancel is not None and cancel.is_set())):
                return
            status = result.get('status') if isinstance(result, dict) else None
            if status in (
                'MANUAL_SUBTITLE_CONFIRMED',
                'MANUAL_PRESERVED',
                'STALE',
                'NO_MANUAL_SUBTITLE',
                'CONTROL_NOT_CONFIRMED',
                'SUBTITLE_EXPORT_INVALID',
                'CONTROL_UNAVAILABLE',
                'INTENT_PROTOCOL_UNAVAILABLE',
            ):
                self._manual_subtitle_done = True
                self._manual_subtitle_pending = False
                kodilog('[ManualSub] Native pre-selected subtitle state: {}'.format(status))
        except Exception as e:
            kodilog(f'[ManualSub] Failed to apply pre-selected subtitle: {e}')

    def check_cinema_subtitles(self):
        """Bounded startup discovery; foreign streams do not finish the search."""
        if getattr(self, '_transport_recovery_child', False):
            return
        exact = self.data.get('selection_policy') == 'exact'
        if exact and getattr(self, '_manual_subtitle_pending', False):
            self.check_manual_subtitle()
        if exact and not subtitle_automation_enabled():
            return
        if ((self.data.get('selection_policy') != 'exact' and xbmc.getSkinDir() != 'skin.bobbi.cinema')
                or getattr(self, '_cinema_subtitle_done', False)
                or getattr(self, '_cinema_subtitle_manual', False)
                or (not exact and (getattr(self, 'subtitles_found', False)
                                   or self.data.get('subtitles_path')))):
            return
        cancel = getattr(self, '_cinema_cancel', None)
        if ((cancel is not None and cancel.is_set()) or not self._owns_playback_session()
                or not self._matches_requested_playback()):
            return
        session = self.playback_session_id
        now = monotonic()
        attempts = getattr(self, '_cinema_subtitle_attempts', 0)
        # 30s IO budget plus native apply/receipt time, not a longer search.
        if attempts >= (20 if exact else 16) or now < getattr(self, '_cinema_subtitle_due', 0.0):
            return
        self._cinema_subtitle_attempts = attempts + 1
        self._cinema_subtitle_due = now + (2.0 if exact else min(30.0, 2.0 ** min(attempts, 5)))
        try:
            if exact:
                call = self.playback_client.call
                from lib.services.subtitle_fallback import playback_context
                result = call(dict(self._owner_context, operation='auto_chinese_subtitle',
                                   native_instance=self._native_instance,
                                   subtitle_final_attempt=attempts == 19,
                                   subtitle_context=playback_context(self.data, self.getTotalTime())))
                if (self.playback_session_id != session or not self._owns_playback_session()
                        or not self._matches_requested_playback()
                        or getattr(self, '_cinema_cancel', None) is not cancel
                        or (cancel is not None and cancel.is_set())):
                    return
                status = result.get('status')
                if status == 'CANDIDATE_LOADED':
                    self._cinema_subtitle_done = True
                    notification('中文字幕已加载；可在字幕菜单更换或调整延迟')
                if status == 'MANUAL_PRESERVED':
                    self._cinema_subtitle_manual = True
                elif status == 'CONFIRMED':
                    self._cinema_subtitle_done = True
                    kodilog('[CinemaSubs] Native current-instance full Chinese track confirmed')
                elif status != 'QUEUED':
                    kodilog('[CinemaSubs] Native subtitle state: {}'.format(status))
                return  # No unscoped subtitle stream/visibility fallback.
            from bobbi_core.subtitle_language import chinese_track
            _, current, subtitles = self.get_player_streams()
            if (self.playback_session_id != session or not self._owns_playback_session()
                    or not self._matches_requested_playback()
                    or getattr(self, '_cinema_cancel', None) is not cancel
                    or (cancel is not None and cancel.is_set())):
                return
            visible = bool(get_visibility('Player.ShowSubtitles'))
            index = current.get('index') if isinstance(current, dict) else None
            old = getattr(self, '_cinema_subtitle_observed', None)
            indices = {sub.get('index') for sub in subtitles if isinstance(sub, dict)}
            if old is not None and ((index != old[0] and index in old[2]) or visible != old[1]):
                # Existing-track changes and user hide/show beat automation.
                self._cinema_subtitle_manual = True
                return
            self._cinema_subtitle_observed = (index, visible, indices)
            track = chinese_track(subtitles)
            if (track is not None and self._owns_playback_session()
                    and self._matches_requested_playback()
                    and not (cancel is not None and cancel.is_set())
                    and not getattr(self, '_cinema_subtitle_manual', False)):
                self.setSubtitleStream(track['index'])
                self.showSubtitles(True)
                self._cinema_subtitle_done = True
                kodilog('[CinemaSubs] Chinese track enabled at startup')
            elif subtitles and attempts == 0:
                kodilog('[CinemaSubs] No identified Chinese stream; no arbitrary subtitle enabled')
        except (KeyError, TypeError, RuntimeError, OSError) as error:
            # Subtitle availability is optional; the existing bounded discovery
            # schedule retries without dropping AV monitoring or reopening UI.
            kodilog('[CinemaSubs] Discovery deferred: ' + type(error).__name__, level=xbmc.LOGWARNING)

    def notify_cinema_subtitles_changed(self, request_id, manual=False):
        """Wake from an attached-sidecar/track event, or freeze a manual choice."""
        if (request_id != self.playback_session_id or not self._owns_playback_session()
                or self._cinema_cancel.is_set()):
            return False
        if manual:
            self._cinema_subtitle_manual = True
        elif not getattr(self, '_cinema_subtitle_manual', False):
            self._cinema_subtitle_attempts = 0
            self._cinema_subtitle_due = 0.0
        return True

    def onAVChange(self):
        # Kodi invokes this for changed streams; no RPC or UI work in callback.
        if getattr(self, 'playback_session_id', ''):
            self.notify_cinema_subtitles_changed(self.playback_session_id)

    def select_audio_stream(self):
        """
        Handles automatic audio stream selection based on user settings.
        """
        if getattr(self, '_transport_recovery_child', False) or self.data.get('selection_policy') == 'exact':
            # Native original-audio preference is request/file-bound and one-shot.
            # A delayed global setAudioStream could override it or a user's choice.
            return
        auto_audio_enabled = get_setting("auto_audio")
        auto_audio_language = str(get_setting("auto_audio_language"))
        if auto_audio_enabled and auto_audio_language and auto_audio_language.lower() != "none":
            from bobbi_platform.kodi import rpc
            from lib.services.native_streams import snapshot
            try:
                before = snapshot(rpc, 'audio', 'legacy_auto')
                wanted = get_language_code(auto_audio_language)
                choices = [row['index'] for row in before['rows'] if wanted and row.get('language') == wanted]
                if len(choices) != 1 or choices[0] == before['current']:
                    return  # Multiple dubs/commentaries in the same language are not a unique choice.
                sleep(500)
                if snapshot(rpc, 'audio', 'legacy_auto')['proof'] == before['proof']:
                    rpc('Player.SetAudioStream', dict(playerid=before['player'], stream=choices[0]))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                return  # Missing or changed file/track evidence leaves the current selection alone.

    def handle_playback_failure(self):
        if self.data.get("selection_policy") == "exact":
            self.cancel_playback()
            return
        self.kill_dialog()
        if self.on_error:
            self.on_error()
        self.stop()

    def handle_playback_start(self):
        began = monotonic()
        session = self.playback_session_id
        cancel_event = getattr(self, '_cinema_cancel', None)
        exact = self.data.get('selection_policy') == 'exact'
        stage = 'MEDIA_OBSERVATION'
        def same_request():
            return (self.playback_session_id == session and self._cinema_cancel is cancel_event
                and (cancel_event is None or not cancel_event.is_set()))
        def note(reason):
            marker = (stage, reason)
            if getattr(self, '_presentation_note', None) != marker:
                self._presentation_note = marker
                kodilog('[CINEMA-HANDOFF] request={} stage={} result={}'.format(
                    session[:8], stage, reason), level=xbmc.LOGINFO)
        def deferred(reason):
            if self.playback_session_id != session or self._cinema_cancel is not cancel_event:
                return False
            self._presentation_finished = True
            # This request-scoped observation lives only with this player, not
            # in a growing set of GUI properties or a durable cache. Even when
            # the budget is exhausted it records an honest terminal result,
            # without acquiring authority or overwriting a newer global label.
            if self.playback_session_id == session and self._cinema_cancel is cancel_event:
                self._presentation_result = dict(request_id=session,
                    native_instance=getattr(self, '_native_instance', None),
                    phase='DEFERRED', stage=stage, reason=reason)
            note(reason)
            callback = getattr(self, 'on_presentation_deferred', None)
            if callback:
                try:
                    callback()  # Only retires this resolver object, never player control.
                except Exception:
                    note('OWNED_WINDOW_RETIREMENT_UNAVAILABLE')
            try:
                remaining = getattr(self, '_presentation_deadline', began) - monotonic()
                current = False
                if (remaining > 0 and self.playback_session_id == session and self._cinema_cancel is cancel_event
                        and not cancel_event.is_set()):
                    from bobbi_core.playback_request import context
                    call = self.playback_client.call
                    state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
                    args = context(state, session)
                    current = (same_request() and monotonic() < self._presentation_deadline
                        and all(args.get(k) == (getattr(self, '_owner_context', None) or {}).get(k)
                                for k in ('boot_id', 'epoch', 'request_id')))
            except Exception:
                current = False
            if current:
                self._record_cinema_handoff('DEFERRED')
                # A status hint, not a control or terminal receipt. The ordinary
                # player controls remain available to return to the playing video.
                set_property('bobbi_cinema_presentation_status', '视频正在播放，可通过播放控制返回视频')
                try:
                    from lib.utils.kodi.utils import notification
                    notification('视频正在播放，可通过播放控制返回视频', heading='波比TV', time=4000)
                except Exception:
                    pass  # A non-blocking hint cannot become media failure.
            return True
        try:
            if not same_request():
                return False
            if not getattr(self, '_media_started', False):
                if (not self._owns_playback_session() or not self.isPlayingVideo()
                        or not self._matches_requested_playback()):
                    return False
                self._media_started = True
            if not getattr(self, '_start_notified', False):
                self._start_notified = True
                # Only presentation recovery gets this total local budget. No
                # resolver/network/startup timeout is extended or restarted.
                self._presentation_deadline = began + 3.0
                self._presentation_attempts = 0
                self._presentation_next_at = 0.0
                if exact:
                    self._presentation_result = dict(request_id=session,
                        native_instance=getattr(self, '_native_instance', None), phase='ATTEMPTING')
                    set_property("bobbi_cinema_started", json_dumps({
                        "request_id": session,
                        "url_sha256": hashlib.sha256(self.getPlayingFile().split("|", 1)[0].encode("utf-8")).hexdigest(),
                        "ids": self.data.get("ids", {}), "tv_data": self.data.get("tv_data", {}),
                        "source_info_hash": self.data.get("info_hash") or self.data.get("prepared_source_info_hash", ""),
                    }))
            elif not exact:
                return True
            if exact:
                if getattr(self, '_handoff_confirmed', False) or getattr(self, '_presentation_finished', False):
                    return True
                if (monotonic() >= self._presentation_deadline or self._presentation_attempts >= 4):
                    return deferred('BUDGET_EXHAUSTED')
                if monotonic() < self._presentation_next_at:
                    return True
                self._presentation_attempts += 1
                self._presentation_next_at = monotonic() + .05
            stage = 'LOADING_RETIREMENT'
            if not getattr(self, '_presentation_loading_retired', False):
                ready = (self.on_started(deadline=self._presentation_deadline) if exact else self.on_started()) if self.on_started else True
                if ready is False:
                    if exact and monotonic() >= self._presentation_deadline:
                        return deferred('BUDGET_EXHAUSTED')
                    note('PENDING')
                    return True  # Keep media monitoring and the same callback/token alive.
                self._presentation_loading_retired = True
            if exact:
                from bobbi_core.playback_request import context
                call = self.playback_client.call
                stage = 'OWNER_READ'
                if not same_request():
                    return False
                remaining = self._presentation_deadline - monotonic()
                if remaining <= 0:
                    return deferred('BUDGET_EXHAUSTED')
                state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
                if not same_request():
                    return False
                args = context(state, session)
                original = getattr(self, '_owner_context', None)
                observed = state.get('observed') or {}
                instance = observed.get('native_instance')
                if (not original or any(args.get(k) != original.get(k) for k in ('boot_id', 'epoch', 'request_id'))
                        or observed.get('request_id') != session or not observed.get('av_started')
                        or not instance or (getattr(self, '_native_instance', None) not in (None, instance))):
                    return deferred('OWNER_CHANGED')
                self._native_instance = instance
                if monotonic() >= self._presentation_deadline:
                    return deferred('BUDGET_EXHAUSTED')
                # A lost request ACK is UNKNOWN. Observe the original admitted
                # request; never submit it again as a new fullscreen command.
                stage = 'FULLSCREEN_ADMISSION'
                if self.data.get('_retry_after_failed_source') and not getattr(self, '_retired_play_failure', False):
                    # Only after this retry has its own native AV receipt. Kodi can
                    # leave the failed source's stock OK modal above a working video.
                    from lib.gui.playback_failure import retire_stock_error
                    self._retired_play_failure = retire_stock_error()
                if not (state.get('desired') or {}).get('fullscreen_requested'):
                    # The compatibility label is only a presentation attempt;
                    # publish it after this fresh same-request owner read.
                    self._record_cinema_handoff('ATTEMPTING')
                    remaining = self._presentation_deadline - monotonic()
                    if remaining <= 0:
                        return deferred('BUDGET_EXHAUSTED')
                    req_msg = dict(args, operation='request_fullscreen', native_instance=instance)
                    rwid = self.data.get('_return_window_id')
                    if type(rwid) is int and 13000 <= rwid <= 13099:
                        req_msg['return_window_id'] = rwid
                    requested = call(req_msg, timeout=min(.3, remaining))
                    if not same_request():
                        return False
                    if monotonic() >= self._presentation_deadline:
                        return deferred('BUDGET_EXHAUSTED')
                    if requested.get('queued') is not True:
                        return deferred('REJECTED')
                    note('QUEUED')
                else:
                    note('ALREADY_ADMITTED')
                self._record_cinema_handoff('ADMITTED')
                stage = 'FULLSCREEN_RECEIPT'
                confirmed = self._confirm_cinema_fullscreen(session, cancel_event)
                if not same_request():
                    return False
                if monotonic() >= self._presentation_deadline:
                    return deferred('BUDGET_EXHAUSTED')
                if confirmed is True:
                    self._handoff_confirmed = True
                    self._presentation_finished = True
                    self._record_cinema_handoff('CONFIRMED')
                    set_property('bobbi_cinema_presentation_status', '')
                    callback = getattr(self, 'on_handoff', None)
                    if callback:
                        callback()
                    kodilog('[CINEMA-HANDOFF] target video and fullscreen confirmed '
                            + self.playback_session_id[:8], level=xbmc.LOGINFO)
                    return True
                if confirmed is False:
                    return deferred('NOT_CONFIRMED')
                note('UNAVAILABLE')
                return True
            return True
        except OSError:
            note('UNAVAILABLE')
            return bool(getattr(self, '_media_started', False))
        except Exception:
            note('REJECTED')
            if exact and getattr(self, '_media_started', False):
                return deferred('REJECTED')
            return False

    def _record_cinema_handoff(self, phase):
        result = getattr(self, '_presentation_result', None) or {}
        if result.get('request_id') != self.playback_session_id:
            result = {}
        self._presentation_result = dict(result, request_id=self.playback_session_id,
            native_instance=getattr(self, '_native_instance', None), phase=phase)
        set_property('bobbi_cinema_handoff', json_dumps({
            'request_id': self.playback_session_id, 'phase': phase,
            'fullscreen': bool(get_visibility(video_fullscreen_check)),
        }))

    def _confirm_cinema_fullscreen(self, session, cancel_event):
        """Observe one requested transition; never reactivate after user returns."""
        ticks = int(HANDOFF_CONFIRMATION_TIMEOUT_SECONDS * 1000 / HANDOFF_CONFIRMATION_POLL_MS)
        deadline = min(monotonic() + HANDOFF_CONFIRMATION_TIMEOUT_SECONDS,
                       getattr(self, '_presentation_deadline', monotonic() + HANDOFF_CONFIRMATION_TIMEOUT_SECONDS))
        for tick in range(ticks + 1):
            if (self.playback_session_id != session or self._cinema_cancel is not cancel_event
                    or self._cinema_cancel.is_set() or not self.isPlayingVideo()):
                return False
            from bobbi_core.playback_request import context
            call = self.playback_client.call
            try:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                state = call({'operation': 'snapshot'}, timeout=min(.3, remaining))
                if (self.playback_session_id != session or self._cinema_cancel is not cancel_event
                        or cancel_event.is_set() or monotonic() >= deadline):
                    return False
                args = context(state, session)
                observed = state.get('observed') or {}
                original = getattr(self, '_owner_context', None)
                if (not original or any(args.get(k) != original.get(k) for k in ('boot_id', 'epoch', 'request_id'))
                        or observed.get('native_instance') != getattr(self, '_native_instance', None)
                        or observed.get('request_id') != session or not observed.get('av_started')):
                    return False
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                confirmed = call(dict(args, operation='confirm_fullscreen',
                                      native_instance=self._native_instance), timeout=min(.3, remaining)).get('confirmed')
            except OSError:
                return None  # The same admitted command remains observable next tick.
            # A synchronous tail can outlive the transport timeout. Such a
            # receipt must not publish success into a newer/expired presenter.
            if (self.playback_session_id != session or self._cinema_cancel is not cancel_event
                    or cancel_event.is_set() or monotonic() >= deadline):
                return False
            if confirmed is True:
                return True
            if monotonic() >= deadline:
                return False
            if tick < ticks:
                sleep(min(HANDOFF_CONFIRMATION_POLL_MS, max(1, int((deadline - monotonic()) * 1000))))
        return False

    def update_playback_progress(self):
        try:
            self.total_time = self.getTotalTime()
            self.current_time = self.getTime()
            if self.total_time and self.total_time > 0:
                self.watched_percentage = round(float(self.current_time / self.total_time * 100), 1)
                self.data["progress"] = self.watched_percentage
                self.data["current_time"] = self.current_time
                self.data["total_time"] = self.total_time
                self._progress_observed_at = monotonic()
                self._simkl_resume_playback_observed = True
                self._trakt_resume_playback_observed = True
                checkpoint = getattr(self, '_file_checkpoint', None)
                if (checkpoint and checkpoint.due(self._progress_observed_at, self.current_time, self.total_time,
                                                   paused=get_visibility('Player.Paused'))
                        and not self._cinema_cancel.is_set() and self._matches_requested_playback()):
                    # Only at a checkpoint: corroborate the sampled clock with
                    # the pinned native instance before handing it to the same
                    # profile-bound, sequenced writer as STARTED and STOP.
                    from lib.services.playback_history import submit_native
                    submit_native(self.data, reason='PROGRESS', profile_binding=self._file_history_binding)
        except Exception as e:
            kodilog(f"Error updating playback progress: {e}")

    def check_autoscrape_threshold(self):
        if self.data.get('cinema_continuity'):
            return  # Do not run the legacy quality-only source picker in parallel.
        try:
            if not getattr(self, "total_time", None) or self.total_time < 60:
                return
            if not getattr(self, "current_time", None):
                return
            if getattr(self, "autoscrape_started", False) is not False:
                return
            if not get_setting("autoscrape_next_episode", False):
                return
            if self.data.get("mode") != "tv":
                return

            threshold = int(get_setting("autoscrape_threshold", 70))
            if self.current_time >= (self.total_time * threshold / 100):
                self.autoscrape_started = True
                next_tv_data = self._get_next_episode_data()
                if not next_tv_data:
                    return
                thread = Thread(target=autoscrape_next_episode, args=(self.data, next_tv_data))
                thread.daemon = True
                thread.start()
        except Exception as e:
            kodilog(f"Error in check_autoscrape_threshold: {e}")

    def check_next_dialog(self):
        if self.data.get('cinema_continuity'):
            return  # Natural EOF, not an early countdown/automatic credit skip.
        try:
            # Only show PlayNext for TV series, never for movies
            if self.data.get("mode") != "tv":
                return

            if not getattr(self, "total_time", None) or self.total_time < 60:
                return
            if not getattr(self, "current_time", None):
                return
            if not getattr(self, "playback_started_properly", False):
                if self.current_time < 10:
                    self.playback_started_properly = True
                else:
                    return
            if self.current_time < (self.total_time * 0.5):
                return

            use_percentage = get_setting("playnext_use_percentage", False)
            if use_percentage:
                percentage = int(get_setting("playnext_percentage", 95))
                if self.next_dialog and self.watched_percentage >= percentage:
                    self._open_next_dialog()
            else:
                time_left = int(self.total_time) - int(self.current_time)
                if self.next_dialog and time_left <= self.playing_next_time:
                    self._open_next_dialog()
        except Exception as e:
            kodilog(f"Error in check_next_dialog: {e}")

    def _open_next_dialog(self):
        """Open PlayNext with one resolved next episode payload."""
        try:
            next_tv_data = self._get_next_episode_data()
        except Exception as e:
            kodilog(f"[PLAYNEXT] Failed resolving next_tv_data for dialog: {e}")
            next_tv_data = None
        item_info = dict(self.data)
        if self._is_valid_next_tv_data(next_tv_data):
            self.data["next_tv_data"] = next_tv_data
            item_info["next_tv_data"] = next_tv_data
        xbmc.executebuiltin(action_url_run(name="run_next_dialog", item_info=item_info))
        self.next_dialog = False

    def _is_valid_next_tv_data(self, next_tv_data) -> bool:
        """Return True when next_tv_data identifies a positive non-current episode."""
        if not isinstance(next_tv_data, dict):
            return False
        try:
            season = int(next_tv_data.get("season"))
            episode = int(next_tv_data.get("episode"))
        except (TypeError, ValueError):
            return False
        if season <= 0 or episode <= 0:
            return False

        current_tv_data = self.data.get("tv_data") or {}
        try:
            current_season = int(current_tv_data.get("season"))
            current_episode = int(current_tv_data.get("episode"))
        except (TypeError, ValueError):
            return True
        return (season, episode) != (current_season, current_episode)

    def _authoritative_next_tv_data(self):
        """Prefer dialog/player next_tv_data, falling back to recalculation."""
        next_tv_data = self.data.get("next_tv_data")
        if self._is_valid_next_tv_data(next_tv_data):
            kodilog(f"[PLAYNEXT] Using authoritative next_tv_data {next_tv_data}")
            return next_tv_data

        next_tv_data = self._get_next_episode_data()
        kodilog(f"[PLAYNEXT] _get_next_episode_data returned {next_tv_data}")
        if self._is_valid_next_tv_data(next_tv_data):
            self.data["next_tv_data"] = next_tv_data
            return next_tv_data
        return None

    def _check_still_watching_threshold(self) -> bool:
        """Check consecutive autoplay count and prompt 'Still Watching?' dialog.

        Returns True if the user stopped (caller should abort), False to continue.
        """
        threshold = int(get_setting("playnext_threshold", 0))
        if threshold <= 0:
            return False

        count_str = get_property("bobbi_consecutive_autoplays")
        try:
            count = int(count_str) if count_str else 1
        except (ValueError, TypeError):
            count = 1

        if count >= threshold:
            from xbmcgui import Dialog

            confirmed = Dialog().yesno(
                "Still watching?",
                "You've watched several episodes in a row. Continue?",
                yeslabel="Continue",
                nolabel="Stop",
            )
            if not confirmed:
                clear_property("bobbi_consecutive_autoplays")
                clear_property("bobbi_next_dialog_action")
                return True
            count = 1
        else:
            count += 1

        set_property("bobbi_consecutive_autoplays", str(count))
        return False

    def _queue_elementum_pack_next(self, next_tv_data: dict) -> bool:
        """Queue the next episode from the currently selected Elementum pack."""
        next_data = build_elementum_pack_next_playback(self.data, next_tv_data)
        if not next_data:
            return False

        JacktookPLayer._nextep_queue.append({"data": next_data})
        kodilog(
            f"[PLAYNEXT] Queued same Elementum pack for "
            f"S{next_tv_data.get('season')}E{next_tv_data.get('episode')}"
        )
        self.stop()
        clear_property("bobbi_next_dialog_action")
        return True

    def _queue_from_autoscrape_cache(self, next_tv_data: dict, ids: dict) -> bool:
        """Queue resolved autoplay data or raw results for manual selection."""
        id_value = ids.get("original_id") or ids.get("imdb_id") or ids.get("tmdb_id")
        if id_value is None:
            return False

        cache_key = get_autoscrape_cache_key(
            id_value, next_tv_data.get("season"), next_tv_data.get("episode")
        )
        results_cache_key = get_autoscrape_results_cache_key(
            id_value, next_tv_data.get("season"), next_tv_data.get("episode")
        )

        from lib.utils.kodi.settings import auto_play_enabled

        cached_data = cache.get(cache_key) if auto_play_enabled() else None
        if cached_data:
            entry_data = dict(cached_data)
            entry_data["autoplay"] = True
            entry_data["playnext_context"] = True
            JacktookPLayer._nextep_queue.append({"data": entry_data})
            kodilog("[PLAYNEXT] Queued autoplay from cache, stopping player")
        else:
            cached_results = cache.get(results_cache_key)
            if not cached_results:
                kodilog(f"[PLAYNEXT] Autoscrape results cache MISS for key={results_cache_key}")
                return False

            entry_data = {
                "mode": self.data.get("mode", "tv"),
                "ids": ids,
                "tv_data": next_tv_data,
                "return_tv_data": self.data.get("tv_data", {}),
                "query": self.data.get("title", ""),
                "media_type": self.data.get("media_type", ""),
                "playnext_context": True,
            }
            JacktookPLayer._nextep_queue.append(
                {
                    "data": entry_data,
                    "results": cached_results,
                }
            )
            kodilog("[PLAYNEXT] Queued source search with per-query cache, stopping player")

        self.stop()
        clear_property("bobbi_next_dialog_action")
        return True

    def _handle_next_dialog_action(self):
        """Handle PlayNext using the dialog's logical next episode as authority.

        Kodi's PLAYLIST may still exist for playback mechanics, but it must not
        decide the PlayNext target here: a stale playlist item can drift from
        the `next_tv_data` shown by the dialog. Resolve the logical next episode
        first, then queue it from cache or via the silent background search.
        """
        if self.data.get('cinema_continuity'):
            # Explicit next uses the same preselected release; never silently
            # falls back to the old independent search/quality preference.
            if getattr(self, '_cinema_next_data', None) and self._owns_playback_session():
                prepared = self._cinema_fresh_next()
                if not prepared or not self._owns_playback_session() or self._cinema_cancel.is_set():
                    return
                if self.data.get('selection_policy') == 'exact':
                    from bobbi_core.playback_request import data_identity
                    call = self.playback_client.call
                    grant = call(dict(self._owner_context, operation='manual_next',
                        native_instance=self._native_instance, selection_identity=data_identity(prepared),
                        **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
                    if not grant.get('authorized'):
                        return
                    prepared.update(_parent_request_id=self.playback_session_id,
                                    _selection_context=dict(self._owner_context),
                                    _continuation_token=grant['token'])
                else:
                    self.stop()
                JacktookPLayer._nextep_queue.append({'data': prepared})
                self._cinema_next_data = None
            return
        kodilog(
            f"[PLAYNEXT] _handle_next_dialog_action:"
            f" tv_data={self.data.get('tv_data')},"
            f" ids={self.data.get('ids')}"
        )

        if self._check_still_watching_threshold():
            return

        next_tv_data = self._authoritative_next_tv_data()
        if not next_tv_data:
            clear_property("bobbi_next_dialog_action")
            return

        ids = self.data.get("ids", {})

        # An explicit PlayNext click may reuse the exact pack selected by the
        # user. This is intentionally independent from global autoplay.
        if self._queue_elementum_pack_next(next_tv_data):
            return

        # Prefer the logical PlayNext queue paths over Kodi PLAYLIST advance.
        # PLAYLIST fallback is intentionally not consulted before next_tv_data.
        if self._queue_from_autoscrape_cache(next_tv_data, ids):
            return  # Cache hit → queued → player.stop() called

        # No cache: fire silent background search thread for the same target.
        kodilog("[PLAYNEXT] No cache, firing silent background search")
        item_data = {
            "ids": ids,
            "title": self.data.get("title", ""),
            "mode": self.data.get("mode", ""),
            "media_type": self.data.get("media_type", ""),
        }
        Thread(target=self._background_search_and_queue, args=(item_data, next_tv_data)).start()
        clear_property("bobbi_next_dialog_action")

    def _background_search_and_queue(self, item_data: dict, next_tv_data: dict) -> None:
        """Search silently in background, queue result, then stop player"""
        from lib.utils.player.utils import autoscrape_next_episode

        try:
            kodilog("[PLAYNEXT] Background search starting (silent)")
            autoscrape_next_episode(item_data, next_tv_data, force=True)
            kodilog("[PLAYNEXT] Background search complete, checking cache")

            ids = item_data.get("ids", {})
            # Check cache again — autoscrape_next_episode populates it
            self._queue_from_autoscrape_cache(next_tv_data, ids)
        except Exception as e:
            kodilog(f"[PLAYNEXT] Background search error: {e}")

    def _validate_next_episode_inputs(self):
        """Validate that we have the data needed to find the next episode.

        Returns (tmdb_id, season, episode) or None.
        """
        if self.data.get("mode") != "tv":
            return None

        ids = self.data.get("ids") or {}
        tmdb_id = ids.get("tmdb_id")
        if not tmdb_id:
            return None

        tv_data = self.data.get("tv_data") or {}
        season = tv_data.get("season")
        episode = tv_data.get("episode")
        if season is None or episode is None:
            return None

        try:
            season = int(season)
            episode = int(episode)
        except (TypeError, ValueError):
            return None

        return tmdb_id, season, episode

    def _fetch_season_episodes(self, tmdb_id: str, season: int) -> Optional[list]:
        """Fetch episode list for a given season from TMDB. Returns list or None."""
        season_details = tmdb_get("season_details", {"id": tmdb_id, "season": season})
        if not season_details or not hasattr(season_details, "episodes"):
            return None
        episodes = getattr(season_details, "episodes", [])
        return episodes or None

    def _advance_across_season_boundary(
        self, tmdb_id: str, season: int, episode: int, episodes: list, tv_details
    ) -> Optional[tuple]:
        """Calculate the next episode position, crossing season boundary if needed.

        Returns (next_season, next_episode, search_episodes) or None if at series end.
        """
        max_episode = max(
            (getattr(ep, "episode_number", 0) for ep in episodes),
            default=0,
        )

        next_season = season
        next_episode = episode + 1

        if episode < max_episode:
            return next_season, next_episode, episodes

        # Season boundary: advance to next season
        # TMDB's number_of_seasons INCLUDES season 0 (specials), so we count
        # only seasons with season_number > 0 from the seasons list instead.
        all_seasons = getattr(tv_details, "seasons", None)
        if all_seasons:
            real_seasons = {
                s.season_number for s in all_seasons if getattr(s, "season_number", 0) > 0
            }
            max_season = max(real_seasons) if real_seasons else 1
        else:
            max_season = getattr(tv_details, "number_of_seasons", 1) or 1
        if season >= max_season:
            return None

        next_season = season + 1
        next_episode = 1
        next_episodes = self._fetch_season_episodes(tmdb_id, next_season)
        if not next_episodes:
            return None

        return next_season, next_episode, next_episodes

    def _find_next_episode_by_number(self, episodes: list, target_episode: int):
        """Find episode by number, checking air_date is not in the future.

        Returns the episode object or None.
        """
        for ep in episodes:
            if getattr(ep, "episode_number", 0) != target_episode:
                continue
            air_date = getattr(ep, "air_date", None)
            if air_date:
                try:
                    parts = air_date.split("-")
                    ep_date = date(int(parts[0]), int(parts[1]), int(parts[2]))
                    if date.today() < ep_date:
                        return None
                except (ValueError, IndexError):
                    pass
            return ep
        return None

    def _get_next_episode_data(self):
        """Return next_tv_data dict for the next aired episode, or None."""
        kodilog(
            f"[PLAYNEXT] _get_next_episode_data: mode={self.data.get('mode')}, "
            f"tv_data={self.data.get('tv_data')}, ids={self.data.get('ids')}"
        )

        inputs = self._validate_next_episode_inputs()
        if not inputs:
            kodilog("[PLAYNEXT] _get_next_episode_data: missing required inputs, returning None")
            return None
        tmdb_id, season, episode = inputs
        kodilog(
            f"[PLAYNEXT] _get_next_episode_data: tmdb_id={tmdb_id},"
            f" season={season}, episode={episode}"
        )

        tv_details = tmdb_get("tv_details", tmdb_id)
        if not tv_details:
            kodilog("[PLAYNEXT] _get_next_episode_data: tv_details fetch failed, returning None")
            return None

        episodes = self._fetch_season_episodes(tmdb_id, season)
        if not episodes:
            kodilog(
                "[PLAYNEXT] _get_next_episode_data: no episodes found for"
                " current season, returning None"
            )
            return None

        pos = self._advance_across_season_boundary(tmdb_id, season, episode, episodes, tv_details)
        if not pos:
            kodilog(
                "[PLAYNEXT] _get_next_episode_data: at series end or"
                " boundary fetch failed, returning None"
            )
            return None
        next_season, next_episode, search_episodes = pos

        next_ep = self._find_next_episode_by_number(search_episodes, next_episode)
        if not next_ep:
            kodilog(
                "[PLAYNEXT] _get_next_episode_data: next episode not found"
                " or not yet aired, returning None"
            )
            return None

        result = {
            "name": getattr(next_ep, "name", ""),
            "episode": next_episode,
            "season": next_season,
        }
        kodilog(f"[PLAYNEXT] _get_next_episode_data returning: {result}")
        return result

    def handle_playback_stop(self):
        if getattr(self, '_transport_parent_queued', False):
            # This is one logical viewing session across two transports. A
            # delayed remote pause from the old player could overwrite the
            # child's new start, and must not spend the capsule's open budget.
            self.data.update(terminal_reason='STOP', completed=False)
            if self.data.get('_pan_file') or not self._is_trakt_tracking_excluded():
                from lib.services.playback_history import submit_native
                submit_native(self.data, deferred=True, save=set_watched_file,
                              profile_binding=getattr(self, '_file_history_binding', None))
            return
        kodilog("[PLAYER] handle_playback_stop entered")
        if self.data.get('selection_policy') == 'exact':
            self.data['terminal_reason'] = getattr(self, '_terminal_reason', 'UNKNOWN')
            self.data['completed'] = self.data['terminal_reason'] == 'NATURAL_EOF'
            kodilog('[CINEMA-TERMINAL] ' + self.data['terminal_reason'], level=xbmc.LOGINFO)
        self._cinema_phase('YAMTRACK_STOP_BEGIN')
        self._sync_yamtrack_watched()
        self._cinema_phase('YAMTRACK_STOP_END')
        self._queue_nuvio_progress_sync()
        if self._is_trakt_scrobble_enabled():
            try:
                scrobble = TraktAPI().scrobble
                if self.data.get('completed') is False:
                    scrobble.trakt_pause_scrobble(self.data)
                else:
                    scrobble.trakt_stop_scrobble(self.data)
            except Exception as e:
                self._log_trakt_playback_failure("stop scrobble", e)
            self._is_trakt_scrobble_active = False
        if getattr(self, "_is_simkl_scrobble_active", False):
            if self._is_simkl_scrobble_enabled():
                self._queue_simkl_scrobble("pause" if self.data.get('completed') is False else "stop")
            self._is_simkl_scrobble_active = False
        self._delete_completed_simkl_playback()
        self._delete_completed_trakt_playback()
        self._cinema_phase('TRACKING_STOP_END')

        if self.data.get('_pan_file') or not self._is_trakt_tracking_excluded():
            self._cinema_phase('HISTORY_SAVE_BEGIN')
            from lib.services.playback_history import submit_native
            submit_native(self.data, deferred=True, save=set_watched_file,
                          profile_binding=getattr(self, '_file_history_binding', None))
            self._cinema_phase('HISTORY_SAVE_END')

        if self.data.get('selection_policy') != 'exact':
            # Exact EOF may already have reserved the child; parent bookkeeping
            # cannot close a new user dialog or clear another request's action.
            close_busy_dialog()
            clear_property("bobbi_next_dialog_action")
        kodilog("[PLAYER] handle_playback_stop completed")

    def offer_terminal_actions(self):
        if (self.data.get('selection_policy') != 'exact'
                or getattr(self, '_transport_parent_queued', False)
                or getattr(self, '_cinema_natural_queued', False)
                or getattr(self, '_terminal_reason', 'UNKNOWN') not in ('ERROR', 'UNKNOWN', 'NATURAL_EOF')):
            return
        episode = self.data.get('mode') in ('tv', 'anime', 'episode')
        ended = getattr(self, '_terminal_reason', 'UNKNOWN') == 'NATURAL_EOF'
        if ended and (not episode or not self.data.get('cinema_continuity')):
            return
        session = self.playback_session_id
        def current():
            return (self.playback_session_id == session and not self.kodi_monitor.abortRequested()
                    and not xbmc.Player().isPlaying() and self._owns_playback_session())
        from lib.gui.terminal_actions import choose
        selected = choose(current, episode, ended)
        if selected == 'sources' and current():
            execute_builtin(action_url_run('search', mode=self.data.get('mode', 'movies'),
                query=self.data.get('query') or self.data.get('title', ''), ids=self.data.get('ids', {}),
                tv_data=self.data.get('tv_data', {}), media_type=self.data.get('media_type', ''),
                force_select=True, rescrape=True))
        elif selected == 'episodes' and current():
            target = build_url('show_episodes_details', mode='tv', ids=self.data.get('ids', {}),
                tv_name=self.data.get('query') or self.data.get('title', ''),
                season=(self.data.get('tv_data') or {}).get('season', 1),
                media_type=self.data.get('media_type', 'tv'))
            execute_builtin('ActivateWindow(videos,%s,return)' % target)

    def _queue_nuvio_progress_sync(self):
        try:
            if not is_nuvio_progress_sync_enabled():
                return
            data = dict(self.data)
            data["ids"] = dict(self.data.get("ids") or {})
            data["tv_data"] = dict(self.data.get("tv_data") or {})
            thread = Thread(target=self._send_nuvio_progress, args=(data,))
            thread.daemon = True
            thread.start()
        except Exception as error:
            kodilog(
                f"[NUVIO] playback sync queue failed; continuing playback ({type(error).__name__})"
            )

    @staticmethod
    def _send_nuvio_progress(data):
        try:
            NuvioClient().push_watch_progress(data)
        except Exception as error:
            kodilog(f"[NUVIO] playback sync failed; continuing playback ({type(error).__name__})")

    def _apply_nuvio_resume(self):
        if getattr(self, '_bobbi_start_over', False) or getattr(self, '_transport_recovery_child', False):
            return
        if getattr(self, "_nuvio_resume_applied", False):
            return
        try:
            progress = float(self.data.get("nuvio_resume_percent"))
            total_time = float(self.getTotalTime())
        except (TypeError, ValueError):
            return
        if progress <= 0 or progress >= 95 or total_time <= 0:
            return
        try:
            self.seekTime(total_time * progress / 100)
            self.playback_started_properly = True
            self._nuvio_resume_applied = True
        except Exception as error:
            kodilog(f"[NUVIO] resume seek failed; continuing playback ({type(error).__name__})")

    def _apply_simkl_resume(self):
        if getattr(self, '_bobbi_start_over', False) or getattr(self, '_transport_recovery_child', False):
            return
        if getattr(self, "_simkl_resume_applied", False):
            return
        try:
            progress = float(self.data.get("simkl_resume_progress"))
            total_time = float(self.getTotalTime())
        except (TypeError, ValueError):
            return
        if progress <= 0 or progress >= 100 or total_time <= 0:
            return
        try:
            self.seekTime(total_time * progress / 100)
            self.playback_started_properly = True
            self._simkl_resume_applied = True
        except Exception as error:
            kodilog(f"[SIMKL] resume seek failed; continuing playback ({type(error).__name__})")

    def _delete_completed_simkl_playback(self):
        if self.data.get('completed') is False:
            return
        if getattr(self, "_simkl_playback_delete_attempted", False):
            return
        if not getattr(self, "_simkl_resume_playback_observed", False):
            return
        session_id = SimklClient._positive_integer(self.data.get("simkl_session_id"))
        try:
            completed = float(self.data.get("progress", 0)) >= 90
        except (TypeError, ValueError):
            completed = False
        if not session_id or not completed:
            return
        self._simkl_playback_delete_attempted = True
        thread = Thread(target=self._delete_simkl_playback, args=(session_id,))
        thread.daemon = True
        thread.start()

    @staticmethod
    def _delete_simkl_playback(session_id):
        try:
            SimklClient().delete_playback(session_id)
        except Exception as error:
            kodilog(f"[SIMKL] playback deletion failed; preserving resume ({type(error).__name__})")

    def _apply_trakt_resume(self):
        if getattr(self, '_bobbi_start_over', False) or getattr(self, '_transport_recovery_child', False):
            return
        if getattr(self, "_trakt_resume_applied", False):
            return
        try:
            progress = float(self.data.get("trakt_resume_progress"))
            total_time = float(self.getTotalTime())
        except (TypeError, ValueError):
            return
        if progress <= 0 or progress >= 80 or total_time <= 0:
            return
        try:
            self.seekTime(total_time * progress / 100)
            self.playback_started_properly = True
            self._trakt_resume_applied = True
        except Exception as error:
            kodilog(f"Trakt resume seek failed; continuing playback ({type(error).__name__})")

    def _delete_completed_trakt_playback(self):
        if self.data.get('completed') is False:
            return
        if getattr(self, "_trakt_playback_delete_attempted", False):
            return
        if not getattr(self, "_trakt_resume_playback_observed", False):
            return
        playback_id = TraktScrobble._playback_positive_integer(self.data.get("trakt_playback_id"))
        try:
            completed = float(self.data.get("progress", 0)) >= 80
        except (TypeError, ValueError):
            completed = False
        if not playback_id or not completed:
            return
        self._trakt_playback_delete_attempted = True
        thread = Thread(target=self._delete_trakt_playback, args=(playback_id,))
        thread.daemon = True
        thread.start()

    @staticmethod
    def _delete_trakt_playback(playback_id):
        try:
            TraktAPI().scrobble.delete_playback(playback_id)
        except Exception as error:
            kodilog(f"Trakt playback deletion failed; preserving resume ({type(error).__name__})")

    def _sync_yamtrack_watched(self):
        if self.data.get('completed') is False:
            return
        if getattr(self, "_yamtrack_stop_attempted", False):
            return
        if self._is_live_tv() or self.data.get("is_informational_placeholder"):
            return
        try:
            progress = float(self.data.get("progress") or 0)
        except (TypeError, ValueError):
            return
        if progress < 90:
            return

        self._yamtrack_stop_attempted = True
        try:
            from lib.clients.yamtrack import send_watched_state

            send_watched_state(self.data)
        except Exception as error:
            kodilog(f"[YAMTRACK] Playback sync failed ({type(error).__name__})")

    def build_playlist(self):
        next_tv_data = self._get_next_episode_data()
        kodilog(f"[PLAYNEXT] build_playlist: next_tv_data={next_tv_data}")
        if not next_tv_data:
            return

        ids = self.data.get("ids") or {}
        episode_name = next_tv_data.get("name", "")
        label = f"{next_tv_data.get('season')}x{next_tv_data.get('episode')}. {episode_name}"
        query = self.data.get("title", "")

        if get_setting("autoscrape_next_episode", False):
            url = build_url(
                "play_autoscraped",
                mode=self.data["mode"],
                query=query,
                ids=ids,
                tv_data=next_tv_data,
                preferred_group=self.preferred_group,
                autoplay_context=str(AUTOPLAY_CONTEXT_NEXT_EPISODE),
            )
        else:
            url = build_url(
                "search",
                mode=self.data["mode"],
                query=query,
                ids=ids,
                tv_data=next_tv_data,
                rescrape=True,
                preferred_group=self.preferred_group,
                autoplay_context=str(AUTOPLAY_CONTEXT_NEXT_EPISODE),
                skip_cancel_on_back=True,
            )

        # Deduplication: Check if this URL is already in the playlist
        for i in range(self.PLAYLIST.size()):
            if self.PLAYLIST[i].getPath() == url:
                kodilog(f"[PLAYNEXT] build_playlist: duplicate URL, skipping: {url}")
                return

        kodilog(f"[PLAYNEXT] build_playlist: adding to PLAYLIST label={label}, url={url}")

        list_item = ListItem(label=label)
        list_item.setPath(url)
        list_item.setProperty("IsPlayable", "true")

        self.PLAYLIST.add(url=url, listitem=list_item)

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

    def set_constants(self, data):
        self._cinema_natural_queued = False
        data = dict(data)
        data.pop('_file_start_observation', None)
        from lib.utils.player.transport_recovery import checked_handoff
        handoff = data.pop('_transport_handoff', None)
        self._transport_handoff = checked_handoff(handoff, data) if handoff is not None else None
        self._transport_recovery_child = self._transport_handoff is not None
        self._transport_recovery = self._transport_source_context = None
        self._transport_diagnostics = None
        self._transport_parent_queued = False
        if data.get("selection_policy") == "exact" and not self.on_started:
            # History/cache entries retain the release identity, not authority
            # to reuse an old request. Internal continuations also get a fresh
            # child URL rather than reviving a cancelled resolver.
            if data.get('_ui_reserved_request') != data.get('request_id') or not data.get('request_id'):
                data["request_id"] = uuid4().hex
            parts = urlsplit(str(data.get("url", "")))
            if parts.scheme == "plugin" and parts.netloc == "plugin.video.bobbi.torrent":
                query = [(key, value) for key, value in parse_qsl(parts.query)
                         if key not in {"request_id", "selection_policy"}]
                query.extend([("selection_policy", "exact"), ("request_id", data["request_id"])])
                data["url"] = urlunsplit(parts._replace(query=urlencode(query)))
        self._cinema_subtitle_attempts = 0
        self._cinema_subtitle_done = False
        self._cinema_subtitle_due = 0.0
        self._cinema_subtitle_manual = False
        self._cinema_subtitle_observed = None
        self._manual_subtitle_consumed = False
        self._manual_subtitle_pending = False
        self._manual_subtitle_done = False
        self._manual_subtitle_attempts = 0
        self._manual_subtitle_due = 0.0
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
        self._start_notified = False
        self._handoff_confirmed = False
        self._media_started = False
        self._presentation_finished = False
        self._presentation_loading_retired = False
        self._presentation_note = None
        self._resolution_answered = False
        self._cinema_end = False
        self._cinema_progress_watchdog = None
        self._cinema_next_status = None
        self._next_summary_sent = None
        from lib.utils.player.discovery_gate import DiscoveryGate
        self._cinema_discovery = DiscoveryGate()
        self._cinema_warm_started = False
        self._cinema_warm_job = None
        self._cinema_next_data = None
        self._cinema_picker_search = None
        self._cinema_picker_queued = False
        self._cinema_warm_result = None
        self._cinema_prepare_ticket = None
        self._cinema_prepare_sent = False
        self._cinema_prepare_inflight = None
        self._cinema_prepare_intent = None
        self._cinema_prepare_attempts = 0
        self._cinema_prepare_due = 0.0
        self._cinema_prepare_diagnostic = None
        self._direct_prepare_sent = False
        self._direct_prepare_due = 0.0
        self._direct_prepare_attempts = 0
        if data.get('selection_policy') == 'exact':
            # Bounded structured context, no paths/URLs/credentials. This records
            # the real adapter fields; a synthetic unit fixture is not evidence
            # that every provider populated them on the box.
            source_hash = data.get('info_hash')
            kodilog('[CINEMA-PREPARE-CONTEXT] ' + json_dumps(dict(
                request=data.get('request_id'), is_torrent=bool(data.get('is_torrent')),
                info_hash=source_hash if isinstance(source_hash, str) and re.fullmatch('[0-9a-fA-F]{40}', source_hash) else None,
                mode=data.get('mode'), ids_present=bool(data.get('ids')),
                title_present=bool(data.get('title')), release_present=bool(data.get('source_title')))), level=xbmc.LOGINFO)
        self._cinema_generation_due = 0.0
        self.url = self.data["url"]
        self.watched_percentage = self.data.get("progress", 0.0)
        self.total_time = 0
        self.current_time = 0
        self._progress_observed_at = None
        self._file_checkpoint = None
        self.playback_started_properly = False
        self.autoscrape_started = False
        self.next_dialog = get_setting("playnext_dialog_enabled")
        self._is_trakt_scrobble_active = False
        self._is_simkl_scrobble_active = False
        self._playback_was_paused = False
        self._yamtrack_stop_attempted = False
        self._simkl_resume_applied = False
        self._simkl_resume_playback_observed = False
        self._simkl_playback_delete_attempted = False
        self._was_superseded = False
        from lib.utils.general.utils import extract_release_group

        self.preferred_group = extract_release_group(self.data.get("title", ""))

        # Skip intro state
        self.skip_intro_enabled = get_setting("skip_intro_enabled")
        self.skip_intro_auto = get_setting("skip_intro_auto")
        self.skip_intro_segments = None
        self.skip_intro_handled = set()
        self._skip_segment_count = 0
        self._segment_next_poll = 0

        # Stinger notification state
        self.stinger_notified = False
        self.stinger_keywords = []
        self.has_stinger = False

    def onPlayBackEnded(self):
        self._wake_monitor()
        if getattr(self, 'data', {}).get('selection_policy') == 'exact':
            return  # Native instance terminal receipt, not this generic callback.
        self._cinema_end = True

    def onPlayBackStopped(self):
        self._wake_monitor()
        if getattr(self, 'data', {}).get('selection_policy') == 'exact':
            return
        self._cinema_end = False
        if hasattr(self, '_cinema_cancel'):
            self._cinema_cancel.set()

    def onPlayBackError(self):
        if (getattr(self, 'data', {}).get('selection_policy') != 'exact'
                and not getattr(self, '_start_notified', False)):
            self._startup_failed_for_reselect = True
        self.onPlayBackStopped()

    def _wake_monitor(self):
        # Generic callbacks are only scheduling hints. The monitor still reads
        # the owned native receipt; a late callback cannot grant EOF or cancel B.
        wake = getattr(self, '_monitor_wake', None)
        if wake is not None:
            wake.set()

    def _wait_monitor_tick(self):
        wake = getattr(self, '_monitor_wake', None)
        if wake is None:
            sleep(1000)
            return
        # Pump Kodi's PythonCallbackHandler (makePendingCalls) during active
        # playback so an anchored SourceSelectWindow receives Back/onAction
        # promptly while video stays minimized in the background.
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

    def _record_started_history(self):
        # Keep the legacy history format/save implementation. Only remove its
        # synchronous disk commit from the time-to-first-frame critical path.
        if not getattr(self, '_cinema_history_pending', False):
            return
        self._cinema_history_pending = False
        if self._owns_playback_session() and self._matches_requested_playback():
            from lib.services.playback_history import capture_start
            captured = capture_start(self.data, self.playback_client, getattr(self, '_owner_context', None),
                                     getattr(self, '_native_instance', None), getattr(self, '_file_history_binding', None))
            self._cinema_phase('START_FACTS_CAPTURED' if captured else 'START_FACTS_UNAVAILABLE')
            self._cinema_phase('START_HISTORY_BEGIN')
            self.mark_watched(self.data)
            if self.data.get('_pan_file') and self.data.get('_file_history') and self._file_history_binding is not None:
                from bobbi_core.playback_completion import FileProgressCheckpoint
                self._file_checkpoint = FileProgressCheckpoint()
            self._cinema_phase('START_HISTORY_END')

    def start_cinema_preparation(self, pre_start=False):
        if self.data.get('direct_source') and not self.data.get('is_torrent'):
            return  # Catalogued direct files do not create personal-cloud jobs.
        attempts = getattr(self, '_cinema_prepare_attempts', 0)
        if (getattr(self, '_cinema_prepare_sent', False) or getattr(self, '_cinema_prepare_blocked', False)
                or getattr(self, '_cinema_prepare_inflight', None) is not None or attempts >= 6
                or monotonic() < getattr(self, '_cinema_prepare_due', 0)):
            return
        cancel = getattr(self, '_cinema_cancel', None)
        if (cancel is None or cancel.is_set()
                or get_property('bobbi_cinema_cancel') == self.playback_session_id
                or not self._owns_playback_session()):
            return
        try:
            from bobbi_core.preparation_client import source_intent, advance_intent
            target = loads(get_property('bobbi_cinema_preparation_target' if pre_start else 'bobbi_cinema_target') or '{}')
            selected_hash = self.data.get('info_hash')
            selected_hash = (selected_hash.lower() if isinstance(selected_hash, str)
                             and re.fullmatch(r'[0-9a-fA-F]{40}', selected_hash) else None)
            if pre_start and selected_hash is None and isinstance(target, dict):
                # Normalize only this comparison. Keep the provider attribute,
                # selected locator and consumer-verified file identity intact.
                from lib.utils.player.utils import _jacktorr_base32_transport_hash
                provider_hash = self.data.get('info_hash')
                if (target.get('request_id') == self.playback_session_id
                        and target.get('session') == self.playback_session_id
                        and self.data.get('request_id') == self.playback_session_id
                        and _jacktorr_base32_transport_hash(provider_hash,
                            self.data.get('magnet') or self.data.get('url'))):
                    import base64
                    selected_hash = base64.b32decode(provider_hash.upper()).hex()
            if pre_start and (not self.data.get('is_torrent') or not isinstance(target, dict)
                    or selected_hash is None or target.get('source_info_hash') != selected_hash):
                if isinstance(target, dict) and target.get('request_id') == self.playback_session_id:
                    self._preparation_diagnostic('EARLY_SOURCE_HASH_MISMATCH')
                return
            intent = (getattr(self, '_cinema_prepare_intent', None) or source_intent(self.data, target)
                      or (None if pre_start else advance_intent(self.data)))
        except (ValueError, TypeError):
            return
        if intent is None:
            if isinstance(target, dict) and target.get('request_id') == self.playback_session_id:
                self._preparation_diagnostic('SOURCE_INTENT_FIELDS_REJECTED')
            return
        self._cinema_prepare_intent = intent
        prepared_session = getattr(self, 'prepared_session', None)
        if prepared_session is None:
            return  # Failed capture is unavailable for this playback, never a retry locator.
        self._cinema_prepare_attempts = attempts + 1
        self._cinema_prepare_due = monotonic() + min(30, 2 ** (attempts + 1))
        job = self._cinema_prepare_inflight = object()
        session, cancel = self.playback_session_id, self._cinema_cancel
        def current_session():
            return (self._cinema_cancel is cancel and not cancel.is_set()
                    and self.playback_session_id == session and self._owns_playback_session()
                    and get_property('bobbi_cinema_cancel') != session)
        def submit():
            try:
                if not current_session():
                    return
                account = prepared_session.capture_account(self.data, allow_capture=not attempts)
                result = None
                allow_submit = not attempts
                if attempts:
                    result = prepared_session.call('status', {'request_id': intent['request_id']}, expected_account=account)
                    # Only an explicit negative may replay the same local intent.
                    allow_submit = (isinstance(result, dict) and result.get('request_id') == intent['request_id']
                                    and result.get('state') == 'absent')
                if not current_session():
                    return
                if allow_submit:
                    result = prepared_session.call('advance' if 'resource_id' in intent else 'prepare', intent, expected_account=account)
                if (not isinstance(result, dict) or result.get('request_id') != intent['request_id']
                        or result.get('state') not in ('queued', 'validating', 'accepted', 'failed')):
                    self._preparation_diagnostic('INTENT_RECEIPT_UNAVAILABLE')
                    return  # Unknown outcome: next bounded attempt queries status, never blind replay.
                if current_session():
                    self._cinema_prepare_ticket = result['request_id']
                    self._cinema_prepare_sent = True
                    kodilog('[CINEMA-PREPARE] INTENT_ACCEPTED_NOT_CLOUD_READY request=' + session, level=xbmc.LOGINFO)
            except Exception as error:
                if getattr(error, 'code', '') == 'SELECTION_UNVERIFIED' and current_session():
                    self._cinema_prepare_blocked = True
                    self._preparation_diagnostic('SELECTION_UNVERIFIED_NOT_SUBMITTED')
                    notification('当前手选文件未自动存入 115，不影响继续观看。', heading='波比TV', time=5000)
                else:
                    kodilog('[CINEMA-PREPARE] ' + type(error).__name__, level=xbmc.LOGWARNING)
            finally:
                if self._cinema_prepare_inflight is job:
                    self._cinema_prepare_inflight = None
                if (attempts == 5 and current_session() and not getattr(self, '_cinema_prepare_sent', False)
                        and not getattr(self, '_cinema_prepare_blocked', False)):
                    self._preparation_diagnostic('INTENT_RETRY_EXHAUSTED')
                    notification('尚未确认是否已存入 115。可重新选择此片源检查，不会重复提交。',
                                 heading='波比TV', time=5000)
        try:
            Thread(target=submit, name='cinema-prepare-ipc', daemon=True).start()
        except RuntimeError:
            if self._cinema_prepare_inflight is job:
                self._cinema_prepare_inflight = None

    def _preparation_diagnostic(self, code):
        if getattr(self, '_cinema_prepare_diagnostic', None) != code:
            self._cinema_prepare_diagnostic = code
            kodilog('[CINEMA-PREPARE] ' + code + ' request=' + self.playback_session_id, level=xbmc.LOGWARNING)

    def check_cinema_continuity(self):
        if not self.data.get('cinema_continuity') or not self._owns_playback_session():
            return
        if self._cinema_cancel.is_set() or self.total_time < 60 or self.current_time < 20:
            return
        if (self.data.get('selection_policy') == 'exact' and not self._cinema_next_data
                and 0 < self.total_time - self.current_time <= 120
                and not get_visibility('Player.Paused') and not get_visibility('Player.Caching')):
            from lib.utils.player.next_source_picker import prefetch
            prefetch(self)
        now = monotonic()
        from lib.utils.player.direct_continuity import is_catalog_source, next_direct_data
        if not is_catalog_source(self.data) and now >= getattr(self, '_cinema_generation_due', 0):
            self._cinema_generation_due = now + 2
            from lib.clients.bobbi_library import prepared_generation
            generation = prepared_generation(session=getattr(self, 'prepared_session', None))
            if generation:
                self.notify_cinema_resources_changed(self.playback_session_id, generation)
        gate = getattr(self, '_cinema_discovery', None)
        if gate is None:
            from lib.utils.player.discovery_gate import DiscoveryGate
            gate = self._cinema_discovery = DiscoveryGate()
        token = gate.begin(monotonic())
        if token is not None:
            session = self.playback_session_id
            cancel_event = self._cinema_cancel
            data = deepcopy(self.data)
            prepared_session = getattr(self, 'prepared_session', None)
            intent = getattr(self, '_cinema_prepare_intent', None)
            if isinstance(intent, dict) and intent.get('request_id') == session and intent.get('selected'):
                data['_bt_current_selected'] = deepcopy(intent['selected'])
            def current_session():
                return (self.playback_session_id == session
                        and self._cinema_cancel is cancel_event
                        and not cancel_event.is_set() and self._owns_playback_session())
            def prepare():
                prepared = None
                reason = 'NO_VERIFIED_SAME_VERSION'
                try:
                    if current_session():
                        ticket = getattr(self, '_cinema_prepare_ticket', None)
                        if ticket:
                            if prepared_session is None:
                                raise RuntimeError('PREPARATION_ACCOUNT_SCOPE_UNAVAILABLE')
                            status = prepared_session.call('status', {'request_id': ticket},
                                expected_account=prepared_session.capture_account(data, allow_capture=False))
                            if status.get('state') == 'accepted':
                                expected_media = 'tmdb:tv:{}:s{}:e{}'.format((data.get('ids') or {}).get('tmdb_id'),
                                    (data.get('tv_data') or {}).get('season'), (data.get('tv_data') or {}).get('episode'))
                                versions = {item['version_key'] for item in status['result'].get('tasks', [])
                                            if item.get('media_id') == expected_media}
                                if len(versions) == 1 and current_session():
                                    data['prepared_version_key'] = next(iter(versions))
                                    self.data['prepared_version_key'] = data['prepared_version_key']
                                    self._cinema_prepare_ticket = None
                        from lib.utils.player.bt_continuity import applies, choose_next, prepared_snapshot
                        if is_catalog_source(data):
                            prepared, reason = next_direct_data(data, lambda: not current_session())
                        elif applies(data):
                            index = prepared_snapshot(session=prepared_session)
                            prepared = choose_next(data, index, lambda: not current_session(), session=prepared_session)
                        else:
                            from lib.clients.bobbi_library import load_index
                            from lib.utils.player.continuity import next_cloud_data
                            index = load_index(session=prepared_session)
                            prepared = next_cloud_data(data, index)
                except Exception as error:
                    kodilog('[CINEMA-NEXT] prepare failed: ' + type(error).__name__)
                finally:
                    def publish():
                        if current_session():
                            self._cinema_next_data = prepared
                            self._cinema_warm_started = False
                            state = 'SAME_VERSION_RESOLVED' if prepared else reason
                            if state != getattr(self, '_cinema_next_status', None):
                                self._cinema_next_status = state
                                kodilog('[CINEMA-NEXT] ' + state, level=xbmc.LOGINFO)
                    gate.finish(token, bool(prepared), monotonic(), publish,
                                provisional=bool(prepared and prepared.get('_next_transport') == 'bt'))
            try:
                Thread(target=prepare, daemon=True).start()
            except RuntimeError:
                gate.finish(token, False, monotonic(), lambda: None)
        if (self._cinema_next_data and not self._cinema_warm_started
                and self._cinema_next_data.get('url', '').startswith('/storage/videos/Clouddrive/CloudDrive/')
                and getattr(self, '_cinema_warm_job', None) is None
                and 0 < self.total_time - self.current_time <= 90
                and not get_visibility('Player.Paused')
                and not get_visibility('Player.Caching')):
            self._cinema_warm_started = True
            warm_data = self._cinema_next_data
            target = warm_data['url']
            warm_job = self._cinema_warm_job = object()
            warm_session = self.playback_session_id
            warm_cancel = self._cinema_cancel
            def warm():
                try:
                    from lib.utils.player.continuity import warm_cloud_head
                    def cancelled():
                        return (warm_cancel.is_set() or self._cinema_cancel is not warm_cancel
                                or self._cinema_next_data is not warm_data
                                or self.playback_session_id != warm_session or not self._owns_playback_session()
                                or get_visibility('Player.Caching'))
                    result = warm_cloud_head(target, cancelled)
                    if not cancelled():
                        self._cinema_warm_result = result
                        kodilog('[CINEMA-NEXT] warm ' + json_dumps(result), level=xbmc.LOGINFO)
                except Exception as error:
                    kodilog('[CINEMA-NEXT] warm failed: ' + type(error).__name__)
                finally:
                    if self._cinema_warm_job is warm_job:
                        self._cinema_warm_job = None
            try:
                Thread(target=warm, daemon=True).start()
            except RuntimeError:
                if self._cinema_warm_job is warm_job:
                    self._cinema_warm_job = None

    def publish_next_summary(self):
        """Project existing results; the resident authority checks current AV ownership."""
        if (not self.data.get('cinema_continuity') or self._cinema_cancel.is_set()
                or self.data.get('selection_policy') != 'exact' or not getattr(self, '_native_instance', None)):
            return
        from bobbi_core.next_episode_summary import project
        selection = None
        picker = getattr(self, '_cinema_picker_search', None)
        if picker and not picker.cancelled():
            existing = picker.snapshot()
            if existing:
                selection = existing[0]
        gate = getattr(self, '_cinema_discovery', None)
        summary = project(self.data, self._cinema_next_data,
            preparing=bool(gate and gate.inflight()) or getattr(
                self, '_cinema_next_status', None) == 'DIRECT_CLOUD_PREPARING',
            failed=getattr(self, '_cinema_next_status', None) == 'DIRECT_CLOUD_FAILED', selection=selection)
        if summary == getattr(self, '_next_summary_sent', None):
            return
        try:
            call = self.playback_client.call
            reply = call(dict(self._owner_context, operation='next_summary',
                native_instance=self._native_instance, account_scope=self.data.get('_account'), summary=summary))
            if reply.get('accepted'):
                self._next_summary_sent = summary
        except (ValueError, OSError, RuntimeError):
            pass  # Presentation never changes continuation eligibility.

    def notify_cinema_resources_changed(self, request_id, generation):
        """Local index/service completion adapter; it never resolves on this thread."""
        if (request_id != self.playback_session_id or not self._owns_playback_session()
                or self._cinema_cancel.is_set() or not isinstance(generation, str)
                or not generation or len(generation) > 128):
            return False
        gate = getattr(self, '_cinema_discovery', None)
        if gate is None:
            from lib.utils.player.discovery_gate import DiscoveryGate
            gate = self._cinema_discovery = DiscoveryGate()
        return gate.wake(generation)

    def _cinema_fresh_next(self):
        """Final bounded ready-cloud check before the one-use next reservation."""
        from lib.utils.player.bt_continuity import applies, choose_next, prepared_snapshot
        if not applies(self.data):
            return dict(self._cinema_next_data) if self._cinema_next_data else None
        session, cancel = self.playback_session_id, self._cinema_cancel
        def cancelled():
            return (cancel.is_set() or self._cinema_cancel is not cancel
                    or self.playback_session_id != session or not self._owns_playback_session())
        data = deepcopy(self.data)
        intent = getattr(self, '_cinema_prepare_intent', None)
        if isinstance(intent, dict) and intent.get('request_id') == session and intent.get('selected'):
            data['_bt_current_selected'] = deepcopy(intent['selected'])
        try:
            prepared_session = getattr(self, 'prepared_session', None)
            return choose_next(data, prepared_snapshot(session=prepared_session), cancelled,
                               fresh=True, session=prepared_session)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return None

    def queue_cinema_natural_end(self):
        if (not self.data.get('cinema_continuity') or not getattr(self, '_cinema_end', False)
                or getattr(self, '_cinema_natural_queued', False) or not self._owns_playback_session()
                or self._cinema_cancel.is_set()):
            return
        self._cinema_next_data = self._cinema_fresh_next()
        if (self.data.get('cinema_continuity') and getattr(self, '_cinema_end', False)
                and self._owns_playback_session() and not self._cinema_cancel.is_set()
                and not self._cinema_next_data):
            kodilog('[CINEMA-NEXT] EOF_WITHOUT_VERIFIED_NEXT', level=xbmc.LOGINFO)
            from lib.utils.player.next_source_picker import queue
            if queue(self, JacktookPLayer._nextep_queue):
                self._cinema_picker_queued = True
                kodilog('[CINEMA-NEXT] NATURAL_EOF_MANUAL_PICKER_RESERVED', level=xbmc.LOGINFO)
                return
            message = ('下一集尚未在 115 就绪，请稍后重试或手动选源'
                       if str(getattr(self, '_cinema_next_status', '')).startswith('DIRECT_CLOUD')
                       else '本集已播完，未找到同版本下一集，请手动选源')
            notification(message, heading='波比TV', time=5000)
        if (not self.data.get('cinema_continuity') or not getattr(self, '_cinema_end', False)
                or not self._owns_playback_session() or self._cinema_cancel.is_set()
                or not self._cinema_next_data):
            return
        if self._check_still_watching_threshold():
            return
        prepared = dict(self._cinema_next_data)
        if self.data.get('selection_policy') == 'exact':
            from bobbi_core.playback_request import context, data_identity
            call = self.playback_client.call
            try:
                grant = call(dict(self._owner_context, operation='authorize_next',
                    native_instance=self._native_instance, selection_identity=data_identity(prepared),
                    **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
                if not grant.get('authorized'):
                    return
                # Consume the short-lived native EOF receipt now. History IO
                # must not delay this one-use reservation past its 3 s budget.
                child = prepared.get('request_id')
                if not isinstance(child, str) or not re.fullmatch('[0-9a-f]{32}', child):
                    child = uuid4().hex
                reserved = call(dict(self._owner_context, operation='reserve_child',
                    token=grant['token'], child_request_id=child,
                    selection_identity=data_identity(prepared),
                    **({'account_scope': prepared.get('_account')} if prepared.get('_next_recheck') else {})))
                prepared['_selection_context'] = context(reserved, child)
                prepared['request_id'] = prepared['_ui_reserved_request'] = child
                prepared.pop('_parent_request_id', None)
                prepared.pop('_continuation_token', None)
            except (AttributeError, OSError, ValueError, RuntimeError) as error:
                kodilog('[CINEMA-NEXT] NATURAL_RESERVATION_REJECTED ' + type(error).__name__, level=xbmc.LOGWARNING)
                return
        entry = {'data': prepared}
        wait_end = getattr(getattr(self, 'kodi_monitor', None), 'wait_for_reserved_next', None)
        if self.data.get('selection_policy') == 'exact' and callable(wait_end):
            # Queue-only state: neither an addon URL nor a media payload can supply this barrier.
            # Retain this parent's monitor even when an outer player drains a chain of children.
            entry['kodi_end_wait'] = (wait_end, monotonic())
        JacktookPLayer._nextep_queue.append(entry)
        self._cinema_natural_queued = True
        self._cinema_next_data = None
        kodilog('[CINEMA-NEXT] NATURAL_EOF_SAME_VERSION_HANDOFF', level=xbmc.LOGINFO)

    def _transport_note(self, event, state=None, error=None, elapsed_ms=None):
        try:
            diagnostic = getattr(self, '_transport_diagnostics', None)
            if diagnostic is None:
                from lib.utils.player.transport_recovery import Diagnostics
                diagnostic = self._transport_diagnostics = Diagnostics(lambda row: kodilog(
                    '[CINEMA-TRANSPORT-DIAG] ' + json_dumps(row), level=xbmc.LOGINFO),
                    request_id=getattr(self, 'playback_session_id', ''))
            diagnostic(event, state=state, error=error, elapsed_ms=elapsed_ms)
        except Exception:
            pass  # Diagnostics cannot prevent or authorize a player action.

    def check_cinema_transport_recovery(self):
        if self.data.get('selection_policy') != 'exact':
            self._transport_note('ENTRY_POLICY')
            return
        if not self.data.get('is_torrent'):
            self._transport_note('ENTRY_NOT_BT')
            return
        if self.data.get('prepared_resource_id'):
            self._transport_note('ENTRY_PREPARED')
            return
        if not getattr(self, '_native_instance', None):
            self._transport_note('ENTRY_NO_INSTANCE')
            return
        if self._cinema_cancel.is_set():
            self._transport_note('ENTRY_CANCELLED')
            return
        self._transport_note('ENTRY_ACTIVE')
        from lib.utils.player.transport_recovery import Recovery, exact_context
        call = self.playback_client.call
        buffering = get_visibility('Player.Caching')
        recovery = getattr(self, '_transport_recovery', None)
        if recovery is None:
            if not buffering:
                self._transport_note('ENTRY_NOT_BUFFERING')
                return
            recovery = self._transport_recovery = Recovery(diagnostic=self._transport_note,
                session=getattr(self, 'prepared_session', None))
        context = getattr(self, '_transport_source_context', None)
        if context is None:
            try:
                snapshot = call({'operation': 'snapshot'})
                if any(snapshot.get(key) != self._owner_context.get(key) for key in ('boot_id', 'epoch')):
                    self._transport_note('CONTEXT_OWNER_CHANGED')
                    recovery.abandon()
                    return
                context = exact_context(self.data, getattr(self, '_cinema_prepare_intent', None),
                                        snapshot, self._native_instance)
                self._transport_source_context = context
                self._transport_note('CONTEXT_READY' if context is not None else 'CONTEXT_REJECTED')
            except (OSError, ValueError, TypeError, RuntimeError) as error:
                self._transport_note('CONTEXT_ERROR', error=error)
                recovery.reset_watch()
                return
        else:
            self._transport_note('CONTEXT_CACHED')
        recovery.tick(monotonic(), self.current_time, buffering,
            get_visibility('Player.Paused') or get_visibility('Player.Seeking'), context, call)

    def queue_cinema_transport_end(self, budget_seconds):
        recovery = getattr(self, '_transport_recovery', None)
        if (not recovery or not recovery.stop_sent or recovery.state in ('REJECTED', 'CONSUMED')
                or self._cinema_cancel.is_set() or not 0 < budget_seconds <= TERMINAL_RECONCILIATION_SECONDS):
            return False
        call = self.playback_client.call
        deadline = monotonic() + budget_seconds
        for _ in range(int(budget_seconds * 20) + 1):
            if self._cinema_cancel.is_set() or monotonic() >= deadline:
                return False
            recovery.poll(monotonic(), call, allow_stop=False)
            if recovery.state == 'STOPPED':
                prepared = recovery.reserve(call)
                if prepared is None:
                    return False
                self._terminal_reason = 'STOP'
                self._cinema_end = False
                self._cinema_next_data = None
                self.data['completed'] = False
                self._transport_parent_queued = True
                JacktookPLayer._nextep_queue.append({'data': prepared})
                kodilog('[CINEMA-TRANSPORT] SAME_FILE_115_CHILD_RESERVED', level=xbmc.LOGINFO)
                return True
            if recovery.state == 'REJECTED':
                return False
            sleep(min(50, max(1, int((deadline - monotonic()) * 1000))))
        return False

    def check_cinema_stall(self):
        # Only the owned direct player after AVStart. A stalled network read is
        # an error/cancel, never a natural EOF authorization for another file.
        if (self.data.get('selection_policy') != 'exact' or self.data.get('is_torrent')
                or not self.url.startswith(('http://', 'https://', '/storage/videos/Clouddrive/'))):
            return False
        from lib.utils.player.direct_continuity import ProgressWatchdog
        watch = getattr(self, '_cinema_progress_watchdog', None)
        if watch is None:
            watch = self._cinema_progress_watchdog = ProgressWatchdog()
        suspended = get_visibility('Player.Paused') or get_visibility('Player.Seeking')
        if not watch.stalled(monotonic(), self.current_time, suspended):
            return False
        if not self._owns_playback_session() or not self._matches_requested_playback():
            return False
        self._cinema_end = False
        self._cinema_next_data = None
        kodilog('[CINEMA-NEXT] DIRECT_PROGRESS_TIMEOUT_90S', level=xbmc.LOGWARNING)
        notification('片源连续 90 秒无播放进度，已停止重试；请重新播放或更换片源', heading='波比TV', time=6000)
        self.cancel_playback()
        return True

    def wait_cinema_terminal(self, budget_seconds=0.5):
        """Reconcile a terminal event while retaining the same request owner.

        Never infer natural EOF from a near-end percentage or absence of a
        player: both are also true after a manual stop/error.
        The monitor uses a bounded 3 s transition, not a playback-start timeout.
        A cancelled/replaced request cannot consume a late successful event.
        """
        if not self.data.get('cinema_continuity') and self.data.get('selection_policy') != 'exact':
            return
        if type(budget_seconds) not in (float, int) or not 0 < budget_seconds <= TERMINAL_RECONCILIATION_SECONDS:
            raise ValueError('Bounded terminal reconciliation required')
        session, cancel = self.playback_session_id, self._cinema_cancel
        exact = self.data.get('selection_policy') == 'exact'
        deadline = monotonic() + budget_seconds
        # Iteration cap is independent of clock/test doubles. No busy polling.
        for _ in range(int(budget_seconds * 1000 / 50)):
            if (self.playback_session_id != session or self._cinema_cancel is not cancel
                    or cancel.is_set() or self._cinema_end):
                return
            try:
                if exact:
                    terminal_state = self.playback_client.terminal_state
                    terminal = terminal_state(getattr(self, '_owner_context', None),
                                              getattr(self, '_native_instance', None))
                    event = ({'session': session, 'end': terminal['reason'] == 'NATURAL_EOF',
                              'reason': terminal['reason']} if terminal else {})
                else:
                    if not self._owns_playback_session():
                        return
                    event = loads(get_property('bobbi_cinema_terminal') or '{}')
                if (self.playback_session_id != session or self._cinema_cancel is not cancel
                        or cancel.is_set()):
                    return
                if isinstance(event, dict) and event.get('session') == self.playback_session_id:
                    self._terminal_reason = event.get('reason', 'UNKNOWN')
                    if event.get('end') is True:
                        # Native demuxer exhaustion can report NATURAL_EOF after
                        # an HTTP read timeout. Keep the native receipt intact,
                        # but do not complete history or reserve another episode
                        # without a recent same-session observation at the end.
                        from bobbi_core.playback_completion import terminal_end
                        natural = terminal_end(terminal if exact else {'reason': event.get('reason')},
                            getattr(self, 'current_time', None),
                            getattr(self, 'total_time', None),
                            getattr(self, '_progress_observed_at', None), monotonic())
                        self._cinema_end = natural
                        if natural and exact and 'completion_observation' in terminal:
                            # The same accepted receipt drives completion and
                            # its final history/scrobble snapshot. Fast-forward
                            # polling can overshoot duration after demux EOF.
                            observed = terminal['completion_observation']
                            self.total_time = observed['duration_ms'] / 1000.
                            self.current_time = min(observed['position_ms'], observed['duration_ms']) / 1000.
                            self.watched_percentage = round(self.current_time / self.total_time * 100, 1)
                            self.data.update(current_time=self.current_time, total_time=self.total_time,
                                             progress=self.watched_percentage)
                        if not natural:
                            self._terminal_reason = 'ERROR'
                            self._cinema_cancel.set()
                            kodilog('[CINEMA-TERMINAL] EARLY_OR_UNPROVED_EOF_REJECTED')
                    elif event.get('end') is False:
                        self._cinema_cancel.set()
                    return
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(50, max(1, int(remaining * 1000))))
        kodilog('[CINEMA-NEXT] no terminal event; no automatic handoff', level=xbmc.LOGINFO)

    def fetch_introdb_segments(self):
        """Public episode data is a suggestion, never an edition/auto-seek proof."""
        try:
            context = deepcopy(getattr(self, '_owner_context', None))
            instance = getattr(self, '_native_instance', None)
            if not context or not instance or self._cinema_cancel.is_set():
                return
            ids = self.data.get("ids", {})
            tv_data = self.data.get("tv_data", {})
            imdb_id = ids.get("imdb_id")
            season = tv_data.get("season")
            episode = tv_data.get("episode")

            if not imdb_id or season is None or episode is None:
                kodilog("Skip intro: Missing IMDb ID, season, or episode")
                return

            from lib.clients.introdb import get_segments
            call = self.playback_client.call
            segments = get_segments(imdb_id, season, episode)
            if self._cinema_cancel.is_set() or context != self._owner_context or instance != self._native_instance:
                return
            reply = call(dict(context, native_instance=instance, operation='segment_register', segments=segments))
            if reply.get('accepted') is True:
                self.skip_intro_segments = dict(context, native_instance=instance)
                self._skip_segment_count = reply.get('count', 0)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            kodilog('Skip segments unavailable for this playback instance')

    def check_skip_intro(self):
        try:
            if not self.skip_intro_enabled or not self.skip_intro_segments:
                return
            if self._cinema_cancel.is_set():
                return
            if (monotonic() < self._segment_next_poll or len(self.skip_intro_handled) >= self._skip_segment_count):
                return
            self._segment_next_poll = monotonic() + 2
            call = self.playback_client.call
            status = call(dict(self.skip_intro_segments, operation='segment_status'))
            if not status.get('available'):
                return
            segment = status['segment']
            if segment['segment_id'] in self.skip_intro_handled:
                return
            self.skip_intro_handled.add(segment['segment_id'])
            # The existing auto preference cannot turn IMDb+episode timestamps
            # into exact-cut evidence. All three public ranges stay manual.
            xbmc.executebuiltin(action_url_run(name='run_skip_intro_dialog', segment_data=json_dumps(segment),
                segment_context=json_dumps(dict(self.skip_intro_segments, expected=status['expected'])),
                skip_label=segment['label']))
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            pass  # No global seek and no retry of a stale overlay action.

    def fetch_stinger_info(self):
        """Fetch stinger keywords from TMDB in a background thread."""
        try:
            if not get_setting("stinger_notifications_enabled"):
                return
            if self.data.get("mode") != "movies":
                return

            ids = self.data.get("ids", {})
            tmdb_id = ids.get("tmdb_id")
            if not tmdb_id:
                kodilog("Stinger: Missing TMDB ID")
                return

            self.stinger_keywords = get_movie_keywords(tmdb_id)
            self.has_stinger = any(
                k.lower() in ("aftercreditsstinger", "duringcreditsstinger")
                for k in self.stinger_keywords
            )
            kodilog(f"Stinger keywords: {self.stinger_keywords}, has_stinger: {self.has_stinger}")
        except Exception as e:
            kodilog(f"Error fetching stinger info: {e}")

    def check_stinger_notification(self):
        try:
            if not get_setting("stinger_notifications_enabled"):
                return
            if not self.has_stinger or self.stinger_notified:
                return
            if not getattr(self, "total_time", None) or self.total_time < 60:
                return
            if not getattr(self, "current_time", None):
                return

            time_left = int(self.total_time) - int(self.current_time)
            stinger_notification_time = int(get_setting("stinger_notification_time", 180))

            if time_left <= stinger_notification_time:
                notification(translation(90183), time=5000)
                self.stinger_notified = True
        except Exception as e:
            kodilog(f"Error in check_stinger_notification: {e}")

    def clear_playback_properties(self):
        clear_property("script.trakt.ids")

    def add_external_trakt_scrolling(self):
        if self._is_trakt_tracking_excluded():
            return
        try:
            ids = self.data.get("ids", {})
            mode = self.data.get("mode")
            title = self.data.get("title", "")

            trakt_ids = {
                "tmdb": ids.get("tmdb_id"),
                "imdb": ids.get("imdb_id"),
                "slug": TraktLists().make_trakt_slug(title),
            }
            if mode == "tv":
                trakt_ids["tvdb"] = ids.get("tvdb_id")
            set_property("script.trakt.ids", json_dumps(trakt_ids))
        except Exception as e:
            self._log_trakt_playback_failure("metadata setup", e)

    def get_player_streams(self):
        activePlayers = '{"jsonrpc": "2.0", "method": "Player.GetActivePlayers", "id": 1}'
        json_query = xbmc.executeJSONRPC(activePlayers)
        json_response = loads(json_query)
        result = json_response.get("result")
        if not result or not isinstance(result, list) or not result:
            return None, {}, []
        playerid = result[0].get("playerid")
        if playerid is None:
            return None, {}, []
        details_query = {
            "jsonrpc": "2.0",
            "method": "Player.GetProperties",
            "params": {
                "properties": ["currentsubtitle", "subtitles"],
                "playerid": playerid,
            },
            "id": 1,
        }
        json_query = xbmc.executeJSONRPC(json_dumps(details_query))
        details = loads(json_query).get("result", {})
        return (
            playerid,
            details.get("currentsubtitle", {}),
            details.get("subtitles", []),
        )

    def ask_user_retry(self):
        dialog = Dialog()
        choice = dialog.yesno(
            translation(90629),
            translation(90630),
            yeslabel=translation(90631),
            nolabel=translation(90242),
        )
        if choice:
            try:
                self.play_video(make_listing(self.data))
            except Exception as e:
                kodilog(f"Retry failed: {e}")
                self.run_error(e)
        else:
            self.cancel_playback()
            notification("Playback Cancelled", time=2000)

    def mark_watched(self, data):
        if not data.get('_pan_file') and self._is_trakt_tracking_excluded():
            return
        from lib.services.playback_history import submit_native
        submit_native(data, deferred=True, reason='STARTED' if data.get('_pan_file') else None, save=set_watched_file,
                      profile_binding=getattr(self, '_file_history_binding', None))

    def _is_live_tv(self):
        return bool(self.data.get("is_live_tv"))

    def _is_trakt_tracking_excluded(self):
        return (
            self._is_live_tv()
            or bool(self.data.get("is_informational_placeholder"))
            or not self._has_trakt_tracking_identity()
        )

    def _has_trakt_tracking_identity(self):
        ids = self.data.get("ids")
        if not isinstance(ids, dict) or not self._is_positive_integer(ids.get("tmdb_id")):
            return False

        mode = self.data.get("mode")
        if mode == "movies":
            return True
        if mode != "tv":
            return False

        tv_data = self.data.get("tv_data")
        return isinstance(tv_data, dict) and all(
            self._is_positive_integer(tv_data.get(key)) for key in ("season", "episode")
        )

    def _is_simkl_tracking_excluded(self):
        return (
            self._is_live_tv()
            or bool(self.data.get("is_informational_placeholder"))
            or not self._has_simkl_tracking_identity()
        )

    def _has_simkl_tracking_identity(self):
        ids = self.data.get("ids")
        if not isinstance(ids, dict) or not self._is_positive_integer(ids.get("tmdb_id")):
            return False
        mode = self.data.get("mode")
        if mode == "movies":
            return True
        if mode != "tv":
            return False
        tv_data = self.data.get("tv_data")
        return (
            isinstance(tv_data, dict)
            and self._is_non_negative_integer(tv_data.get("season"))
            and self._is_positive_integer(tv_data.get("episode"))
        )

    @staticmethod
    def _is_positive_integer(value):
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return value > 0
        return isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0

    @staticmethod
    def _is_non_negative_integer(value):
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return value >= 0
        return isinstance(value, str) and value.strip().isdigit()

    def _log_trakt_playback_failure(self, action, error):
        ids = self.data.get("ids") or {}
        kodilog(
            f"[TRAKT] {action} failed; continuing playback "
            f"(mode={self.data.get('mode')!r}, tmdb_id={ids.get('tmdb_id')!r}): {error}"
        )

    def cancel_playback(self):
        kodilog("[PLAYER] cancel_playback called")
        if self.data.get("selection_policy") == "exact":
            if not self._owns_playback_session():
                return
            self._cinema_cancel.set()
            set_property("bobbi_cinema_cancel", self.playback_session_id)
            call = self.playback_client.call
            try:
                call(dict(self._owner_context, operation='cancel'))
            except (AttributeError, OSError, ValueError, RuntimeError):
                kodilog('[PLAYER] scoped cancel unavailable; no unowned Stop fallback', level=xbmc.LOGERROR)
            if not self._resolution_answered and not self.data.get("direct_playback_handoff"):
                self._resolution_answered = True
                setResolvedUrl(get_addon_handle(), False, ListItem(offscreen=True))
            self._cleanup_playback_session()
            return
        self._cleanup_playback_session()
        try:
            setResolvedUrl(get_addon_handle(), False, ListItem(offscreen=True))
        except Exception as e:
            kodilog(
                f"setResolvedUrl failed in cancel_playback (expected when using direct play): {e}"
            )
        self.stop()

    def _cleanup_playback_session(self):
        if self.data.get("selection_policy") == "exact":
            if self._owns_playback_session() and self.on_error:
                self.on_error()
            return
        kodilog("[PLAYER] _cleanup_playback_session: clearing PLAYLIST, closing dialogs")
        self.PLAYLIST.clear()
        close_busy_dialog()
        close_all_dialog()

    def run_error(self, e: Exception):
        cancelled = getattr(self, '_cinema_cancel', None)
        if (not getattr(self, '_start_notified', False)
                and not (cancelled and cancelled.is_set()) and self._owns_playback_session()):
            self._startup_failed_for_reselect = True
        if self.data.get("selection_policy") == "exact":
            if self._owns_playback_session():
                kodilog("[CINEMA-HANDOFF] playback failed: " + type(e).__name__, level=xbmc.LOGWARNING)
                # Internal continuation has no resolver window to report the
                # failure. Keep it visible without leaking provider exceptions
                # or notifying after a superseding request/user cancellation.
                if (not self.on_error and not self._cinema_cancel.is_set()
                        and getattr(self, '_startup_failure_category', '') not in {'cancelled', 'aborted'}):
                    notification('播放准备失败，请返回片源列表重试', heading='波比TV', time=4000)
                self.cancel_playback()
                self.clear_playback_properties()
                self._release_playback_session()
            return
        notification("Playback Failed", time=3500)
        if self.on_error:
            self.on_error()
        self.cancel_playback()
        self.clear_playback_properties()
