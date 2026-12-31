"""Stock Kodi's resident OSD for commands that depend on the current visit.

NotifyAll carries an action and an opaque visit token, never media, indices
from a provider, or an executable string. Input and completed dialogs share
the Host's Event. Only the regular owner tick pumps Kodi callbacks at rest.
"""
from collections import deque
from copy import deepcopy
from threading import Thread
import time
from typing import NamedTuple
from uuid import uuid4

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_core.next_episode_summary import episode_ref
from bobbi_platform.i18n import is_english
from bobbi_platform.standard_session import PlaybackRequest
from bobbi_platform.osd_media import track_format, timeline
from bobbi_platform.osd_versions import version_count
from lib.services.osd_session import PausedChapter, Video, cast_portraits, submit_version, observation
from lib.services.osd_playback import (can_seek, confirm_stop, numeric_target, play_pause, seek_value,
                                       step_chapter, step_queue, video_queue)
from lib.services.osd_tracks import Tracks, WINDOWS, ROW_KEYS
from lib.services.osd_signal import FIELDS as SIGNAL_FIELDS, ProcessInfo

_CAST = tuple(Keys.CAST_ART + str(i) for i in range(4))
_PUBLISHED = (Keys.DECISION_SCOPE, Keys.VERSIONS, Keys.CHAPTERS, Keys.MARKERS, Keys.AUDIO_BADGE,
              Keys.INTRO_START, Keys.INTRO_END, Keys.PREVIOUS_EPISODE, Keys.NEXT_EPISODE, Keys.EPISODE_STATUS, *_CAST)
_DECISIONS = {'continue_next': 'confirmed', 'stop_after': 'stop'}
_TRANSPORT = {'transport_previous': -1, 'transport_next': 1}
_ROWS = tuple(key for fields in ROW_KEYS for key in fields)
_TRACK = (Keys.STREAM_VIEW, Keys.STREAM_PANEL_READ, Keys.FAILED_STREAM_PANEL,
          Keys.STREAM_STATUS, Keys.STREAM_PAGED, Keys.STREAM_FILTERED, *_ROWS)
_TRACK_CHECK_SECONDS = .5
_AV_START = object()  # Only the native notification can request a fresh read.
_DELAY = {'audio': 'Action(AudioDelay)', 'subtitle': 'Action(SubtitleDelay)'}
_SETTINGS = {'audio': 'ActivateWindow(OSDAudioSettings)', 'subtitle': 'ActivateWindow(OSDSubtitleSettings)'}
_LABELS = {'intro': ('片头', 'Intro'), 'after_intro': ('跳过片头', 'Skip intro'),
           'credits': ('片尾', 'Credits'), 'chapter': ('章节', 'Chapter')}


class _OpeningDialog(NamedTuple):
    row: PlaybackRequest
    top: int
    panel: str
    opened: str
    closed: str


def attach(owner, monitor):
    """An unavailable optional OSD must not stop the standard playback owner."""
    try:
        import xbmc
        import xbmcgui
        from bobbi_platform.kodi import rpc

        controls = StockOSD(owner, monitor, xbmcgui.Window(10000), rpc, xbmc, xbmcgui)
        controls.start()
        monitor.bind_input(controls.notify)
        owner.on_video_read = controls._sync_playback
        return controls
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def choose_episode_version(labels):
    """Run on the existing resolver worker, never on the player callback thread."""
    import xbmcgui
    return xbmcgui.Dialog().select('Choose version' if is_english() else '选择版本', labels, 15000)


def _intro_enabled():
    try:
        from lib.utils.kodi.utils import get_setting
        return get_setting('skip_intro_enabled') is True
    except (ImportError, RuntimeError, OSError, ValueError):
        return False


def _choose_chapter(dialog, rows):
    en = is_english()
    labels = []
    for ms, kind, title in rows:
        total = ms // 1000
        stamp = f'{total // 3600:02d}:{total // 60 % 60:02d}:{total % 60:02d}'
        label = _LABELS[kind][en] if kind != 'chapter' or not title else ''
        labels.append('   ·   '.join(part for part in (stamp, label, title) if part))
    labels.append(('Kodi 书签', 'Kodi bookmarks')[en])
    pick = dialog.select(('章节', 'Chapters')[en], labels)
    if type(pick) is int and pick == len(rows):
        return 'bookmarks'
    if type(pick) is int and 0 <= pick < len(rows):
        return rows[pick][0]


class StockOSD:
    def __init__(self, owner, monitor, window, rpc, kodi, gui):
        self.owner, self.monitor, self.window = owner, monitor, window
        self.rpc, self.kodi, self.gui, self.dialog = rpc, kodi, gui, gui.Dialog
        self.lease = uuid4().hex
        self.events = deque()
        self.info = ProcessInfo()
        self.start_dialog = None
        self.generation = 0
        self.video = self.tracks = self.worker = self.finished = None
        self.track_due = self.track_revision = 0
        self.chapter = None
        self.changing = None
        self.episode_actions = {}
        self.scope = ''
        self.decision_scope, self.next_seek = '', None
        self.tail_hint_seen = False
        self.closed = False

    def start(self):
        self._clear(*_PUBLISHED, *_TRACK, *SIGNAL_FIELDS, Keys.TAP_SCOPE, Keys.TRANSPORT_SCOPE, Keys.PREPARING)
        self._seed()
        self.window.setProperty(Keys.MODE, 'standard')
        self.window.setProperty(Keys.STOCK, self.lease)
        self.window.setProperty(Keys.RESIDENT, 'true')

    def _reserve_visit(self):
        self.next_scope = uuid4().hex
        self.next_playback = self.owner.session.generation, self.owner.av_generation
        self.window.setProperty(Keys.NEXT_SCOPE, self.next_scope)

    def _sync_playback(self):
        # Player and Monitor arrive independently. Reserve input for the
        # observed selection before the user opens the menu, even if the
        # Monitor announcement has not run yet. Track changes keep the seed.
        if self.next_playback != (self.owner.session.generation, self.owner.av_generation) and self._ours():
            self._reserve_visit()

    def _seed(self):
        self._reserve_visit()
        self.next_panel = uuid4().hex
        self.window.setProperty(Keys.NEXT_STREAM_PANEL, self.next_panel)

    def _clear(self, *keys):
        for key in keys:
            self.window.clearProperty(key)

    def _ours(self):
        return not self.closed and self.window.getProperty(Keys.STOCK) == self.lease

    def close(self):
        if self.closed:
            return
        owned = self._ours()
        self.closed = True
        self._cancel_episode()
        self.start_dialog = None
        self.info.retire()
        self.chapter = None
        self.events.clear()
        self.monitor.bind_input(None)
        if self.owner.on_video_read == self._sync_playback:
            self.owner.on_video_read = None
        if owned:
            self._clear(Keys.RESIDENT, Keys.STOCK, Keys.NEXT_SCOPE, Keys.NEXT_STREAM_PANEL, Keys.TAP_SCOPE,
                        Keys.TRANSPORT_SCOPE, Keys.STREAM_PANEL, Keys.MODE, Keys.PREPARING, *_PUBLISHED, *_TRACK, *SIGNAL_FIELDS)
        if self.info.worker:
            self.info.worker.join()
        if self.worker:
            self.worker.join()
        if self.finished:
            self._discard(*self.finished[:2])

    def notify(self, sender, method):
        if self.closed or not isinstance(method, str):
            return
        if self.chapter and (sender == 'bobbi.osd' or sender == 'xbmc' and method in (
                'Player.OnPlay', 'Player.OnResume', 'Player.OnPause', 'Player.OnStop', 'Player.OnAVStart')):
            self.chapter = None
        if sender == 'xbmc' and method in ('Player.OnAVStart', 'Player.OnStop'):
            self.info.retire()
            self.start_dialog = None
            self.generation += 1
            self.events.clear()
            self.events.append(_AV_START if method == 'Player.OnAVStart' else 'retire')
        elif (sender == 'xbmc' and method == 'Player.OnAVChange'
              and (self.info.video or self.video and (self.scope or self.tracks))):
            if len(self.events) < 12 and 'signal' not in self.events:
                self.events.append('signal')
        elif sender == 'bobbi.osd' and len(method) <= 96 and method.startswith('Other.Bobbi'):
            event = method.removeprefix('Other.Bobbi')
            if event in ('Hide', 'Refresh'):
                # Back and a new visit supersede transport taps, even in a full burst.
                self.events = deque(item for item in self.events if not (
                    isinstance(item, str) and (item.startswith('Tap.') or item in ('Hide', 'Refresh'))))
                if len(self.events) == 12:
                    self.events.pop()
            if len(self.events) == 12:
                return
            self.events.append(event)
        else:
            return
        self.owner.host.wake_owner()

    def wait(self):
        """Wake for local IPC, queued inputs or a completed dialog. No OSD timer."""
        return self.owner.host.wait_for_work(self.monitor, self._pending)

    def _pending(self):
        return bool(self.events or self.finished or self.info.finished)

    def _leaving_osd(self):
        return 'Hide' in self.events or 'Refresh' in self.events

    def process(self):
        # The regular owner tick handles this without blocking input or playback.
        if self.video and self.scope:
            try:
                if self.next_seek != self.owner.last_seek[0]:
                    self._refresh_decision()
                elif self.tail_hint_seen:
                    self.tail_hint_seen = self.kodi.getCondVisibility('Control.IsVisible(6687)')
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                pass  # A changing player or window cannot renew a decision.
        opening = self.start_dialog
        if opening:
            if opening.row is not self.owner.session.current or opening.row.state not in ('submitted', 'playing'):
                self.start_dialog = None
            elif opening.row.clock.av_started:
                self.start_dialog = None
                if self._ours() and self.owner.host.check_profile():
                    self._restore_dialog(opening.panel, expected=opening.top)
        if self.info.finished:
            self.info.publish(self)
        if self.chapter and self.chapter.due(time.monotonic()):
            self._check_chapter()
        if not self.events and not self.finished:
            if self.changing:
                self._finish_episode()
            row = self.owner.session.current
            if row and row.recovery.episode and not self.worker:
                self._offer_episode(row)
            if self.tracks:
                if self.track_revision is not None and self.track_revision != self.owner.stream_revision:
                    self._refresh_tracks()
                elif time.monotonic() >= self.track_due:
                    self._refresh_tracks(poll=self.track_revision is not None)
            return
        if self.finished:
            action, result, apply = self.finished
            self.finished = None
            self.worker.join()
            self.worker = None
            if self._ours():
                self._clear(Keys.PREPARING)
            try:
                if result is not None:
                    apply(result)
            except Exception:
                self._reject()
        for _ in range(12):
            if not self.events:
                break
            method = self.events.popleft()
            try:
                if self._ours() and self.owner.host.check_profile():
                    self._handle(method)
            except Exception:
                self._reject()
        if self.changing:
            self._finish_episode()

    def _reject(self, status='rejected'):
        if self._ours() and self.owner.host.check_profile():
            from lib.services.osd_playback import _notice
            _notice(status)

    def _discard(self, action, result):
        if action == 'versions' and isinstance(result, dict) and self.owner.host.source_streams is not None:
            self.owner.host.source_streams.revoke(result['request_id'])

    def _modal(self, action, work, apply, require):
        """Keep progress observation and owner IPC running while a person decides."""
        if self.worker:
            return

        def complete(result):
            try:
                require()
            except Exception:
                self._discard(action, result)
                return
            apply(result)

        def task():
            try:
                require()
                result = work(self.dialog())
                self.finished = action, result, complete
            except Exception:
                # A failure coming from a retired visit must not interrupt a
                # different film with a notification or an unsolicited dialog.
                try:
                    require()
                except Exception:
                    self.finished = action, None, apply
                else:
                    self.finished = action, False, self._failed
            finally:
                self.owner.host.wake_owner()

        if action == 'versions':
            self.window.setProperty(Keys.PREPARING, 'true')
        self.worker = Thread(target=task, name='bobbi-osd-' + action, daemon=True)
        self.worker.start()

    def _failed(self, _):
        self._reject('failed')

    def _restore_dialog(self, panel, *, expected=None):
        """AVStart can overtake onload. Read only the current, uncovered dialog."""
        topmost = getattr(self.gui, 'getCurrentWindowDialogId', None)
        try:
            top = topmost() if topmost else None
            if expected is not None and top != expected:
                return
            kind = next((k for k, number in WINDOWS.items() if top == 10000 + number), None)
            if top == 10116:
                window, opened, closed = 'playerprocessinfo', 'ProcessInfo', 'CloseInfo'
            elif kind and panel:
                window, opened, closed = str(WINDOWS[kind]), 'Tracks.' + kind + '.' + panel, 'CloseTracks'
            else:
                return
            row = self.owner.session.current
            if closed in self.events or not row or row.state not in ('submitted', 'playing'):
                return
            # Monitor and Player callbacks can be pumped on separate turns.
            # Await the owner's matched AV sample without a timer or RPC poll.
            if not row.clock.av_started:
                self.start_dialog = _OpeningDialog(row, top, panel, opened, closed)
                return
            if opened in self.events or not self.kodi.getCondVisibility('Window.IsActive(' + window + ')'):
                return
            if kind:
                self._open_tracks(kind, panel)
            else:
                video = Video.observe(self.owner, self.rpc, self.generation)
                if video.request:
                    self.info.show(self, video=video)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            pass  # A superseded read must not interrupt playback or open another window.

    def _handle(self, method):
        if self.changing and (method is _AV_START or method in ('retire', 'Hide', 'Refresh')):
            # OnStop is also emitted at natural EOF and can precede the player
            # callback. Dismiss the UI, let the matching terminal decide.
            self._cancel_episode(closing=method == 'retire' or method == 'Hide' and not self.owner.player.isPlaying())
        if method != 'signal':
            # Several taps may have been queued before the first one ran.
            self.chapter = None
        if self.start_dialog:
            if method == self.start_dialog.opened:
                return  # This exact visit is already waiting for its AV sample.
            if method == self.start_dialog.closed:
                self.start_dialog = None
        if method is _AV_START or method == 'retire':
            # An AV notification and a genuinely new OSD can arrive in one
            # wait. Retire the old visit, preserving only an unconsumed seed
            # which the still-open window has already taken for a fresh read.
            self._clear(Keys.TAP_SCOPE)
            opening = 'Refresh' in self.events and self._visible('videoosd')
            if not opening:
                # onload may already have claimed the row even when Kodi pumps
                # Refresh on a different turn. Re-read, never replay its keys.
                if (method is _AV_START and self.window.getProperty(Keys.TRANSPORT_SCOPE) == self.next_scope
                        and self._visible('videoosd')):
                    self.events.append('Refresh')
                self._clear(Keys.TRANSPORT_SCOPE)
            panel = self.window.getProperty(Keys.STREAM_PANEL)
            opening_tracks = (panel == self.next_panel and
                              any('Tracks.' + kind + '.' + self.next_panel in self.events for kind in WINDOWS))
            old_panel = self.window.getProperty(Keys.STREAM_PANEL_READ)
            self.video = self.tracks = None
            self.scope = ''
            self._clear(*_PUBLISHED, *_TRACK, Keys.PREPARING, *SIGNAL_FIELDS)
            if method is _AV_START:
                self._restore_dialog(panel if panel in (old_panel, self.next_panel, 'opening') else '')
            if (old_panel and not self.tracks and not self.start_dialog
                    and self.window.getProperty(Keys.STREAM_PANEL) == old_panel):
                number = next((n for n in WINDOWS.values() if self._visible(n)), None)
                if number and not self.owner.player.isPlayingVideo():
                    self.kodi.executebuiltin('Dialog.Close(%d,true)' % number)
                else:
                    self._track_failed(old_panel)
            if self._visible(1126) and not self.kodi.getCondVisibility('Player.HasAudio + !Player.HasVideo'):
                self.kodi.executebuiltin('Dialog.Close(1126,true)')
            if not opening and not opening_tracks:
                self._seed()
            return
        if method == 'ProcessInfo':
            self.info.show(self)
            return
        if method == 'CloseInfo':
            self.info.retire()
            self._clear(*SIGNAL_FIELDS)
            return
        if method in ('Hide', 'CloseTracks'):
            if not self.window.getProperty(Keys.STREAM_PANEL):
                self.tracks = None
                self._clear(*_TRACK)
                if method == 'Hide' or not self._visible('videoosd'):
                    self.video = None
                    self._clear(*_PUBLISHED, Keys.PREPARING)
                if not self.window.getProperty(Keys.NEXT_STREAM_PANEL):
                    self.next_panel = uuid4().hex
                    self.window.setProperty(Keys.NEXT_STREAM_PANEL, self.next_panel)
            return
        if method == 'signal':
            if self.info.video:
                self.info.refresh_audio(self)
            if self.tracks:
                audio = self.tracks.kind == 'audio'
                self._refresh_tracks()
                if audio:
                    return  # The badge and checkmark share the same observation.
            if self.video and self.scope and self._visible('videoosd') and self.window.getProperty(Keys.TAP_SCOPE) == self.scope:
                self._signal(self.video)
            return
        action, _, args = method.partition('.')
        name, _, token = args.partition('.')
        if action == 'Refresh':
            # A burst may include open, tap, back and another open in one
            # owner turn. Only the surviving visit may consume its seed.
            if not self._leaving_osd() and self._visible('videoosd'):
                self._open()
        elif action == 'Confirm' and self._visible(1126):
            self._confirm(args)
        elif action == 'Tracks' and name in WINDOWS and token in (self.next_panel, 'opening'):
            self._open_tracks(name, token)
        elif action == 'Pick' and self.tracks and token and token == self.tracks.view:
            self._pick(name, token)
        elif action == 'Cast' and self.video and args and args == self.scope:
            self._cast(args)
        elif action == 'Tap' and self.video and token:
            if name in _DECISIONS:
                self._decide(name, token)
            elif token == self.scope and not self._leaving_osd():
                self._tap(name, token)

    def _cast(self, scope):
        video = self.video

        def current():
            return (self._ours() and self.video is video and self.scope == scope
                    and self.window.getProperty(Keys.TAP_SCOPE) == scope and self._visible(1142))

        try:
            if not current():
                return
            self._clear(*_CAST)
            video.require(self.owner, self.generation)
            portraits = cast_portraits(self.owner, len(_CAST))
            video.require(self.owner, self.generation)
            if current():
                for key, path in zip(_CAST, portraits):
                    self.window.setProperty(key, path)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            pass  # Optional artwork must not interrupt playback or the text view.

    def _visible(self, window):
        # For a stock custom dialog Kodi reports 10000 + the skin ID.
        # Window.IsActive can wait behind a whole video frame and also
        # matches a panel covered by another modal.
        top = getattr(self.gui, 'getCurrentWindowDialogId', None)
        if top is not None:
            if isinstance(window, int):
                return top() == 10000 + window
            if window == 'videoosd' and top() == 12901:
                return True
            if window == 'playerprocessinfo':
                return top() == 10116
        return self.kodi.getCondVisibility('Window.IsActive(' + str(window) + ')')

    def _confirm(self, seed):
        # This keymap bridge can be opened without VideoOSD. A callback from
        # another playback, another visit or an earlier owner cannot stop it.
        if seed != self.next_scope:
            return
        self.kodi.executebuiltin('Dialog.Close(1126,true)')
        if self.worker:
            return
        self._reserve_visit()
        ticket = self.next_scope
        video = Video.observe(self.owner, self.rpc, self.generation)

        def require():
            if not self._ours() or self.next_scope != ticket:
                raise ValueError('OSD_VISIT_RETIRED')
            video.require(self.owner, self.generation)

        def stop(confirmed):
            if confirmed is True:
                require()
                self.rpc('Player.Stop', dict(playerid=video.player_id))

        if not self.kodi.getCondVisibility('Skin.HasSetting(BobbiConfirmStop)'):
            stop(True)
        else:
            self._modal('confirm', confirm_stop, stop, require)

    def _require(self, video, token):
        if (not self._ours() or self.video is not video or self.window.getProperty(Keys.TAP_SCOPE) != token
                or token != self.scope or not (self._visible('videoosd')
                   or self._visible(1114) or self._visible(1115))):
            raise ValueError('OSD_VISIT_RETIRED')
        return video.require(self.owner, self.generation)

    def _refresh_decision(self):
        """Renew only the episode buttons after the seek has a matched video clock."""
        seek = self.owner.last_seek[0]
        previous = self.decision_scope and self.next_seek is not None and self.next_seek + 1 == seek
        if self.decision_scope:
            previous = previous and self.window.getProperty(Keys.DECISION_SCOPE) == self.decision_scope
            self.decision_scope = ''
            if self._ours():
                self._clear(Keys.DECISION_SCOPE)
        session, revision = self.owner.session, (self.owner.stream_revision, seek)
        if not session.can_decide_next(self.video.request, revision):
            return
        data = self._require(self.video, self.scope)
        # The slider rounds up to 100% and its hint fades after release.
        # Consume it even for a near miss. Refocusing cannot reuse that fade.
        hint = self.next_seek is not None and self.kodi.getCondVisibility('Control.IsVisible(6687)')
        fresh = hint and not self.tail_hint_seen
        self.tail_hint_seen = hint
        if (previous and fresh and session.current.clock.skipped_tail(session.clock(), revision)
                and not self._leaving_osd() and self._transport_active() and self._episode(data)
                and self.kodi.getCondVisibility('Control.HasFocus(87) + !System.IdleTime(1)')):
            session.current.clock.accept_slider(session.clock(), revision)
        token = uuid4().hex
        self.window.setProperty(Keys.DECISION_SCOPE, token)
        self.decision_scope, self.next_seek = token, seek

    def _decide(self, name, token):
        # An active VideoOSD can still be covered by the signal or track panel.
        if not self.scope or token != self.decision_scope or self.gui.getCurrentWindowDialogId() != 12901:
            return
        self._require(self.video, self.scope)
        if (self.window.getProperty(Keys.DECISION_SCOPE) == token and self.next_seek == self.owner.last_seek[0]
                and self.gui.getCurrentWindowDialogId() == 12901):
            self.owner.decide_next(self.video.request, _DECISIONS[name])

    def _open(self):
        claimed = self.window.getProperty(Keys.TRANSPORT_SCOPE)
        if self.video and self.scope and self.scope == claimed == self.window.getProperty(Keys.TAP_SCOPE):
            return  # The same onload was already bound by AVStart.
        token, playback = self.next_scope, self.next_playback
        self.episode_actions.clear()
        self._reserve_visit()
        self._clear(Keys.TAP_SCOPE, *_PUBLISHED)
        self.video, self.scope = None, ''
        try:
            video = Video.observe(self.owner, self.rpc, self.generation)
        except Exception:
            if self._ours() and self.window.getProperty(Keys.TRANSPORT_SCOPE) == claimed:
                self._clear(Keys.TRANSPORT_SCOPE)
            raise
        # observe() just matched this exact file and generation. The next
        # volatile read (_signal) and the button both recheck them.
        data = self.owner.session.current.data if video.request else {}
        if (not self._ours() or not self._visible('videoosd')
                or self.window.getProperty(Keys.TRANSPORT_SCOPE) != claimed):
            return
        if playback != (video.selection, video.av_generation):
            # The player may change before Monitor pumps OnAVStart. The new
            # file can receive fresh input, never taps queued for the old one.
            token = uuid4().hex
        self.video, self.scope = video, token
        self.decision_scope, self.next_seek = '', None
        self.tail_hint_seen = False
        self.window.setProperty(Keys.TAP_SCOPE, token)
        if claimed != token:
            self.window.setProperty(Keys.TRANSPORT_SCOPE, token)
        if self._episode(data):
            english = is_english()
            self.window.setProperty(Keys.PREVIOUS_EPISODE, 'Play previous episode' if english else '播放上一集')
            self.window.setProperty(Keys.NEXT_EPISODE, 'Play next episode' if english else '播放下一集')
        hints = data.get('_osd') or {}
        count = version_count(data)
        if count:
            self.window.setProperty(Keys.VERSIONS, str(count))
        if isinstance(hints, dict) and hints:
            rows, points, spans = timeline(hints, self.owner.player.getTotalTime())
            for at, kind, _ in rows if _intro_enabled() else ():
                if kind == 'intro':
                    self.window.setProperty(Keys.INTRO_START, str((at + 999) // 1000))
                elif kind == 'after_intro':
                    self.window.setProperty(Keys.INTRO_END, str((at + 999) // 1000))
            self.window.setProperty(Keys.CHAPTERS, points)
            self.window.setProperty(Keys.MARKERS, spans)
        self._signal(self.video)
        self._refresh_decision()

    def _signal(self, video):
        props = self.rpc('Player.GetProperties', dict(playerid=video.player_id, properties=['currentaudiostream']))
        track = props.get('currentaudiostream') or {}
        badge = track_format(track.get('codec'), track.get('name'))
        self._require(video, self.scope)
        self.window.setProperty(Keys.AUDIO_BADGE, badge)

    def _episode(self, data):
        return episode_ref(data) and not video_queue(self.kodi)

    def _cancel_episode(self, *, closing=False):
        if self.changing:
            session = self.owner.session
            if closing and session.change:
                session.change.detached = True
            elif not closing:
                session.cancel_change()
            self.changing = None
            if self._ours():
                self._clear(Keys.PREPARING, Keys.EPISODE_STATUS)

    def _transport_active(self):
        # Kodi's topmost dialog includes its closing animation. IsActive
        # excludes it, but alone would include an OSD under another dialog.
        return (self.gui.getCurrentWindowDialogId() == 12901
                and self.kodi.getCondVisibility('Window.IsActive(videoosd)'))

    def _change_episode(self, direction):
        if self.changing or self.worker:
            return
        action = self.episode_actions.get(direction, 'retry')
        if action != 'retry':
            video, token = self.video, self.scope
            self._episode_destination(self.owner.session.current, action, lambda: self._require(video, token))
            return
        if not self.owner.session.change_episode(self.video.request, direction):
            self._reject('unavailable')
            return
        # A decoder may discover another subtitle while the viewer chooses
        # a version. Video.require rechecks the file, AV generation and visit.
        self.changing = direction, self.owner.last_seek[0]
        hint = ('正在加载上一集', 'Loading previous episode') if direction < 0 else ('正在加载下一集', 'Loading next episode')
        en = is_english()
        self.window.setProperty(Keys.EPISODE_STATUS, hint[en] + (' · Back to cancel' if en else ' · 返回取消'))
        self.window.setProperty(Keys.PREPARING, 'true')

    def _finish_episode(self):
        direction, seek = self.changing
        owner, video, token = self.owner, self.video, self.scope
        row = owner.session.current
        if row and row.state == 'ended':
            self._cancel_episode(closing=True)
            return
        if owner.session.change and row and (row.inactive or row.pending_stop):
            return

        def require():
            data = self._require(video, token)
            if (owner.last_seek[0] != seek or not self._transport_active()
                    or not self._episode(data) or self._leaving_osd()):
                raise ValueError('EPISODE_VISIT_CHANGED')

        if (not video or not self._ours()
                or self.window.getProperty(Keys.TAP_SCOPE) != token
                or not owner.host.check_profile() or owner.last_seek[0] != seek):
            self._cancel_episode()
            return
        result = owner.session.take_change()
        if not result:
            return
        self._cancel_episode()
        try:
            require()
        except (AttributeError, OSError, RuntimeError, ValueError):
            if result.candidate:
                owner.discard_episode(result.candidate)
            return
        if result.outcome == 'candidate':
            status = owner.open_next(result.candidate, direction=direction, require_current=require,
                                     proof=result.proof)
            if status in ('submitted', 'submission_unknown'):
                self.video = None
                if self.window.getProperty(Keys.TAP_SCOPE) == token and self.gui.getCurrentWindowDialogId() == 12901:
                    self.kodi.executebuiltin('Dialog.Close(videoosd)')
                if status == 'submission_unknown':
                    self._reject('pending')
            elif status != 'cancelled':
                self._reject('failed')
        elif result.outcome != 'cancelled':
            self._episode_failure(direction, result)

    def _episode_failure(self, direction, result):
        from lib.utils.player.next_source_picker import episode_action
        en = is_english()
        action, reason, label = episode_action(result, direction, self.owner.session.current.data, en)
        self.episode_actions[direction] = action
        hint = reason + (' · OK  ' if en else ' · 确定') + label
        self.window.setProperty(Keys.PREVIOUS_EPISODE if direction < 0 else Keys.NEXT_EPISODE, hint)

    def _episode_destination(self, row, action, require):
        from lib.utils.player.next_source_picker import episode_destination

        if action == 'login':
            # The explicit choice still needs the old grant. A successful
            # renewal retires it, so only the visit may outlive the exchange.
            require()
            require = self._login_visit(row)

        def navigate(destination):
            command, confirmed = destination
            if confirmed and not confirmed():
                return
            if self._visible('videoosd'):
                self.kodi.executebuiltin('Dialog.Close(videoosd)')
            self.kodi.executebuiltin(command)

        self._modal('episode', lambda dialog: episode_destination(self.owner, row, action, dialog, require),
                    navigate, require)

    def _login_visit(self, row):
        from bobbi_platform.standard_subtitle_ui import request_id
        from lib.utils.player.next_source_picker import current_view
        owner = self.owner
        generation = self.generation, owner.av_generation
        blocked = row.recovery.blocked  # A prior stop-after choice only blocks autoplay.
        video = self.video if row.state == 'playing' else None
        view = None if video else current_view(allow_home=True)

        def check(*, covered=False):
            if (not self._ours() or owner.closed or owner.host.stopping.is_set() or not owner.host.check_profile()
                    or owner.session.current is not row or generation != (self.generation, owner.av_generation)
                    or row.pending_stop or row.recovery.blocked != blocked or not owner.events.empty()
                    or self._leaving_osd()):
                raise ValueError('EPISODE_VISIT_CHANGED')
            if video:
                if (self.video is not video or self.window.getProperty(Keys.TAP_SCOPE) != self.scope
                        or not owner.player.isPlayingVideo() or owner.player.getPlayingFile() != video.path
                        or request_id(owner.player) != row.request_id
                        or not covered and self.gui.getCurrentWindowDialogId() != 12901):
                    raise ValueError('EPISODE_VISIT_CHANGED')
            elif not view or owner.player.isPlaying() or not covered and current_view(allow_home=True) != view:
                raise ValueError('EPISODE_VISIT_CHANGED')

        return check

    def _offer_episode(self, row):
        """After EOF, reuse the existing dialog worker. The result is single-use."""
        from lib.utils.player.next_source_picker import current_view, episode_action
        owner, session = self.owner, self.owner.session
        if not session.episode_view_current(row) or owner.player.isPlaying():
            row.recovery.episode = None
            return
        if not self._ours() or not row.recovery.expired and session.clock() - row.next_episode.ended_at < .25:
            return
        view = current_view(allow_home=True)
        if not view:
            return
        direction, result = row.recovery.episode
        row.recovery.episode = None
        picker, row.recovery.picker = row.recovery.picker, None
        if picker and picker.get('view') != view:
            session.answer_episode(row, direction, False)
            return
        en = is_english()
        action, title, label = episode_action(result, direction, row.data, en)
        options = [(action, label)]
        if action != 'browse':
            options.append(('browse', 'Episodes' if en else '查看分集'))
        options.append(('cancel', 'Back' if en else '返回'))

        def require():
            if (not self._ours() or owner.closed or not owner.host.check_profile()
                    or not session.episode_view_current(row) or owner.player.isPlaying()
                    or current_view(allow_home=True) != view):
                raise ValueError('EPISODE_OFFER_RETIRED')

        def choose(dialog):
            index = dialog.select(title, [text for _, text in options], 10000)
            return options[index][0] if type(index) is int and 0 <= index < len(options) else 'cancel'

        def answer(code):
            if code in ('retry', 'cancel'):
                session.answer_episode(row, direction, code == 'retry')
            else:
                self._episode_destination(row, code, require)

        self._modal('episode', choose, answer, require)

    def _tap(self, action, token):
        video = self.video
        require = lambda: self._require(video, token)
        data = require()
        player_id = video.player_id
        if action in _TRANSPORT:
            if not self._transport_active():
                return
            if video_queue(self.kodi):
                step_queue(_TRANSPORT[action] > 0, self.kodi, require)
                return
            if episode_ref(data):
                self._change_episode(_TRANSPORT[action])
                return
            action = 'chapter_next' if _TRANSPORT[action] > 0 else 'chapter_previous'

        def send(method, **kwargs):
            require()
            self.rpc('Player.' + method, dict(playerid=player_id, **kwargs))

        def jump(ms):
            if ms == 'bookmarks':
                require()
                self.kodi.executebuiltin('ActivateWindow(videobookmarks)')
            elif can_seek(self.owner.player, self.kodi, ms):
                send('Seek', value=seek_value(ms))
            else:
                raise ValueError('OSD_SEEK_RANGE')

        if action == 'resume':
            play_pause(self.kodi, send, toggle=False)
        elif action in ('audio_delay', 'subtitle_delay'):
            require()
            self.kodi.executebuiltin(_DELAY[action.split('_')[0]])
        elif action == 'find_subtitles':
            self._find_subtitles(require)
        elif action == 'tempo':
            if self.kodi.getCondVisibility('Player.TempoEnabled + !Player.Paused + !Player.Forwarding + !Player.Rewinding'):
                current = float(self.kodi.getInfoLabel('Player.PlaySpeed'))
                tempo = next((v for v in (1.0, 1.25, 1.5) if v > current + .005), 1.0)
                send('SetTempo', tempo=tempo)
        elif action == 'versions' and version_count(data):
            from bobbi_platform.osd_versions import prepare_version
            seconds = self.owner.player.getTime()
            original = deepcopy(data)
            self._modal(action,
                lambda dialog: prepare_version(self.owner.host, original, seconds, dialog, require),
                lambda candidate: submit_version(self.owner, candidate, require), require)
        elif self.kodi.getCondVisibility('Player.SeekEnabled'):
            if action == 'seek':
                self._modal('seek', numeric_target, jump, require)
            elif action in ('chapters', 'chapter_next', 'chapter_previous', 'skip_intro'):
                rows, _, _ = timeline(data.get('_osd'), self.owner.player.getTotalTime())
                if action == 'skip_intro':
                    if not _intro_enabled():
                        return
                    # The skin's seconds are presentation only. Recheck the
                    # observed clock against the actual edition's millisecond range.
                    marks = {kind: at for at, kind, _ in rows}
                    now = self.owner.player.getTime() * 1000
                    if marks.get('intro', float('inf')) <= now < marks.get('after_intro', 0):
                        jump(marks['after_intro'])
                elif action == 'chapters':
                    if rows:
                        self._modal('chapters', lambda dialog: _choose_chapter(dialog, rows), jump, require)
                    else:
                        jump('bookmarks')
                else:
                    serial = self.owner.last_seek[0]
                    target = step_chapter(action, self.owner.player, self.kodi, require, jump, rows)
                    if (target is not None and self.kodi.getCondVisibility('Player.Paused')
                            and self.kodi.getInfoLabel('Player.Process(videodecoder)').startswith('am-')):
                        self.chapter = PausedChapter(video, token, serial + 1, target, time.monotonic())

    def _check_chapter(self):
        check = self.chapter
        sample_again = False
        try:
            now = time.monotonic()
            if self.events or self.worker or not check.current(self.owner, self.kodi, now):
                return
            self._require(check.video, check.scope)
            actual = round(self.owner.player.getTime() * 1000)
            if actual - check.target < 1500:
                return
            if check.sample < 0:
                check.sample, check.sampled_at = actual, now
                sample_again = True
                return
            if abs(actual - check.sample) > 50:
                return
            if not check.current(self.owner, self.kodi, time.monotonic()):
                return
            self._require(check.video, check.scope)
            if self.chapter is check and self.owner.last_seek == (check.serial, check.target):
                self.rpc('Player.Seek', dict(playerid=check.video.player_id, value=seek_value(check.target)))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            pass  # A retired or changing item needs no action.
        finally:
            if self.chapter is check and not sample_again:
                self.chapter = None

    def _find_subtitles(self, require, *, panel=None):
        proof = observation(self.owner, self.rpc, subtitles=True)['proof']
        require()
        if panel:
            self.tracks = None
            self.kodi.executebuiltin('Dialog.Close(%d,true)' % panel)
        self.kodi.executebuiltin('RunScript(script.bobbi.opensubtitles,bobbi_context=' + proof + ')')

    def _open_tracks(self, kind, token):
        if self.window.getProperty(Keys.STREAM_PANEL) != token or not self._visible(WINDOWS[kind]):
            return
        if token == 'opening':
            # The last popover closed before the owner consumed its seed.
            # Mint a display nonce only, never a delayed player command.
            token = uuid4().hex
            self.window.setProperty(Keys.STREAM_PANEL, token)
        self.next_panel = uuid4().hex
        self.window.setProperty(Keys.NEXT_STREAM_PANEL, self.next_panel)
        self.tracks = None
        self._clear(*_TRACK)
        try:
            if self.video and self.scope and self.window.getProperty(Keys.TAP_SCOPE) == self.scope:
                self._require(self.video, self.scope)
            else:
                # Direct keymap opens are independent visits (e.g. Yatse).
                self.scope = ''
                self.video = Video.observe(self.owner, self.rpc, self.generation)
            self.track_revision = self.owner.stream_revision
            self.tracks = Tracks(self.rpc, self.window, kind, token, self.video, session=self.owner.session.current)
            self.tracks.publish(self._track_guard(self.tracks))
            self.track_due = time.monotonic() + _TRACK_CHECK_SECONDS
        except Exception:
            self._track_failed(token)
            raise

    def _track_failed(self, panel):
        if (self._ours() and self.window.getProperty(Keys.STREAM_PANEL) == panel
                and self.owner.host.check_profile()):
            self.tracks = None
            self._clear(*_TRACK)
            self.window.setProperty(Keys.FAILED_STREAM_PANEL, panel)
            self.window.setProperty(Keys.STREAM_PANEL_READ, panel)
            return True

    def _refresh_tracks(self, *, poll=False):
        tracks = self.tracks
        self.track_due = time.monotonic() + _TRACK_CHECK_SECONDS
        self.track_revision = self.owner.stream_revision
        try:
            if not self._visible(tracks.number):
                # An input dialog can cover an AVChange. Read the full table
                # on return, even when the selected index hasn't changed.
                self.track_revision = None
                return
            if (not self._ours() or self.window.getProperty(Keys.STREAM_PANEL) != tracks.panel
                    or self.window.getProperty(Keys.STREAM_VIEW) != tracks.view):
                return
            guard = self._track_guard(tracks)
            guard()
            changed = tracks.refresh(guard, poll=poll)
            if (changed and tracks.kind == 'audio' and self.scope
                    and self.window.getProperty(Keys.TAP_SCOPE) == self.scope):
                stream = tracks.selected_stream()
                self.window.setProperty(Keys.AUDIO_BADGE, track_format(stream.get('codec'), stream.get('name')))
        except Exception:
            self._track_failed(tracks.panel)

    def _track_guard(self, tracks):
        video = tracks.video
        def require():
            if (not self._ours() or self.tracks is not tracks or self.video is not video
                    or not self._visible(tracks.number) or self.window.getProperty(Keys.STREAM_PANEL) != tracks.panel):
                raise ValueError('OSD_PANEL_RETIRED')
            video.require(self.owner, self.generation)
        return require

    def _pick(self, action, token):
        tracks = self.tracks
        guard = self._track_guard(tracks)
        def require():
            guard()
            if self.window.getProperty(Keys.STREAM_VIEW) != token or tracks.view != token:
                raise ValueError('OSD_PANEL_UPDATED')
        try:
            require()
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            # A revoked account can predate the next owner tick. Expose the
            # footer fallback immediately, without touching a replacement.
            if (self._visible(tracks.number) and self.window.getProperty(Keys.STREAM_VIEW) == token
                    and self._track_failed(tracks.panel)):
                self._reject('changed')
            return

        def redraw(method, value):
            try:
                method(value, guard)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                if self._track_failed(tracks.panel):
                    self._reject('changed')

        if action in ('prev', 'next'):
            # Multiple repeats can arrive before a single frame has painted.
            # Consume only adjacent directions for this exact published page.
            delta = -1 if action == 'prev' else 1
            while self.events and self.events[0] in ('Pick.prev.' + token, 'Pick.next.' + token):
                delta += -1 if self.events.popleft().startswith('Pick.prev.') else 1
            redraw(tracks.turn, delta)
        elif action == 'filter':
            def accept(text):
                require()
                redraw(tracks.filter, text)
            self._modal('filter', lambda dialog: dialog.input(('查找轨道', 'Find track')[tracks.en]) or None,
                        accept, require)
        elif action == 'clear':
            redraw(tracks.filter, '')
        elif action == 'find' and tracks.kind == 'subtitle':
            self._find_subtitles(require, panel=tracks.number)
        elif action in ('delay', 'settings'):
            self.tracks = None
            self.kodi.executebuiltin('Dialog.Close(%d,true)' % tracks.number)
            self.video.require(self.owner, self.generation)
            self.kodi.executebuiltin((_DELAY if action == 'delay' else _SETTINGS)[tracks.kind])
        else:
            def manual_choice(target):
                require()
                row = self.owner.session.current
                if row and self.video.request == row.request_id:
                    # A verified manual pick can precede the first AV sample.
                    row.tracks.manual_choice(tracks.kind)
                    if row.tracks.opening or row.preparation.binding:
                        from lib.services.playback_history import watch_choice
                        watch_choice(row, tracks, target)
                # Retire the view before the setter. A lost reply must not
                # let queued OK presses dispatch the same command again.
                self.tracks = None
                self.owner.stream_revision += 1

            try:
                if not tracks.choose(action, manual_choice):
                    self._refresh_tracks()
                    self._reject('changed')
                    return
            except Exception:
                sent = self.tracks is None
                if self._track_failed(tracks.panel):
                    self._reject('pending' if sent else 'failed')
                return
            if (not self._ours() or self.video is not tracks.video
                    or self.window.getProperty(Keys.STREAM_PANEL) != tracks.panel
                    or not self._visible(tracks.number)):
                return
            try:
                tracks.video.require(self.owner, self.generation)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                self._track_failed(tracks.panel)
                return
            # The visit was consumed before the setter. Keep controls stable
            # until the dialog's own onunload clears the skin's view token.
            self.kodi.executebuiltin('Dialog.Close(%d,true)' % tracks.number)
            if tracks.kind == 'audio' and self.scope and self._visible('videoosd'):
                self._signal(self.video)
