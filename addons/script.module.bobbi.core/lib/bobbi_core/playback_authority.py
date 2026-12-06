"""Single serialized owner adapter. No cloud, UI properties or unscoped Stop.

The resident service is the only caller. Native IO is supplied by the Kodi
adapter; tests supply a simulated actor and are not hardware acceptance.
"""
from copy import deepcopy
from threading import get_ident
from uuid import uuid4
from time import monotonic
import json
import re

from bobbi_core.native_receipt import ReceiptHistory, SHA, receipt, subtitle_snapshot_follows
from bobbi_core.playback_owner import PlaybackOwner
from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE


# Only explicit controls may reconcile native windows while observing state.
# New/unknown operations default to observation, never incidental pause/resume.
_WINDOW_CONTROL_OPERATIONS = (
    'playback_command', 'segment_register', 'segment_action', 'reserve_next_picker',
    'select', 'bind_file', 'torrent_subtitle_context', 'register_manual_subtitle',
    'claim_start', 'resolver_failed',
    'cancel', 'register_window', 'begin_window_close', 'close_window',
    'auto_chinese_subtitle', 'apply_manual_subtitle', 'transport_capture', 'transport_stop',
    'authorize_next',
    'manual_next', 'reserve_child', 'consume_next', 'return_to_menu', 'claim_fullscreen',
    'request_fullscreen', 'confirm_fullscreen', 'acquire_pause', 'release_pause',
)


class NativeObservationUnavailable(OSError):
    """Temporary native transport failure, not an invalid identity/protocol."""


def _subtitle_failure(reason):
    """Bounded observed failures, never infer 'no subtitles' from an IO error."""
    groups = {
        'NO_QUALIFIED_CHINESE_SUBTITLE': {'NO_MATCHED_CHINESE_TEXT'},
        'SUBTITLE_PROVIDER_AUTH_REQUIRED': {'ASSRT_TOKEN_NOT_CONFIGURED', 'ASSRT_HTTP_401', 'ASSRT_HTTP_403'},
        'SUBTITLE_PROVIDER_RATE_LIMITED': {'ASSRT_RATE_LIMIT', 'ASSRT_HTTP_429'},
        'SUBTITLE_LOOKUP_TIMEOUT': {'SUBTITLE_DEADLINE', 'SUBTITLE_IO_DEADLINE',
                                   'SUBTITLE_DOWNLOAD_TIMEOUT', 'ASSRT_HTTP_408'},
        'SUBTITLE_LOOKUP_STOPPED': {'CANCELLED_OR_DEADLINE', 'TORRENT_SUBTITLE_CANCELLED_OR_TIMEOUT'},
        'SUBTITLE_PROVIDER_UNAVAILABLE': {'ASSRT_HTTP_400', 'ASSRT_HTTP_404', 'ASSRT_HTTP_410',
            'ASSRT_HTTP_500', 'ASSRT_HTTP_502', 'ASSRT_HTTP_503', 'ASSRT_HTTP_504',
            'ASSRT_RESPONSE_INVALID', 'ASSRT_QUOTA_STATE_INVALID'},
        'SUBTITLE_CANDIDATE_UNAVAILABLE': {'MATCHED_SUBTITLE_UNAVAILABLE'},
        'SUBTITLE_TIMELINE_REJECTED': {'SUBTITLE_TIMELINE_MISMATCH'},
        'SUBTITLE_TEXT_REJECTED': {'SUBTITLE_NOT_TEXT', 'SUBTITLE_CHINESE_INSUFFICIENT',
            'SUBTITLE_CHINESE_PARTIAL', 'SUBTITLE_ENCODING_UNSUPPORTED'},
        'SUBTITLE_IDENTITY_REJECTED': {'TORRENT_METADATA_IDENTITY_CHANGED',
            'TORRENT_PLAYING_FILE_CHANGED', 'TORRENT_SUBTITLE_IDENTITY_MISMATCH'},
        'SUBTITLE_CONTEXT_UNAVAILABLE': {'MEDIA_CONTEXT_MISSING'},
        'SUBTITLE_SERVICE_UNAVAILABLE': {'SUBTITLE_IPC_UNAVAILABLE', 'SUBTITLE_IPC_TIMEOUT',
            'SUBTITLE_IPC_REJECTED', 'SUBTITLE_IO_REAP_FAILED', 'SUBTITLE_IO_BUSY',
            'SUBTITLE_IO_PYTHON_UNAVAILABLE', 'SUBTITLE_IO_LIFETIME_FAILED', 'SUBTITLE_ACCOUNT_CHANGED'},
        'MANUAL_PRESERVED': {'MANUAL_PRESERVED'},
    }
    if isinstance(reason, str):
        for status, known in groups.items():
            if reason in known:
                return {'status': status, 'reason': reason}
        # Unknown HTTP error codes still prove a provider response, not an
        # empty search or an unknown local failure. Do not infer auth, quota or
        # retry permission from nonstandard codes such as the observed 493.
        if re.fullmatch(r'ASSRT_HTTP_[45][0-9]{2}', reason):
            return {'status': 'SUBTITLE_PROVIDER_UNAVAILABLE', 'reason': reason}
    # Arbitrary provider messages, URLs and exception text cannot cross this
    # presentation boundary. Unknown failure is not proof of an empty search.
    return {'status': 'SUBTITLE_LOOKUP_UNAVAILABLE', 'reason': 'SUBTITLE_REASON_UNKNOWN'}


class PlaybackAuthority:
    def __init__(self, native, *, subtitle_root=None, profile_current=lambda: True):
        self.native = native
        from pathlib import Path
        self.subtitle_root = str(Path(subtitle_root)) if subtitle_root is not None else None
        self.profile_current = profile_current
        self.owner = PlaybackOwner()
        self.history = ReceiptHistory()
        self.thread = get_ident()
        self.bound_url = None
        self.pending_stop = None
        self.last_native = None
        self.terminal_seen_at = None
        self.native_idle = False
        self.native_epoch = None
        self.reservation_epoch = None
        self.previous_instance = None
        self.gui_state = {}
        self.selection_gui_intent = None
        self.native_windows = {}
        self.continuation = None
        self.reserved_continuation = False
        self.next_picker = None
        self.subtitle_pending = None
        self.subtitle_completed = None
        self.manual_subtitle = None
        self.start_receipt = None
        self.start_receipt_consumed = False
        self.loading_close = None
        self.fullscreen_attempt = None
        self.subtitle_status_receipt = None
        self.dismissed_startup_failure = None
        self.accounts = None
        self.selection_account = None
        self.native_handoff = None
        self.transport_attempt = None
        self.transport_child = None
        self.account_revocation = None
        self.next_presentation = None
        self.playback_commands = {}
        self.media_segments = None
        self.return_anchor_protocol = 0
        self.return_anchor_state = None

    def next_summary_snapshot(self):
        """No native commands/IO. The resident tick has already observed events."""
        stored = self.next_presentation
        if not stored:
            return None
        args, instance, account, value = stored
        observed = self.owner.observed or {}
        if (not self.owner._current(*args) or observed.get('request_id') != args[2]
                or observed.get('native_instance') != instance
                or (account is not None and (self.accounts is None or not self.accounts.is_current(account)))):
            self.next_presentation = None
            return None
        return deepcopy(value)

    def configure_accounts(self, accounts):
        """One existing AccountManager, never a parallel credential owner."""
        self._serial()
        self.accounts = accounts

    def account_changed(self, previous=None, current=None):
        """Serialized revocation; never stop a newly selected/external player."""
        self._serial()
        grant = self.continuation
        selection_changed = (self.accounts is not None and self.selection_account is not None
                             and not self.accounts.is_current(self.selection_account))
        grant_scope = grant.get('account_scope') if grant else None
        if (self.account_revocation is None and not selection_changed
                and not (self.accounts is not None and grant_scope is not None
                         and not self.accounts.is_current(grant_scope))):
            return False
        row = self.refresh()
        owner = self.owner
        desired = owner.desired
        if self.account_revocation is None and desired:
            self.account_revocation = dict(request_id=desired['request_id'], epoch=self.reservation_epoch,
                stop_child=selection_changed, next_stop=0.0, stop_attempts=0,
                native_instance=(row['native_instance'] if row and row['request_id'] == desired['request_id']
                                 and row['url_sha256'] == self.bound_url else None),
                url_sha256=self.bound_url)
        pending = self.account_revocation
        if not desired or not pending or pending['request_id'] != desired['request_id']:
            self.account_revocation = None
            return False
        self.continuation = None
        self.manual_subtitle = None
        request = desired['request_id']
        owner.cancel(owner.boot_id, owner.epoch, request)
        if self.native_epoch == pending['epoch']:
            result = self.native.intent({'expected_epoch': self.native_epoch, 'request_id': ''})
            if isinstance(result, dict) and result.get('reserved') is True:
                self.native_epoch = result['selection_epoch']
            else:
                raise NativeObservationUnavailable('Account revocation barrier unconfirmed')
        # Also runs after an applied intent whose reply was lost: epoch change
        # alone is not evidence that the old cloud player actually stopped.
        # Every attempt rereads this exact instance/request/transport. This is
        # a conditional stop retry, NOT command-id idempotence (old F9 has none).
        if (pending['stop_child'] and row and row['phase'] != 'TERMINAL'
                and row['native_instance'] == pending['native_instance']
                and row['request_id'] == request and row['url_sha256'] == pending['url_sha256']):
            if monotonic() >= pending['next_stop']:
                pending['stop_attempts'] += 1
                pending['next_stop'] = monotonic() + min(2.0, .5 * pending['stop_attempts'])
                self._control(row, 'stop')
            return 'pending'
        self.account_revocation = None
        return True

    def _handoff_note(self, request_id, stage, reason, attempt):
        report = getattr(self.native, 'handoff_diagnostic', None)
        if report is not None:
            try:
                report(request_id, stage, reason, attempt)
            except Exception:
                pass  # Optional diagnostics cannot change playback ownership.

    def _continuation_note(self, stage, grant, child_request_id=''):
        """Observe accepted causal boundaries, never expose the one-use token."""
        report = getattr(self.native, 'continuation_diagnostic', None)
        if report is not None:
            try:
                from hashlib import sha256
                report(dict(schema=1, stage=stage, kind=grant['kind'],
                    parent_request_id=grant['request_id'], parent_native_instance=grant['native_instance'],
                    selection_sha256=sha256(grant['selection_identity'].encode('utf-8')).hexdigest(),
                    child_request_id=child_request_id))
            except Exception:
                pass  # Missing/broken logging must not alter the accepted owner transition.

    def _loading_window(self, dialog_id, token):
        read = getattr(self.native, 'loading_window', None)
        if read is None:
            return None
        try:
            value = read(dialog_id, token)
        except (OSError, ValueError, RuntimeError):
            return None
        if (not isinstance(value, dict)
                or any(type(value.get(key)) is not bool for key in ('visible', 'matching', 'modal'))
                or type(value.get('active_window')) is not int):
            return None
        return value

    def _retry_retired_loading_fullscreen(self, args, instance, row):
        """One conditional requeue after retirement; native Claim remains final."""
        attempt, closing, owner = self.fullscreen_attempt, self.loading_close, self.owner
        if (not attempt or not closing or attempt['retried'] or not closing['released']
                or attempt['args'] != args or closing['args'] != args
                or attempt['instance'] != instance or closing['instance'] != instance
                or not owner.owns_instance(*args, instance)
                or owner.desired['fullscreen_confirmed'] or not owner.desired['fullscreen_allowed']
                or owner.windows or owner.user_intent != attempt['owner_intent']
                or not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
                or row['user_intent'] != attempt['native_intent']
                or row['user_intent'] != closing['native_intent']
                or self.native_epoch != self.reservation_epoch
                or self.gui_state['gui_user_intent'] != attempt['gui_intent']
                or self.gui_state['gui_user_intent'] != self.selection_gui_intent
                or not 0 <= monotonic() - attempt['started'] < 1.0):
            return False
        # Exactly the registered resolver's one retirement edge may invalidate
        # the first queued command. Other GUI changes do not grant retry rights.
        if (attempt['generation'] != closing['generation']
                or self.gui_state['gui_generation'] != closing['generation'] + 1):
            return False
        window = self._loading_window(closing['dialog_id'], closing['token'])
        if (not window or window['visible'] or window['modal']
                or window['active_window'] != closing['active_window']):
            return False
        closing['hidden'] = True
        attempt['retried'] = True
        command = dict(native_instance=instance, request_id=args[2],
                       selection_epoch=self.reservation_epoch,
                       gui_generation=self.gui_state['gui_generation'],
                       gui_user_intent=self.selection_gui_intent)
        rwid = attempt.get('return_window_id')
        if type(rwid) is int and 13000 <= rwid <= 13099 and self.return_anchor_protocol == 1:
            command['return_window_id'] = rwid
        self._handoff_note(args[2], 'RETRY', 'OWNED_LOADING_RETIRED', 2)
        result = self.native.fullscreen(command)
        return isinstance(result, dict) and result.get('queued') is True

    def _serial(self):
        if get_ident() != self.thread:
            raise RuntimeError('Playback authority has exactly one service thread')

    def event(self, sender, method, data):
        self._serial()
        if sender == 'xbmc' and method == 'Player.OnBobiControl':
            return self._command_result(data)
        if sender != 'xbmc' or method != 'Player.OnBobiState':
            return False
        row = self.history.accept(data)
        if row is None:
            return False
        self.last_native = row
        owner = self.owner
        if (self.start_receipt and owner.desired
                and row['request_id'] == owner.desired['request_id']
                and row['url_sha256'] == self.bound_url):
            self.start_receipt_consumed = True
        if row['phase'] == 'TERMINAL':
            self.terminal_seen_at = monotonic()
            # Only immutable native receipts reach here. ReceiptHistory already
            # deduplicates terminal events; log before cancellation can revoke
            # client reads. Diagnostic failure must never change lifecycle rules.
            diagnostic = getattr(self.native, 'terminal_diagnostic', None)
            if diagnostic is not None:
                try:
                    diagnostic(row['request_id'], row['native_instance'], row['reason'])
                except Exception:
                    pass
            # Startup may fail before the service polls OPEN. An immutable
            # matching terminal can establish OPEN, never invent AV_STARTED.
            desired = owner.desired
            if (owner.observed is None and desired and desired['file_bound']
                    and row['url_sha256'] == self.bound_url):
                owner.observe_open(owner.boot_id, desired['epoch'], row['request_id'],
                                   row['native_instance'], row['file_identity'])
            if owner.observed and owner.observed['native_instance'] == row['native_instance']:
                owner.observe_terminal(row['native_instance'], row['reason'])
                terminal = owner.terminal
                if 'completion_observation' in row:
                    terminal['completion_observation'] = deepcopy(row['completion_observation'])
                explicit_next = (self.continuation and self.continuation['kind'] == 'manual'
                    and self.continuation['request_id'] == terminal['request_id']
                    and self.continuation['native_instance'] == terminal['native_instance']
                    and self.continuation['native_user_intent'] == row['user_intent']
                    and terminal['reason'] == 'STOP')
                transport = self.continuation
                explicit_transport = bool(transport and transport['kind'] == 'transport'
                    and transport.get('stop_command_id') and transport['request_id'] == terminal['request_id']
                    and transport['native_instance'] == terminal['native_instance']
                    and transport['native_user_intent'] == row['user_intent'] and terminal['reason'] == 'STOP')
                if transport and transport['kind'] == 'transport' and terminal['reason'] != 'STOP':
                    self.continuation = None  # EOF wins; never replay the ended file.
                if (owner.desired and terminal['request_id'] == owner.desired['request_id']
                        and terminal['reason'] != 'NATURAL_EOF' and not explicit_next and not explicit_transport):
                    owner.cancel(owner.boot_id, owner.epoch, terminal['request_id'])
            return True
        desired = owner.desired
        if (row['phase'] in ('OPEN', 'AV_STARTED') and desired and desired['file_bound']
                and row['url_sha256'] == self.bound_url):
            observe = owner.observe_started if row['phase'] == 'AV_STARTED' else owner.observe_open
            observe(owner.boot_id, desired['epoch'], row['request_id'],
                    row['native_instance'], row['file_identity'])
        observed = owner.observed
        if observed and observed['native_instance'] == row['native_instance']:
            prior_intent = observed.get('native_user_intent')
            if prior_intent is not None and prior_intent != row['user_intent']:
                owner.user_intent += 1
                owner.pause = None
            observed['native_user_intent'] = row['user_intent']
            observed['paused'] = row['paused']
            owner.confirm_owned_pause(row['native_instance'], row['paused'])
        return True

    def _revoke_live_intent(self, row):
        """Same-event live intent may revoke rights, never admit an event/owner."""
        row = receipt(row)
        if not row or row['phase'] != 'AV_STARTED':
            return False
        owner = self.owner
        observed = owner.observed
        previous = self.history.items.get(row['native_instance'])
        if (not observed or not observed['av_started'] or not previous
                or self.native_epoch != self.reservation_epoch
                or not owner.owns_instance(owner.boot_id, owner.epoch,
                                           row['request_id'], row['native_instance'])
                or row['sequence'] != previous['sequence']
                or type(observed.get('native_user_intent')) is not int
                or row['user_intent'] <= observed['native_user_intent']
                or not subtitle_snapshot_follows(row, previous)):
            return False
        # BobiUserIntent changes live fields without BobiEvent/sequence. Keep
        # immutable ReceiptHistory/last_native intact; reuse strict live-field
        # validation only to revoke an already owned automatic action.
        owner.user_intent += 1
        owner.pause = None
        observed['native_user_intent'] = row['user_intent']
        grant = self.continuation
        if (grant and grant.get('request_id') == row['request_id']
                and grant.get('native_instance') == row['native_instance']
                and type(grant.get('native_user_intent')) is int
                and grant['native_user_intent'] < row['user_intent']):
            self.continuation = None
        return True

    def refresh(self, strict_protocol=False, *, reconcile_windows=True):
        """Observe the full lifecycle; only owner ticks/controls reconcile windows."""
        self._serial()
        try:
            response = self.native.state()
        except (OSError, RuntimeError) as error:
            raise NativeObservationUnavailable('Native observation temporarily unavailable') from error
        if strict_protocol and (not isinstance(response, dict) or type(response.get('protocol')) is not int):
            raise RuntimeError('Native presentation protocol requires integer version')
        if not isinstance(response, dict) or response.get('protocol') != 1 or 'playback' not in response:
            raise RuntimeError('原生播放实例接口不可用，未回退到不带归属的控制')
        if type(response.get('selection_epoch')) is not int or response['selection_epoch'] < 0:
            raise RuntimeError('原生开播请求屏障不可用')
        self.native_epoch = response['selection_epoch']
        self.native_handoff = response.get('handoff')
        self.gui_state = {key: response.get(key) for key in
                          ('gui_generation', 'gui_user_intent', 'fullscreen_instance')}
        proto = response.get('return_anchor_protocol')
        self.return_anchor_protocol = proto if type(proto) is int else 0
        anchor = response.get('return_anchor')
        self.return_anchor_state = deepcopy(anchor) if isinstance(anchor, dict) else None
        if (self.reservation_epoch is not None and self.native_epoch != self.reservation_epoch
                and self.owner.desired and not self.owner.desired['cancelled']):
            self.owner.cancel(self.owner.boot_id, self.owner.epoch, self.owner.desired['request_id'])
        row = receipt(response.get('playback'))
        self.native_idle = response['playback'] is None
        if not self.native_idle and row is None:
            raise ValueError('Invalid native playback is not an idle player')
        if row:
            observed = self.owner.observed
            if (row['phase'] != 'TERMINAL' and observed
                    and observed['native_instance'] != row['native_instance']):
                self.owner.observe_terminal(observed['native_instance'], 'SUPERSEDED')
            self.event('xbmc', 'Player.OnBobiState', row)
            if row['phase'] != 'TERMINAL' and self.owner.observed is None:
                self.owner.observe_external(row['native_instance'], row['file_identity'] or row['url_sha256'])
            self._revoke_live_intent(row)
        windows = self._window_snapshot(response.get('windows', []))
        self.gui_state['windows'] = windows
        if reconcile_windows:
            self._reconcile_windows(windows, row)
        return row

    def _continuation_receipt(self, row):
        if row is not None:
            return row
        # CApplicationPlayer destroys IPlayer after EOF; polling then returns
        # null. Retain the already observed immutable terminal, not an inferred
        # EOF. The native selection barrier and GUI intent still gate takeover.
        previous, terminal = self.last_native, self.owner.terminal
        if (self.native_idle and previous and terminal and previous['phase'] == 'TERMINAL'
                and previous['native_instance'] == terminal['native_instance']
                and previous['request_id'] == terminal['request_id']
                and self.native_epoch == self.reservation_epoch
                and self.terminal_seen_at is not None and 0 <= monotonic() - self.terminal_seen_at <= 3.0):
            return previous
        return None

    @staticmethod
    def _window_snapshot(windows):
        if not isinstance(windows, list) or len(windows) > 8:
            raise ValueError('Bounded native window snapshot required')
        current = {}
        for window in windows:
            if (not isinstance(window, dict) or window.get('role') not in ('subtitles', 'audio')
                    or not isinstance(window.get('token'), str)
                    or not re.fullmatch('[0-9a-f]{32}', window['token'])):
                raise ValueError('Native window token required')
            current[window['token']] = window
        return current

    def _reconcile_windows(self, current, row):
        owner = self.owner
        # Acquire nested windows before releasing closing parents.
        for token, window in current.items():
            if token in self.native_windows or not row or row['phase'] != 'AV_STARTED':
                continue
            args = (owner.boot_id, owner.epoch, window.get('request_id'))
            instance = window.get('native_instance')
            if row['native_instance'] != instance or not owner.owns_instance(*args, instance):
                continue
            if owner.register_window(*args, token, window['role']):
                self.native_windows[token] = (args, instance)
                action = owner.acquire_pause(*args, instance, token, row['paused'])
                if action:
                    self._control(row, action['action'], token)
        for token in tuple(self.native_windows):
            if token in current:
                continue
            args, instance = self.native_windows.pop(token)
            action = owner.release_pause(*args, instance, token)
            owner.close_window(*args, token)
            if action and row and row['native_instance'] == instance:
                self._control(row, action['action'], token)

    def _control(self, row, action, window_token=None):
        command = {'native_instance': row['native_instance'], 'user_intent': row['user_intent'],
                   'expected_sequence': row['sequence'], 'selection_epoch': self.native_epoch,
                   'action': action, 'command_id': uuid4().hex}
        if window_token:
            command['window_token'] = window_token
        result = self.native.control(command)
        return isinstance(result, dict) and result.get('queued') is True

    def _command_result(self, value):
        from .playback_presentation import result
        if type(value) is not dict or type(value.get('command_id')) is not str:
            return False
        stored = self.playback_commands.get(value.get('command_id'))
        if stored and stored['command']['expected']['boot_id'] != self.owner.boot_id:
            return False
        checked = result(value, stored['command'], strict=stored.get('strict_result', False)) if stored else None
        if checked is None or stored['status'] in ('applied', 'rejected', 'failed'):
            return False
        stored['status'] = checked['status']
        return True

    def _terminal_commands(self, response, command_id):
        """Settle only original stop ledgers; this observation never owns a player."""
        if (type(response.get('control_protocol')) is not int or response['control_protocol'] != 1
                or type(response.get('terminal_commands')) is not list
                or len(response['terminal_commands']) > 64):
            return
        for value in response['terminal_commands']:
            if (type(value) is dict and value.get('action') == 'user_stop'
                    and value.get('command_id') == command_id):
                self._command_result(value)

    def _playback_view(self, row, publish=True, recover_command=None, include_start_facts=False):
        from .playback_presentation import project
        owner, desired = self.owner, self.owner.desired
        unavailable = dict(available=False, reason='SCOPED_CONTROL_UNAVAILABLE')
        if (not desired or desired['cancelled'] or not row or row['phase'] != 'AV_STARTED'
                or self.native_epoch != self.reservation_epoch
                or not owner.owns_instance(owner.boot_id, owner.epoch, desired['request_id'], row['native_instance'])
                or row['file_identity'] != desired.get('file_identity')):
            return unavailable
        try:
            raw = self.native.subtitles()
            label = getattr(self.native, 'subtitle_status', lambda _: '')(row)
            view = project(raw, owner.boot_id, owner.epoch, row, label)
            if view['available']:
                if include_start_facts and 'start_facts' in view:
                    # Only the requested pure start read pays for these two IOs.
                    # Never add global properties to the scoped control surface.
                    from .playback_start_facts import video_observation
                    before = deepcopy(raw['receipt'])
                    try:
                        properties = self.native.video()
                        after = self.native.state()
                        video = video_observation(properties, before, raw['selection_epoch'], after)
                        if video is not None:
                            candidate = dict(view, start_facts=dict(view['start_facts'], video=video))
                            # Preserve the presentation's existing wire budget.
                            if len(json.dumps(candidate, ensure_ascii=False).encode('utf-8')) <= 12288:
                                view = candidate
                    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
                        pass  # Unsupported/failed video must preserve scoped audio/subtitles.
                if recover_command is not None:
                    for value in raw.get('commands', [])[:16]:
                        if type(value) is dict and value.get('command_id') == recover_command:
                            self._command_result(value)
                publisher = getattr(self.native, 'publish_playback_presentation', None)
                if publish and publisher is not None:
                    publisher(row, view)
            return view
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            return unavailable

    def _read_playback(self, include_owner=False, recover_command=None, include_start_facts=False):
        """Observe only; owner ticks, never browser reads, reconcile lifecycle.

        Retained command results may settle the existing ledger. No window,
        pause lease, playback ownership or skin publication is changed here.
        """
        unavailable = dict(available=False, reason='SCOPED_CONTROL_UNAVAILABLE')
        if include_owner:
            unavailable['mode'] = 'unavailable'
        try:
            response = self.native.state()
            if (type(response) is not dict or type(response.get('protocol')) is not int
                    or response['protocol'] != 1
                    or type(response.get('selection_epoch')) is not int):
                return unavailable
            # Native retains terminal stop results beyond player destruction and
            # later selections. Read them before current-player admission, never
            # refresh/reconcile lifecycle or infer success from idle/STOP state.
            if recover_command is not None:
                self._terminal_commands(response, recover_command)
            row = receipt(response.get('playback'))
            if recover_command is not None:
                original = self.playback_commands[recover_command]['command']['expected']
                if (not row or row['request_id'] != original['request_id']
                        or row['native_instance'] != original['native_instance']):
                    return unavailable
            # An unsupported or stale Bobbi instance must never enable global
            # fallback. Only native's explicitly untagged AV instance is an
            # ordinary Kodi/external player; this read does not claim it.
            if include_owner and row and row['phase'] == 'AV_STARTED' and row['request_id'] == '':
                return dict(available=False, mode='external', reason='NATIVE_KODI_INTERACTION')
            if response['selection_epoch'] != self.reservation_epoch:
                return unavailable
            view = self._playback_view(row, publish=False, recover_command=recover_command,
                                       include_start_facts=include_start_facts)
            return dict(view, mode='managed' if view['available'] else 'unavailable') if include_owner else view
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            return unavailable

    def _prior_playback_command(self, value):
        ident, scope = value['command_id'], value['expected']
        if scope['boot_id'] != self.owner.boot_id:
            return dict(command_id=ident, status='rejected')
        stored = self.playback_commands.get(ident)
        if stored:
            # Never re-submit after timeout, lost reply, or duplicate browser events.
            return dict(command_id=ident, status=stored['status'] if stored['command'] == value else 'rejected')
        return None

    @staticmethod
    def _playback_target_allowed(value, view):
        from .playback_presentation import TRANSPORT_ACTIONS
        if not view['available'] or view['expected'] != value['expected']:
            return False
        params, action = value['params'], value['action']
        if action in TRANSPORT_ACTIONS and not view.get(TRANSPORT_ACTIONS[action], False):
            return False
        if action == 'seek' and (not view['can_seek'] or params['position_ms'] >= view['duration_ms']):
            return False
        if action in ('audio_stream', 'manual_subtitle_stream'):
            streams = view['audio' if action == 'audio_stream' else 'subtitles']
            if not any(item['index'] == params['index'] and item['stream_key'] == params['stream_key'] for item in streams):
                return False
        return True

    @staticmethod
    def _playback_scope_retired(original, current, strict_result):
        """Only monotonic evidence makes a final command's old admission dead."""
        if original['boot_id'] != current['boot_id']:
            return False
        if original['epoch'] < current['epoch']:
            return strict_result or original['native_instance'] != current['native_instance']
        if not strict_result:
            # Old native receipts omit counters. Retiring a same-player ID
            # could let its delayed minimal result settle a new command.
            return False
        identity = ('epoch', 'request_id', 'native_instance', 'file_sha256', 'selection_epoch')
        counters = ('expected_sequence', 'user_intent', 'subtitle_intent', 'audio_intent')
        return (all(original[key] == current[key] for key in identity)
                and all(current[key] >= original[key] for key in counters)
                and any(current[key] > original[key] for key in counters))

    def _playback_admission(self, value):
        prior = self._prior_playback_command(value)
        if prior is not None:
            return prior
        ident = value['command_id']
        final = ('applied', 'rejected', 'failed')
        full = dict(command_id=ident, status='rejected', reason='PLAYBACK_COMMAND_LEDGER_FULL')
        if len(self.playback_commands) >= 256 and not any(
                row['status'] in final for row in self.playback_commands.values()):
            return full
        # Never refresh/reconcile first and rebase a stale user's expectation.
        # This exact pure observation also supplies retirement evidence; no TTL
        # alone can make a rejected, still-current command safe to forget.
        view = self._read_playback()
        if not self._playback_target_allowed(value, view):
            return dict(command_id=ident, status='rejected')
        if len(self.playback_commands) >= 256:
            for old_id, stored in tuple(self.playback_commands.items()):
                if (stored['status'] in final and self._playback_scope_retired(
                        stored['command']['expected'], view['expected'], stored.get('strict_result', False))):
                    del self.playback_commands[old_id]
                    if len(self.playback_commands) < 256:
                        break
        return full if len(self.playback_commands) >= 256 else None

    def _playback_command(self, value, row, *, admitted=False):
        from .playback_presentation import command, native_command, TRANSPORT_ACTIONS
        value = command(value)
        prior = self._prior_playback_command(value) if admitted else self._playback_admission(value)
        if prior is not None:
            return prior
        ident = value['command_id']
        view = self._playback_view(row)
        if not self._playback_target_allowed(value, view):
            return dict(command_id=ident, status='rejected')
        stored = dict(command=deepcopy(value), status='unknown', account_scope=deepcopy(self.selection_account),
            strict_result=(value['action'] in TRANSPORT_ACTIONS or view.get('transport_protocol') == 1))
        self.playback_commands[ident] = stored
        try:
            reply = self.native.control(native_command(value))
            # Admission ACKs identify the original command, even on rejection.
            # A malformed/lost ACK cannot prove that native did not receive it.
            if (type(reply) is dict and reply.get('command_id') == ident
                    and type(reply.get('queued')) is bool):
                stored['status'] = 'queued' if reply['queued'] else 'rejected'
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            pass  # Native may have received it; only the final receipt can resolve uncertainty.
        return dict(command_id=ident, status=stored['status'])

    def _segments(self, message, row):
        from . import media_segments
        operation = message['operation']
        args = tuple(message.get(key) for key in ('boot_id', 'epoch', 'request_id'))
        if (not self.owner._current(*args) or not row or row['native_instance'] != message.get('native_instance')
                or row['request_id'] != args[2]):
            return dict(available=False)
        view = self._playback_view(row, publish=operation != 'segment_status')
        if not view['available']:
            return dict(available=False)
        if operation == 'segment_register':
            segments = media_segments.normalize(message.get('segments'), row['file_identity'],
                view['duration_ms'] / 1000, monotonic())
            self.media_segments = dict(args=args, instance=row['native_instance'], segments=segments)
            return dict(accepted=bool(segments), count=len(segments))
        stored = self.media_segments
        if (not stored or stored['args'] != args or stored['instance'] != row['native_instance']
                or message.get('expected', view['expected']) != view['expected']):
            return dict(available=False)
        segment = media_segments.current(stored['segments'], view['position_ms'], view['duration_ms'],
                                         row['file_identity'], monotonic())
        if (not segment or not view['can_seek'] or segment['end_ms'] >= view['duration_ms']
                or message.get('segment_id', segment['segment_id']) != segment['segment_id']):
            return dict(available=False)
        if operation == 'segment_status':
            return dict(available=True, segment=dict(segment_id=segment['segment_id'], kind=segment['kind'],
                label=media_segments.LABELS[segment['kind']]), expected=view['expected'], auto_allowed=False)
        if operation == 'segment_action' and 'expected' in message:
            result = self._playback_command(dict(expected=message['expected'], command_id=message.get('command_id'),
                action='seek', params=dict(position_ms=segment['end_ms'])), row)
            return dict(result, queued=result['status'] == 'queued')
        return dict(available=False)

    def dispatch(self, message):
        """Mutations retain account CAS; pure presentation fences unlocked IO."""
        self._serial()
        if not isinstance(message, dict):
            raise ValueError('Object command required')
        scope = message.get('account_scope')
        if message.get('operation') in ('playback_command', 'playback_receipt'):
            payload = message.get('command') if message['operation'] == 'playback_command' else message
            ident = payload.get('command_id') if type(payload) is dict else None
            stored = self.playback_commands.get(ident) if type(ident) is str else None
            required = stored['account_scope'] if stored else self.selection_account
            if scope is not None and scope != required:
                return dict(available=False, status='rejected', reason='PLAYBACK_SCOPE_CHANGED')
            # Retained commands carry their original account authority through
            # selection changes; never rebind an old intent to the new account.
            scope = required
        if message.get('operation') in ('reserve_child', 'transport_status', 'transport_stop') and self.continuation:
            required = self.continuation.get('account_scope')
            if required is not None:
                if scope != required:
                    raise RuntimeError('CONTINUATION_ACCOUNT_CHANGED')
                scope = required
        desired = self.owner.desired
        if (self.selection_account is not None and desired
                and message.get('request_id') == desired['request_id']
                and message.get('operation') != 'select'):
            if scope is not None and scope != self.selection_account:
                raise RuntimeError('PLAYBACK_ACCOUNT_CHANGED')
            scope = self.selection_account
        if message.get('operation') == 'reserve_next_picker' and scope is None and self.accounts is not None:
            # Even an account-independent BT parent must not produce a delayed
            # picker after the user changes accounts. Capture only at EOF; an
            # existing playback/caller scope above must never be replaced.
            scope = self.accounts.snapshot()
            message = dict(message, account_scope=scope)
        if scope is not None:
            if self.accounts is None:
                raise RuntimeError('PLAYBACK_ACCOUNT_OWNER_UNAVAILABLE')
            if message.get('operation') == 'playback_presentation':
                # Slow native state/catalog reads must not hold the account
                # lock also needed by every live stream cancellation check.
                # Only this pure read is eligible: receipt recovery may settle
                # the command ledger, and other observations reconcile owner state.
                captured = self.accounts.run_if_current(scope, lambda: deepcopy(scope))
                if self.profile_current() is not True:
                    raise OSError('PROFILE_CHANGED')
                value = self._dispatch(message)
                def publish_current():
                    # Waiting for the account CAS cannot renew profile authority.
                    if self.profile_current() is not True:
                        raise OSError('PROFILE_CHANGED')
                    return value
                # Never rebind a completed view after account switch/ABA/logout.
                return self.accounts.run_if_current(captured, publish_current)
            return self.accounts.run_if_current(scope, lambda: self._dispatch(message))
        return self._dispatch(message)

    def _dispatch(self, message):
        self._serial()
        if not isinstance(message, dict):
            raise ValueError('Object command required')
        operation = message.get('operation')
        if operation == 'capabilities':
            from bobbi_core import CORE_VERSION, CORE_CAPABILITIES
            return dict(version=CORE_VERSION, capabilities=list(CORE_CAPABILITIES))
        if operation == 'resource_snapshot':
            if set(message) != {'operation'}:
                raise ValueError('Read-only resource snapshot takes no arguments')
            response = self.native.state()
            if (not isinstance(response, dict) or type(response.get('protocol')) is not int
                    or response['protocol'] != 1 or 'playback' not in response):
                raise RuntimeError('Native resource observation unavailable')
            raw = response['playback']
            checked = receipt(raw) if raw is not None else None
            if raw is not None and checked is None:
                raise ValueError('Native resource receipt invalid')
            # Do not call refresh(): observing retention must never reconcile
            # windows, pause/resume, claim playback or mutate playback authority.
            return dict(protocol=1, playback=checked)
        if operation == 'return_anchor_state':
            if set(message) != {'operation'}:
                raise ValueError('Read-only return anchor state takes no arguments')
            response = self.native.state()
            if (not isinstance(response, dict) or type(response.get('protocol')) is not int
                    or response['protocol'] != 1):
                raise RuntimeError('Native return anchor observation unavailable')
            proto = response.get('return_anchor_protocol')
            anchor = response.get('return_anchor')
            return dict(
                protocol=proto if type(proto) is int else 0,
                anchor=deepcopy(anchor) if isinstance(anchor, dict) else None,
            )
        if operation == 'next_summary':
            # Presentation only: unlike normal owner commands this path does
            # not call refresh/reconcile or issue player/window commands.
            from bobbi_core.next_episode_summary import checked, envelope
            value = checked(message.get('summary'))
            args = (message.get('boot_id'), message.get('epoch'), message.get('request_id'))
            instance = message.get('native_instance')
            fresh = self.native.state()
            row = receipt(fresh.get('playback')) if (isinstance(fresh, dict)
                and type(fresh.get('protocol')) is int and fresh['protocol'] == 1
                and fresh.get('selection_epoch') == self.reservation_epoch) else None
            observed = self.owner.observed or {}
            if (not self.owner._current(*args) or not row or row['phase'] != 'AV_STARTED'
                    or row['request_id'] != args[2] or row['native_instance'] != instance
                    or observed.get('native_instance') != instance
                    or row.get('file_identity') != self.owner.desired.get('file_identity')
                    or self.owner.desired.get('file_evidence') in PLAY_ONCE_EVIDENCE):
                return {'accepted': False}
            account = deepcopy(self.selection_account or message.get('account_scope'))
            self.next_presentation = (args, instance, account, envelope(value, 'native',
                dict(boot_id=args[0], epoch=args[1], request_id=args[2], native_instance=instance), account, args[1]))
            return {'accepted': True}
        if (operation == 'playback_presentation'
                and message.get('account_scope') is not None and self.selection_account != message['account_scope']):
            return dict(available=False, status='rejected', reason='PLAYBACK_SCOPE_CHANGED')
        if operation == 'playback_presentation':
            include_owner = message.get('include_owner', False)
            include_start_facts = message.get('include_start_facts', False)
            if type(include_owner) is not bool or type(include_start_facts) is not bool:
                raise ValueError('Boolean presentation request required')
            return self._read_playback(include_owner=include_owner, include_start_facts=include_start_facts)
        if operation == 'playback_receipt':
            from .playback_presentation import expected
            scope = expected(message.get('expected'))
            stored = self.playback_commands.get(message.get('command_id'))
            if (scope['boot_id'] != self.owner.boot_id or not stored
                    or stored['command']['expected'] != scope):
                return dict(status='unknown')
            if stored['status'] in ('queued', 'unknown'):
                self._read_playback(recover_command=message['command_id'])
            return dict(command_id=message['command_id'], status=stored['status'])
        if operation == 'playback_command':
            from .playback_presentation import command, TRANSPORT_ACTIONS
            value = command(message.get('command'))
            prior = self._playback_admission(value)
            if prior is not None:
                return prior
            # Duplicate/full admissions above are entirely read-only. Explicit
            # user transport must not incidentally acquire/release a window lease.
            row = self.refresh(reconcile_windows=value['action'] not in TRANSPORT_ACTIONS)
            return self._playback_command(value, row, admitted=True)
        row = self.refresh(reconcile_windows=operation in _WINDOW_CONTROL_OPERATIONS)
        owner = self.owner
        if operation in ('segment_register', 'segment_status', 'segment_action'):
            return self._segments(message, row)
        if operation == 'snapshot':
            return owner.snapshot()
        args = (message.get('boot_id'), message.get('epoch'), message.get('request_id'))
        if operation == 'next_picker_status':
            permit = self.next_picker
            terminal_matches = bool(permit and row and row['phase'] == 'TERMINAL'
                and row['reason'] == 'NATURAL_EOF'
                and row['native_instance'] == permit['native_instance']
                and row['request_id'] == permit['parent_request_id']
                and row['user_intent'] == permit['native_user_intent'])
            allowed = bool(permit and permit['args'] == args and owner._current(*args)
                and self.native_epoch == self.reservation_epoch
                and owner.observed is None
                and (self.native_idle or terminal_matches)
                and type(permit['gui_user_intent']) is int and permit['gui_user_intent'] >= 0
                and type(self.gui_state.get('gui_user_intent')) is int
                and self.gui_state.get('gui_user_intent') == permit['gui_user_intent'])
            if permit and permit['args'] == args and not allowed:
                # A newer player/UI interaction is final revocation, not a
                # temporary reason to retry and reopen this old picker later.
                self.next_picker = None
            return dict(allowed=allowed, snapshot=owner.snapshot())
        if operation == 'reserve_next_picker':
            # EOF grants permission to show choices, never to bind/start a source.
            # Reserve before optional metadata/search IO spends the retained
            # native terminal's three-second admission window.
            child = message.get('child_request_id')
            if (not isinstance(child, str) or not re.fullmatch('[0-9a-f]{32}', child)
                    or child == args[2]):
                raise ValueError('Fresh next-picker request identity required')
            terminal = owner.terminal
            ended = self._continuation_receipt(row)
            instance = message.get('native_instance')
            if (self.continuation or self.next_picker or not owner._current(*args)
                    or self.native_epoch != self.reservation_epoch or owner.observed is not None
                    or type(self.gui_state.get('gui_user_intent')) is not int
                    or self.gui_state['gui_user_intent'] < 0
                    or not ended or ended['phase'] != 'TERMINAL' or ended['reason'] != 'NATURAL_EOF'
                    or ended['native_instance'] != instance or ended['request_id'] != args[2]
                    or not terminal or terminal['native_instance'] != instance
                    or not owner.consume_next(*args, instance)):
                return {'reserved': False}
            permit = dict(parent_request_id=args[2], native_instance=instance,
                native_user_intent=ended['user_intent'],
                gui_user_intent=self.gui_state.get('gui_user_intent'))
            scope = self.selection_account if self.selection_account is not None else message.get('account_scope')
            selected = self.dispatch(dict(operation='select', boot_id=args[0], epoch=args[1],
                request_id=child, selection_identity='next-picker:' + args[2], account_scope=scope))
            permit['args'] = (selected['boot_id'], selected['epoch'], child)
            self.next_picker = permit
            return dict(reserved=True, snapshot=selected, account_scope=deepcopy(self.selection_account))
        if operation == 'startup_failure':
            # Read-only recovery receipt. Cancellation still revokes ALL control
            # rights; acknowledging an exact failed open does not restore them.
            desired, terminal, native = owner.desired, owner.terminal, self.last_native
            if (args != (owner.boot_id, owner.epoch, (desired or {}).get('request_id'))
                    or self.dismissed_startup_failure == args
                    or self.native_epoch != self.reservation_epoch
                    or not desired or not desired['start_claimed'] or not desired['file_bound']
                    or desired['file_identity'] != message.get('file_identity')
                    or not terminal or terminal['request_id'] != args[2]
                    or terminal['epoch'] != args[1] or terminal['reason'] != 'ERROR'
                    or terminal['av_started'] or terminal['file_identity'] != desired['file_identity']
                    or owner.observed is not None or not native
                    or native['phase'] != 'TERMINAL' or native['reason'] != 'ERROR'
                    or native['native_instance'] != terminal['native_instance']
                    or native['request_id'] != args[2] or native['url_sha256'] != self.bound_url
                    or (row is not None and row != native)):
                return {'failed': False}
            return dict(failed=True, receipt=dict(boot_id=args[0], epoch=args[1], request_id=args[2],
                file_identity=terminal['file_identity'], native_instance=terminal['native_instance'],
                url_sha256=self.bound_url))
        if operation == 'font_preflight_guard':
            if set(message) != {'operation', 'boot_id', 'epoch', 'request_id', 'file_identity'}:
                raise ValueError('Exact font preflight ownership required')
            desired = owner.desired
            allowed = bool(owner._current(*args)
                and self.native_epoch == self.reservation_epoch
                and desired and desired['file_bound'] and desired['start_claimed']
                and desired['file_identity'] == message['file_identity']
                and (self.native_idle or (row and row['phase'] == 'TERMINAL'))
                and owner.observed is None)
            return {'allowed': allowed}
        if operation == 'select':
            old = owner.snapshot()
            if 'retry_from' in message and (not isinstance(message['retry_from'], dict)
                                          or message.get('account_scope') is None):
                raise ValueError('Exact automatic retry guard required')
            result = owner.select(*args, message.get('selection_identity'), retry_from=message.get('retry_from'))
            if owner.epoch != old['epoch']:
                reserved = self.native.intent({'expected_epoch': self.native_epoch, 'request_id': args[2]})
                if not isinstance(reserved, dict) or reserved.get('reserved') is not True:
                    owner.cancel(owner.boot_id, owner.epoch, args[2])
                    raise RuntimeError('Native selection changed; stale intent rejected')
                self.reservation_epoch = reserved['selection_epoch']
                self.selection_gui_intent = self.gui_state['gui_user_intent']
                self.selection_account = deepcopy(message.get('account_scope'))
                # Original IDs/expectations survive selection for receipt-only
                # recovery. Admission retires only proved-stale final records;
                # pending/unknown entries are never evicted to make room.
                self.media_segments = None
                self.transport_child = None
                self.transport_attempt = None
                self.account_revocation = None
                self.continuation = None
                self.reserved_continuation = False
                self.next_picker = None
                self.subtitle_pending = None
                self.manual_subtitle = None
                self.start_receipt = None
                self.start_receipt_consumed = False
                self.loading_close = None
                self.fullscreen_attempt = None
                self.bound_url, self.pending_stop = None, None
                self.previous_instance = row['native_instance'] if row and row['phase'] != 'TERMINAL' else None
                if row and row['phase'] != 'TERMINAL' and owner.observed is None:
                    owner.observe_external(row['native_instance'], row['file_identity'] or row['url_sha256'])
            return result
        if operation == 'bind_file':
            # Identity remains UI-only even if native intent applied but its
            # reply was lost before the permit could be returned/stored.
            if owner.desired and owner.desired['selection_identity'].startswith('next-picker:'):
                return {'bound': False}
            if self.transport_child and (message.get('file_identity') != self.transport_child['file_identity']
                    or args[2] != self.transport_child['child_request_id']):
                return {'bound': False}
            url_hash = message.get('url_sha256')
            if not isinstance(url_hash, str) or not SHA.fullmatch(url_hash):
                raise ValueError('Actual resolved transport digest required, not media hash')
            if self.bound_url is not None and self.bound_url != url_hash:
                return {'bound': False}
            accepted = owner.bind_file(*args, message.get('selection_identity'), message.get('file_identity'),
                                      message.get('file_evidence', 'AUTO_VERIFIED_FILE'))
            if accepted:
                self.bound_url = url_hash
            return {'bound': accepted}
        if operation == 'torrent_subtitle_context':
            from bobbi_core.torrent_subtitles import checked_context
            if (not owner._current(*args) or self.native_epoch != self.reservation_epoch
                    or not owner.desired['file_bound'] or not owner.desired['start_claimed']):
                return {'registered': False}
            metadata = checked_context(message.get('torrent'), owner.desired['file_identity'])
            setter = getattr(self.native, 'set_torrent_context', None)
            if setter is None:
                return {'registered': False}
            setter(args[2], owner.desired['file_identity'], metadata)
            return {'registered': True}
        if operation == 'register_manual_subtitle':
            from bobbi_core.manual_subtitle import export_to_native_cache
            if (not owner._current(*args) or self.native_epoch != self.reservation_epoch
                    or not owner.desired['file_bound'] or not owner.desired['start_claimed']):
                return {'registered': False, 'reason': 'STALE'}
            file_identity = message.get('file_identity')
            if file_identity is not None and file_identity != owner.desired['file_identity']:
                return {'registered': False, 'reason': 'FILE_IDENTITY_MISMATCH'}
            if self.subtitle_root is None or self.profile_current() is not True:
                return {'registered': False, 'reason': 'SUBTITLE_ROOT_UNAVAILABLE'}
            acct_check = self.accounts.is_current if self.accounts is not None else None
            exported = export_to_native_cache(
                message.get('manual_subtitle'),
                args[2],
                self.subtitle_root,
                account_current=acct_check,
                current=self.profile_current,
            )
            if exported is None:
                return {'registered': False, 'reason': 'SUBTITLE_EXPORT_INVALID'}
            existing = self.manual_subtitle
            if (existing is not None and existing['request_id'] == args[2]
                    and existing['file_identity'] == owner.desired['file_identity']):
                if existing['sha256'] == exported['sha256']:
                    return {'registered': True, 'path': existing['path'],
                            'sha256': existing['sha256'], 'bytes': existing['bytes']}
                return {'registered': False, 'reason': 'ALREADY_REGISTERED'}
            self.manual_subtitle = dict(
                request_id=args[2],
                file_identity=owner.desired['file_identity'],
                path=exported['path'],
                sha256=exported['sha256'],
                bytes=exported['bytes'],
                origin=exported['origin'],
                account_scope=deepcopy(exported['account_scope']),
                applied=False,
                result=None,
                pending=None,
            )
            return {'registered': True, 'path': exported['path'],
                    'sha256': exported['sha256'], 'bytes': exported['bytes']}
        if operation in ('claim_start', 'claim_status'):
            if owner.desired and owner.desired['selection_identity'].startswith('next-picker:'):
                return {'status': 'UI_ONLY'}
            if not owner._current(*args) or self.native_epoch != self.reservation_epoch:
                return {'status': 'STALE'}
            claim_id = message.get('claim_id')
            if claim_id is not None and (not isinstance(claim_id, str)
                    or not re.fullmatch('[0-9a-f]{32}', claim_id)):
                raise ValueError('Exact claim command identity required')
            if operation == 'claim_status' and claim_id is None:
                raise ValueError('Receipt query requires its command identity')
            if (self.reserved_continuation
                    and self.gui_state.get('gui_user_intent') != self.selection_gui_intent):
                owner.cancel(*args)
                return {'status': 'STALE'}
            if owner.desired['resolver_failure']:
                return {'status': 'STALE'}
            if self.start_receipt is not None:
                expected = dict(boot_id=args[0], epoch=args[1], request_id=args[2],
                    claim_id=claim_id, route=message.get('route'),
                    file_identity=owner.desired['file_identity'], url_sha256=self.bound_url)
                if expected != self.start_receipt:
                    return {'status': 'ALREADY_CLAIMED'}
                if (self.start_receipt_consumed or owner.desired['observed_once'] or owner.observed is not None
                        or (row and row['phase'] != 'TERMINAL')):
                    return {'status': 'CONSUMED'}
                return {'status': 'CLAIMED', 'receipt': deepcopy(self.start_receipt)}
            if operation == 'claim_status':
                return {'status': 'ALREADY_CLAIMED' if owner.desired['start_claimed'] else 'NOT_RECEIVED'}
            target = owner.stop_barrier_target(*args)
            if target:
                if target['native_instance'] != self.previous_instance:
                    return {'status': 'OTHER_PLAYBACK'}
                if not row or row['native_instance'] != target['native_instance']:
                    return {'status': 'WAIT_TERMINAL'}
                stop_key = (row['native_instance'], row['sequence'], row['user_intent'])
                if self.pending_stop != stop_key:
                    if not self._control(row, 'stop'):
                        return {'status': 'CONTROL_UNAVAILABLE'}
                    self.pending_stop = stop_key
                return {'status': 'WAIT_TERMINAL'}
            # A newer external open must not be silently stopped or displaced.
            if row and row['phase'] != 'TERMINAL':
                return {'status': 'OTHER_PLAYBACK'}
            if not owner.desired['file_bound']:
                return {'status': 'UNBOUND_FILE'}
            if not owner.claim_start(*args, message.get('route')):
                return {'status': 'ALREADY_CLAIMED'}
            if claim_id is None:
                return {'status': 'CLAIMED'}  # Isolated legacy caller, no replay rights.
            self.start_receipt = dict(boot_id=args[0], epoch=args[1], request_id=args[2],
                claim_id=claim_id, route=message.get('route'),
                file_identity=owner.desired['file_identity'], url_sha256=self.bound_url)
            return {'status': 'CLAIMED', 'receipt': deepcopy(self.start_receipt)}
        if operation == 'resolver_failed':
            return {'recorded': owner.resolver_failed(*args, message.get('category'))}
        if operation == 'cancel':
            if args == (owner.boot_id, owner.epoch, (owner.desired or {}).get('request_id')):
                self.dismissed_startup_failure = args
            observed = deepcopy(owner.observed)
            accepted = owner.cancel(*args)
            if accepted:
                self.manual_subtitle = None
                if self.fullscreen_attempt and self.fullscreen_attempt['args'] == args and not owner.desired['fullscreen_confirmed']:
                    self._handoff_note(args[2], 'FAIL', 'NATIVE_FULLSCREEN_UNCONFIRMED',
                                       2 if self.fullscreen_attempt['retried'] else 1)
                cancelled_native = False
                if self.native_epoch == self.reservation_epoch:
                    reserved = self.native.intent({'expected_epoch': self.native_epoch, 'request_id': ''})
                    cancelled_native = (isinstance(reserved, dict) and reserved.get('reserved') is True
                                        and type(reserved.get('selection_epoch')) is int)
                    if cancelled_native:
                        self.native_epoch = reserved['selection_epoch']
                if cancelled_native and row and row['request_id'] == args[2] and row['phase'] != 'TERMINAL':
                    self._control(row, 'stop')
            return {'cancelled': accepted}
        if operation == 'register_window':
            return {'registered': owner.register_window(*args, message.get('token'), message.get('role'))}
        if operation == 'begin_window_close':
            token = message.get('token')
            registered = owner.windows.get(token) if isinstance(token, str) else None
            window = self._loading_window(message.get('dialog_id'), token)
            if (self.fullscreen_attempt is not None or not owner._current(*args)
                    or not registered or registered['role'] != 'loading'
                    or not row or row['phase'] != 'AV_STARTED'
                    or not owner.owns_instance(*args, row['native_instance'])
                    or not window or not window['visible'] or not window['matching']
                    or type(self.gui_state['gui_generation']) is not int
                    or self.gui_state['gui_user_intent'] != self.selection_gui_intent):
                return {'tracked': False}
            self.loading_close = dict(args=args, token=token, dialog_id=message['dialog_id'],
                instance=row['native_instance'], native_intent=row['user_intent'],
                generation=self.gui_state['gui_generation'], active_window=window['active_window'],
                released=False, hidden=False)
            self._handoff_note(args[2], 'WINDOW_CLOSE', 'OWNED_LOADING_VISIBLE', 0)
            return {'tracked': True}
        if operation == 'close_window':
            pending = self.loading_close
            # A removed token alone proves nothing. Only this retained tracked
            # close receipt can acknowledge a lost reply, while the exact
            # request/native instance and original GUI intent remain current.
            if (pending and pending['released'] and pending['args'] == args
                    and pending['token'] == message.get('token')
                    and row and row['phase'] == 'AV_STARTED'
                    and row['native_instance'] == pending['instance']
                    and owner.owns_instance(*args, pending['instance'])
                    and row['user_intent'] == pending['native_intent']
                    and self.native_epoch == self.reservation_epoch
                    and self.gui_state['gui_user_intent'] == self.selection_gui_intent):
                return {'closed': True}
            closed = owner.close_window(*args, message.get('token'))
            if closed and pending and pending['args'] == args and pending['token'] == message.get('token'):
                pending['released'] = True
                window = self._loading_window(pending['dialog_id'], pending['token'])
                pending['hidden'] = bool(window and not window['visible']
                    and window['active_window'] == pending['active_window'])
            return {'closed': closed}
        instance = message.get('native_instance')
        if operation == 'auto_chinese_subtitle':
            result = self._auto_chinese_subtitle(args, instance, row, message.get('subtitle_context'))
            self._publish_subtitle_status(args, instance, result,
                                          message.get('subtitle_final_attempt') is True)
            return result
        if operation == 'apply_manual_subtitle':
            result = self._apply_manual_subtitle(args, instance, row)
            if result.get('status') not in ('NO_MANUAL_SUBTITLE', 'STALE'):
                self._publish_subtitle_status(args, instance, result,
                                              message.get('subtitle_final_attempt') is True)
            return result
        if operation in ('transport_capture', 'transport_status', 'transport_stop'):
            from .transport_handoff import dispatch
            result = dispatch(self, message, row, args)
            if (operation == 'transport_status' and result.get('state') == 'CAPTURED'
                    and row and any(window.get('request_id') == args[2]
                        and window.get('native_instance') == row['native_instance']
                        for window in self.gui_state['windows'].values())):
                # A fresh native window invalidates a live capture even before
                # the resident tick acquires its pause lease. Observation must
                # not acquire that lease or issue the pause itself.
                self.continuation = None
                return dict(state='REJECTED')
            return result
        if operation in ('authorize_next', 'manual_next'):
            identity = message.get('selection_identity')
            if not isinstance(identity, str) or not identity or len(identity) > 1024:
                raise ValueError('Exact next-release identity required')
            if (self.continuation or not owner._current(*args)
                    or owner.desired['file_evidence'] in PLAY_ONCE_EVIDENCE):
                return {'authorized': False}
            if operation == 'authorize_next':
                row = self._continuation_receipt(row)
                if row is None or row['native_instance'] != instance:
                    return {'authorized': False}
                accepted = owner.consume_next(*args, instance)
            else:
                accepted = bool(row and row['phase'] == 'AV_STARTED'
                    and row['native_instance'] == instance and owner.owns_instance(*args, instance))
                if accepted:
                    accepted = self._control(row, 'stop')
            if not accepted:
                return {'authorized': False}
            self.continuation = dict(token=uuid4().hex, request_id=args[2],
                native_instance=instance, selection_identity=identity,
                native_user_intent=row['user_intent'] if row else None,
                gui_user_intent=self.gui_state.get('gui_user_intent'),
                kind='natural' if operation == 'authorize_next' else 'manual',
                account_scope=deepcopy(message.get('account_scope')))
            self._continuation_note('GRANTED', self.continuation)
            return {'authorized': True, 'token': self.continuation['token']}
        if operation == 'reserve_child':
            row = self._continuation_receipt(row)
            grant, terminal = self.continuation, owner.terminal
            transport = grant and grant['kind'] == 'transport'
            allowed_reasons = ({'STOP'} if transport else
                               {'NATURAL_EOF'} if grant and grant['kind'] == 'natural' else {'STOP', 'NATURAL_EOF'})
            capsule = None
            if transport:
                from .transport_handoff import checked_receipt, matches_grant
                capsule = checked_receipt(self.native_handoff)
                if (not matches_grant(capsule, grant) or capsule['phase'] != 'STOPPED'
                        or not capsule['restorable'] or not 0 <= monotonic() - grant['started'] <= 30
                        or capsule['command_id'] != grant.get('stop_command_id')
                        or message.get('child_request_id') != grant['child_request_id']):
                    raise RuntimeError('Transport recovery requires its exact stopped capsule')
            if (not owner._current(*args) or not grant or not terminal
                    or grant['request_id'] != args[2] or grant['token'] != message.get('token')
                    or grant['selection_identity'] != message.get('selection_identity')
                    or terminal['native_instance'] != grant['native_instance']
                    or not row or row['native_instance'] != grant['native_instance']
                    or row['user_intent'] != grant['native_user_intent']
                    or self.gui_state.get('gui_user_intent') != grant['gui_user_intent']
                    or terminal['reason'] not in allowed_reasons or owner.observed is not None):
                raise RuntimeError('Continuation has no matching terminal and one-use grant')
            result = self.dispatch(dict(operation='select', boot_id=args[0], epoch=args[1],
                request_id=message.get('child_request_id'), selection_identity=grant['selection_identity'],
                account_scope=grant.get('account_scope')))
            self.reserved_continuation = True
            self._continuation_note('CHILD_RESERVED', grant, result['desired']['request_id'])
            if transport:
                self.transport_child = dict(child_request_id=grant['child_request_id'],
                    file_identity=grant['file_identity'], capsule=capsule['token'], position_ms=capsule['position_ms'])
            return result
        if operation == 'consume_next':
            return {'consumed': owner.consume_next(*args, instance)}
        if operation == 'return_to_menu':
            return {'accepted': owner.user_action(*args, instance, operation)}
        if operation == 'claim_fullscreen':
            return {'claimed': owner.claim_fullscreen(*args, instance)}
        if operation == 'request_fullscreen':
            gui = self.gui_state
            return_window_id = message.get('return_window_id')
            if return_window_id is not None:
                if type(return_window_id) is not int or not 13000 <= return_window_id <= 13099:
                    raise ValueError('Bounded Python window id required for return anchor')
            if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
                    or type(gui['gui_generation']) is not int or type(self.selection_gui_intent) is not int
                    or gui['gui_user_intent'] != self.selection_gui_intent
                    or not owner.claim_fullscreen(*args, instance)):
                return {'queued': False}
            command = dict(native_instance=instance, request_id=args[2],
                           selection_epoch=self.reservation_epoch,
                           gui_generation=gui['gui_generation'], gui_user_intent=self.selection_gui_intent)
            if return_window_id is not None and self.return_anchor_protocol == 1:
                command['return_window_id'] = return_window_id
            self.fullscreen_attempt = dict(args=args, instance=instance, generation=gui['gui_generation'],
                gui_intent=self.selection_gui_intent, native_intent=row['user_intent'],
                owner_intent=owner.user_intent, started=monotonic(), retried=False,
                return_window_id=return_window_id)
            self._handoff_note(args[2], 'REQUEST', 'CONDITIONAL_NATIVE_COMMAND', 1)
            result = self.native.fullscreen(command)
            return {'queued': isinstance(result, dict) and result.get('queued') is True}
        if operation == 'confirm_fullscreen':
            # A caller-controlled visibility bool is not a native GUI receipt.
            actual = self.gui_state.get('fullscreen_instance') == instance
            was_confirmed = bool(owner.desired and owner.desired['fullscreen_confirmed'])
            confirmed = owner.confirm_fullscreen(*args, instance, actual)
            if confirmed and not was_confirmed:
                self._handoff_note(args[2], 'CONFIRM', 'NATIVE_INSTANCE_RECEIPT',
                    2 if self.fullscreen_attempt and self.fullscreen_attempt['retried'] else 1)
            elif not confirmed:
                self._retry_retired_loading_fullscreen(args, instance, row)
            return {'confirmed': confirmed}
        if operation in ('acquire_pause', 'release_pause'):
            if not row or row['native_instance'] != instance:
                return {'queued': False}
            if operation == 'acquire_pause':
                action = owner.acquire_pause(*args, instance, message.get('token'), row['paused'])
            else:
                action = owner.release_pause(*args, instance, message.get('token'))
            return {'queued': bool(action and self._control(row, action['action'], message.get('token')))}
        raise ValueError('Unknown playback-owner operation')

    def _publish_subtitle_status(self, args, instance, result, final_attempt=False):
        """Presentation has the same serialized owner as native subtitle work."""
        publish = getattr(self.native, 'publish_subtitle_status', None)
        if publish is None or result.get('status') == 'STALE':
            return
        try:
            current = self.refresh(strict_protocol=True)
            event = self.history.items.get(instance)
            previous = self.subtitle_status_receipt
            if previous and previous['native_instance'] != instance:
                previous = None
            if (current and current['phase'] == 'AV_STARTED'
                    and current['native_instance'] == instance
                    and current['request_id'] == args[2]
                    and event and event['sequence'] == current['sequence']
                    and subtitle_snapshot_follows(current, event)
                    and subtitle_snapshot_follows(current, previous)
                    and self.native_epoch == self.reservation_epoch
                    and self.owner.owns_instance(*args, instance)):
                # A display watermark is not an accepted playback event. Keep
                # manual intent even if later native reads repeat an older row.
                self.subtitle_status_receipt = deepcopy(current)
                publish(current, result.get('status'), final_attempt)
        except (OSError, ValueError, RuntimeError):
            # Unknown native/presentation state is not a stop, a new owner, or
            # permission to replace manual intent. It cannot fail playback.
            return

    def _auto_chinese_subtitle(self, args, instance, row, context=None):
        from bobbi_core.subtitle_language import chinese_track

        if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
                or not self.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        catalog = self.native.subtitles()
        if not isinstance(catalog, dict) or catalog.get('status') != 'READY':
            return {'status': 'CATALOG_UNAVAILABLE'}
        captured = receipt(catalog.get('receipt'))
        if (not captured or captured['native_instance'] != instance
                or captured['request_id'] != args[2] or captured['phase'] != 'AV_STARTED'
                or catalog.get('selection_epoch') != self.reservation_epoch):
            return {'status': 'STALE'}
        for key in ('subtitle_intent', 'subtitle_auto_intent'):
            if type(captured.get(key)) is not int or captured[key] < 0:
                return {'status': 'INTENT_PROTOCOL_UNAVAILABLE'}
        if captured['subtitle_intent'] != captured['subtitle_auto_intent']:
            return {'status': 'MANUAL_PRESERVED'}
        if (self.manual_subtitle is not None
                and self.manual_subtitle['request_id'] == args[2]
                and self.manual_subtitle['file_identity'] == captured.get('file_identity')):
            return {'status': 'MANUAL_PRESERVED'}
        completed_key = (instance, args[2], captured['subtitle_intent'], self.reservation_epoch)
        if self.subtitle_completed and self.subtitle_completed[0] == completed_key:
            return dict(self.subtitle_completed[1])
        context_setter = getattr(self.native, 'set_subtitle_context', None)
        if context_setter is not None and context is not None:
            context_setter(captured, context)
        if captured.get('subtitle_file_applied') is True:
            current = self.refresh()
            if (not current or current['native_instance'] != instance
                    or current.get('subtitle_intent') != captured['subtitle_intent']
                    or not self.owner.owns_instance(*args, instance)
                    or not isinstance(captured.get('subtitle_file_sha256'), str)
                    or not SHA.fullmatch(captured['subtitle_file_sha256'])):
                return {'status': 'STALE'}
            candidate = (self.subtitle_pending and self.subtitle_pending.get('candidate') is True
                         and self.subtitle_pending['claim'][:2] == (instance, captured.get('subtitle_file_sha256')))
            result = {'status': ('CANDIDATE_LOADED' if candidate else 'CONFIRMED') if catalog.get('visible') is True else 'CONTROL_NOT_CONFIRMED',
                      'subtitle_sha256': captured.get('subtitle_file_sha256')}
            if catalog.get('visible') is True:
                self.subtitle_completed = (completed_key, result)
            return result
        streams = catalog.get('streams')
        if not isinstance(streams, list) or len(streams) > 256:
            return {'status': 'CATALOG_UNAVAILABLE'}
        track = chinese_track(streams)
        if track is None:
            return self._auto_external_subtitle(args, instance, captured)
        if not isinstance(track.get('stream_key'), str) or not SHA.fullmatch(track['stream_key']):
            return {'status': 'STREAM_IDENTITY_UNAVAILABLE'}
        # Re-read before admission; the native actor repeats this comparison at
        # execution and also verifies the actual stream fingerprint, not ordinal.
        current = self.refresh()
        if (not current or current['native_instance'] != instance
                or current.get('subtitle_intent') != captured['subtitle_intent']
                or not self.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        if catalog.get('current_index') == track['index'] and catalog.get('visible') is True:
            cancel_lookup = getattr(self.native, 'cancel_external_subtitle_lookup', None)
            if cancel_lookup is not None:
                cancel_lookup()
            self.subtitle_pending = None
            result = {'status': 'CONFIRMED', 'stream_key': track['stream_key']}
            self.subtitle_completed = (completed_key, result)
            return result
        claim = (instance, track['stream_key'], captured['subtitle_intent'], self.reservation_epoch)
        if (self.subtitle_pending and self.subtitle_pending['claim'][0] == instance
                and self.subtitle_pending['claim'][2:] == claim[2:]):
            return {'status': 'QUEUED' if monotonic() - self.subtitle_pending['submitted'] < 3.0
                    else 'CONTROL_NOT_CONFIRMED', 'stream_key': track['stream_key']}
        command = dict(native_instance=instance, request_id=args[2],
            selection_epoch=self.reservation_epoch, subtitle_intent=captured['subtitle_intent'],
            command_id=uuid4().hex, index=track['index'], stream_key=track['stream_key'])
        accepted = self.native.subtitle(command)
        if isinstance(accepted, dict) and accepted.get('queued') is True:
            self.subtitle_pending = dict(claim=claim, submitted=monotonic(), command_id=command['command_id'])
            cancel_lookup = getattr(self.native, 'cancel_external_subtitle_lookup', None)
            if cancel_lookup is not None:
                cancel_lookup()
        return {'status': 'QUEUED' if isinstance(accepted, dict) and accepted.get('queued') is True
                else 'CONTROL_UNAVAILABLE', 'stream_key': track['stream_key']}

    def _auto_external_subtitle(self, args, instance, captured):
        if self.subtitle_root is None or self.profile_current() is not True:
            return {'status': 'SUBTITLE_SERVICE_UNAVAILABLE'}
        lookup = getattr(self.native, 'external_subtitle', None)
        if lookup is None:
            return {'status': 'NO_FULL_CHINESE_TRACK'}
        try:
            result = lookup(captured)
        except (OSError, ValueError, RuntimeError):
            return {'status': 'SUBTITLE_SERVICE_UNAVAILABLE'}
        if not isinstance(result, dict) or result.get('state') not in ('ready', 'candidate'):
            if isinstance(result, dict) and result.get('state') == 'pending':
                return {'status': 'SUBTITLE_PREPARING'}
            return _subtitle_failure(result.get('reason') if isinstance(result, dict) else None)
        if any(result.get(k) != captured[k] for k in ('native_instance', 'request_id', 'subtitle_intent')):
            return {'status': 'STALE'}
        file = result.get('file')
        import os
        root = self.subtitle_root + os.sep
        if (not isinstance(file, dict) or set(file) != {'path', 'sha256', 'bytes'}
                or not isinstance(file['path'], str) or not file['path'].startswith(root)
                or not re.fullmatch(r'[0-9a-f]{32}\.(?:srt|ass|ssa|vtt)', file['path'][len(root):])
                or not isinstance(file['sha256'], str) or not SHA.fullmatch(file['sha256'])
                or type(file['bytes']) is not int or not 0 < file['bytes'] <= 8 * 1024 * 1024):
            return {'status': 'SUBTITLE_EXPORT_INVALID'}
        current = self.refresh()
        if (self.profile_current() is not True or not current or current['phase'] != 'AV_STARTED' or current['native_instance'] != instance
                or current.get('subtitle_intent') != captured['subtitle_intent']
                or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
                or not self.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        claim = (instance, file['sha256'], captured['subtitle_intent'], self.reservation_epoch)
        if (self.subtitle_pending and self.subtitle_pending['claim'][0] == instance
                and self.subtitle_pending['claim'][2:] == claim[2:]):
            return {'status': 'QUEUED' if monotonic() - self.subtitle_pending['submitted'] < 3.0
                    else 'CONTROL_NOT_CONFIRMED'}
        command = dict(file, native_instance=instance, request_id=args[2],
            selection_epoch=self.reservation_epoch, subtitle_intent=captured['subtitle_intent'],
            command_id=uuid4().hex)
        if result.get('account_scope') is not None:
            current_account = getattr(self.native, 'subtitle_candidate_current', None)
            if current_account is None or current_account(result) is not True:
                return {'status': 'STALE'}
        accepted = self.native.subtitle_file(command)
        if isinstance(accepted, dict) and accepted.get('queued') is True:
            self.subtitle_pending = dict(claim=claim, submitted=monotonic(), command_id=command['command_id'],
                                         candidate=result.get('state') == 'candidate')
            return {'status': 'QUEUED'}
        return {'status': 'CONTROL_UNAVAILABLE'}

    def _apply_manual_subtitle(self, args, instance, row):
        """Apply one registered explicit pre-selected subtitle once at AV_STARTED.

        Prior saved track/Off settings leave subtitle_intent == subtitle_auto_intent
        at AV_STARTED and are overridden by this explicit selection. Any manual
        user Off or track change after start increments subtitle_intent and wins.
        """
        import hashlib
        import os
        from pathlib import Path
        import stat

        ms = self.manual_subtitle
        if ms is None:
            return {'status': 'NO_MANUAL_SUBTITLE'}
        if (not row or row['phase'] != 'AV_STARTED' or row['native_instance'] != instance
                or row['request_id'] != args[2] or ms['request_id'] != args[2]
                or row.get('file_identity') != ms['file_identity']
                or self.native_epoch != self.reservation_epoch
                or not self.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        if ms['applied'] is True:
            return dict(ms['result'])
        if self.profile_current() is not True or self.subtitle_root is None:
            ms['applied'] = True
            ms['result'] = {'status': 'STALE'}
            return {'status': 'STALE'}
        if ms['account_scope'] is not None:
            if self.accounts is None or not self.accounts.is_current(ms['account_scope']):
                ms['applied'] = True
                ms['result'] = {'status': 'STALE'}
                return {'status': 'STALE'}
        catalog = self.native.subtitles()
        if not isinstance(catalog, dict) or catalog.get('status') != 'READY':
            return {'status': 'CATALOG_UNAVAILABLE'}
        captured = receipt(catalog.get('receipt'))
        if (not captured or captured['native_instance'] != instance
                or captured['request_id'] != args[2] or captured['phase'] != 'AV_STARTED'
                or captured.get('file_identity') != ms['file_identity']
                or catalog.get('selection_epoch') != self.reservation_epoch):
            return {'status': 'STALE'}
        for key in ('subtitle_intent', 'subtitle_auto_intent'):
            if type(captured.get(key)) is not int or captured[key] < 0:
                ms['applied'] = True
                ms['result'] = {'status': 'INTENT_PROTOCOL_UNAVAILABLE'}
                return dict(ms['result'])
        # Post-start user manual Off or track change increments subtitle_intent
        # above subtitle_auto_intent and must win over delayed pre-selected intent.
        if captured['subtitle_intent'] != captured['subtitle_auto_intent']:
            ms['applied'] = True
            ms['result'] = {'status': 'MANUAL_PRESERVED'}
            return dict(ms['result'])
        if captured.get('subtitle_file_applied') is True:
            current = self.refresh()
            if (not current or current['native_instance'] != instance
                    or current.get('subtitle_intent') != captured['subtitle_intent']
                    or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
                    or not self.owner.owns_instance(*args, instance)):
                return {'status': 'STALE'}
            if (captured.get('subtitle_file_sha256') == ms['sha256']
                    and catalog.get('visible') is True):
                result = {'status': 'MANUAL_SUBTITLE_CONFIRMED', 'subtitle_sha256': ms['sha256']}
                ms['applied'] = True
                ms['result'] = result
                return dict(result)
            result = {'status': 'CONTROL_NOT_CONFIRMED', 'subtitle_sha256': captured.get('subtitle_file_sha256')}
            ms['applied'] = True
            ms['result'] = result
            return dict(result)
        pending = ms['pending']
        if (pending is not None and pending['instance'] == instance
                and pending['subtitle_intent'] == captured['subtitle_intent']
                and pending['epoch'] == self.reservation_epoch):
            if monotonic() - pending['submitted'] < 3.0:
                return {'status': 'QUEUED'}
            ms['applied'] = True
            ms['result'] = {'status': 'CONTROL_NOT_CONFIRMED'}
            return dict(ms['result'])
        root = self.subtitle_root + os.sep
        target = Path(ms['path'])
        if (not ms['path'].startswith(root)
                or not re.fullmatch(r'[0-9a-f]{32}\.(?:srt|ass|ssa|vtt)', ms['path'][len(root):])):
            ms['applied'] = True
            ms['result'] = {'status': 'SUBTITLE_EXPORT_INVALID'}
            return dict(ms['result'])
        try:
            tinfo = target.lstat()
            if not stat.S_ISREG(tinfo.st_mode) or tinfo.st_size != ms['bytes']:
                raise ValueError('size_drift')
            with target.open('rb') as stream:
                raw = stream.read(ms['bytes'] + 1)
            if len(raw) != ms['bytes'] or hashlib.sha256(raw).hexdigest() != ms['sha256']:
                raise ValueError('digest_drift')
        except (OSError, ValueError):
            ms['applied'] = True
            ms['result'] = {'status': 'SUBTITLE_EXPORT_INVALID'}
            return dict(ms['result'])
        current = self.refresh()
        if (self.profile_current() is not True or not current or current['phase'] != 'AV_STARTED'
                or current['native_instance'] != instance
                or current['request_id'] != args[2]
                or current.get('file_identity') != ms['file_identity']
                or current.get('subtitle_intent') != captured['subtitle_intent']
                or current.get('subtitle_auto_intent') != captured['subtitle_auto_intent']
                or not self.owner.owns_instance(*args, instance)):
            return {'status': 'STALE'}
        if ms['account_scope'] is not None and (self.accounts is None or not self.accounts.is_current(ms['account_scope'])):
            ms['applied'] = True
            ms['result'] = {'status': 'STALE'}
            return {'status': 'STALE'}
        command = dict(
            path=ms['path'],
            sha256=ms['sha256'],
            bytes=ms['bytes'],
            native_instance=instance,
            request_id=args[2],
            selection_epoch=self.reservation_epoch,
            subtitle_intent=captured['subtitle_intent'],
            command_id=uuid4().hex,
        )
        accepted = self.native.subtitle_file(command)
        if isinstance(accepted, dict) and accepted.get('queued') is True:
            ms['pending'] = dict(
                instance=instance,
                subtitle_intent=captured['subtitle_intent'],
                epoch=self.reservation_epoch,
                command_id=command['command_id'],
                submitted=monotonic(),
            )
            return {'status': 'QUEUED'}
        ms['applied'] = True
        ms['result'] = {'status': 'CONTROL_UNAVAILABLE'}
        return dict(ms['result'])
