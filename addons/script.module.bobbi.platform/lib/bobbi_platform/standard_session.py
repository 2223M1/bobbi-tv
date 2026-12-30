"""Standard Kodi lifecycle, not a native receipt or an atomic player API.

All mutations run on the resident thread. Workers return data, never player
commands. A ListItem request property AND the observed file associate AV start;
an unassociated event only retires this request. No global stop/fullscreen loop.
"""
from copy import deepcopy
import re
from threading import Event, Thread
import time
from uuid import uuid4

from bobbi_core.next_episode_summary import NextPrompt, NextResolution, media, same_series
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


class StandardSession:
    START_TIMEOUT = 20

    def __init__(self, accounts, history=lambda data: None, next_loader=None,
                 open_next=lambda data: None, clock=time.monotonic, *, paused=lambda: False,
                 observer=None, next_policy=lambda prefetch: True, next_prompt=NextPrompt, trace=None,
                 next_chapters=None):
        self.accounts, self.history = accounts, history
        self.next_loader, self.open_next, self.clock = next_loader, open_next, clock
        self.paused = paused
        self.observer = observer
        self.trace = trace
        self.next_policy = next_policy
        self.next_prompt = next_prompt
        self.next_chapters = next_chapters
        self.current = None
        self.generation = 0
        self.worker = self.job = None
        self.closed = False

    def trace_event(self, row, event, at=None):
        if self.trace and (row.get('data') or {}).get('_torrent'):
            try:
                elapsed = (self.clock() if at is None else at) - row['selected_at']
                self.trace(row['request_id'], event, round(1000 * elapsed))
            except Exception:
                pass  # Local diagnostic output can never control playback.

    def _emit_observation(self, event, row, **extra):
        if self.observer is None or not row:
            return
        payload = dict(
            event=event,
            request_id=row['request_id'],
            generation=row['generation'],
            account=deepcopy(row['account']),
            position=row['position'],
            duration=row['duration'],
            observed_clock=row.get('progress_observed') is not None,
            paused=bool(row.get('last_paused', False)),
            data=deepcopy(row.get('data') or {}),
        )
        payload.update(extra)
        try:
            self.observer(payload)
        except Exception:
            pass

    def current_request(self, request):
        row = self.current
        return bool(not self.closed and row and row['request_id'] == request
                    and not row['cancel'].is_set() and self.accounts.is_current(row['account']))

    @property
    def handoff_pending(self):
        """Owner-side presentation hint. Never probe accounts or start a lookup."""
        row = self.current
        if not row or self.closed or row['cancel'].is_set():
            return False
        if row['state'] == 'ended':
            # EOF can outlive a negative final lookup until NEXT_DEADLINE.
            return bool(row['next_data'] or (self.job and self.job['owner'] is row))
        return row['state'] in ('selected', 'submitted')

    def next_summary(self):
        from bobbi_core.next_episode_summary import project, envelope
        row = self.current
        if (not row or row['state'] != 'playing' or row.get('inactive')
                or not self.current_request(row['request_id'])):
            return None
        complete = row.get('_continuation_order') == []
        summary = project(row['data'] or {}, row['next_data'], preparing=bool(
            self.job and self.job['owner'] is row), failed=row.get('next_error', False),
            resolution=NextResolution('confirmed_end') if complete else None)
        result = envelope(summary, 'standard', dict(request_id=row['request_id'],
            generation=row['generation']), row['account'], row['generation'])
        prompt = row.get('prompt')
        if prompt and not complete and summary['current_media_ref'] and not row.get('pending_stop'):
            result['choice'] = self._choice(row, prompt)
            if (result['choice'] != 'stop' and row.get('av_reported') and row.get('end_observed') is not None
                    and summary['reason_code'] in ('FINAL_CHECK_REQUIRED', 'SAME_RELEASE_PREPARED')):
                stage = prompt.card(row['position'], row['duration'], row.get('notice_at'))
                if stage:
                    result['card'] = stage
        return result

    @staticmethod
    def _choice(row, prompt):
        if row.get('next_choice'):
            return row['next_choice']
        return 'ask' if prompt.threshold and row.get('auto_count', 0) >= prompt.threshold else 'auto'

    def decide_next(self, request, choice):
        """One explicit OSD decision. No stop, seek or handoff on this path."""
        row = self.current
        if (not self.current_request(request) or row['state'] != 'playing' or row.get('inactive')
                or not row.get('prompt') or row.get('pending_stop')
                or row.get('_continuation_order') == [] or not self.next_policy(False)):
            return False
        offered = self._choice(row, row['prompt'])
        if choice in ('stop', 'confirmed') and offered == choice:
            return True  # A repeated OK from this visit cannot change the decision.
        if choice == 'stop':
            row['next_data'] = None
            row.pop('picker', None)
            row['picker_blocked'] = True
        elif choice == 'confirmed' and offered == 'ask':
            # A viewer may renew the current run from the OSD even when
            # prefetch is off. Only a verified candidate can get a card.
            if row.get('end_observed') is None or not row.get('av_reported') or self.paused():
                return False
        else:
            return False
        row['next_choice'] = choice
        return True

    def _allows_next(self, row):
        if row.get('next_choice') in ('stop', 'expired') or not self.next_policy(False):
            return False
        current, target = media(row['data']), media(row['next_data'])
        if current and target and not same_series(current, target):
            return False
        # Submitting a child is not proof that it started. A missing AV
        # callback must not let an unattended chain run without counting.
        if 'auto_from' in row:
            prompt = self.next_prompt()
            if not row.get('av_reported') or (prompt.threshold and not current):
                return False
            if self._choice(row, prompt) == 'ask':
                row['next_choice'] = 'expired'
                return False
        return True

    def retire(self, reason='SUPERSEDED'):
        row = self.current
        if row:
            if reason != 'UNCONFIRMED_START':
                row.pop('picker', None)
            row['cancel'].set()
            row['next_data'] = None
            if row['state'] in ('submitted', 'playing'):
                self.trace_event(row, reason)
            if row['state'] == 'playing':
                self._save(row, reason)
                self._emit_observation('TERMINAL', row, reason=reason)
            row['state'] = 'retired'

    def select(self, request, account):
        if self.closed:
            raise RuntimeError('STANDARD_SESSION_CLOSED')
        if not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request):
            raise ValueError('STANDARD_REQUEST_REQUIRED')
        self.accounts.require_current(account, authenticated=False)
        self.retire()
        self.generation += 1
        self.current = dict(request_id=request, account=deepcopy(account),
            generation=self.generation, state='selected', cancel=Event(), data=None,
            selected_at=self.clock(), position=0., duration=0., observed=0., progress_observed=None,
            next_data=None, terminal=None)
        return dict(request_id=request, generation=self.generation)

    def select_successor(self, data):
        """Only the resident's EOF handoff can inherit an automatic run."""
        parent = self.current
        count = 0
        if (parent and parent['state'] == 'continued' and parent['account'] == data['_account']
                and parent.get('next_choice') != 'confirmed'
                and same_series(media(parent['data']), media(data))):
            count = parent.get('auto_count', 0)
        self.select(data['request_id'], data['_account'])
        self.current['auto_from'] = count

    def register(self, request, data):
        check_media(data)
        if not self.current_request(request) or self.current['state'] != 'selected':
            return {'accepted': False}
        if data.get('request_id') != request or data.get('_account') != self.current['account']:
            raise ValueError('STANDARD_SELECTION_CHANGED')
        self.current.update(data=deepcopy(data), state='submitted', submitted_at=self.clock())
        self.trace_event(self.current, 'REGISTERED', self.current['submitted_at'])
        # Only the resident's onAVStarted + checked player read can add facts.
        self.current['data'].pop('_file_start_observation', None)
        self.current['data'].pop('_file_history_sequence', None)
        if self.current.get('offline_115') and data.get('prepared_resource_id'):
            # The picker owns just the manual transfer. A prepared video may
            # qualify separately after its own matched, advancing AV samples.
            self.current['prepare_checked'] = False
        return {'accepted': True}

    def can_select_after_login(self, generation):
        # A completed or cancelled newer selection also invalidates the old
        # QR window. Never retire another request to resume the older one.
        return (type(generation) is int and generation == self.generation and not self.closed
                and (self.current is None or self.current['state'] == 'retired'))

    @staticmethod
    def _allow_offline_selection(row, body):
        """Pin one explicit pre-play choice. A retry cannot change its file or media."""
        from bobbi_core.source_intent import checked_body
        intent = body.get('intent')
        if (row['state'] != 'selected' or body.get('method') != 'prepare_selected'
                or not isinstance(intent, dict) or intent.get('purpose') != 'manual'
                or intent.get('request_id') != row['request_id']):
            return False
        try:
            _, selected, source = checked_body(intent)
        except (ValueError, TypeError):
            return False
        chosen = row.get('torrent_selection', '')
        if (selected['torrent_file_id'] < 1 or not (chosen == 'bt:' + source
                or chosen.startswith('transport:') and row.get('source_info_hash') == source)):
            return False
        return row.setdefault('offline_intent', deepcopy(intent)) == intent

    @staticmethod
    def rolling_episode(row):
        data = row.get('data') or {}
        return (data.get('mode') in ('tv', 'anime', 'episode')
                and bool(data.get('prepared_resource_id') or data.get('resolved_backend') == 'local_torrserver'))

    @staticmethod
    def rolling_started(row):
        return (row['state'] == 'playing' and row.get('av_reported') and row.get('clock_confirmed')
                and row['progress_observed'] is not None and row['progress_observed'] == row['observed']
                and not row.get('last_paused') and not row.get('pending_stop'))

    def _rolling_intent(self, row, request):
        """Recheck the resident's resolved file and current opt-in at admission."""
        from bobbi_core.preparation_client import advance_intent, playback_intent
        if (not self.rolling_started(row) or row.get('local_bt') or not row['account'].get('authenticated')
                or self.next_policy(True) is not True):
            return None
        data = row['data']
        if not data.get('prepared_resource_id'):
            if row.get('offline_115') or not self._verified_local_torrent(row):
                return None
            return playback_intent(data)
        from bobbi_core.prepared_transport import verified_playback
        if not verified_playback(row):
            return None
        # Echo only the qualification claimed from this host's resolve lane.
        # The ledger recomputes it before accepting a new window.
        intent = advance_intent(data, request_id=request, qualification=row['prepared_binding'].qualification)
        if not intent or not row.get('offline_115'):
            return intent
        chosen, source = row.get('torrent_selection', ''), intent['source_info_hash']
        if not (chosen == 'bt:' + source
                or chosen.startswith('transport:') and row.get('source_info_hash') == source):
            return None
        # A cached exact hit need not have sent a transfer. If the picker did
        # pin one, a later resolve cannot silently switch files or episodes.
        original = row.get('offline_intent')
        if original:
            media = original['media']
            if (original['selected'] != data['video_context']['selected'] or media['kind'] != 'tv'
                    or intent['media_id'] != 'tmdb:tv:{}:s{}:e{}'.format(
                        media['tmdb_id'], media['season'], media['episode'])):
                return None
        return intent

    def reserve_rolling(self, row):
        """Keep the original playback ID (and any manual receipt) immutable."""
        if (row is not self.current or not self.current_request(row['request_id'])
                or 'rolling_intent' in row or not self.rolling_episode(row)):
            return None
        request = uuid4().hex if row['data'].get('prepared_resource_id') else row['request_id']
        intent = self._rolling_intent(row, request)
        row['rolling_intent'] = deepcopy(intent)
        if intent and 'resource_id' in intent:
            row['advance_request_id'] = intent['request_id']
        return intent

    def admitted_rolling(self, row):
        """Discovery may only read back the still-current, already spent grant."""
        if (not row or row is not self.current or not row.get('rolling_submitted')
                or not self.current_request(row['request_id']) or not self.rolling_episode(row)):
            return None
        request = row.get('advance_request_id') or row['request_id']
        intent = self._rolling_intent(row, request)
        return intent if intent == row['rolling_submitted'] else None

    def torrent_ticket(self, body, check_profile):
        """Bind one selection to a torrent. A download gains a hash only after inspection."""
        operation = body['operation']
        request, chosen = body.get('request_id'), body.get('selection_identity')
        if (not self.current_request(request) or not isinstance(chosen, str)
                or not re.fullmatch('bt:[0-9a-f]{40}|transport:[0-9a-f]{64}', chosen)):
            return {}
        row = self.current
        target = row.get('offline_target')
        if target and target['selection_identity'] != chosen:
            return {}
        if operation == 'torrent_reserve' and row['state'] == 'selected':
            if row.setdefault('torrent_selection', chosen) != chosen:
                return {}
            if chosen.startswith('transport:') and not row.get('offline_115'):
                # Local URL playback grants no later right to share the swarm.
                row.update(local_bt=True, prepare_checked=True)
        if row.get('torrent_selection') != chosen or row['state'] not in ('selected', 'submitted'):
            return {}
        if operation == 'torrent_bind':
            from bobbi_core.public_torrent import valid_binding
            if (not valid_binding(body) or not row.get('offline_115') or not target
                    or target['info_hash'] and target['info_hash'] != body['info_hash']
                    or row['state'] != 'selected' or row['generation'] != body['generation']
                    or not check_profile()
                    or row.setdefault('source_info_hash', body['info_hash']) != body['info_hash']):
                return {}
        proof = {'source_info_hash': row['source_info_hash']} if 'source_info_hash' in row else {}
        return dict(request_id=request, generation=row['generation'], state=row['state'],
                    selection_identity=chosen, account=deepcopy(row['account']), **proof)

    def dispatch(self, body):
        operation = body.get('operation')
        if operation == 'login_checkpoint':
            return {'generation': self.generation} if self.can_select_after_login(self.generation) else {}
        if operation == 'select':
            if 'after_login' in body and not self.can_select_after_login(body['after_login']):
                return {}
            offline = body.get('offline_115') is True
            if 'offline_target' in body:
                from bobbi_core.public_torrent import valid_target
                if not offline or not valid_target(body['offline_target']):
                    raise ValueError('OFFLINE_SOURCE_INVALID')
            if offline:
                from bobbi_core.account_scope import validate_snapshot
                validate_snapshot(body['account'], authenticated=True)
            result = self.select(body['request_id'], body['account'])
            if offline:
                # Never reuse the pre-play transfer grant for background work.
                self.current.update(offline_115=True, prepare_checked=True)
                if 'offline_target' in body:
                    self.current['offline_target'] = deepcopy(body['offline_target'])
            elif body.get('local_bt') is True:
                self.current.update(local_bt=True, prepare_checked=True)
            return result
        if operation == 'register':
            return self.register(body['request_id'], body['data'])
        if operation == 'current':
            return {'current': self.current_request(body['request_id'])}
        if operation == 'cancel':
            if self.current and self.current['request_id'] == body['request_id']:
                self.current.pop('picker', None)
            if not self.current_request(body['request_id']):
                return {'cancelled': False}
            self.retire('CANCELLED')
            return {'cancelled': True}
        if operation == 'preparation_current':
            from bobbi_core.preparation_client import playback_intent
            row = self.current
            if not row or row['account'] != body.get('account') or not self.current_request(row['request_id']):
                return False
            if body.get('method') in ('prepare', 'advance') and self.rolling_episode(row):
                target = row.get('rolling_intent')
                if (not target or target != body.get('intent')
                        or body['method'] != ('advance' if 'resource_id' in target else 'prepare')):
                    return False
                row['rolling_intent'] = None  # A late reply cannot reopen this grant.
                if self._rolling_intent(row, target['request_id']) != target:
                    return False
                row['rolling_submitted'] = target
                return True
            if row.get('offline_115'):
                return self._allow_offline_selection(row, body)
            if (body.get('method') != 'prepare' or row.get('local_bt') or row['state'] != 'playing'
                    or row['progress_observed'] is None or row['data'].get('prepared_resource_id')):
                return False
            target = playback_intent(row['data'])
            return bool(target and target == body.get('intent'))
        if operation == 'snapshot':
            row = self.current
            data = row.get('data') or {} if row else {}
            return {'adapter': 'standard', 'desired': (dict(request_id=row['request_id'],
                cancelled=not self.current_request(row['request_id']),
                file_evidence=data.get('file_evidence', 'UNVERIFIED')) if row else None)}
        raise ValueError('STANDARD_OPERATION_UNKNOWN')

    def observe(self, request, url, position, duration):
        if not self.current_request(request):
            return False
        row = self.current
        data = row['data'] or {}
        # Kodi may remove transport options from getPlayingFile, not the path.
        if not url or not matches_path(data, url):
            return False
        if row['state'] not in ('submitted', 'playing'):
            return False
        first = row['state'] == 'submitted'
        now = self.clock()
        prev_pos = row['position']
        prev_obs = row['progress_observed']
        prev_paused = bool(row.get('last_paused', False))
        cur_paused = bool(self.paused())
        row.update(state='playing', observed=now, last_paused=cur_paused)
        observed = (type(position) in (int, float) and type(duration) in (int, float)
                    and 0 <= position <= duration and 0 < duration < 864000)
        # A gap can keep the last resume position, never its authority to end.
        row['end_observed'] = now if observed and not cur_paused else None
        if observed:
            row.update(position=float(position), duration=float(duration), progress_observed=now)
        rolling = self.rolling_episode(row)
        if (rolling or self.trace and data.get('_torrent')) and not row.get('clock_confirmed'):
            # Kodi can publish one clock value for two or three owner ticks.
            # Count elapsed time and actual progress across those short repeats.
            if not observed or cur_paused:
                row.pop('moving_since', None)
            elif ('moving_since' not in row or prev_paused or prev_obs is None
                    or rolling and not row.get('av_reported')
                    or not 0 <= position - prev_pos <= now - prev_obs + 1
                    or position == prev_pos and now - row['last_motion'] >= .5):
                row.update(moving_since=now, moving_from=position, last_motion=now)
            elif position > prev_pos:
                row['last_motion'] = now
                if now - row['moving_since'] >= 1 and position - row['moving_from'] >= 1:
                    row['clock_confirmed'] = True
                    self.trace_event(row, 'CLOCK_ADVANCING', now)
        if first:
            self.trace_event(row, 'MATCHED_VIDEO', now)
            row['last_emit_at'] = now
            self._save(row, 'STARTED')
            self._emit_observation('AV_START', row, observed_clock=observed)
            if data.get('_pan_file') and data.get('_file_history') and data.get('selection_policy') == 'exact':
                from bobbi_core.playback_completion import FileProgressCheckpoint
                row['checkpoint'] = FileProgressCheckpoint()
        else:
            trigger = None
            if observed and prev_obs is None:
                self._save(row, 'STARTED')
                trigger = 'TimeUpdate'
            elif cur_paused != prev_paused:
                trigger = 'Pause' if cur_paused else 'Unpause'
            elif observed and prev_obs is not None:
                expected_advance = 0.0 if prev_paused else max(0.0, now - prev_obs)
                if abs(float(position) - (prev_pos + expected_advance)) >= 4.0:
                    trigger = 'TimeUpdate'
            if trigger is None and observed and (now - row.get('last_emit_at', 0.0)) >= 10.0:
                trigger = 'TimeUpdate'
            if trigger is not None:
                row['last_emit_at'] = now
                self._emit_observation('PROGRESS', row, trigger=trigger, observed_clock=observed)
        checkpoint = row.get('checkpoint')
        if checkpoint and observed and checkpoint.due(now, position, duration, paused=cur_paused) and not first:
            self._save(row, 'PROGRESS')
        return True

    def observe_other(self, request, url):
        """Only a successfully read, nonempty foreign item proves takeover.

        Missing observations during open/seek are not user intent. Pending new
        selections can also still see the old video while resolution finishes.
        """
        row = self.current
        if not row or row['state'] not in ('submitted', 'playing', 'ended') or not url:
            return False
        if not matches_path(row['data'] or {}, url) or (request and request != row['request_id']):
            if row['state'] == 'submitted':
                # The old video may still be closing. It cannot cancel this
                # submission, but an ambiguous transition cannot open a dialog.
                row.pop('picker', None)
                row['picker_blocked'] = True
                return False
            if not self.current_request(row['request_id']):
                return False
            self.retire('EXTERNAL_PLAYBACK')
            return True
        return False

    def terminal(self, request, kind, playing=False):
        if not self.current_request(request):
            return False
        row = self.current
        if kind == 'STOPPED':
            row.pop('picker', None)
            row['picker_blocked'] = True
        if playing:
            # Kodi sometimes delivers STOP/ERROR just before isPlaying falls.
            # Keep it on this generation only. Never infer EOF from an idle poll.
            if kind in ('STOPPED', 'ERROR') and row['state'] == 'playing':
                row['pending_stop'] = kind, self.clock() + .5
            return False
        pending = row.pop('pending_stop', None)
        if pending and kind == 'ENDED' and self.clock() <= pending[1]:
            kind = pending[0]
        if row['state'] == 'ended' and kind in ('STOPPED', 'ERROR'):
            term_reason = 'STOP' if kind == 'STOPPED' else 'ERROR'
            self.retire(term_reason)
            self._save(row, term_reason)
            return False
        if row['state'] != 'playing':
            return False
        # Standard Ended can also mean an early read failure. A recent observed
        # end position is required; a percent threshold alone is not EOF.
        from bobbi_core.playback_completion import observed_end
        natural = (kind == 'ENDED' and observed_end(row['position'], row['duration'],
            row.get('end_observed'), self.clock()))
        reason = 'NATURAL_EOF' if natural else ('STOP' if kind == 'STOPPED' else 'ERROR')
        self.trace_event(row, 'EARLY_END' if kind == 'ENDED' and not natural else reason)
        row.update(state='ended' if natural else 'retired', terminal=self.clock())
        self._save(row, reason)
        self._emit_observation('TERMINAL', row, reason=reason)
        if not natural:
            row['cancel'].set()
        return natural

    def _save(self, row, reason):
        if row.get('progress_observed') is None:
            return  # A matched item without a clock is not position zero.
        if row['data'].get('_mounted_path'):
            return  # A directory observation cannot authorize title history or resume.
        if row['data'].get('_pan_file'):
            row['data']['_file_history_sequence'] = row['data'].get('_file_history_sequence', 0) + 1
        data = deepcopy(row['data'])
        if 'torrent_origin' in row:
            data['url'] = row['torrent_origin']  # The seek port dies with this playback.
        data.pop('_share_selection', None)
        data.update(current_time=row['position'], total_time=row['duration'],
            progress=(100 * row['position'] / row['duration'] if row['duration'] else 0),
            terminal_reason=reason, completed=reason == 'NATURAL_EOF',
            lifecycle_evidence='standard-kodi-observation')
        try:
            if self.history(data) is False:
                row['history_error'] = True
        except Exception:
            # Persistence failure cannot kill the resident player observer.
            row['history_error'] = True

    @staticmethod
    def _verified_local_torrent(row):
        """The observed URL and file must belong to this resident's selection."""
        from bobbi_core.playback_request import local_stream_path, selected_torrent_identity
        from bobbi_core.prepared_transport import exact_local_request
        data = row['data']
        if (not exact_local_request(row) or data.get('file_evidence') != 'AUTO_VERIFIED_FILE'
                or not selected_torrent_identity(data)):
            return False
        source, ticket = data['info_hash'], row.get('torrent_selection', '')
        transport = (isinstance(ticket, str) and ticket.startswith('transport:')
                     and (row.get('local_bt') or row.get('source_info_hash') == source))
        if not (row.get('verified_bt_successor') is True or ticket == 'bt:' + source or transport):
            return False
        if local_stream_path(data):
            return True
        # The paired local helper omits the path, but fixes the endpoint and
        # uses the exact inspected file ID. A configured backend names the file.
        from .torrserver import ENDPOINT
        return data.get('url') == f'{ENDPOINT}/stream?link={source}&index={data["file_id"]}&play'

    def _verified_for_next(self, row):
        data = row['data']
        if data.get('prepared_resource_id'):
            from bobbi_core.prepared_transport import verified_playback
            return verified_playback(row)
        if data.get('resolved_backend') == 'local_torrserver':
            return self._verified_local_torrent(row)
        return True

    def _preview(self, row):
        """One bounded resolver. A same-pack preview never starts a transfer."""
        if (row['state'] != 'playing' or row.get('inactive') or row.get('end_observed') is None
                or row.get('pending_stop') or row.get('next_choice') == 'stop'):
            return False
        data, now = row['data'], self.clock()
        remaining = row['duration'] - row['position']
        if now >= row.get('next_settings_due', 0) or ('prefetch' not in row and remaining <= 120):
            from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
            eligible = (data.get('selection_policy') == 'exact' and not data.get('_pan_file')
                        and data.get('file_evidence') not in PLAY_ONCE_EVIDENCE and media(data))
            row['prompt'] = self.next_prompt() if eligible and self.next_policy(False) else None
            if remaining <= 120 or 'prefetch' in row:
                row['prefetch'] = self.next_policy(True)
            row['next_settings_due'] = now + (5 if remaining <= 180 else 60)
        prompt = row['prompt']
        if self.next_chapters and prompt and prompt.enabled and row.get('av_reported'):
            prompt = row['prompt'] = self.next_chapters(row, prompt)
        lead = prompt.lead(row['duration']) if prompt else 0
        if row['next_data'] and row.get('av_reported') and 0 < remaining <= lead:
            # A lookup can finish late, or a seek can land inside the window.
            row['notice_at'] = min(row.get('notice_at', row['position']), row['position'])
        else:
            row.pop('notice_at', None)
        # An early percentage notice gets a single look. Preserve the rest
        # of the existing retry budget for a copy that finishes near EOF.
        attempts = 1 if remaining > 120 else 5
        if (remaining > max(120, lead)
                or row.get('attempts', 0) >= attempts or now < row.get('retry_at', 0)):
            return False
        if 'prefetch' not in row:
            row['prefetch'] = self.next_policy(True)
        return row['prefetch'] or bool(
            prompt and prompt.enabled and not data.get('_owned_next') and 'direct_source' not in data
            and (data.get('prepared_source_info_hash') or data.get('info_hash')))

    def tick(self, playing=False):
        row = self.current
        if row and 'pending_stop' in row:
            kind, deadline = row['pending_stop']
            if self.clock() > deadline:
                del row['pending_stop']
            elif not playing:
                self.terminal(row['request_id'], kind)
        if row and not row['cancel'].is_set() and not self.closed:
            probe = getattr(self.accounts, 'probe_current', self.accounts.is_current)
            current = probe(row['account'])
            # An AV_START bookmark can briefly lock the source registry. Do
            # nothing until a fresh check; never defer a stop or EOF decision.
            if current is None and playing and row['state'] == 'playing':
                return
            if not current:
                self.retire('ACCOUNT_CHANGED')
        if self.worker and not self.worker.is_alive():
            self.worker.join()
            job, self.worker, self.job = self.job, None, None
            if row is job['owner'] and row.get('next_choice') != 'stop' and self.current_request(row['request_id']):
                row['next_data'] = job.get('result')
                row['next_error'] = bool(job.get('failed'))
                if not row['next_error'] and '_continuation_order' in job['data']:
                    row['_continuation_order'] = job['data']['_continuation_order']
                if job.get('final'):
                    row['next_final_checked'] = True
                row['retry_at'] = self.clock() + (5, 15, 30, 30, 30)[min(row['attempts'] - 1, 4)]
        if not row or self.closed or row['cancel'].is_set() or self.current is not row:
            return
        if row['state'] == 'submitted' and (row.get('start_failure')
                or self.clock() - row['submitted_at'] >= self.START_TIMEOUT):
            # A successful Kodi submission is not evidence of an AV start.
            # Never stop a player or save an invented position on timeout.
            row['startup_expired'] = not playing
            self.retire('UNCONFIRMED_START')
            return
        # Expire independently of a ready candidate or unrelated active player.
        if row['state'] == 'ended' and self.clock() - row['terminal'] >= 20:
            self.retire('NEXT_DEADLINE')
            return
        if (row.get('data') or {}).get('_mounted_path'):
            return  # Opening a specific path does not select any other file.
        if row.get('_continuation_order') == [] or row.get('next_unverified'):
            if row['state'] == 'ended':
                self.retire('CONTINUITY_UNAVAILABLE')
            return
        near_end = self._preview(row)
        final_scan = row['state'] == 'ended' and not row.get('final_scan')
        if final_scan and not self._allows_next(row):
            self.retire('CONTINUITY_DISABLED')
            return
        provisional = bool(row['next_data'] and row['next_data'].get('_next_transport') == 'bt')
        needs_final = bool(row['next_data'] and row['next_data'].get('_next_recheck'))
        if (self.next_loader and self.worker is None and (not row['next_data'] or provisional or (final_scan and needs_final))
                and (near_end or final_scan)):
            if not self._verified_for_next(row):
                row.update(next_unverified=True, prompt=None, next_data=None)
                return
            row['attempts'] = row.get('attempts', 0) + 1
            if final_scan:
                row['final_scan'] = True
            job = dict(request_id=row['request_id'], owner=row,
                       data=deepcopy(row['data']), cancel=row['cancel'], final=final_scan)
            # Only this lifecycle can mint final-scan state. Never inherit
            # these internal fields from a ListItem or a previous handoff.
            for key in tuple(job['data']):
                if key.startswith('_continuation_'):
                    del job['data'][key]
            if row.get('advance_request_id'):
                job['data']['_continuation_request_id'] = row['advance_request_id']
            if not final_scan and not row['prefetch']:
                job['data']['_continuation_same_pack'] = True
            if final_scan:
                job['data']['_continuation_final'] = True
                candidate = row['next_data']
                if candidate and isinstance(candidate.get('video_context'), dict):
                    job['data']['_continuation_video_context'] = deepcopy(candidate['video_context'])
                if candidate and candidate.get('_catalog_next'):
                    job['data']['_continuation_direct_source'] = deepcopy(candidate['direct_source'])
                if candidate and isinstance(candidate.get('_owned_source'), dict):
                    from .owned_playback import next_selection_identity
                    job['data']['_continuation_owned_identity'] = next_selection_identity(candidate)
            self.job = job
            def cancelled():
                return (job['cancel'].is_set() or row.get('next_choice') == 'stop'
                        or not self.accounts.is_current(row['account'])
                        or (row['terminal'] is not None and self.clock() - row['terminal'] >= 20))
            def work():
                try:
                    job['result'] = self.next_loader(job['data'], cancelled)
                except Exception:
                    job['result'] = None  # Availability never changes release policy.
                    job['failed'] = True
            self.worker = Thread(target=work, name='bobbi-standard-next', daemon=True)
            self.worker.start()
        if row['state'] == 'ended' and not playing and self.clock() - row['terminal'] >= .25:
            if row['next_data'] and (not row['next_data'].get('_next_recheck') or row.get('next_final_checked')):
                if not self._allows_next(row) or not self._verified_for_next(row):
                    self.retire('CONTINUITY_DISABLED')
                    return
                if not self.current_request(row['request_id']):
                    return
                data = row['next_data']
                row['next_data'] = None
                row['state'] = 'continued'  # Claim once before sending anything.
                self.open_next(data)

    def close(self):
        self.closed = True
        if self.job:
            self.job['cancel'].set()
        try:
            # Service retirement is neither a user STOP nor observed EOF.
            self.retire('SERVICE_CLOSED')
        finally:
            if self.worker:
                self.worker.join()
