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

    @staticmethod
    def _now():
        return monotonic()

    def _segments(self, message, row):
        from .playback_handlers import subtitles_segments
        return subtitles_segments.handle_segments(self, message, row)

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
        from .playback_handlers import POST_REFRESH_HANDLERS, PRE_REFRESH_HANDLERS

        self._serial()
        if not isinstance(message, dict):
            raise ValueError('Object command required')
        operation = message.get('operation')
        pre_handler = PRE_REFRESH_HANDLERS.get(operation)
        if pre_handler is not None:
            return pre_handler(self, message)
        row = self.refresh(reconcile_windows=operation in _WINDOW_CONTROL_OPERATIONS)
        post_handler = POST_REFRESH_HANDLERS.get(operation)
        if post_handler is None:
            raise ValueError('Unknown playback-owner operation')
        args = (message.get('boot_id'), message.get('epoch'), message.get('request_id'))
        return post_handler(self, message, row, args)

    def _publish_subtitle_status(self, args, instance, result, final_attempt=False):
        from .playback_handlers import subtitles_segments
        return subtitles_segments.publish_subtitle_status(self, args, instance, result, final_attempt)

    def _auto_chinese_subtitle(self, args, instance, row, context=None):
        from .playback_handlers import subtitles_segments
        return subtitles_segments.auto_chinese_subtitle(self, args, instance, row, context)

    def _auto_external_subtitle(self, args, instance, captured):
        from .playback_handlers import subtitles_segments
        return subtitles_segments.auto_external_subtitle(self, args, instance, captured, _subtitle_failure)

    def _apply_manual_subtitle(self, args, instance, row):
        from .playback_handlers import subtitles_segments
        return subtitles_segments.apply_manual_subtitle(self, args, instance, row)
