"""Real ordinary playback trials; no independent video/CDN reads or lower-quality fallback."""
import ast
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlencode, parse_qsl, urlsplit
import urllib.request

RUN_ID=globals().get('RUN_ID', '20261020')
if not __debug__:
    raise RuntimeError('TRIAL_REQUIRES_RUNTIME_GUARDS')
assert type(RUN_ID) is str and re.fullmatch('[A-Za-z0-9_-]{1,64}', RUN_ID), 'TRIAL_RUN_SCOPE'
BASE=Path('/storage/.local/share/bobbi-private-trials')/RUN_ID
BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
# TESTS and OPERATIONS are injected from the one tool-side manifest by the CLI.
assert NAME in TESTS and OP in OPERATIONS, 'TRIAL_SCOPE'
attempt=globals().get('ATTEMPT',1)
assert type(attempt) is int and 1<=attempt<=10
record_path = BASE / ('trial-' + NAME + ('' if attempt==1 else '-'+str(attempt)) + '.json')
sys.path.insert(0, '/storage/.kodi/addons/script.module.bobbi.core/lib')
def call(message):
    # Real device-local host IPC; CLI probes have no xbmcvfs interpreter.
    config=json.loads(Path('/storage/.kodi/userdata/addon_data/script.module.bobbi.platform/runtime.json').read_text())
    request=urllib.request.Request('http://127.0.0.1:%d/control'%config['port'],
        data=json.dumps(dict(action='standard_playback',body=message)).encode(),
        headers={'Authorization':'Bearer '+config['token'],'Content-Type':'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=.3) as response:
        result=json.load(response)
    if result.get('ok') is not True:
        error = RuntimeError('PLAYBACK_OWNER_UNAVAILABLE')
        # Only the runtime's fixed public transport enum may classify a gap.
        # An unspecified/rejected reply is not evidence of transient failure.
        error.owner_response = ('unavailable' if result.get('error') == 'unavailable'
                                else 'rejected_or_unspecified')
        raise error
    return result['result']



def rpc(method, params=None):
    return stock_rpc(method, params)


def snapshot():
    for attempt in range(3):
        try: return call({'operation': 'snapshot'})
        except OSError:
            if attempt == 2: raise
            time.sleep(.1)


def save(record):
    record_path.write_text(json.dumps(record, ensure_ascii=True))


def state(record, require=False, observe=None):
    import hashlib
    observe = observe or (lambda channel, read: read())
    authority = observe('OWNER_SNAPSHOT', snapshot)
    desired = authority.get('desired') or {}
    players = observe('ACTIVE_PLAYERS', lambda: rpc('Player.GetActivePlayers'))
    row = {}
    if players:
        if (len(players) != 1 or players[0].get('type') != 'video' or type(players[0].get('playerid')) is not int
                or players[0].get('playertype', 'internal') != 'internal'):
            raise RuntimeError('OTHER_PLAYBACK')
        row = observe('PLAYER_ITEM', lambda: stock_item(rpc, players[0]['playerid']))
        if (not row.get('request_id') or row['request_id'] != desired.get('request_id')
                or desired.get('cancelled') is True):
            raise RuntimeError('UNVERIFIED_REQUEST')
        row['phase'] = 'VIDEO_ACTIVE'
    rid = desired.get('request_id')
    if not record.get('request_id') and rid and rid != record.get('prior_request'):
        record['request_id'] = rid
        save(record)
    if record.get('request_id') and rid != record['request_id']:
        raise RuntimeError('USER_CHANGED_SELECTION')
    if row:
        if record.get('file_sha256', row['file_sha256']) != row['file_sha256']:
            raise RuntimeError('TRIAL_FILE_CHANGED')
        if 'file_sha256' not in record:
            record['file_sha256'] = row['file_sha256']
            record['file_identity_sha256'] = row['file_sha256']
            record['first_av_observed_at'] = time.monotonic()
            if record.get('selected_at') is not None:
                record['select_to_av_observed_seconds'] = record['first_av_observed_at'] - record['selected_at']
            save(record)
    if require and not row:
        raise RuntimeError('NOT_PLAYING')
    return authority, players, row


def unsupported_control_evidence(record, operation):
    """These unattended commands lack compare-and-set on stock Kodi."""
    if operation not in ('seek', 'manual_off', 'font_switch'):
        raise ValueError('CONTROL_SCOPE')
    _, _, before = state(record, require=True)
    methods = rpc('JSONRPC.Introspect', {'getdescriptions': False, 'getmetadata': False}).get('methods')
    if not isinstance(methods, dict):
        raise ValueError('CONTROL_SCHEMA_UNAVAILABLE')
    visible = {key: key in methods for key in ('Player.Seek', 'Player.SetSubtitle', 'Settings.SetSettingValue')}
    _, _, after = state(record, require=True)
    if before != after:
        raise RuntimeError('PLAYBACK_CHANGED')
    return dict(state='not_tested', passed=None, operation=operation, mutation_performed=False,
                reason='ATTENDED_CONTROL_REQUIRED', request_id=after['request_id'], file_sha256=after['file_sha256'],
                observed_protocol=visible, atomic_instance_bound=False)


def cancel_pending(record):
    """Cancel this standard request only. Never stop an active Kodi player."""
    authority, players, row = state(record)
    desired = authority.get('desired') or {}
    request = record.get('request_id')
    if not request or desired.get('request_id') != request:
        raise RuntimeError('USER_CHANGED_SELECTION')
    if row or players or rpc('Player.GetActivePlayers'):
        raise RuntimeError('ACTIVE_PLAYER')
    if desired.get('cancelled') is not True:
        call(dict(operation='cancel', request_id=request))
        current = snapshot().get('desired') or {}
        if current.get('request_id') != request or current.get('cancelled') is not True:
            raise RuntimeError('CANCELLATION_NOT_CONFIRMED')
    return True


def stop_original(record):
    """An attended, one-shot stock action. The pending marker is never replayed."""
    request = record.get('request_id')
    file_sha = record.get('file_sha256')
    if (not re.fullmatch('[0-9a-f]{32}', str(request)) or not re.fullmatch('[0-9a-f]{64}', str(file_sha))):
        raise ValueError('STOP_TRIAL_NOT_BOUND')
    scope = dict(request_id=request, file_sha256=file_sha, run_id=RUN_ID, attempt=attempt, work=NAME)
    marker = record_path.with_suffix('.stock-stop.json')
    if marker.is_symlink():
        raise ValueError('STOP_JOURNAL_INVALID')
    if marker.exists():
        if not marker.is_file() or marker.stat().st_size > 16384:
            raise ValueError('STOP_JOURNAL_INVALID')
        previous = json.loads(marker.read_text())
        if not isinstance(previous, dict) or previous.get('scope') != scope:
            raise ValueError('STOP_TRIAL_SCOPE_CHANGED')
        if (previous.get('operation') != 'stop' or previous.get('retry_allowed') is not False
                or previous.get('atomic_instance_bound') is not False
                or previous.get('state') not in ('unconfirmed','idle_observed','different_item_observed','action_rejected')):
            raise ValueError('STOP_JOURNAL_INVALID')
        return previous
    state(record, require=True)
    result = dict(name=NAME, operation='stop', scope=scope, state='unconfirmed',
                  retry_allowed=False, atomic_instance_bound=False)
    with marker.open('x') as output:
        json.dump(result, output)
        output.flush()
        import os
        os.fsync(output.fileno())
    observed = stock_action(rpc, 'stop', request=request, file_sha256=file_sha)
    result.update(state=observed['state'], acknowledged=observed['acknowledged'],
                  idle_observed=observed['state'] == 'idle_observed', terminal_reason=None)
    marker.write_text(json.dumps(result))
    return result


def seconds(moment):
    return moment['hours'] * 3600 + moment['minutes'] * 60 + moment['seconds'] + moment['milliseconds'] / 1000


def decoder_snapshot(raw, began, ended):
    """Keep every channel; a Dolby Vision enhancement layer is not a new total."""
    import hashlib
    import re
    blocks = list(re.finditer(r'(?m)^vdec channel (\d+) statistics:', raw))
    channels = []
    for index, marker in enumerate(blocks):
        text = raw[marker.end():blocks[index + 1].start() if index + 1 < len(blocks) else len(raw)]
        device = re.search(r'(?m)^\s*device name\s*:\s*(\S+)', text)
        fields = {key.strip(): int(value) for key, value in re.findall(
            r'(?m)^\s*(frame count|drop count|fra err count|hw err count|frame width|frame height)\s*:\s*(\d+)', text)}
        channels.append(dict(channel=int(marker[1]), device=device[1] if device else None, counters=fields))
    channels.sort(key=lambda row: (row['channel'], row['device'] or ''))
    known = bool(channels) and len({row['channel'] for row in channels}) == len(channels)
    bases = [row for row in channels if row['device'] == 'dvbldec']
    primary = (bases[0] if len(bases) == 1 else channels[0] if len(channels) == 1 else None) if known else None
    return dict(schema=2, read_started=began, read_completed=ended, raw=raw,
                sha256=hashlib.sha256(raw.encode()).hexdigest(), channels=channels,
                identity_known=known, primary_channel=primary['channel'] if primary else None)


def decoder_intervals(first, last):
    """Deltas only within one playback/channel identity, never across a reset."""
    a, b = first.get('decoder', {}), last.get('decoder', {})
    bindings = [(video.get('file_sha256') or video.get('native_instance'), video.get('request_id'))
                for video in ((row.get('video') or row.get('native') or {}) for row in (first, last))]
    if (not a.get('identity_known') or not b.get('identity_known') or not all(bindings[0])
            or bindings[0] != bindings[1] or b['read_started'] < a['read_completed']):
        return []
    old = {row['channel']: row for row in a['channels']}
    result = []
    for row in b['channels']:
        previous = old.get(row['channel'])
        if not previous or not row['device'] or previous['device'] != row['device']:
            continue
        x, y = previous['counters'], row['counters']
        if any(x.get(k) != y.get(k) for k in ('frame width', 'frame height')):
            continue
        keys = ('frame count', 'drop count', 'fra err count', 'hw err count')
        reset = any(y[k] < x[k] for k in keys if k in x and k in y)
        result.append(dict(channel=row['channel'], device=row['device'], reset=reset,
                           delta=None if reset else {k: y[k]-x[k] for k in keys if k in x and k in y}))
    return result


def decoder_frame_pair(first, last):
    if 'decoder' not in first and 'decoder' not in last:
        # Read frozen schema-1 evidence as-is; do not invent its lost channels.
        return tuple(row.get('decoder_counters', {}).get('frame count') for row in (first, last))
    a, b = first.get('decoder', {}), last.get('decoder', {})
    selected = a.get('primary_channel')
    if selected is not None and selected == b.get('primary_channel'):
        interval = next((r for r in decoder_intervals(first, last) if r['channel'] == selected), None)
        if interval and not interval['reset'] and 'frame count' in interval['delta']:
            return tuple(next(r for r in row['channels'] if r['channel'] == selected)['counters']['frame count']
                         for row in (a, b))
    return None, None


def clock_interval_stable(first, last):
    """A positive advancing clock, not a stationary startup sentinel or jump."""
    if any(row.get('phase') not in ('VIDEO_ACTIVE', 'AV_STARTED') or row.get('speed') != 1
            or row.get('caching') is not False or row.get('seconds', -1) < 0 for row in (first, last)):
        return False
    wall = last['wall'] - first['wall']
    advance = last['seconds'] - first['seconds']
    frames = decoder_frame_pair(first, last)
    return (0.15 <= wall <= 2 and advance > 0.03
            and abs(advance - wall) <= max(.15, wall * .3)
            and all(type(value) is int for value in frames) and frames[1] > frames[0])


def bounded_clock_start(record, budget=5):
    """Retain every startup sample; never reset or extend the five-second bound."""
    assert 0 < budget <= 5
    began = time.monotonic()
    samples, consecutive = [], 0
    while True:
        current = sample(record)
        samples.append(current)
        elapsed = time.monotonic() - began
        if len(samples) > 1 and clock_interval_stable(samples[-2], current):
            consecutive += 1
        else:
            consecutive = 0
        if consecutive >= 2 and elapsed <= budget:
            return dict(stable=True, budget_seconds=budget, elapsed_seconds=elapsed, samples=samples,
                        **startup_health(samples))
        if elapsed >= budget:
            return dict(stable=False, budget_seconds=budget, elapsed_seconds=elapsed, samples=samples,
                        reason='CLOCK_NOT_STABLE_WITHIN_BOUND', **startup_health(samples))
        time.sleep(min(.25, budget - elapsed))


def startup_health(samples):
    """A later stable segment cannot erase an observed positive-clock freeze."""
    frozen, maximum = 0.0, 0.0
    discontinuities, gaps = 0, sum(bool(row.get('acquisition_gap')) for row in samples)
    for first, last in zip(samples, samples[1:]):
        wall = last['wall'] - first['wall']
        if wall > 2:
            gaps += 1
        if (first.get('phase') not in ('VIDEO_ACTIVE', 'AV_STARTED') or last.get('phase') not in ('VIDEO_ACTIVE', 'AV_STARTED')
                or first.get('seconds', -1) < 0 or last.get('seconds', -1) < 0):
            frozen = 0.0
            continue  # Preserve, but do not misinterpret the negative initial sentinel.
        advance = last['seconds'] - first['seconds']
        frames = decoder_frame_pair(first, last)
        if (advance < -.03 or (all(type(value) is int for value in frames) and frames[1] < frames[0])
                or any(r['reset'] for r in decoder_intervals(first, last))):
            discontinuities += 1
        if advance > wall + max(.3, wall * .3):
            discontinuities += 1
        stalled = (advance <= .03 or last.get('caching') is True or last.get('speed') != 1
                   or all(type(value) is int for value in frames) and frames[1] == frames[0])
        frozen = frozen + max(0, wall) if stalled else 0.0
        maximum = max(maximum, frozen)
    return dict(no_observed_stall=maximum < 1 and not discontinuities and not gaps,
                max_observed_stall_seconds=maximum, clock_discontinuities=discontinuities,
                observation_gaps=gaps, stall_threshold_seconds=1)


def startup_signal_diagnostics(samples):
    """Separate observed signals without weakening/replacing the legacy verdict.

    Decoder progress is not proof of rendered frames, and a clock catch-up is
    not proof of a seek. Keep those distinctions and acquisition gaps explicit.
    Runs describe endpoint observations, not exact transition timestamps.
    """
    from math import isfinite
    def number(value):
        return type(value) in (int, float) and isfinite(value)
    runs = {name: [] for name in ('caching_sample_runs', 'stationary_decoder_with_caching_runs',
                                  'stationary_clock_with_decoder_progress_runs')}
    gaps = [dict(sample_index=index, cause=row['acquisition_gap'], wall=row.get('wall'))
            for index, row in enumerate(samples) if row.get('acquisition_gap')]
    steps, resets = [], []
    def extend(name, index, first, last):
        entries = runs[name]
        if entries and entries[-1]['last_index'] == index:
            entries[-1].update(last_index=index + 1, last_wall=last['wall'])
        else:
            entries.append(dict(first_index=index, last_index=index + 1,
                                first_wall=first['wall'], last_wall=last['wall']))
        entries[-1]['wall_seconds'] = entries[-1]['last_wall'] - entries[-1]['first_wall']
    for index, (first, last) in enumerate(zip(samples, samples[1:])):
        if not all(number(row.get('wall')) for row in (first, last)):
            continue
        wall = last['wall'] - first['wall']
        if wall > 2:
            gaps.append(dict(first_index=index, last_index=index + 1, wall_seconds=wall,
                             first_phase=first.get('phase'), last_phase=last.get('phase')))
        if not 0 < wall <= 2:
            continue  # Do not convert an unobserved interval into an observed run.
        # Initial valid media PTS can be slightly negative. Caching/decoder
        # observations remain real; do not trim their first half-second.
        if any(row.get('phase') not in ('VIDEO_ACTIVE', 'AV_STARTED') or not number(row.get('seconds'))
               for row in (first, last)):
            continue
        bindings = [(video.get('file_sha256') or video.get('native_instance'), video.get('request_id'))
                    for video in ((row.get('video') or row.get('native') or {}) for row in (first, last))]
        if not all(bindings[0]) or bindings[0] != bindings[1]:
            continue
        advance = last['seconds'] - first['seconds']
        frames = decoder_frame_pair(first, last)
        counts = all(type(value) is int and value >= 0 for value in frames)
        if advance < -.03 or advance > wall + max(.3, wall * .3):
            steps.append(dict(first_index=index, last_index=index + 1, wall_seconds=wall,
                              media_seconds=advance, direction='backward' if advance < 0 else 'forward',
                              decoder_advanced=counts and frames[1] > frames[0],
                              meaning='CLOCK_STEP_NOT_SEEK_PROOF'))
        if (counts and frames[1] < frames[0]) or any(r['reset'] for r in decoder_intervals(first, last)):
            resets.append(dict(first_index=index, last_index=index + 1))
        caching = all(row.get('caching') is True for row in (first, last))
        if caching:
            extend('caching_sample_runs', index, first, last)
        if caching and counts and frames[1] == frames[0]:
            extend('stationary_decoder_with_caching_runs', index, first, last)
        if (abs(advance) <= .03 and counts and frames[1] > frames[0]
                and all(row.get('caching') is False and row.get('speed') == 1 for row in (first, last))):
            extend('stationary_clock_with_decoder_progress_runs', index, first, last)
    return dict(runs, observation_gap_events=gaps, clock_step_events=steps,
                decoder_counter_reset_events=resets, changes_legacy_result=False,
                decoder_channel_intervals=[dict(first_index=i, last_index=i+1, channels=decoder_intervals(a, b))
                                           for i, (a, b) in enumerate(zip(samples, samples[1:]))],
                render_continuity_proven=False, exact_transition_times_proven=False)


def request_status(record, desired):
    """A previous cancelled source is history, not this new picker's failure."""
    category = (desired.get('resolver_failure') or {}).get('category')
    current = bool(record.get('request_id')) and desired.get('request_id') == record['request_id']
    return dict(cancelled=desired.get('cancelled') if current else None,
                failure=category if current else None,
                prior_failure=category if not current else None)


def sample(record):
    observation_times = dict(sample_started=time.monotonic())
    read_observations = []
    def observe(channel, read):
        # One fixed set of read stages, scoped to this sample. No raw exception
        # body, URL, account, command parameter or extra RPC is recorded.
        stage = dict(channel=channel, started=time.monotonic(), status='ok')
        try:
            return read()
        except Exception as error:
            stage['status'] = 'error'
            error.trial_read_diagnostic = dict(channel=channel, stages=read_observations)
            raise
        finally:
            stage['completed'] = time.monotonic()
            stage['elapsed_seconds'] = max(0, stage['completed']-stage['started'])
            read_observations.append(stage)
    authority, active, row = state(record, observe=observe)
    desired = authority.get('desired') or {}
    value = dict(wall=time.monotonic(), phase=row.get('phase'), video=row,
                 **request_status(record, desired))
    if active and row.get('phase') == 'VIDEO_ACTIVE':
        observation_times['player_time_started'] = time.monotonic()
        properties = observe('PLAYER_PROPERTIES', lambda: rpc('Player.GetProperties', dict(playerid=row['playerid'],
            properties=['time', 'totaltime', 'speed', 'subtitleenabled', 'currentsubtitle',
                        'currentvideostream', 'currentaudiostream'])))
        observation_times['player_time_completed'] = time.monotonic()
        value['seconds'] = seconds(properties.pop('time'))
        value['duration'] = seconds(properties.pop('totaltime'))
        for key in ('currentaudiostream', 'currentvideostream', 'currentsubtitle'):
            if key in properties:
                properties[key] = stock_track(properties[key])
        value.update(properties)
        observation_times['caching_started'] = time.monotonic()
        value['caching'] = observe('CACHING', lambda: rpc('XBMC.GetInfoBooleans',
            {'booleans': ['Player.Caching']}))['Player.Caching']
        observation_times['caching_completed'] = time.monotonic()
    labels = ['Container(1000).ListItem.Label', 'Container(1000).NumItems',
              'Container(1000).ListItem.Property(source_site)', 'Window(10000).Property(AM6B.SubtitleState)',
              'Window.Property(playback_error)', 'Window.Property(source_count)']
    value['labels'] = observe('LABELS', lambda: rpc('XBMC.GetInfoLabels', {'labels': labels}))
    value['window'] = observe('GUI', lambda: rpc('GUI.GetProperties', {'properties': ['currentwindow']}))
    observation_times['decoder_started'] = time.monotonic()
    def read_decoder():
        try:
            return Path('/sys/class/vdec/vdec_status').read_text()[:32768]
        except (FileNotFoundError, PermissionError):
            return ''
    decoder = observe('DECODER', read_decoder)
    value['decoder_available'] = bool(decoder)
    observation_times['decoder_completed'] = time.monotonic()
    if row and not stock_same(row, observe('PLAYER_RECHECK', lambda: stock_item(rpc, row['playerid']))):
        raise RuntimeError('PLAYBACK_CHANGED')
    value['decoder'] = decoder_snapshot(decoder, observation_times['decoder_started'],
                                        observation_times['decoder_completed'])
    primary = next((r for r in value['decoder']['channels']
                    if r['channel'] == value['decoder']['primary_channel']), None)
    value['decoder_counters'] = primary['counters'] if primary else {}
    value['decoder_counter_source'] = (dict(channel=primary['channel'], device=primary['device'])
                                       if primary else None)
    observation_times['sample_completed'] = time.monotonic()
    value['observation_times'] = observation_times
    value['read_observations'] = read_observations
    return value


def stream_identity(value):
    """Exact selected stream scalars; free text is hashed, never exported."""
    import hashlib
    import re
    if type(value) is not dict:
        return {}
    result = {}
    for key in ('index', 'channels', 'bitrate', 'samplerate', 'bitsperrawsample'):
        item = value.get(key)
        if type(item) is int and 0 <= item <= (4096 if key == 'index' else 1000000000):
            result[key] = item
    for key in ('isdefault', 'isforced', 'isexternal'):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    for key in ('name', 'language', 'codec'):
        item = value.get(key)
        if type(item) is str and len(item.encode('utf-8')) <= 4096:
            result[key + '_sha256'] = hashlib.sha256(item.encode('utf-8')).hexdigest()
            if key == 'language' and re.fullmatch('[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?', item):
                result[key] = item
    return result


def trial_process_identity():
    """Read-only restart evidence, not a cache flush or a cold-cache claim."""
    pids = subprocess.check_output(['pidof', 'kodi.bin'], timeout=3).decode().split()
    assert len(pids) == 1 and pids[0].isdigit(), 'TRIAL_PROCESS_UNPROVEN'
    pid = int(pids[0])
    raw = Path('/proc/%d/stat' % pid).read_text()
    fields = raw[raw.rfind(')') + 2:].split()
    return dict(pid=pid, start_ticks=int(fields[19]),
        boot_sha256=hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest())


def capture_startup_trace(record, budget=40):
    """Keep explicit read gaps; never retry past a rejected/changed owner."""
    assert 0 < budget <= 40
    trace = []
    interrupted, gaps = None, []
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        began = time.monotonic()
        try:
            current = sample(record)
        except Exception as error:
            # Exception messages may contain signed URLs. Do not export them,
            # and do not discard the already observed startup interval.
            failure = dict(type=type(error).__name__,
                reason='STARTUP_OBSERVATION_INTERRUPTED', samples_retained=len(trace))
            # Only the local sample() schema may annotate a failure. A caller's
            # exception attributes never become an unbounded diagnostic dump.
            from math import isfinite
            diagnostic = getattr(error, 'trial_read_diagnostic', None)
            channels = {'OWNER_SNAPSHOT', 'PLAYER_ITEM', 'PLAYER_RECHECK', 'ACTIVE_PLAYERS', 'PLAYER_PROPERTIES',
                        'CACHING', 'LABELS', 'GUI', 'DECODER'}
            fields = {'channel', 'started', 'completed', 'elapsed_seconds', 'status'}
            if (type(diagnostic) is dict and set(diagnostic) == {'channel', 'stages'}
                    and type(diagnostic['channel']) is str and diagnostic['channel'] in channels
                    and type(diagnostic['stages']) is list
                    and 0 < len(diagnostic['stages']) <= len(channels)
                    and all(type(stage) is dict and set(stage) == fields and type(stage['channel']) is str
                        and stage['channel'] in channels
                        and stage['status'] in ('ok', 'error')
                        and all(type(stage[key]) in (int, float) and isfinite(stage[key]) and stage[key] >= 0
                                for key in ('started', 'completed', 'elapsed_seconds'))
                        for stage in diagnostic['stages'])
                    and len({s['channel'] for s in diagnostic['stages']}) == len(diagnostic['stages'])
                    and diagnostic['stages'][-1]['channel'] == diagnostic['channel']):
                failure['read_diagnostic'] = diagnostic
            # call() emits this local constant for an unsuccessful owner reply.
            # Preserve only that exact enum, never a remote body or message prefix.
            if (type(error) is RuntimeError and len(error.args) == 1
                    and type(error.args[0]) is str and error.args[0] == 'PLAYBACK_OWNER_UNAVAILABLE'):
                failure['cause'] = 'PLAYBACK_OWNER_UNAVAILABLE'
                response = getattr(error, 'owner_response', None)
                if response in ('unavailable', 'rejected_or_unspecified'):
                    failure['owner_response'] = response
            if failure.get('owner_response') == 'unavailable' and len(gaps) < 3:
                gap = dict(sample_started=began, sample_completed=time.monotonic(), recovered=False)
                gaps.append(gap)
                trace.append(dict(wall=gap['sample_completed'], phase=None,
                    acquisition_gap='OWNER_UNAVAILABLE', observation_times={key:gap[key]
                        for key in ('sample_started', 'sample_completed')}))
                interrupted = dict(failure, acquisition_gaps=gaps, samples_retained=len(trace))
                # Re-enter sample() with fresh request and file checks.
                # This is read-only and cannot authorize a control or selection.
                time.sleep(max(0, min(.5-(time.monotonic()-began), deadline-time.monotonic())))
                continue
            if gaps:
                failure['acquisition_gaps'] = gaps
            return trace, failure
        for gap in gaps:
            gap['recovered'] = True
        compact = {key: current[key] for key in (
            'wall', 'phase', 'seconds', 'speed', 'caching', 'observation_times',
            'read_observations',
            'cancelled', 'failure', 'subtitleenabled', 'decoder_counters',
            'decoder_counter_source', 'decoder_available', 'decoder') if key in current}
        compact['video'] = current.get('video') or {}
        for key in ('currentaudiostream', 'currentsubtitle'):
            if key in current:
                compact[key] = stream_identity(current[key])
        trace.append(compact)
        if interrupted:
            interrupted['samples_retained'] = len(trace)
        time.sleep(max(0, min(.5 - (time.monotonic() - began), deadline - time.monotonic())))
    return trace, interrupted


def startup_coverage(samples, health):
    """Coverage is additional to, never a replacement for, the old predicate."""
    from copy import deepcopy
    from math import isfinite
    def valid(value):
        return type(value) in (int, float) and isfinite(value)
    def positive(row):
        return (row.get('phase') in ('VIDEO_ACTIVE', 'AV_STARTED') and valid(row.get('seconds'))
                and row['seconds'] >= 0 and valid(row.get('wall')))
    av = [row for row in samples if row.get('phase') in ('VIDEO_ACTIVE', 'AV_STARTED')]
    points = [row for row in av if positive(row)]
    pairs, span, longest = 0, 0.0, 0.0
    for first, last in zip(samples, samples[1:]):
        if positive(first) and positive(last) and last['wall'] > first['wall']:
            pairs += 1
            span += last['wall'] - first['wall']
            longest = max(longest, span)
        else:
            span = 0.0
    result = dict(legacy_health=deepcopy(health), av_sample_count=len(av),
        positive_av_sample_count=len(points), positive_adjacent_interval_count=pairs,
        longest_contiguous_positive_av_span_seconds=longest,
        whole_startup_or_render_continuity_proven=False)
    if pairs and health.get('no_observed_stall') is False:
        result.update(status='observed_anomaly', reason='ORIGINAL_HEALTH_FAILURE_PRESERVED', passed=False)
    elif not av:
        result.update(status='not_covered', reason='NO_AV_STARTED_WITHIN_CAPTURE', passed=None)
    elif not pairs or longest < health.get('stall_threshold_seconds', 1):
        result.update(status='not_covered', reason='INSUFFICIENT_POSITIVE_AV_INTERVALS', passed=None)
    elif health.get('no_observed_stall') is True:
        result.update(status='no_anomaly_in_observed_window', reason='BOUNDED_OBSERVATION_ONLY', passed=True)
    else:
        result.update(status='not_covered', reason='HEALTH_RECEIPT_UNAVAILABLE', passed=None)
    return result


PICKER_WINDOWS = (13001, 13002)
# A generic Kodi confirmation dialog is not owned merely because its ID is
# known. Its visible heading/choice needs separate attended confirmation.
RETIRING_WINDOWS = PICKER_WINDOWS
PICKER_LABELS = (
    'Window.Property(info.ids)', 'Window.Property(info.media_type)', 'Window.Property(info.mode)',
    'Window.Property(info.tv_data)', 'Window.Property(info.year)', 'Window.Property(info.query)',
    'Window.Property(source_count)', 'Window.Property(playback_error)', 'Window.Property(source_loading)',
)


def gui_observation():
    """Bracket public window and label reads. Kodi exposes no generation token."""
    def window():
        return rpc('GUI.GetProperties', {'properties': ['currentwindow', 'currentcontrol']})
    before = window()
    keys = ['System.HasVisibleModalDialog', 'System.ScreenSaverActive', 'System.DPMSActive'] + [
        'Window.IsVisible({})'.format(i) for i in RETIRING_WINDOWS]
    visible = rpc('XBMC.GetInfoBooleans', {'booleans': keys})
    assert all(type(visible.get(key)) is bool for key in keys), 'WINDOW_RECEIPT_UNAVAILABLE'
    labels = rpc('XBMC.GetInfoLabels', {'labels': list(PICKER_LABELS)})
    after = window()
    window_id = before['currentwindow']['id']
    assert type(window_id) is int, 'GUI_RECEIPT_UNAVAILABLE'
    return dict(window=window_id, control=before.get('currentcontrol', {}).get('id'), labels=labels,
        modal=visible.get('System.HasVisibleModalDialog') is True,
        asleep=visible['System.ScreenSaverActive'] or visible['System.DPMSActive'],
        visible=[i for i in RETIRING_WINDOWS if visible.get('Window.IsVisible({})'.format(i)) is True],
        stable=before == after, evidence='stock_window_double_read')


def assert_picker_idle(record):
    assert rpc('Player.GetActivePlayers') == [], 'UNEXPECTED_PLAYBACK'
    current = snapshot()
    desired = current.get('desired') or {}
    assert desired.get('request_id') == record.get('prior_request'), 'USER_CHANGED_SELECTION'
    assert can_start_trial(current), 'UNEXPECTED_SELECTION'


def prepare_home(record, timeout=8):
    """One Back only for the known old dialog, then observed closure and stable Home."""
    deadline = time.monotonic() + timeout
    initial = gui_observation()
    while not initial['stable'] and time.monotonic() < deadline:
        time.sleep(.1)
        initial = gui_observation()
    assert initial['stable'], 'UNSTABLE_GUI'
    assert_picker_idle(record)
    # Kodi Input.Back can return OK after only waking the display. Do not
    # mislabel that as a stuck source window, or send an automatic second Back
    # that could dismiss a newly exposed unrelated confirmation dialog.
    assert not initial.get('asleep'), 'DISPLAY_ASLEEP_ATTENDED_WAKE_REQUIRED'
    retiring = initial['window'] in RETIRING_WINDOWS or bool(initial['visible'])
    assert not initial['modal'] or initial['window'] in RETIRING_WINDOWS, 'UNOWNED_MODAL'
    if retiring:
        rpc('Input.Back')
    while time.monotonic() < deadline:
        assert_picker_idle(record)
        view = gui_observation()
        if (view['stable'] and not view['visible'] and not view['modal']
                and view['window'] not in RETIRING_WINDOWS
                and not view.get('asleep')):
            break
        time.sleep(.1)
    else:
        raise AssertionError('OLD_WINDOW_NOT_RETIRED')
    if view['window'] != 10000:
        rpc('Input.Home')
    previous = None
    while time.monotonic() < deadline:
        assert_picker_idle(record)
        view = gui_observation()
        key = (view['window'], view.get('control'))
        if view['stable'] and view['window'] == 10000 and not view['modal'] and not view['visible']:
            if key == previous:
                return dict(window=view['window'], control=view.get('control'), observed_at=time.monotonic())
            previous = key
        else:
            previous = None
        time.sleep(.1)
    raise AssertionError('HOME_NOT_STABLE')


def property_dict(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        return {}
    try:
        result = ast.literal_eval(value)
    except (ValueError, SyntaxError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def picker_identity(view, test):
    labels = view['labels']
    ids = property_dict(labels.get('Window.Property(info.ids)'))
    if not ids or not labels.get('Window.Property(source_count)'):
        return False  # The newly created window may not have populated yet.
    assert str(ids.get('tmdb_id')) == str(test['tmdb_id']), 'PICKER_MEDIA_MISMATCH'
    kind = labels.get('Window.Property(info.media_type)')
    mode = labels.get('Window.Property(info.mode)')
    assert kind == test['kind'] or (not kind and mode == ('movies' if test['kind'] == 'movie' else 'tv')), 'PICKER_KIND_MISMATCH'
    if test['kind'] == 'tv':
        episode = property_dict(labels.get('Window.Property(info.tv_data)'))
        assert all(str(episode.get(k)) == str(test[k]) for k in ('season', 'episode')), 'PICKER_EPISODE_MISMATCH'
    return True


def bind_picker(record, view):
    home = record['home']
    if (not view['stable'] or view['window'] not in PICKER_WINDOWS
            or view['window'] not in view['visible'] or home.get('window') != 10000):
        return False
    if not picker_identity(view, record['test']):
        return False
    binding = dict(window=view['window'], evidence='stock_window_and_media',
                   tmdb_id=record['test']['tmdb_id'], kind=record['test']['kind'])
    if record.get('picker'):
        assert record['picker'] == binding, 'PICKER_REPLACED'
    else:
        record['picker'] = binding
        record['picker_observed_at'] = time.monotonic()
        save(record)
    return True


def require_picker(record):
    assert record.get('picker'), 'NEW_PICKER_NOT_OBSERVED'
    assert_picker_idle(record)
    view = gui_observation()
    assert bind_picker(record, view), 'PICKER_NOT_CURRENT'
    return view


def picker_query_receipt(record, view):
    """Acceptance of a completed query, not a nonempty or playable source set.

    The caller supplies the final require_picker view; its repeated
    window/media binding is kept alongside the actual GUI observations.
    """
    labels = view['labels']
    loading = labels.get('Window.Property(source_loading)')
    error = labels.get('Window.Property(playback_error)')
    count = labels.get('Window.Property(source_count)')
    count = int(count) if isinstance(count, str) and count.isascii() and count.isdecimal() else None
    completed = loading == 'false' if loading in ('true', 'false') else None
    if isinstance(error, str) and error.strip():
        accepted, reason = False, 'QUERY_ERROR_OBSERVED'
    elif completed is True and count is not None and error == '':
        accepted, reason = True, 'QUERY_COMPLETED_WITHOUT_ERROR'
    else:
        accepted, reason = None, 'QUERY_PENDING' if completed is False else 'QUERY_EVIDENCE_INCOMPLETE'
    return dict(schema=1, completed=completed, accepted=accepted, reason=reason,
                loading=loading, source_count=count, error=error,
                picker=dict(record['picker']), observed_at=time.monotonic())


def rewind_picker(record, timeout=3):
    """Every traversal starts at observed item 1, even on a non-wrapping list."""
    assert 0 < timeout <= 3, 'PICKER_REWIND_SCOPE'
    require_picker(record)
    subprocess.run([shutil.which('kodi-send'), '--action=SetFocus(1000)'],
                   check=True, timeout=3, stdout=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    sent = False
    labels = ['Container(1000).CurrentItem', 'Container(1000).NumItems']
    while time.monotonic() < deadline:
        require_picker(record)
        focused = rpc('XBMC.GetInfoBooleans', {'booleans': ['Control.HasFocus(1000)']})
        if focused.get('Control.HasFocus(1000)') is True:
            if not sent:
                require_picker(record)
                rpc('Input.ExecuteAction', {'action': 'firstpage'})
                sent = True
            require_picker(record)
            position = rpc('XBMC.GetInfoLabels', {'labels': labels})
            require_picker(record)
            count = position.get(labels[1], '')
            if position.get(labels[0]) == '1' and isinstance(count, str) and count.isdigit() and int(count) > 0:
                return dict(current_item=1, item_count=int(count), reset_action='firstpage')
        time.sleep(.1)
    raise AssertionError('PICKER_FIRST_ITEM_NOT_OBSERVED')


def wait_picker_idle(record, duration=35):
    """Read-only >30s proof: no Select, playback command or navigation is issued."""
    assert type(duration) in (int, float) and 30 < duration <= 40, 'PICKER_WAIT_SCOPE'
    began = time.monotonic()
    observations = 0
    while True:
        view = require_picker(record)
        observations += 1
        elapsed = time.monotonic() - began
        if elapsed >= duration:
            result = dict(passed=True, seconds=elapsed, observations=observations,
                          picker=record['picker'], query_finished=view['labels'].get('Window.Property(source_loading)') == 'false')
            record['picker_idle'] = result
            save(record)
            return result
        time.sleep(min(.5, duration - elapsed))


def checked_trial_metadata(test, data):
    import unicodedata
    import re
    def normalized(text):
        text=''.join(c for c in unicodedata.normalize('NFKD',text) if not unicodedata.combining(c))
        return ' '.join(re.findall(r'[^\W_]+',text.casefold()))
    field, date = ('title','release_date') if test['kind']=='movie' else ('name','first_air_date')
    assert isinstance(data,dict) and data.get('id')==test['tmdb_id'], 'TRIAL_METADATA_ID_MISMATCH'
    assert normalized(test['title']) in {normalized(str(data.get(k) or '')) for k in (field,'original_'+field)}, 'TRIAL_METADATA_TITLE_MISMATCH'
    assert str(data.get(date,'')).startswith(str(test['year'])+'-'), 'TRIAL_METADATA_YEAR_MISMATCH'
    assert not test.get('animation') or 16 in [v.get('id') for v in data.get('genres',[])], 'TRIAL_NOT_ANIMATION'
    return {key:data.get(key) for key in ('id',field,'original_'+field,'original_language',date)}


def trial_metadata(test):
    from bobbi_core.project_metadata import tmdb_key
    from bobbi_core.metadata_transport import fetch
    key=tmdb_key()
    assert key, 'TRIAL_APPLICATION_CONFIG_MISSING'
    result=fetch('https://api.themoviedb.org/3/'+test['kind']+'/'+str(test['tmdb_id'])+'?'+urlencode(
        dict(api_key=key,language='en-US')),time.monotonic()+12)
    assert result['status']==200, 'TRIAL_METADATA_UNAVAILABLE'
    verified=checked_trial_metadata(test,json.loads(result['body']))
    return dict(verified=verified,route=result['route'],checked_at=time.time())


def can_start_trial(initial):
    desired = initial.get('desired') or {}
    return not desired or desired.get('cancelled') is True


def watch_next(record, duration=45):
    """Observe item changes, without treating a user choice as automatic continuation."""
    request = record.get('request_id')
    fingerprint = record.get('file_sha256')
    if not request or not fingerprint:
        raise ValueError('TRIAL_NOT_BOUND')
    trace = stock_trace(rpc, duration, request)
    rows = trace['samples']
    first = rows[0].get('video') if rows else None
    parent = bool(first and first['request_id'] == request and first['file_sha256'] == fingerprint)
    child = next((row['video'] for row in rows if row.get('video') and row['video'].get('request_id')
                  and row['video']['request_id'] != request and row['video']['file_sha256'] != fingerprint), None)
    errors = sum(row['state'] == 'unavailable' for row in rows)
    changed = parent and child is not None
    return dict(trace, operation='next_watch', item_changed=changed, acquisition_gaps=errors,
                state='change_observed' if changed else 'change_unconfirmed',
                passed=None, terminal_reason=None, parent_matched=parent,
                note='A different item is observable. Stock Kodi does not identify the cause of this transition.')


if OP in ('start','requery'):
    assert rpc('Player.GetActivePlayers') == [], 'ACTIVE_PLAYER'
    initial = snapshot()
    desired = initial.get('desired') or {}
    assert can_start_trial(initial), 'ACTIVE_SELECTION'
    if OP=='start':assert not record_path.exists(), 'TRIAL_ALREADY_STARTED'
    else:assert record_path.exists() and not json.loads(record_path.read_text()).get('request_id'), 'OPEN_REQUEST_EXISTS'
    test = TESTS[NAME]
    verified = trial_metadata(test)  # Before any GUI change; no guessed work identities.
    record = dict(test=test, metadata_verification=verified, prior_request=desired.get('request_id'), started=time.monotonic())
    save(record)
    record['home'] = prepare_home(record)
    record['picker_mode'] = globals().get('PICKER') is True
    record['ordinary_ui'] = globals().get('ORDINARY_UI') is True
    record['force_select'] = record['picker_mode'] and not record['ordinary_ui']
    record['launch_mode'] = ('ordinary_ui' if record['ordinary_ui'] else
                             'forced_picker' if record['picker_mode'] else 'legacy_unforced')
    params = dict(action='search', query=test['title'], year=str(test['year']),
        mode='movies' if test['kind']=='movie' else 'tv', media_type=test['kind'],
        ids=json.dumps(dict(tmdb_id=test['tmdb_id'])),
        tv_data=json.dumps({k:test[k] for k in ('season','episode') if k in test}), skip_cancel_on_back='true')
    if globals().get('START_OVER') is True:
        params['_bobbi_start_over']='true'
        record['explicit_start_over']=True
    if globals().get('RESUME_PERCENT') is not None:
        percent = RESUME_PERCENT
        assert type(percent) in (int,float) and 0 < percent < 100, 'RESUME_SCOPE'
        params['_bobbi_resume_percent'] = str(percent)
        record['explicit_resume_percent'] = percent
    url = 'plugin://plugin.video.bobbi/?' + urlencode(params)
    if record['force_select']:
        url += '&force_select=true'
    record['launched_at'] = time.monotonic()
    save(record)
    subprocess.run([shutil.which('kodi-send'), '--action=RunPlugin(' + url + ')'],
                   check=True, timeout=4, stdout=subprocess.DEVNULL)
    record['launch_accepted'] = True  # The command ACK is separate from query acceptance.
    save(record)
    samples=[]
    while time.monotonic() - record['launched_at'] < 28:
        if record['picker_mode']:
            assert_picker_idle(record)
            view = gui_observation()
            bound = bind_picker(record, view)
        current=sample(record)
        samples.append(current)
        if record['picker_mode']:
            assert not record.get('request_id'), 'UNEXPECTED_SELECTION'
            if bound and view['labels'].get('Window.Property(source_loading)') == 'false':
                break
        if record.get('request_id') and (current.get('phase')=='VIDEO_ACTIVE' or current.get('failure') or current.get('cancelled')):
            break
        time.sleep(2)
    query = picker_query_receipt(record, require_picker(record)) if record['picker_mode'] else None
    print(json.dumps(dict(name=NAME, operation=OP, launch_accepted=True,
                         query=query, record=record, samples=samples), ensure_ascii=True))
else:
    record=json.loads(record_path.read_text())
    assert record.get('test') == TESTS[NAME], 'TRIAL_MEDIA_MISMATCH'
    if OP=='next_watch':
        print(json.dumps(dict(name=NAME, **watch_next(record, globals().get('DURATION', 45))), ensure_ascii=True))
    elif OP=='cancel':
        cancel_pending(record)
        print(json.dumps(dict(name=NAME,operation=OP,cancelled=True,request_id=record['request_id'])))
    elif OP in ('cards','select'):
        traversal_start = rewind_picker(record)
        labels=['Container(1000).ListItem.Label','Container(1000).ListItem.Property(source_site)',
                'Container(1000).ListItem.Property(resolution)','Container(1000).ListItem.Property(size)',
                'Container(1000).ListItem.Property(subtitle_badge)',
                'Container(1000).ListItem.Property(seeders)','Container(1000).ListItem.Property(peers)',
                'Container(1000).ListItem.Property(status_plain)',
                'Container(1000).ListItem.Property(recommendation_status)',
                'Container(1000).ListItem.Property(recommendation_reason)',
                'Container(1000).ListItem.Property(source_key)']
        cards=[]
        chosen=False
        # The product can display 100 cards. A maintenance probe must not
        # mistake an exact target after item 60 for a missing source.
        for _ in range(min(100, traversal_start['item_count']) if OP=='select' else 20):
            require_picker(record)
            card=rpc('XBMC.GetInfoLabels',{'labels':labels})
            if (OP=='select' and card[labels[0]]==TITLE and card[labels[1]]==SITE
                    and (globals().get('SOURCE_KEY') is None or card[labels[-1]]==SOURCE_KEY)):
                import hashlib
                assert not record.get('request_id'), 'REQUEST_ALREADY_STARTED'
                selection_process = trial_process_identity() if globals().get('TRACE') is True else None
                require_picker(record)
                assert rpc('XBMC.GetInfoLabels',{'labels':labels}) == card, 'CARD_CHANGED'
                record['selected_card']=card
                source_key = card[labels[-1]]
                record['exact_source_key_requested'] = (type(globals().get('SOURCE_KEY')) is str
                    and bool(SOURCE_KEY) and source_key == SOURCE_KEY)
                record['selected_source_key_sha256'] = hashlib.sha256(source_key.encode()).hexdigest()
                if selection_process is not None:
                    record['selection_process'] = selection_process
                record['selected_at']=time.monotonic()
                save(record)
                rpc('Input.Select');chosen=True
                break
            if card in cards:break
            cards.append(card)
            rpc('Input.Down');time.sleep(.1)
        trace=[]
        trace_error=None
        if chosen and globals().get('TRACE') is True:
            # One uninterrupted, bounded acquisition starts immediately after
            # Select. Separate tool-call latency must not hide subtitle startup.
            trace,trace_error=capture_startup_trace(record)
        result=dict(name=NAME,operation=OP,cards=cards if OP=='cards' else [],selected=chosen, picker_start=traversal_start,
                    samples=trace,record=record if trace or trace_error else None)
        if trace_error:
            result.update(error=trace_error['type'],reason=trace_error['reason'],trace_error=trace_error)
        if trace or trace_error:
            result['trace_health']=startup_health(trace)
            result['trace_signal_diagnostics']=startup_signal_diagnostics(trace)
            result['trace_coverage']=startup_coverage(trace, result['trace_health'])
            result['trace_passed']=not trace_error and result['trace_coverage']['passed'] is True
            with record_path.with_suffix('.startup.json').open('x') as output:
                json.dump(result,output)
            path=record_path.with_suffix('.startup.json')
            raw=path.read_bytes()
            # Full per-channel diagnostics exceed the bounded control wire.
            # Keep them intact in a sidecar; the local caller verifies/downloads it.
            print(json.dumps(dict(artifact=str(path),bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())))
        else:
            print(json.dumps(result,ensure_ascii=True))
    elif OP=='picker_wait':
        result = wait_picker_idle(record, globals().get('DURATION', 35))
        print(json.dumps(dict(name=NAME, operation=OP, record=record, **result), ensure_ascii=True))
    elif OP=='wait':
        began=time.monotonic()
        samples=[]
        while time.monotonic()-began<28:
            current=sample(record)
            samples.append(current)
            if record.get('request_id') and (current.get('phase')=='VIDEO_ACTIVE' or current.get('failure') or current.get('cancelled')):break
            time.sleep(2)
        print(json.dumps(dict(name=NAME, operation=OP, record=record, samples=samples),ensure_ascii=True))
    elif OP=='inspect':
        print(json.dumps(dict(name=NAME, operation=OP, record=record, sample=sample(record), gui=gui_observation()), ensure_ascii=True))
    elif OP=='stop':
        print(json.dumps(stop_original(record), ensure_ascii=True))
    elif OP in ('seek','manual_off','font_switch'):
        print(json.dumps(dict(name=NAME, **unsupported_control_evidence(record, OP)), ensure_ascii=True))
    elif OP=='observe':
        _, _, row=state(record, require=True)
        target=None
        settle=[]
        startup=bounded_clock_start(record)
        samples=[]
        began=time.monotonic()
        for index in range(4):
            samples.append(sample(record))
            if index<3:time.sleep(10)
        first,last=samples[0],samples[-1]
        wall=last['wall']-first['wall']
        advance=last.get('seconds',0)-first.get('seconds',0)
        passed=(startup['stable'] and startup['no_observed_stall']
                and all(s.get('phase')=='VIDEO_ACTIVE' and s.get('speed')==1 and not s.get('caching') for s in samples)
                and wall-2 <= advance <= wall+2)
        print(json.dumps(dict(name=NAME, operation=OP, target=target, settle=settle, samples=samples, passed=passed,
            startup_clock=startup, record=record,
            start_timing_note='Select-to-first-AV is an observed upper bound, not an exact native event timestamp; startup samples remain separate',
            wall_seconds=round(wall,3), play_seconds=round(advance,3),
            decoder=last.get('decoder', {}).get('raw', '')[:3000],
            crashes=sorted(p.name for p in Path('/storage/.kodi/temp').glob('kodi_crashlog*'))[-4:]),ensure_ascii=True))
