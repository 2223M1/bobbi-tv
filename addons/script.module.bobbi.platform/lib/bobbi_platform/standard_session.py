"""Standard Kodi lifecycle, not a native receipt or an atomic player API.

All mutations run on the resident thread. Workers return data, never player
commands. A ListItem request property AND the observed file associate AV start;
an unassociated event only retires this request. No global stop/fullscreen loop.
"""
from copy import deepcopy
from dataclasses import dataclass, field
import re
from threading import Event, Thread
import time
from typing import Literal, Protocol
from uuid import uuid4

from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
from bobbi_core.next_episode_summary import NextPrompt, NextResolution, episode_ref, media, same_series
from bobbi_core.playback_completion import FileProgressCheckpoint, PlaybackClock
from bobbi_core.prepared_transport import PlaybackBinding
from bobbi_core.typed_ref import LibraryFile
from .playback import check_media


def matches_path(data, url):
    expected = str(data.get('url', '')).partition('|')[0]
    if isinstance(url, str) and url.partition('|')[0] == expected:
        return True
    if data.get('_mounted_path'):
        from bobbi_core.disc_media import playback_path
        from bobbi_core.library_contract import public_vfs_path
        try:
            return public_vfs_path(url) in (expected, playback_path(expected))
        except ValueError:
            return False
    return False


class _NextLookup(Thread):
    """One isolated resolver input. Only the resident consumes its result."""

    def __init__(self, owner, data, final, loader, cancelled, deadline=None):
        super().__init__(name='bobbi-standard-next', daemon=True)
        self.owner, self.data, self.final = owner, data, final
        self.loader, self.cancelled = loader, cancelled
        self.result, self.done, self.deadline = None, False, deadline
        self.detached = False
        self._asked = False

    def choose(self, prompt, labels, clock):
        if self._asked or self.cancelled():
            return None
        # Reserve one real UI interval. Subtract the unused portion immediately
        # so the caller cannot extend the network budget by answering quickly.
        self._asked = True
        began = clock()
        self.deadline += 15
        try:
            return prompt(labels)
        finally:
            self.deadline -= max(0, 15 - (clock() - began))

    @property
    def resolution(self):
        if self.result:
            return NextResolution('candidate', self.result)
        failure = self.data.get('_continuation_result')
        if isinstance(failure, NextResolution) and failure.outcome != 'candidate':
            return failure

    def run(self):
        try:
            self.result = self.loader(self.data, self.cancelled)
        except OSError:
            self.data['_continuation_result'] = NextResolution('offline')
        except Exception:
            self.data['_continuation_result'] = NextResolution('error')


@dataclass(slots=True, eq=False, repr=False)
class _Continuation:
    """One selection's preview, viewer decision and final EOF check."""

    candidate: dict | None = None
    return_version: tuple | None = None
    order: list | None = None
    prompt: NextPrompt | None = None
    choice: str | None = None
    auto_count: int | None = None  # None means a manual start.
    notice_at: float | None = None
    prefetch: bool | None = None
    settings_due: float = 0.
    attempts: int = 0
    retry_at: float = 0.
    resolution: NextResolution | None = None
    unverified: bool = False
    final: str | None = None
    ended_at: float | None = None

    def expired(self, now):
        return self.ended_at is not None and now - self.ended_at >= 20

    def offered(self, prompt):
        if self.choice:
            return self.choice
        return 'ask' if prompt.threshold and (self.auto_count or 0) >= prompt.threshold else 'auto'

    def allows(self, row, next_prompt):
        current, target = media(row.data), media(self.candidate)
        if current and target and not same_series(current, target):
            return False
        # Submitting a child is not proof that it started. A missing AV
        # callback must not let an unattended chain run without counting.
        if self.auto_count is not None:
            prompt = next_prompt()
            if not row.clock.av_started or (prompt.threshold and not current):
                return False
            if self.offered(prompt) == 'ask':
                self.choice = 'expired'
                return False
        return True

    def preview(self, row, session):
        now, policy = session.clock(), session.next_policy
        clock, data = row.clock, row.data
        remaining = clock.duration - clock.position
        if now >= self.settings_due or (self.prefetch is None and remaining <= 120):
            self.prompt = session.next_prompt() if episode_ref(data) and policy(False) else None
            if remaining <= 120 or self.prefetch is not None:
                self.prefetch = policy(True)
            self.settings_due = now + (5 if remaining <= 180 else 60)
        lead = self.prompt.lead(clock.duration) if self.prompt else 0
        if (self.candidate and clock.av_started and 0 < remaining <= lead
                and (not session.next_chapters or session.next_chapters(row))):
            # A lookup can finish late, or a seek can land inside the window.
            if self.notice_at is None or clock.position < self.notice_at:
                self.notice_at = clock.position
        else:
            self.notice_at = None
        # Reserve all but one attempt for a copy that finishes near EOF.
        if (remaining > max(120, lead) or self.attempts >= (1 if remaining > 120 else 5)
                or now < self.retry_at):
            return False
        if self.prefetch is None:
            self.prefetch = policy(True)
        return self.prefetch or bool(
            self.prompt and self.prompt.enabled and not data.get('_owned_next') and 'direct_source' not in data
            and (data.get('prepared_source_info_hash') or data.get('info_hash')))

    def needs_lookup(self, final):
        if self.resolution and self.candidate:
            return final  # Keep the file identity after an unsuccessful manual check, not a play permit.
        return (not self.candidate or self.candidate.get('_next_transport') == 'bt'
                or (final and self.candidate.get('_next_recheck')))

    def lookup_input(self, row, final, direction=None):
        # Only this lifecycle can mint final-scan state. Never inherit it
        # from a ListItem or a previous handoff.
        data = deepcopy({k: v for k, v in row.data.items() if not k.startswith('_continuation_')})
        if row.preparation.advance_request:
            data['_continuation_request_id'] = row.preparation.advance_request
        if direction is not None:
            data['_continuation_direction'] = direction
        if final:
            data['_continuation_final'] = True
            candidate = self.candidate if self.candidate and direction != -1 else {}
            if isinstance(candidate.get('video_context'), dict):
                data['_continuation_video_context'] = deepcopy(candidate['video_context'])
            if candidate.get('_catalog_next'):
                data['_continuation_direct_source'] = deepcopy(candidate['direct_source'])
            if candidate.get('_folder_series') or isinstance(candidate.get('_owned_source'), dict):
                from .owned_playback import next_selection_identity
                data['_continuation_owned_identity'] = next_selection_identity(candidate)
            if self.return_version and direction == self.return_version[0]:
                data['_continuation_owned_identity'] = self.return_version[1]
                data['_continuation_owned_return'] = True
            if direction is None:
                self.final = 'pending'
        elif not self.prefetch:
            data['_continuation_same_pack'] = True
        if direction is None:
            self.attempts += 1
        return data

    def accept(self, job, now):
        self.candidate = job.result
        self.resolution = None if self.candidate else job.resolution
        if self.resolution and self.resolution.outcome == 'confirmed_end':
            self.order = []
        elif '_continuation_order' in job.data:
            self.order = job.data['_continuation_order']
        if job.final:
            self.final = 'checked'
        self.retry_at = now + (5, 15, 30)[min(self.attempts - 1, 2)]

    @property
    def ready(self):
        return bool(not self.resolution and self.candidate and (self.final == 'checked' or not self.needs_lookup(True)))


@dataclass(slots=True, eq=False, repr=False)
class _SourceSelection:
    """The picker owns the transfer choice. Only inspection can bind a URL to a hash."""

    mode: Literal['default', 'local_bt', 'offline_115'] = 'default'
    retry_of: str | None = None
    retries: int = 0
    target: dict | None = None
    ticket: str = ''
    info_hash: str | None = None
    intent: dict | None = None
    origin: str | None = None
    verified_successor: bool = False
    magnet_projection: tuple | None = None

    def matches(self, digest):
        return (self.ticket == 'bt:' + digest
                or self.ticket.startswith('transport:') and self.info_hash == digest)

    def accepts_file(self, data):
        from bobbi_core.playback_request import torrent_file_identity
        from bobbi_core.torrent_subtitles import checked_context
        metadata = data.get('_torrent') or {}
        file = metadata.get('file') or {}
        digest = metadata.get('info_hash')
        identity = torrent_file_identity(digest, file.get('id'), file.get('path'), file.get('length'))
        checked_context(metadata, identity)
        return (not self.ticket.startswith('bt:') or self.ticket == 'bt:' + digest) and self.info_hash in (None, digest)

    def pin(self, intent):
        if self.intent is None:
            self.intent = deepcopy(intent)
        return self.intent == intent


@dataclass(slots=True, eq=False, repr=False)
class _Preparation:
    """Each request has at most one background preparation attempt."""

    binding: PlaybackBinding | None = None
    pending_history: tuple = ()  # Borrowed until registration, never part of a playback payload.
    state: Literal['open', 'closed', 'reserved', 'admitted'] = 'open'
    advance_request: str | None = None
    intent: dict | None = None

    def reserve(self, intent):
        self.intent = deepcopy(intent)
        if intent:
            self.state = 'reserved'
            if 'resource_id' in intent:
                self.advance_request = intent['request_id']

    def consume(self, body):
        if self.state != 'reserved' or not self.intent or self.intent != body.get('intent'):
            return False
        if body.get('method') != ('advance' if 'resource_id' in self.intent else 'prepare'):
            return False
        self.state = 'closed'  # Even a failed final check spends the grant.
        return True


class _TrackController(Protocol):
    def finish(self) -> None: ...
    def observe(self, owner, row) -> None: ...


@dataclass(slots=True, eq=False, repr=False)
class _Tracks:
    context: dict = field(default_factory=dict)
    candidate: dict | None = None
    controller: _TrackController | None = None
    opening: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    precise: dict = field(default_factory=dict)
    replacement: tuple[str, dict] | None = None
    manual_audio: bool = False
    manual_subtitle: bool = False

    def manual_choice(self, kind):
        self.pending.pop(kind, None)
        if kind == 'audio':
            self.manual_audio = True
        elif kind == 'subtitle':
            self.manual_subtitle = True
            if self.controller:
                self.controller.finish()


@dataclass(slots=True, eq=False, repr=False)
class _Recovery:
    picker: dict | None = None
    blocked: bool = False
    expired: bool = False
    failure: str | None = None
    step: int | None = None  # Only a staged episode has an adjacent-episode recovery.
    episode: tuple[int, NextResolution] | None = None

    def block(self):
        self.picker = None
        self.episode = None
        self.blocked = True


@dataclass(slots=True)
class _EarlyTerminal:
    kind: str
    revision: tuple | None
    at: float
    position: float

    def current(self, now, revision, clock):
        # A stop veto lasts for the request. An early end expires on motion,
        # a new stream, or loss of the end evidence that correlated it.
        return self.kind != 'ENDED' or (
            revision == self.revision and 0 <= now - self.at <= 3 and self.position == clock.position
            and clock.awaiting_idle(now, revision))


@dataclass(slots=True, eq=False, repr=False, kw_only=True)
class PlaybackRequest:
    """Private to the resident, one instance per generation. Only data crosses the media boundary."""

    request_id: str
    account: dict
    generation: int
    selected_at: float
    cancel: Event = field(default_factory=Event)
    state: Literal['selected', 'submitted', 'playing', 'ended', 'continued', 'retired'] = 'selected'
    data: dict = field(default_factory=dict)
    clock: PlaybackClock | None = None
    pending_stop: _EarlyTerminal | None = None
    inactive: bool = False
    history_error: bool = False
    facts_av: int | None = None
    replacing_video: tuple[str, int, int] | None = None
    switch_stopped: int | None = None
    source: _SourceSelection = field(default_factory=_SourceSelection)
    preparation: _Preparation = field(default_factory=_Preparation)
    tracks: _Tracks = field(default_factory=_Tracks)
    recovery: _Recovery = field(default_factory=_Recovery)
    next_episode: _Continuation = field(default_factory=_Continuation)
    directory: LibraryFile | None = None

    def submit(self, data, now, *, expected_av, trace):
        self.data = deepcopy(data)
        if data.get('_pan_file') or data.get('_directory_relative') or '_folder_series' in data:
            from bobbi_core.directory_episode import bind
            bind(self.data)
        # Only the resident's onAVStarted + checked player read can add facts.
        self.data.pop('_file_start_observation', None)
        self.data.pop('_file_track_choices', None)
        self.data.pop('_file_history_sequence', None)
        if self.source.mode == 'offline_115' and data.get('prepared_resource_id'):
            # The picker owns just the manual transfer. A prepared video may
            # qualify separately after its own matched, advancing AV samples.
            self.preparation.state = 'open'
        exact_file = data.get('_pan_file') and data.get('_file_history') and data.get('selection_policy') == 'exact'
        self.directory = LibraryFile.for_playback(data)
        self.clock = PlaybackClock(submitted_at=now, expected_av=expected_av,
            rolling=self.rolling_episode, trace=trace,
            checkpoint=FileProgressCheckpoint() if exact_file or self.directory else None)
        self.state = 'submitted'

    @property
    def rolling_episode(self):
        return (self.data.get('mode') in ('tv', 'anime', 'episode')
                and bool(self.data.get('prepared_resource_id') or self.data.get('resolved_backend') == 'local_torrserver'))

    @property
    def rolling_started(self):
        return (self.state == 'playing' and self.clock.av_started and self.clock.confirmed
                and self.clock.live and not self.pending_stop)


class StandardSession:
    START_TIMEOUT = 20

    def __init__(self, accounts, history=lambda data: None, next_loader=None,
                 open_next=lambda data: None, clock=time.monotonic, *, paused=lambda: False,
                 observer=None, next_policy=lambda prefetch: True, next_prompt=NextPrompt, trace=None,
                 next_chapters=None, discard=None):
        self.accounts, self.history = accounts, history
        self.next_loader, self.open_next, self.clock = next_loader, open_next, clock
        self.paused = paused
        self.observer = observer
        self.trace = trace
        self.next_policy = next_policy
        self.next_prompt = next_prompt
        self.next_chapters = next_chapters
        self.current: PlaybackRequest | None = None
        self.generation = 0
        self.worker: _NextLookup | None = None
        self.change: _NextLookup | None = None
        self.discard = discard
        self.closed = False

    def trace_event(self, row, event, at=None):
        if self.trace and row.data.get('_torrent'):
            try:
                elapsed = (self.clock() if at is None else at) - row.selected_at
                self.trace(row.request_id, event, round(1000 * elapsed))
            except Exception:
                pass  # Local diagnostic output can never control playback.

    def _emit_observation(self, event, row, **extra):
        if self.observer is None or not row:
            return
        payload = dict(
            event=event,
            request_id=row.request_id,
            generation=row.generation,
            account=deepcopy(row.account),
            position=row.clock.position,
            duration=row.clock.duration,
            observed_clock=row.clock.has_progress,
            paused=row.clock.paused,
            data=deepcopy(row.data),
        )
        payload.update(extra)
        try:
            self.observer(payload)
        except Exception:
            pass

    def current_request(self, request):
        row = self.current
        return bool(not self.closed and row and row.request_id == request
                    and not row.cancel.is_set() and self.accounts.is_current(row.account))

    @property
    def handoff_pending(self):
        """Owner-side presentation hint. Never probe accounts or start a lookup."""
        row = self.current
        if not row or self.closed or row.cancel.is_set():
            return False
        if row.state == 'ended':
            # EOF can outlive a negative final lookup until NEXT_DEADLINE.
            return bool(row.next_episode.candidate or self.worker and self.worker.owner is row.next_episode)
        return row.state in ('selected', 'submitted')

    def next_summary(self):
        from bobbi_core.next_episode_summary import project, envelope
        row = self.current
        if (not row or row.state != 'playing' or row.inactive
                or not self.current_request(row.request_id)):
            return None
        episode, clock = row.next_episode, row.clock
        complete = episode.order == []
        summary = project(row.data, episode.candidate, preparing=bool(
            self.worker and self.worker.owner is episode and self.worker.deadline is None),
            resolution=NextResolution('confirmed_end') if complete else episode.resolution)
        result = envelope(summary, 'standard', dict(request_id=row.request_id,
            generation=row.generation), row.account, row.generation)
        if episode.prompt and not complete and summary['current_media_ref'] and not row.pending_stop:
            result['choice'] = episode.offered(episode.prompt)
            if (result['choice'] != 'stop' and episode.notice_at is not None and clock.av_started and clock.live
                    and summary['reason_code'] in ('FINAL_CHECK_REQUIRED', 'SAME_RELEASE_PREPARED')):
                stage = episode.prompt.card(clock.position, clock.duration, episode.notice_at)
                if stage:
                    result['card'] = stage
        return result

    def can_decide_next(self, request, revision, *, stop=False):
        row = self.current
        return bool(row and row.state == 'playing' and request == row.request_id
                    and not row.inactive and not row.pending_stop
                    and (stop or row.clock.live) and row.clock.revision == revision
                    and row.next_episode.prompt and row.next_episode.order != [])

    def decide_next(self, request, choice, revision):
        """One explicit OSD decision. No stop, seek or handoff on this path."""
        # An already open menu can still cancel autoplay during a pause.
        if (not self.can_decide_next(request, revision, stop=choice == 'stop')
                or not self.current_request(request) or not self.next_policy(False)):
            return False
        row = self.current
        episode = row.next_episode
        offered = episode.offered(episode.prompt)
        if choice in ('stop', 'confirmed') and offered == choice:
            return True  # A repeated OK from this visit cannot change the decision.
        if choice == 'stop':
            self._discard_candidate(episode)
            row.recovery.block()
        elif choice == 'confirmed' and offered == 'ask':
            if not row.clock.av_started or self.paused():
                return False
        else:
            return False
        episode.choice = choice
        return True

    def _allows_next(self, row):
        episode = row.next_episode
        return (episode.choice not in ('stop', 'expired') and self.next_policy(False)
                and episode.allows(row, self.next_prompt))

    def recovery_order(self, row):
        """Only a completed, empty final lookup can lead to a manual picker."""
        episode = row.next_episode
        if (row is self.current and row.state == 'ended' and episode.final == 'checked'
                and not episode.candidate and self.clock() - episode.ended_at >= .25):
            return {} if episode.order is None else {'following': deepcopy(episode.order)}

    def _offer_episode(self, row, result, direction=1):
        """An idle viewer gets one action, without reusing a playback grant."""
        if result.outcome in ('cancelled', 'confirmed_end') or not episode_ref(row.data):
            self.retire('CONTINUITY_UNAVAILABLE')
            return
        self._discard_candidate(row.next_episode)
        row.next_episode.final = 'offered'
        row.recovery.episode = direction, result

    def episode_view_current(self, row):
        """An expired start may only offer navigation, never another submission."""
        if not row or row is not self.current or self.closed:
            return False
        if row.recovery.expired:
            return (row.state == 'retired' and not row.recovery.blocked
                    and self.clock() - row.clock.submitted_at < 2 * self.START_TIMEOUT
                    and self.accounts.is_current(row.account))
        return self.current_request(row.request_id)

    def answer_episode(self, row, direction, retry):
        if (row is not self.current or row.state != 'ended' or row.next_episode.final != 'offered'
                or self.change or not self.current_request(row.request_id)):
            return False
        if not retry or row.next_episode.expired(self.clock()) or not self._verified_for_next(row):
            self.retire('CONTINUITY_UNAVAILABLE')
            return False
        row.next_episode.ended_at = self.clock()
        self.change = self._lookup(row, True, direction)
        return True

    def _discard_candidate(self, episode):
        candidate, episode.candidate = episode.candidate, None
        if candidate and self.discard:
            self.discard(candidate)

    def retire(self, reason='SUPERSEDED'):
        row = self.current
        if row:
            self.cancel_change()
            row.preparation.pending_history = ()
            row.tracks.replacement = None
            row.recovery.episode = None
            if reason != 'UNCONFIRMED_START':
                row.recovery.picker = None
            row.cancel.set()
            self._discard_candidate(row.next_episode)
            if row.state in ('submitted', 'playing'):
                self.trace_event(row, reason)
            if row.state == 'playing':
                self._save(row, reason)
                self._emit_observation('TERMINAL', row, reason=reason)
            row.state = 'retired'

    def _selection(self, request, account):
        if self.closed:
            raise RuntimeError('STANDARD_SESSION_CLOSED')
        if not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request):
            raise ValueError('STANDARD_REQUEST_REQUIRED')
        self.accounts.require_current(account, authenticated=False)
        return PlaybackRequest(request_id=request, account=deepcopy(account),
            generation=self.generation + 1, selected_at=self.clock())

    def _activate(self, row):
        self.retire()
        self.generation, self.current = row.generation, row

    def select(self, request, account):
        self._activate(self._selection(request, account))
        return dict(request_id=request, generation=self.generation)

    def stage_episode(self, data, *, expected_av, direction=None):
        """Prepare a file, including its one-use receipts, without retiring the viewer's current movie."""
        check_media(data)
        child = self._selection(data['request_id'], data['_account'])
        child.recovery.step = direction or 1
        parent = self.current
        if parent and parent.account == child.account and (parent.data.get('_owned_source') or parent.data.get('_folder_series')):
            from .owned_playback import next_selection_identity
            child.next_episode.return_version = (-(direction or 1), next_selection_identity(parent.data))
        if direction is None:
            child.next_episode.auto_count = 0
            if (parent and parent.state == 'continued' and parent.account == child.account
                    and parent.next_episode.choice != 'confirmed'
                    and same_series(media(parent.data), media(data))):
                child.next_episode.auto_count = parent.next_episode.auto_count or 0
        child.submit(data, self.clock(), expected_av=expected_av, trace=bool(self.trace and data.get('_torrent')))
        return child

    def select_successor(self, child):
        """Handoff.ready runs once, after ListItem construction and final checks."""
        if self.closed or child.generation != self.generation + 1 or child.cancel.is_set():
            return False
        self.accounts.require_current(child.account, authenticated=False)
        parent = self.current
        if (parent and parent.account == child.account and parent.preparation.binding
                and child.preparation.binding and same_series(media(parent.data), media(child.data))):
            child.tracks.precise, parent.tracks.precise = parent.tracks.precise, {}
        self._activate(child)
        self.trace_event(child, 'REGISTERED', child.clock.submitted_at)
        return self.current_request(child.request_id)

    def register(self, request, data, *, expected_av=0):
        check_media(data)
        row = self.current
        if not self.current_request(request) or row.state != 'selected':
            return {'accepted': False}
        if data.get('request_id') != request or data.get('_account') != row.account:
            raise ValueError('STANDARD_SELECTION_CHANGED')
        row.submit(data, self.clock(), expected_av=expected_av, trace=bool(self.trace and data.get('_torrent')))
        self.trace_event(row, 'REGISTERED', row.clock.submitted_at)
        return {'accepted': True}

    def can_select_after_login(self, generation):
        # A completed or cancelled newer selection also invalidates the old
        # QR window. Never retire another request to resume the older one.
        return (type(generation) is int and generation == self.generation and not self.closed
                and (self.current is None or self.current.state == 'retired'))

    def can_retry_source(self, body):
        """A single foreground retry may replace only its unsubmitted parent."""
        prior = self.current
        return (set(body) == {'operation', 'request_id', 'account', 'retry_of'}
                and self.current_request(body['retry_of']) and self.current is prior and prior.state == 'selected'
                and prior.account == body['account'] and prior.source.mode != 'offline_115'
                and prior.source.retries < 3 and body['request_id'] != prior.request_id
                and isinstance(body['request_id'], str) and bool(re.fullmatch('[0-9a-f]{32}', body['request_id'])))

    @staticmethod
    def _allow_offline_selection(row, body):
        """Pin one explicit pre-play choice. A retry cannot change its file or media."""
        from bobbi_core.source_intent import checked_body
        intent = body.get('intent')
        if body.get('method') in ('manual_magnet', 'magnet_status', 'magnet_retry'):
            from bobbi_core.manual_magnet import authorize
            return authorize(row, intent, status=body['method'] != 'manual_magnet')
        if (row.state != 'selected' or body.get('method') != 'prepare_selected'
                or not isinstance(intent, dict) or intent.get('purpose') != 'manual'
                or intent.get('request_id') != row.request_id):
            return False
        try:
            _, selected, source = checked_body(intent)
        except (ValueError, TypeError):
            return False
        if selected['torrent_file_id'] < 1 or not row.source.matches(source):
            return False
        original = row.source.intent
        if (original and original.get('source_info_hash') == source
                and original['media'] == intent['media'] and 'selected' not in original):
            # A retired BT mapping needs stronger evidence. Pin the exact
            # file and close the previous cloud-only grant before validation.
            row.source.intent = None
        return row.source.pin(intent)

    def _rolling_intent(self, row, request):
        """Recheck the resident's resolved file and current opt-in at admission."""
        from bobbi_core.preparation_client import advance_intent, playback_intent
        if (not row.rolling_started or row.source.mode == 'local_bt' or not row.account.get('authenticated')
                or self.next_policy(True) is not True):
            return None
        data = row.data
        if not data.get('prepared_resource_id'):
            if row.source.mode == 'offline_115' or not self._verified_local_torrent(row):
                return None
            return playback_intent(data)
        from bobbi_core.prepared_transport import verified_playback
        if not verified_playback(row):
            return None
        # Echo only the qualification claimed from this host's resolve lane.
        # The ledger recomputes it before accepting a new window.
        intent = advance_intent(data, request_id=request, qualification=row.preparation.binding.qualification)
        if not intent or row.source.mode != 'offline_115':
            return intent
        if not row.source.matches(intent['source_info_hash']):
            return None
        # A cached exact hit need not have sent a transfer. If the picker did
        # pin one, a later resolve cannot silently switch files or episodes.
        original = row.source.intent
        if original:
            media = original['media']
            if (original.get('selected') != data['video_context']['selected'] or media['kind'] != 'tv'
                    or intent['media_id'] != 'tmdb:tv:{}:s{}:e{}'.format(
                        media['tmdb_id'], media['season'], media['episode'])):
                return None
        return intent

    def reserve_preparation(self, row):
        """One attempt per playback. A prepared episode needs its own request ID."""
        if row is not self.current or row.preparation.state != 'open':
            return None
        row.preparation.state = 'closed'
        if not self.current_request(row.request_id):
            return None
        if not row.rolling_episode:
            from bobbi_core.preparation_client import playback_intent
            return playback_intent(row.data)
        request = uuid4().hex if row.data.get('prepared_resource_id') else row.request_id
        intent = self._rolling_intent(row, request)
        row.preparation.reserve(intent)
        return intent

    def admitted_rolling(self, row):
        """Discovery may only read back the still-current, already spent grant."""
        if (not row or row is not self.current or row.preparation.state != 'admitted'
                or not self.current_request(row.request_id) or not row.rolling_episode):
            return None
        request = row.preparation.advance_request or row.request_id
        intent = self._rolling_intent(row, request)
        return intent if intent == row.preparation.intent else None

    def preparation_current(self, body, player_current=None):
        from bobbi_core.preparation_client import playback_intent
        row = self.current
        if not row or row.account != body.get('account') or not self.current_request(row.request_id):
            return False
        if body.get('method') in ('prepare', 'advance') and row.rolling_episode:
            grant = row.preparation
            if not grant.consume(body) or (player_current and not player_current(row)):
                return False
            if self._rolling_intent(row, grant.intent['request_id']) != grant.intent:
                return False
            grant.state = 'admitted'
            return True
        if row.source.mode == 'offline_115':
            return self._allow_offline_selection(row, body)
        if (body.get('method') != 'prepare' or row.source.mode == 'local_bt' or row.state != 'playing'
                or not row.clock.has_progress or row.data.get('prepared_resource_id')):
            return False
        target = playback_intent(row.data)
        return bool(target and target == body.get('intent'))

    def torrent_ticket(self, body, check_profile):
        """Bind one selection to a torrent. A download gains a hash only after inspection."""
        operation = body['operation']
        request, chosen = body.get('request_id'), body.get('selection_identity')
        if (not self.current_request(request) or not isinstance(chosen, str)
                or not re.fullmatch('bt:[0-9a-f]{40}|transport:[0-9a-f]{64}', chosen)):
            return {}
        row = self.current
        target = row.source.target
        if target and target['selection_identity'] != chosen:
            return {}
        if operation == 'torrent_reserve' and row.state == 'selected':
            if row.source.ticket and row.source.ticket != chosen:
                return {}
            row.source.ticket = chosen
            if chosen.startswith('transport:') and row.source.mode != 'offline_115':
                # Local URL playback grants no later right to share the swarm.
                row.source.mode = 'local_bt'
                row.preparation.state = 'closed'
        if row.source.ticket != chosen or row.state not in ('selected', 'submitted'):
            return {}
        if operation == 'torrent_bind':
            from bobbi_core.public_torrent import valid_binding
            if (not valid_binding(body) or row.source.mode != 'offline_115' or not target
                    or target['info_hash'] and target['info_hash'] != body['info_hash']
                    or row.state != 'selected' or row.generation != body['generation']
                    or not check_profile()):
                return {}
            # Once inspected, neither the hash nor the byte budget can change.
            # Legacy hash-only bindings remain read-only for manual_magnet.
            if row.source.info_hash is not None:
                if (row.source.info_hash != body['info_hash']
                        or target.get('release_bytes') != body.get('release_bytes')):
                    return {}
            else:
                row.source.info_hash = body['info_hash']
                if 'release_bytes' in body:
                    target['release_bytes'] = body['release_bytes']
        proof = {'source_info_hash': row.source.info_hash} if row.source.info_hash is not None else {}
        return dict(request_id=request, generation=row.generation, state=row.state,
                    selection_identity=chosen, account=deepcopy(row.account), **proof)

    def dispatch(self, body):
        operation = body.get('operation')
        if operation == 'login_checkpoint':
            return {'generation': self.generation} if self.can_select_after_login(self.generation) else {}
        if operation == 'select':
            if 'after_login' in body and not self.can_select_after_login(body['after_login']):
                return {}
            if 'retry_of' in body and not self.can_retry_source(body):
                return {}
            offline = body.get('offline_115') is True
            if 'offline_target' in body:
                from bobbi_core.public_torrent import valid_pick_target
                if not offline or not valid_pick_target(body['offline_target']):
                    raise ValueError('OFFLINE_SOURCE_INVALID')
            if offline:
                from bobbi_core.account_scope import validate_snapshot
                validate_snapshot(body['account'], authenticated=True)
            retries = self.current.source.retries + 1 if 'retry_of' in body else 0
            result = self.select(body['request_id'], body['account'])
            if offline or body.get('local_bt') is True or 'retry_of' in body:
                # The pre-play transfer belongs to the picker. A retry may
                # read a direct share, but never grants cloud preparation.
                row = self.current
                row.source.mode = 'offline_115' if offline else 'local_bt'
                row.source.target = deepcopy(body.get('offline_target'))
                row.source.retry_of = body.get('retry_of')
                row.source.retries = retries
                row.preparation.state = 'closed'
            return result
        if operation == 'register':
            return self.register(body['request_id'], body['data'])
        if operation == 'current':
            return {'current': self.current_request(body['request_id'])}
        if operation == 'cancel':
            if self.current and self.current.request_id == body['request_id']:
                self.current.recovery.picker = None
            if not self.current_request(body['request_id']):
                return {'cancelled': False}
            self.retire('CANCELLED')
            return {'cancelled': True}
        if operation == 'preparation_current':
            return self.preparation_current(body)
        if operation == 'snapshot':
            row = self.current
            data = row.data if row else {}
            return {'adapter': 'standard', 'desired': (dict(request_id=row.request_id,
                cancelled=not self.current_request(row.request_id),
                file_evidence=data.get('file_evidence', 'UNVERIFIED')) if row else None)}
        raise ValueError('STANDARD_OPERATION_UNKNOWN')

    def observe(self, request, url, position, duration, *, revision=None, av_started_at=None, av_generation=0):
        if not self.current_request(request):
            return False
        row = self.current
        data = row.data
        # Kodi may remove transport options from getPlayingFile, not the path.
        if not url or not matches_path(data, url):
            return False
        if row.state not in ('submitted', 'playing'):
            return False
        first = row.state == 'submitted'
        now = self.clock()
        clock = row.clock
        was_confirmed, had_progress = clock.confirmed, clock.has_progress
        started = clock.match_av(av_started_at, av_generation)
        if clock.expected_av and not clock.av_started:
            # During Player.play() Kodi can already expose the new ListItem
            # and path while getTime() and Stop still belong to the old file.
            # Keep the startup deadline and the old callback association.
            return False
        row.state = 'playing'
        observed, trigger, checkpoint = clock.sample(
            now, position, duration, paused=bool(self.paused()), revision=revision, first=first)
        if clock.confirmed and not was_confirmed:
            self.trace_event(row, 'CLOCK_ADVANCING', now)
        if first:
            self.trace_event(row, 'MATCHED_VIDEO', now)
        if observed and not had_progress:
            self._save(row, 'STARTED')
        if first:
            self._emit_observation('AV_START', row, observed_clock=observed)
        elif trigger:
            self._emit_observation('PROGRESS', row, trigger=trigger, observed_clock=observed)
        if row is not self.current or row.cancel.is_set():
            return False  # A callback retired this generation while publishing.
        if checkpoint:
            self._save(row, 'PROGRESS')  # Keep file sequence advancement after observer delivery.
        if started:
            if row.next_episode.auto_count is not None:
                row.next_episode.auto_count += 1
            self.trace_event(row, 'AV_STARTED', av_started_at)
        return True

    def observe_other(self, request, url):
        """Only a successfully read, nonempty foreign item proves takeover.

        Missing observations during open/seek are not user intent. Pending new
        selections can also still see the old video while resolution finishes.
        """
        row = self.current
        if not row or row.state not in ('submitted', 'playing', 'ended') or not url:
            return False
        if not matches_path(row.data, url) or (request and request != row.request_id):
            if row.state == 'submitted':
                # The old video may still be closing. It cannot cancel this
                # submission, but an ambiguous transition cannot open a dialog.
                row.recovery.block()
                return False
            if not self.current_request(row.request_id):
                return False
            self.retire('EXTERNAL_PLAYBACK')
            return True
        return False

    def terminal(self, request, kind, playing=False, *, revision=None):
        row = self.current
        # The owner has already matched the callback's request and generation.
        # A stop can still dismiss a pending dialog after a credential renewal.
        if kind == 'STOPPED' and row and row.request_id == request and row.generation == self.generation:
            row.recovery.block()
        if not self.current_request(request):
            return False
        now = self.clock()
        if playing:
            if row.state == 'playing' and (kind in ('STOPPED', 'ERROR')
                    or not row.pending_stop and kind == 'ENDED' and row.clock.awaiting_idle(now, revision)):
                row.pending_stop = _EarlyTerminal(kind, revision, now, row.clock.position)
            return False
        pending, row.pending_stop = row.pending_stop, None
        if pending and kind == 'ENDED' and pending.kind != 'ENDED':
            kind = pending.kind
        if row.state == 'ended' and kind in ('STOPPED', 'ERROR'):
            term_reason = 'STOP' if kind == 'STOPPED' else 'ERROR'
            self.retire(term_reason)
            self._save(row, term_reason)
            return False
        if row.state != 'playing':
            return False
        # Standard Ended can also mean an early read failure. A recent observed
        # end position is required; a percent threshold alone is not EOF.
        natural = kind == 'ENDED' and row.clock.at_end(now, revision)
        skipped = bool(kind == 'ENDED' and row.clock.skipped_tail(now, revision) and episode_ref(row.data))
        reason = 'NATURAL_EOF' if natural else ('STOP' if kind == 'STOPPED' or skipped else 'ERROR')
        ask = (kind == 'ENDED' and not natural and not skipped and row.clock.confirm_tail(now, revision)
               and episode_ref(row.data) and self._allows_next(row) and self._verified_for_next(row))
        handoff = natural or skipped
        self.trace_event(row, 'EARLY_END' if kind == 'ENDED' and not handoff else reason)
        row.state = 'ended' if handoff or ask else 'retired'
        if handoff or ask:
            row.next_episode.ended_at = now
            if ask:
                self._offer_episode(row, NextResolution('error', detail='confirm_tail'))
        else:
            self._discard_candidate(row.next_episode)
        self._save(row, reason)
        self._emit_observation('TERMINAL', row, reason=reason)
        if not handoff and not ask:
            row.cancel.set()
            self.cancel_change()
        return natural

    def _save(self, row, reason):
        clock = row.clock
        if not clock.has_progress:
            return  # A matched item without a clock is not position zero.
        if row.directory:
            if not clock.av_started:
                return
            # No authenticated paths, proxy ports or STRM targets on disk.
            data = dict(directory_key=row.directory.key)
        elif row.data.get('_mounted_path'):
            return
        else:
            if row.data.get('_pan_file'):
                row.data['_file_history_sequence'] = row.data.get('_file_history_sequence', 0) + 1
            data = deepcopy(row.data)
        if (data.get('resolved_backend') == 'cloud_magnet_115'
                or data.get('prepared_resource_id') and str(data.get('url', '')).startswith(('http:', 'https:'))):
            # Reopen from the original resource. A signed CD2 address is ephemeral.
            data.pop('url', None)
        if row.source.origin is not None:
            data['url'] = row.source.origin  # The seek port dies with this playback.
        data.pop('_share_selection', None)
        data.update(current_time=clock.position, total_time=clock.duration,
            progress=100 * clock.position / clock.duration,
            terminal_reason=reason, completed=reason == 'NATURAL_EOF',
            lifecycle_evidence='standard-kodi-observation')
        try:
            if self.history(data) is False:
                row.history_error = True
        except Exception:
            # Persistence failure cannot kill the resident player observer.
            row.history_error = True

    @staticmethod
    def _verified_local_torrent(row):
        """The observed URL and file must belong to this resident's selection."""
        from bobbi_core.playback_request import local_stream_path, selected_torrent_identity
        from bobbi_core.prepared_transport import exact_local_request
        data = row.data
        if (not exact_local_request(row) or data.get('file_evidence') != 'AUTO_VERIFIED_FILE'
                or not selected_torrent_identity(data)):
            return False
        source, ticket = data['info_hash'], row.source.ticket
        transport = (isinstance(ticket, str) and ticket.startswith('transport:')
                     and (row.source.mode == 'local_bt' or row.source.info_hash == source))
        if not (row.source.verified_successor is True or ticket == 'bt:' + source or transport):
            return False
        if local_stream_path(data):
            return True
        # The paired local helper omits the path, but fixes the endpoint and
        # uses the exact inspected file ID. A configured backend names the file.
        from .torrserver import ENDPOINT
        return data.get('url') == f'{ENDPOINT}/stream?link={source}&index={data["file_id"]}&play'

    def _verified_for_next(self, row):
        data = row.data
        if data.get('prepared_resource_id'):
            from bobbi_core.prepared_transport import verified_playback
            return verified_playback(row)
        if data.get('resolved_backend') == 'local_torrserver':
            return self._verified_local_torrent(row)
        return True

    def _lookup(self, row, final, direction=None):
        episode, stop, account = row.next_episode, row.cancel, row.account
        data = episode.lookup_input(row, final, direction)
        deadline = self.clock() + self.START_TIMEOUT if direction else None

        def interrupted():
            if stop.is_set():
                return True
            if direction:
                change = self.change
                return change is None or change.data is not data or self.clock() >= change.deadline
            return self.change is not None or episode.choice == 'stop' or episode.expired(self.clock())

        def cancelled():
            return interrupted() or not self.accounts.is_current(account)

        cancelled.interrupted = interrupted  # Tight network loops need no registry read per chunk.
        job = _NextLookup(episode, data, final, self.next_loader, cancelled, deadline)
        if direction:
            cancelled.choose = lambda prompt, labels: job.choose(prompt, labels, self.clock)
        return job

    def _start_lookup(self, job):
        self.worker = job
        self.worker.start()

    def change_episode(self, request, direction):
        """Reserve one foreground check, even when autoplay and prefetch are off."""
        row = self.current
        if (direction not in (-1, 1) or not self.next_loader or self.change
                or not self.current_request(request) or row.state != 'playing'
                or row.pending_stop or row.inactive or not row.clock.av_started
                or not episode_ref(row.data) or not self._verified_for_next(row)):
            return False
        self.change = self._lookup(row, True, direction)
        if not self.worker:
            self._start_lookup(self.change)
        return True

    def cancel_change(self):
        job, self.change = self.change, None
        if job and job.done and job.result and self.discard:
            self.discard(job.result)

    def take_change(self):
        """Called after the OSD drains Back and other queued inputs."""
        job, row = self.change, self.current
        if job and not job.done and self.clock() < job.deadline:
            return None  # tick() already checks the account while the resolver runs.
        if (not job or not row or row.next_episode is not job.owner or row.state not in ('playing', 'ended')
                or row.pending_stop or row.state == 'playing' and row.inactive or not self.current_request(row.request_id)):
            self.cancel_change()
            return NextResolution('cancelled')
        result = job.resolution or NextResolution('error', detail='unavailable')
        if self.clock() >= job.deadline:
            self.cancel_change()
            result = NextResolution('offline', detail='timeout')
        elif result.candidate and (not same_series(episode_ref(row.data), episode_ref(result.candidate))
                or result.candidate.get('_account') != row.account or not self._verified_for_next(row)):
            self.cancel_change()
            result = NextResolution('error', detail='identity_changed')
        if result.outcome not in ('candidate', 'cancelled') and job.data['_continuation_direction'] == 1:
            episode = row.next_episode
            episode.resolution = result
            episode.notice_at = None
            if result.outcome == 'confirmed_end' or job.data.get('_continuation_order') == []:
                self._discard_candidate(episode)
                episode.order = []
        self.change = None
        return result

    def _advance_change(self, row, playing):
        job = self.change
        if (row.pending_stop and row.pending_stop.kind != 'ENDED'
                or row.state == 'playing' and self.clock() >= job.deadline and (row.inactive or job.detached)):
            self.cancel_change()
            return
        if row.state == 'playing' and job.detached and not row.inactive and not row.pending_stop:
            self.cancel_change()
            return
        if row.state == 'playing' and (row.inactive or row.pending_stop):
            return
        if not self.worker and not job.done and not job.cancelled():
            self._start_lookup(job)
        # Normally the OSD consumes the result after processing Back. If the
        # player closed it at EOF, keep the accepted direction instead of
        # starting a second, possibly opposite, automatic lookup.
        if row.state != 'ended' or playing or self.clock() - row.next_episode.ended_at < .25:
            return
        result = self.take_change()
        if result:
            direction = job.data['_continuation_direction']
            if result.outcome == 'candidate':
                self._deliver(row, result.candidate, direction)
            else:
                self._offer_episode(row, result, direction)

    def _deliver(self, row, data, direction=None):
        """Claim the end once. Recovery is safe only before a send."""
        row.state = 'continued'
        status = self.open_next(data, direction=direction) if direction else self.open_next(data)
        if row is not self.current:
            return
        if status == 'before_submission_failed' and self.current_request(row.request_id):
            row.state = 'ended'
            self._offer_episode(row, NextResolution('error', detail='not_submitted'), direction or 1)
        elif status == 'cancelled':
            self.retire('CANCELLED')

    def _finish_lookup(self, row):
        worker = self.worker
        if not worker or worker.is_alive():
            return
        worker.join()
        self.worker = None
        worker.done = True
        if worker is self.change:
            return
        if (row and worker.owner is row.next_episode and worker.owner.final != 'offered'
                and worker.deadline is None and not worker.cancelled.interrupted()
                and self.current_request(row.request_id) and row is self.current):
            if worker.owner.candidate is not worker.result:
                self._discard_candidate(worker.owner)
            worker.owner.accept(worker, self.clock())
        elif worker.result and self.discard:
            self.discard(worker.result)

    def tick(self, playing=None, *, revision=None):
        row = self.current
        if playing is not None and row and row.state == 'playing':
            # An idle poll hides the notice. A late EOF still needs its evidence.
            row.inactive = not playing
        if row and row.pending_stop:
            pending = row.pending_stop
            if not pending.current(self.clock(), revision, row.clock):
                row.pending_stop = None
            elif not playing:
                self.terminal(row.request_id, pending.kind, revision=pending.revision)
        if row and not row.cancel.is_set() and not self.closed:
            probe = getattr(self.accounts, 'probe_current', self.accounts.is_current)
            current = probe(row.account)
            # An AV_START bookmark can briefly lock the source registry. Do
            # nothing until a fresh check; never defer a stop or EOF decision.
            if current is None and playing and row.state == 'playing':
                return
            if not current:
                self.retire('ACCOUNT_CHANGED')
        self._finish_lookup(row)
        if not row or self.closed or row.cancel.is_set() or self.current is not row:
            return
        if row.state == 'ended' and row.next_episode.expired(self.clock()):
            self.retire('NEXT_DEADLINE')
            return
        if self.change:
            self._advance_change(row, playing)
            return
        if row.state == 'submitted' and (row.recovery.failure
                or self.clock() - row.clock.submitted_at >= self.START_TIMEOUT):
            # A successful Kodi submission is not evidence of an AV start.
            # Never stop a player or save an invented position on timeout.
            row.recovery.expired = not playing
            self.retire('UNCONFIRMED_START')
            if (not playing and row.recovery.step and not row.recovery.blocked and episode_ref(row.data)):
                row.recovery.picker = None
                row.recovery.episode = row.recovery.step, NextResolution('error', detail='unconfirmed_start')
                if self.discard:
                    self.discard(row.data)
            return
        self._continue(row, playing)

    def _continue(self, row, playing):
        episode = row.next_episode
        ended = row.state == 'ended'
        if episode.final == 'offered':
            return
        data = row.data
        if (episode.order == [] or episode.unverified or data.get('mode') in ('movie', 'movies')
                or not data.get('_folder_series') and (data.get('_mounted_path') or data.get('_pan_file')
                                                       or data.get('file_evidence') in PLAY_ONCE_EVIDENCE)):
            # A film or a grant for one file has no episode lookup to run.
            if ended:
                self.retire('CONTINUITY_UNAVAILABLE')
            return
        near_end = (row.state == 'playing' and not row.inactive and row.clock.live
                    and not row.pending_stop and episode.choice != 'stop'
                    and episode.preview(row, self))
        final = ended and episode.final is None
        if final and not self._allows_next(row):
            self.retire('CONTINUITY_DISABLED')
            return
        if (near_end or final) and self.next_loader and not self.worker and episode.needs_lookup(final):
            if not self._verified_for_next(row):
                episode.unverified = True
                episode.prompt = episode.candidate = None
                return
            self._start_lookup(self._lookup(row, final))
        if not ended or playing or self.clock() - episode.ended_at < .25:
            return
        if not episode.ready:
            if episode.final == 'checked' and episode.resolution and self._allows_next(row):
                self._offer_episode(row, episode.resolution)
            return
        if not self._allows_next(row) or not self._verified_for_next(row):
            self.retire('CONTINUITY_DISABLED')
            return
        if self.current_request(row.request_id) and row is self.current:
            data, episode.candidate = episode.candidate, None
            self._deliver(row, data)

    def close(self):
        self.closed = True
        try:
            # Service retirement is neither a user STOP nor observed EOF.
            self.retire('SERVICE_CLOSED')
        finally:
            if self.worker:
                self.worker.join()
                self._finish_lookup(None)
