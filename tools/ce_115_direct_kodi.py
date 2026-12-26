"""Ephemeral attended direct-CDN/sharestream diagnostic, not an installed addon.

Uses the captured standard playback adapter and one explicit Kodi player open.
Kodi and Bobbi may record playback progress. Automatic Stop is disabled.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import traceback
from urllib.parse import quote

from ce_115_direct_remote import (DiagnosticError, catalog_scope, checked_catalog_scope, checked_account, checked_target, digest, encoded, inspect,
    require, retained_tuple, safe_error, target_evidence)

TOOL_REVISION = 13
SHARE_DIAGNOSTICS = {'sharestream-open-range': 'open_range',
                     'sharestream-open-range-microbatch': 'open_range_microbatch',
                     'sharestream-open-range-bound-guard': 'open_range_bound_guard',
                     'sharestream-block-startup-1m': 'block_startup_1m',
                     'sharestream-block-timing': 'block_timing'}
ROUTES = ('direct', 'sharestream', *SHARE_DIAGNOSTICS)


def checked_route(value):
    require(isinstance(value, str) and value in ROUTES, 'DIAGNOSTIC_SCOPE')
    return value


def error_location(error):
    """Code locations only: no messages, source text, locals or full paths."""
    return dict(error_type=type(error).__name__, error_frames=[
        dict(file=Path(frame.filename).name, function=frame.name, line=frame.lineno)
        for frame in traceback.extract_tb(error.__traceback__)[-6:]])


class HostAbort(DiagnosticError):
    """Fixed cancellation code; never an upstream or native exception body."""
    code = 'cancelled'


class SampleReadUnavailable(Exception):
    """Only a read-channel gap; never an authority rejection or control retry."""
    def __init__(self, channel, error):
        super().__init__('SAMPLE_READ_UNAVAILABLE')
        self.evidence = dict(channel=channel, reason='READ_UNAVAILABLE', **error_location(error))


def sample_read(channel, read):
    try:
        return read()
    except OSError as error:
        # Includes socket/URL read timeouts. Identity checks, invalid replies,
        # HostAbort and programming errors remain fatal and are not retried.
        raise SampleReadUnavailable(channel, error) from None


def check_abort(runtime):
    if runtime.abort_requested():
        raise HostAbort('HOST_ABORT_REQUESTED')


def idle(view):
    authority, observed, players = view
    require(players == [], 'ACTIVE_PLAYER')
    require(not observed.get('playback'), 'ACTIVE_PLAYER')
    desired = authority.get('desired') or {}
    require(not desired or desired.get('cancelled') is True, 'ACTIVE_SELECTION')
    return desired.get('request_id')


def require_owned(view, record, unopened=False):
    authority, observed, players = view
    desired = authority.get('desired') or {}
    require(desired.get('request_id') == record['request_id'] and desired.get('cancelled') is not True,
            'OTHER_REQUEST')
    row = observed.get('playback') or {}
    if unopened:
        require(not players and not row, 'ACTIVE_PLAYER')
    elif row:
        require(row.get('request_id') == record['request_id'] and row.get('file_sha256') == record['file_sha256'],
                'OTHER_INSTANCE')
    return observed, row


def preserved_address(address, ua, valid_cdn):
    require(isinstance(address, str) and address.count('|') == 1, 'UA_INVALID')
    url, headers = address.split('|')
    require(valid_cdn(url) and isinstance(ua, str) and bool(ua)
        and headers == 'User-Agent=' + quote(ua, safe=''), 'UA_INVALID')
    return address  # Never strip, decode/re-encode or append arbitrary headers.


def perform_start(runtime, expected, target, record):
    """Admission is single-shot; an ambiguous open is never issued twice."""
    checked_catalog_scope(expected.get('catalog_scope'))
    if target.get('schema') == 2:
        checked_target(target)
        require(target['size'] is not None and target['size'] == expected.get('size')
                and expected.get('baseline_sha256') == target['baseline_sha256']
                and expected.get('size_evidence') == 'retained_tuple_and_exact_history', 'INSPECT_CHANGED')
        record.update(target_evidence(target), tuple_sha256=expected.get('tuple_sha256'))
    route = checked_route(record.get('route', 'direct'))
    record.update(route=route, tool_revision=TOOL_REVISION)
    runtime.route = route
    if route in SHARE_DIAGNOSTICS:
        record['transport_diagnostic'] = {'mode': SHARE_DIAGNOSTICS[route], 'seconds': 60}
    check_abort(runtime)
    initial = runtime.view()
    check_abort(runtime)
    initial_token = idle(initial)
    fresh = runtime.inspect(target)
    check_abort(runtime)
    require(fresh == expected, 'INSPECT_CHANGED')
    record['catalog_scope'] = expected['catalog_scope']
    account = checked_account(runtime.account())
    check_abort(runtime)
    require(account['account_id'][4:] == fresh['account_fingerprint']
        and account['epoch'] == fresh['account_epoch'], 'ACCOUNT_CHANGED')
    row = runtime.tuple(target)
    check_abort(runtime)
    require(digest(encoded(row)) == expected['tuple_sha256'], 'INSPECT_CHANGED')
    record.update(state='preflight', settings_before=runtime.settings())
    check_abort(runtime)
    record['native_before'] = runtime.native_identity()
    check_abort(runtime)
    record['user_state_before'] = runtime.user_state()
    check_abort(runtime)
    runtime.save(record)
    record.update(state='resolving', resolve_began=time.monotonic())
    runtime.save(record)
    check_abort(runtime)
    runtime.require_catalog_scope(expected['catalog_scope'])
    if route == 'direct':
        address, ua, valid_cdn = runtime.resolve(row, account)
        check_abort(runtime)
        address = preserved_address(address, ua, valid_cdn)
        record.update(ua_sha256=digest(ua), original_pipe_preserved=True,
                      grant_timing='during_resolve')
    else:
        address = runtime.resolve_sharestream(row, account)
        check_abort(runtime)
        # The existing resident stream validates its loopback URL and acquires
        # the CDN grant on GET. Do not request a second grant or invent its UA.
        record.update(original_pipe_preserved=None, grant_timing='first_stream_get',
                      ua_handling='resident_sharestream')
    record.update(resolve_completed=time.monotonic(), baseline_ua_comparison='not_recorded',
                  url_sha256=digest(address))
    require(runtime.account() == account, 'ACCOUNT_CHANGED')
    runtime.require_catalog_scope(expected['catalog_scope'])
    check_abort(runtime)
    latest = runtime.view()
    check_abort(runtime)
    require(idle(latest) == initial_token, 'STATE_CHANGED')
    record['state'] = 'select_unconfirmed'
    runtime.save(record)
    check_abort(runtime)
    # Recheck local scope and standard selection immediately before submission.
    runtime.require_catalog_scope(expected['catalog_scope'])
    selected = runtime.select(latest[0], record['request_id'], target['selection_identity'], account)
    check_abort(runtime)
    desired = selected.get('desired') or {}
    require(desired.get('request_id') == record['request_id'] and desired.get('cancelled') is not True,
            'OTHER_REQUEST')
    record['owner_context'] = dict(request_id=record['request_id'])
    record['file_sha256'] = digest(address.partition('|')[0])
    record['file_identity'] = target['selection_identity'] + '|diagnostic:' + expected['tuple_sha256'] + '|transport:' + digest(address)
    runtime.save(record)
    require_owned(runtime.view(), record, unopened=True)
    check_abort(runtime)
    require(runtime.account() == account, 'ACCOUNT_CHANGED')
    runtime.require_catalog_scope(expected['catalog_scope'])
    check_abort(runtime)
    context = runtime.bind(record['request_id'], record['file_identity'], address)
    check_abort(runtime)
    require(all(context.get(k) == v for k, v in record['owner_context'].items()), 'OTHER_REQUEST')
    require_owned(runtime.view(), record, unopened=True)
    check_abort(runtime)
    require(runtime.account() == account, 'ACCOUNT_CHANGED')
    runtime.require_catalog_scope(expected['catalog_scope'])
    check_abort(runtime)
    record.update(state='open_unconfirmed', play_issued_at=time.monotonic(), retry_allowed=False)
    runtime.save(record)  # Before the only Kodi opener; even a lost ACK stays unconfirmed.
    try:
        check_abort(runtime)
        runtime.require_catalog_scope(expected['catalog_scope'])
        runtime.play(address, record['request_id'], record['file_identity'])
    except HostAbort:
        # Runtime.play raises HostAbort only before its one Kodi opener. This
        # known pre-call cancellation may revoke our still-pending exact intent.
        record['open_cancelled_before_call'] = True
        raise
    record['open_call_returned'] = True
    runtime.save(record)
    return record


def decoder(raw, began, ended):
    markers = list(re.finditer(r'(?m)^vdec channel (\d+) statistics:', raw))
    channels = []
    for index, marker in enumerate(markers):
        block = raw[marker.end():markers[index + 1].start() if index + 1 < len(markers) else len(raw)]
        device = re.search(r'(?m)^\s*device name\s*:\s*([a-zA-Z0-9_-]+)', block)
        fields = {key.strip(): int(value) for key, value in re.findall(
            r'(?m)^\s*(frame count|drop count|fra err count|hw err count|frame width|frame height)\s*:\s*(\d+)', block)}
        channels.append(dict(channel=int(marker[1]), device=device[1] if device else None, counters=fields))
    return dict(read_started=began, read_completed=ended, channels=channels,
                sha256=hashlib.sha256(raw.encode()).hexdigest())


def seconds(value):
    return value['hours'] * 3600 + value['minutes'] * 60 + value['seconds'] + value['milliseconds'] / 1000


class Runtime:
    def __init__(self, directory):
        import xbmc
        self.monitor = xbmc.Monitor()
        self.abort_requested = self.monitor.abortRequested
        self.directory = Path(directory)
        self.root = Path('/storage/.kodi')
        for addon in ('script.module.bobbi.platform', 'script.module.bobbi.core', 'script.module.bobbi.catalog'):
            sys.path.insert(0, str(self.root / 'addons' / addon / 'lib'))
        from bobbi_platform.playback_client import capture
        self.protocol = capture()

    def rpc(self, method, params=None):
        import xbmc
        check_abort(self)
        value = json.loads(xbmc.executeJSONRPC(json.dumps(dict(jsonrpc='2.0', id=801,
            method=method, params=params or {}))))
        check_abort(self)
        require('error' not in value, 'RPC_REJECTED')
        return value['result']

    def account(self):
        return self.protocol.host_call('account_status', {})

    def dispatch(self, operation, **options):
        check_abort(self)
        return self.protocol.host_call('standard_playback', dict(operation=operation, **options))

    def view(self, reader=None):
        reader = reader or (lambda channel, read: read())
        from ce_stock_player import stock_video
        owner = reader('owner', lambda: self.dispatch('snapshot'))
        players = reader('active_players', lambda: self.rpc('Player.GetActivePlayers'))
        video = reader('item', lambda: stock_video(self.rpc)) if players else None
        return owner, {'playback': video}, players

    def inspect(self, target):
        proof = inspect(self.root, target, self.account, lambda: self.rpc('Profiles.GetCurrentProfile'))
        self.catalog_binding = proof['catalog_scope']
        return proof

    def tuple(self, target):
        return retained_tuple(self.root, target, self.catalog_binding,
                              lambda: self.rpc('Profiles.GetCurrentProfile'))

    def require_catalog_scope(self, expected):
        require(catalog_scope(self.root, lambda: self.rpc('Profiles.GetCurrentProfile'))
                == checked_catalog_scope(expected), 'STATE_CHANGED')

    def resolve(self, row, account):
        from bobbi_catalog.api import Client, valid_cdn
        require(self.account() == account, 'ACCOUNT_CHANGED')
        client = Client(credential=self.root / 'userdata/addon_data/script.module.bobbi.platform/115-os_linux.json',
                        account_scope=account)
        address = client.resolve(row['share'], row, time.monotonic() + 8)
        require(self.account() == account, 'ACCOUNT_CHANGED')
        return address, client.ua, valid_cdn

    def resolve_sharestream(self, row, account):
        from bobbi_catalog.stream import resolve
        check_abort(self)
        require(self.account() == account, 'ACCOUNT_CHANGED')
        # Same inspected locator/guid/title/size/media; no title search, cache
        # substitution, grant request, HEAD/GET probe or file download here.
        mode = SHARE_DIAGNOSTICS.get(getattr(self, 'route', None))
        options = {'diagnostic': {'mode': mode, 'seconds': 60}} if mode is not None else {}
        address = resolve(row['locator'], row['guid'], row['name'], row['size'], row['media'], account=account, **options)
        check_abort(self)
        require(self.account() == account, 'ACCOUNT_CHANGED')
        check_abort(self)
        return address  # bobbi_catalog.stream.resolve performs the existing strict URL validation.

    def select(self, state, request, identity, account):
        require(self.dispatch('snapshot') == state and self.account() == account, 'STATE_CHANGED')
        require(self.rpc('Player.GetActivePlayers') == [], 'ACTIVE_PLAYER')
        self.scope = account
        answer = self.dispatch('select', request_id=request, account=account)
        require(answer.get('request_id') == request, 'OTHER_REQUEST')
        return self.dispatch('snapshot')

    def bind(self, request, identity, address):
        require(self.account() == self.scope, 'ACCOUNT_CHANGED')
        data = dict(request_id=request, _account=self.scope, url=address, selection_policy='exact',
                    is_torrent=False, title='115 diagnostic', _bobbi_start_over=True, subtitles_path=[])
        reply = self.dispatch('register', request_id=request, data=data)
        require(reply.get('accepted') is True, 'OTHER_REQUEST')
        return {'request_id': request}

    def cancel_pending(self, record):
        desired = self.dispatch('snapshot').get('desired') or {}
        request = record['request_id']
        if desired.get('request_id') != request or desired.get('cancelled') is True:
            return {'performed': False}
        require(not record.get('play_issued_at') or record.get('open_cancelled_before_call') is True, 'ACTIVE_PLAYER')
        require(self.rpc('Player.GetActivePlayers') == [], 'ACTIVE_PLAYER')
        result = self.dispatch('cancel', request_id=request)
        after = self.dispatch('snapshot').get('desired') or {}
        return dict(performed=True, acknowledged=result.get('cancelled') is True
                    and after.get('request_id') == request and after.get('cancelled') is True)

    def play(self, address, request, identity):
        import xbmc
        import xbmcgui
        check_abort(self)
        label = ('Exact-file sharestream supervised diagnostic' if getattr(self, 'route', 'direct').startswith('sharestream')
                 else 'Exact-file direct-CDN supervised diagnostic')
        item = xbmcgui.ListItem(label=label, path=address)
        item.setProperty('bobbi.standard.request', request)
        item.getVideoInfoTag().setUniqueID(request, 'bobbi_request')
        item.setProperty('no-ext-subs-scan', 'true')
        item.setProperty('StartOffset', '0')
        item.setProperty('StartPercent', '0')
        item.getVideoInfoTag().setResumePoint(0, 0)
        player = xbmc.Player()
        check_abort(self)
        self.require_catalog_scope(self.catalog_binding)
        require(self.dispatch('current', request_id=request).get('current') is True, 'OTHER_REQUEST')
        require(not player.isPlaying(), 'ACTIVE_PLAYER')
        check_abort(self)
        player.play(address, item, windowed=True)

    def wait(self, duration):
        check_abort(self)
        # Kodi's zero timeout means wait FOREVER, not yield immediately. A slow
        # observation already used this tick's delay; do not stall the deadline.
        if duration <= 0:
            return
        if self.monitor.waitForAbort(duration):
            raise HostAbort('HOST_ABORT_REQUESTED')
        check_abort(self)

    def save(self, record):
        temporary = self.directory / 'result.pending'
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(record, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(self.directory / 'result.json'))

    def settings(self):
        result = {}
        for name in ('audiooutput.channels', 'audiooutput.passthrough', 'audiooutput.ac3passthrough',
                     'audiooutput.dtshdpassthrough', 'audiooutput.truehdpassthrough',
                     'videoplayer.adjustrefreshrate', 'videoplayer.usedisplayasclock'):
            try:
                value = self.rpc('Settings.GetSettingValue', {'setting': name}).get('value')
                result[name] = value if type(value) in (bool, int, float) else None
            except Exception:
                result[name] = None
        return result

    def native_identity(self):
        result = hashlib.sha256()
        with Path('/proc/self/exe').open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                check_abort(self)
                result.update(block)
        return dict(sha256=result.hexdigest(), application=self.rpc('Application.GetProperties',
            {'properties': ['version']}))

    def user_state(self):
        # Only hashes of relevant existing files; no copied account/database state.
        result = {}
        for name in ('guisettings.xml', 'advancedsettings.xml',
                     'addon_data/plugin.video.bobbi/database.pickle', 'addon_data/plugin.video.bobbi/settings.xml'):
            path = self.root / 'userdata' / name
            if path.is_file() and path.stat().st_size <= 64 * 1024 * 1024:
                result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                result[name] = None
        return result

    def sample(self, record):
        started = time.monotonic()
        _, row = require_owned(self.view(sample_read), record)
        sample = dict(wall=started, phase='VIDEO_ACTIVE' if row else 'WAITING')
        if row:
            sample['video'] = {k: row[k] for k in ('request_id', 'file_sha256', 'playerid')}
            properties = sample_read('player_properties', lambda: self.rpc('Player.GetProperties', dict(playerid=row['playerid'],
                properties=['time', 'totaltime', 'speed', 'currentvideostream', 'currentaudiostream'])))
            sample.update(seconds=seconds(properties['time']), duration=seconds(properties['totaltime']),
                speed=properties['speed'], caching=sample_read('caching', lambda: self.rpc('XBMC.GetInfoBooleans',
                {'booleans': ['Player.Caching']}))['Player.Caching'])
            for field in ('currentvideostream', 'currentaudiostream'):
                stream = properties.get(field) or {}
                sample[field] = {k: stream[k] for k in ('width', 'height', 'bitrate', 'channels', 'samplerate')
                                 if type(stream.get(k)) in (int, float)}
            labels = ('Player.CacheLevel', 'Player.ProgressCache', 'Player.CacheTime')
            raw_labels = sample_read('cache_labels', lambda: self.rpc('XBMC.GetInfoLabels', {'labels': list(labels)}))
            sample['cache_labels'] = {k: float(v) if re.fullmatch(r'-?\d+(?:\.\d+)?', str(v)) else None
                                      for k, v in raw_labels.items() if k in labels}
        began = time.monotonic()
        path = Path('/sys/class/vdec/vdec_status')
        def read_decoder():
            try:
                return path.read_text()[:32768]
            except (FileNotFoundError, PermissionError):
                return ''
        raw = sample_read('decoder', read_decoder)
        sample['decoder_available'] = bool(raw)
        sample['decoder'] = decoder(raw, began, time.monotonic())
        _, after = require_owned(self.view(sample_read), record)
        require(bool(after) == bool(row), 'OTHER_INSTANCE')
        sample['completed'] = time.monotonic()
        if sample.get('phase') == 'VIDEO_ACTIVE' and 'first_av_observed_at' not in record:
            record['first_av_observed_at'] = sample['completed']
            record['play_to_av_observed_seconds'] = record['first_av_observed_at'] - record['play_issued_at']
            record['resolve_to_av_observed_seconds'] = record['first_av_observed_at'] - record['resolve_began']
        return sample


def observe_samples(runtime, record, duration):
    """C00 admission-window policy: skip expired slots, never replay a read."""
    require(type(duration) is int and 10 <= duration <= 60, 'DIAGNOSTIC_SCOPE')
    origin, interval = record['play_issued_at'], .5
    deadline, planned = origin + duration, duration * 2
    record['sample_errors'] = []
    summary = record['sampling'] = dict(admission_deadline_monotonic=deadline,
        sample_interval_seconds=interval, planned_points=planned, collected_points=0,
        error_points=0, skipped_points=0, unstarted_points=planned, has_gaps=False,
        stopped_reason='sampling', qualification='Deadline bounds new sample admission. Expired slots are skipped, '
        'read-channel failures are missing observations, and neither missed reads nor playback/control are replayed. '
        'An in-flight read reports its actual completion and overrun; it does not extend the admission window.')
    try:
        for index in range(planned):
            check_abort(runtime)
            scheduled = origin + index * interval
            runtime.wait(max(0, min(scheduled - time.monotonic(), deadline - time.monotonic())))
            admitted = time.monotonic()
            if admitted >= deadline:
                summary['stopped_reason'] = 'deadline'
                break
            if admitted >= scheduled + interval:
                summary['skipped_points'] += 1
                continue
            try:
                sample = runtime.sample(record)
                check_abort(runtime)
                sample.update(schedule_index=index, schedule_lag_seconds=max(0, admitted - scheduled))
                record['samples'].append(sample)
                summary['collected_points'] += 1
            except SampleReadUnavailable as error:
                check_abort(runtime)
                record['sample_errors'].append(dict(schedule_index=index, wall=admitted,
                    completed=time.monotonic(), **error.evidence))
                summary['error_points'] += 1
                sample = {}
            summary['unstarted_points'] = planned - sum(summary[key] for key in
                ('collected_points', 'error_points', 'skipped_points'))
            summary['has_gaps'] = bool(summary['error_points'] or summary['skipped_points'])
            record['state'] = 'observing'
            runtime.save(record)
        else:
            runtime.wait(max(0, deadline - time.monotonic()))
            summary['stopped_reason'] = 'schedule_complete'
    except BaseException:
        summary['stopped_reason'] = 'fatal_error'
        raise
    finally:
        summary['unstarted_points'] = planned - sum(summary[key] for key in
            ('collected_points', 'error_points', 'skipped_points'))
        summary['has_gaps'] = bool(summary['error_points'] or summary['skipped_points'] or summary['unstarted_points'])
        summary['monotonic_ended'] = time.monotonic()
        summary['overrun_seconds'] = max(0, summary['monotonic_ended'] - deadline)


def kodi_entry(parameters, directory):
    route = checked_route(parameters.get('route', 'direct'))
    runtime = Runtime(directory)
    record = dict(schema=1, operation='start', run_id=parameters['run_id'], request_id=parameters['request_id'],
        tool_revision=TOOL_REVISION, route=route,
        state='preflight', diagnostic_only=True, product_proof=False, retry_allowed=False,
        limitations=['Not ordinary source-selection acceptance', 'Not renewal or account-revocation proof',
                     'Kodi may update per-file watch records and logs', 'Observed AV time is an upper bound',
                     'Windowed diagnostic with no automatic external subtitle discovery',
                     'Compare resolve-to-AV: sharestream obtains its CDN grant on GET'], samples=[])
    record.update(target_evidence(parameters['target']))
    runtime.save(record)

    try:
        perform_start(runtime, parameters['inspection'], parameters['target'], record)
        observe_samples(runtime, record, parameters['duration'])
        check_abort(runtime)
        # A stock player-id Stop cannot atomically identify this trial. Leave
        # playback to the operator and retain the fingerprint for an explicit command.
        record['stop_state'] = 'operator_only'
        active = any(point.get('phase') == 'VIDEO_ACTIVE' for point in record['samples'])
        record['state'] = ('completed_with_gaps' if record['sampling']['has_gaps'] else 'completed') if active else 'no_video_observed'
    except Exception as error:
        may_have_opened = record.get('play_issued_at') and record.get('open_cancelled_before_call') is not True
        record.update(state='unconfirmed' if may_have_opened else 'not_started',
                      **safe_error(error), **error_location(error))
        # Never guess ownership or replay either open or stop after an error.
        if not may_have_opened and record.get('state') == 'not_started':
            try:
                record['pending_cleanup'] = runtime.cancel_pending(record)
            except Exception as cleanup_error:
                record['pending_cleanup'] = dict(state='unconfirmed', **safe_error(cleanup_error))
    try:
        check_abort(runtime)
        record['settings_after'] = runtime.settings()
        check_abort(runtime)
        record['user_state_after'] = runtime.user_state()
        check_abort(runtime)
        record['settings_unchanged'] = record.get('settings_before') == record['settings_after']
        record['observed_user_files_unchanged'] = record.get('user_state_before') == record['user_state_after']
        record['native_after'] = runtime.native_identity()
    except Exception as error:
        record['after_observation'] = safe_error(error)
    runtime.save(record)
