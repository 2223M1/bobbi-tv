"""Review a single local Kodi experience record. See docs/ce-experience-review.md.

This process never controls Kodi. Results concern the supplied measurements only.
"""
import argparse
from collections import defaultdict
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import statistics
import struct
from typing import NamedTuple
import zlib


SCENES = ('home', 'category', 'detail', 'settings', 'source', 'osd')
STATIONARY = ('empty', 'browse', 'paused', 'paused_browse', 'playing_browse')
PATHS = ('local8080', 'lan8080', 'r1', 'builtin')
GLASS_MANIFEST = Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.platform/resources/renderer/glass_assets.json'
PLUGIN_SKIN = 'plugin.video.bobbi/resources/skins/Default/1080i/'
PYTHON_DIALOGS = {
    'source': {PLUGIN_SKIN + name for name in ('source_select.xml', 'source_select_direct.xml', 'source_pack_select.xml')},
    'add_source': {'script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml'},
    'progress': {PLUGIN_SKIN + name for name in ('custom_progress_dialog.xml', 'search_status.xml')},
}
# Kodi 21.3 WindowIDs.h and the four native dialog constructors. DialogConfirm
# is also used by yes/no and OK. Only the progress ID below is a transient.
NATIVE_PROGRESS = {10101: 'DialogConfirm.xml', 10138: 'DialogBusy.xml',
                   10151: 'DialogExtendedProgressBar.xml', 10160: 'DialogBusy.xml'}
CSV_FIELDS = ['pid', 'seq', 'monotonic_ns', 'ok', 'quads', 'slots', 'period_ns', 'surface'] + [
    f'{name}{slot}' for slot in range(4) for name in ('runs', 'hits', 'submit_ns')]


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)


def count(value):
    return type(value) is int and 0 <= value < 2**63


def token(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[\w.-]{1,80}', value))


def dialog_xml(value):
    """Keep the addon identity. A Python basename alone cannot qualify a recycled ID."""
    if not isinstance(value, str):
        return ''
    for prefix in ('special://home/addons/', '/storage/.kodi/addons/'):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    for prefix in ('special://skin/1080p/', 'skin.bobbi.cinema/1080p/'):
        if value.startswith(prefix) and value[len(prefix):] in NATIVE_PROGRESS.values():
            return value[len(prefix):]
    return value


def local_file(folder, name):
    if not isinstance(name, str) or not name or ':' in name or Path(name).anchor:
        raise ValueError('relative path required')
    target = (folder / name).resolve()
    if not target.is_relative_to(folder) or not target.is_file():
        raise ValueError('missing local evidence file')
    return target


def stats(values):
    """Median and nearest-rank tail percentiles, without dropping outliers."""
    ordered = sorted(values)
    n = len(ordered)
    return dict(n=n, mean=statistics.fmean(ordered) if n else None,
                p50=statistics.median(ordered) if n else None,
                p95=ordered[(95*n-1)//100] if n else None,
                p99=ordered[(99*n-1)//100] if n else None, maximum=ordered[-1] if n else None)


class Swap(NamedTuple):
    ns: int
    ok: int
    glass: bool
    period: int
    pid: int = 0
    surface: int = 0
    seq: int = 0
    slots: tuple = ()


def read_csv(data):
    with io.StringIO(data.decode('utf-8-sig'), newline='') as stream:
        rows = csv.reader(stream, strict=True)
        if next(rows, []) != CSV_FIELDS:
            raise ValueError('unexpected renderer header')
        for row in rows:
            if len(row) != len(CSV_FIELDS) or not all(v.isdecimal() and len(v) <= 20 for v in row):
                raise ValueError('malformed renderer row')
            pid, seq, ns, ok, quads, slots, period, surface, *counters = map(int, row)
            if not pid or not seq or not surface or ok > 1 or slots > 15:
                raise ValueError('malformed renderer counters')
            yield Swap(ns, ok, bool(quads and slots), period, pid, surface, seq, tuple(counters))


def read_segment(segment, folder, traces):
    if 'csv' in segment:
        path = local_file(folder, segment['csv'])
        start, end = segment.get('start_ns'), segment.get('end_ns')
        if 'swaps' in segment or not count(start) or not count(end) or start >= end:
            raise ValueError('invalid renderer range')
        if path not in traces:
            data = path.read_bytes()
            traces[path] = hashlib.sha256(data).hexdigest(), list(read_csv(data))
        return [s for s in traces[path][1] if start <= s.ns < end]
    period = segment.get('period_ms')
    if not number(period) or not isinstance(segment.get('swaps'), list):
        raise ValueError('invalid inline segment')
    result = []
    for row in segment['swaps']:
        if (not isinstance(row, list) or len(row) != 3 or not number(row[0])
                or not all(count(flag) and flag <= 1 for flag in row[1:])):
            raise ValueError('invalid inline swap')
        result.append(Swap(round(row[0]*1e6), row[1], bool(row[2]), round(period*1e6)))
    return result


def split_swaps(rows, gaps):
    """Even a short gap in the renderer sequence breaks adjacency."""
    part = []
    for row in rows:
        if part:
            prev = part[-1]
            lost = row.pid and row.pid == prev.pid and row.seq != prev.seq + 1
            if lost or row.ns <= prev.ns:
                gaps.append('discontinuous')
            if (lost or row.ns <= prev.ns or row.pid != prev.pid
                    or row.surface != prev.surface or row.period != prev.period):
                yield part
                part = []
        part.append(row)
    if part:
        yield part


def frame_stats(intervals, period):
    # Exact integer arithmetic keeps half-cycles and a strict 3% boundary reproducible.
    missing = [max(0, (2*ns + period)//(2*period) - 1) for ns in intervals] if period else []
    missed = sum(cycles > 0 for cycles in missing)
    return dict(stats(ns/1e6 for ns in intervals), long_120ms=sum(ns >= 120_000_000 for ns in intervals),
                missed_intervals=missed if period else None, missed_cycles=sum(missing) if period else None,
                missed_ratio=missed/len(intervals) if period and intervals else None)


def png_identity(path):
    """Check PNG framing and CRCs. Legibility still needs a human review."""
    raw = path.read_bytes()
    if len(raw) < 33 or not raw.startswith(b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR'):
        raise ValueError('not PNG')
    size = struct.unpack_from('>II', raw, 16)
    if not all(size):
        raise ValueError('invalid canvas')
    offset, pixels = 8, False
    while offset + 12 <= len(raw):
        length, kind = struct.unpack_from('>I4s', raw, offset)
        end = offset + 8 + length
        if end + 4 > len(raw) or zlib.crc32(raw[offset+4:end]) != struct.unpack_from('>I', raw, end)[0]:
            raise ValueError('bad PNG chunk')
        offset = end + 4
        if kind == b'IDAT' and length:
            pixels = True
        if kind == b'IEND' and length == 0 and pixels and offset == len(raw):
            return hashlib.sha256(raw).hexdigest(), size
    raise ValueError('incomplete PNG')


class Review:
    def __init__(self, record, folder):
        self.folder = Path(folder).resolve()
        self.record = record
        self.failures = []
        self.incomplete = []
        self.external = []
        self.result = dict(schema=1, scope='offline_experience_only', failures=self.failures,
                           incomplete=self.incomplete, external=self.external)

    def rows(self, name):
        rows = self.record.get(name, [])
        if not isinstance(rows, list):
            self.incomplete.append(name + '.invalid')
            return
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                self.incomplete.append(f'{name}[{i}].invalid')
            else:
                if any(key in row and row[key] != value for key, value in self.result['identity'].items()):
                    self.failures.append(f'{name}[{i}].identity')
                yield i, row

    def identity(self):
        identity = self.record.get('identity')
        if not isinstance(identity, dict):
            identity = {}
        verified = {}
        for key in ('commit', 'package_sha256', 'renderer_sha256', 'firmware_sha256',
                    'display_mode', 'profile_id', 'sample_sha256'):
            value = identity.get(key)
            pattern = r'[0-9a-fA-F]{7,40}' if key == 'commit' else r'[0-9a-fA-F]{64}'
            if key == 'display_mode':
                valid = isinstance(value, str) and re.fullmatch(r'[\w.@ -]{1,80}', value) and value.strip()
            elif key == 'profile_id':
                valid = token(value)
            else:
                valid = isinstance(value, str) and re.fullmatch(pattern, value)
            if not valid:
                self.incomplete.append('identity.' + key)
            else:
                verified[key] = value
        self.result['identity'] = verified

    def frames(self):
        traces = {}
        ranges = defaultdict(list)
        groups = defaultdict(lambda: ([], []))
        segments, summaries = [], []
        for index, segment in self.rows('segments'):
            label, scene = f'segments[{index}]', segment.get('scene')
            if scene not in SCENES:
                self.incomplete.append(label + '.scene')
                continue
            try:
                rows = read_segment(segment, self.folder, traces)
            except (ValueError, OSError, csv.Error):
                self.incomplete.append(label + '.invalid_trace')
                continue
            if not rows:
                self.incomplete.append(label + '.no_swaps')
                continue
            gaps = []
            for part in split_swaps(rows, gaps):
                head = part[0]
                overlap = any(head.ns <= end and part[-1].ns >= start for start, end in ranges[head.pid])
                if overlap:
                    self.incomplete.append(label + '.overlap')
                ranges[head.pid].append((head.ns, part[-1].ns))
                if not head.period:
                    self.incomplete.append(label + '.unknown_period')
                successes = [s for s in part if s.ok]
                failures = len(part) - len(successes)
                if failures:
                    self.failures.append(label + '.failed_swaps')
                if len(successes) < 2:
                    self.incomplete.append(label + '.insufficient_swaps')
                # A failed swap delays the next displayed frame. Never cut that elapsed time out.
                intervals, glass = [], []
                for a, b in zip(successes, successes[1:]):
                    intervals.append(b.ns - a.ns)
                    if a.glass and b.glass:
                        glass.append(b.ns - a.ns)
                if not overlap:
                    all_group, glass_group = groups[scene, head.period]
                    all_group.extend(intervals)
                    glass_group.extend(glass)
                totals = dict(zip(CSV_FIELDS[8:], map(sum, zip(*(s.slots for s in part)))))
                segments.append(dict(index=index, scene=scene, pid=head.pid or None, surface=head.surface or None,
                    first_ns=head.ns, last_ns=part[-1].ns, period_ms=head.period/1e6, attempted=len(part), overlap=overlap,
                    failed_swaps=failures, drawn_swaps=sum(s.glass for s in successes), slots_including_failures=totals,
                    all_ms=frame_stats(intervals, head.period), glass_ms=frame_stats(glass, head.period)))
            if gaps:
                self.incomplete.append(label + '.sequence_or_clock_gap')
        measured = set()
        for (scene, period), (intervals, glass) in sorted(groups.items()):
            metrics = frame_stats(intervals, period)
            at_60 = bool(period and abs(1e9/period - 60) < 0.1)
            failed = sum(s['failed_swaps'] for s in segments
                         if not s['overlap'] and s['scene'] == scene and s['period_ms'] == period/1e6)
            summaries.append(dict(scene=scene, period_ms=period/1e6, at_60hz=at_60, failed_swaps=failed,
                                  all_ms=metrics, glass_ms=frame_stats(glass, period)))
            if at_60:
                measured.add(scene)
                if metrics['n'] < 1000:
                    self.incomplete.append('frames.' + scene + '.under_1000')
                elif (metrics['p95'] > 18 or metrics['p99'] > 25
                      or 100*metrics['missed_intervals'] >= 3*metrics['n']):
                    self.failures.append('frames.' + scene + '.budget')
        self.incomplete.extend(f'frames.{scene}.no_60hz' for scene in SCENES if scene not in measured)
        self.result['trace_sha256'] = sorted(digest for digest, _ in traces.values())
        self.result.update(segments=segments, frame_groups=summaries)

    def process(self, name):
        idle = name == 'idle'
        length = 180 if idle else 240
        measured, results = set(), []
        for index, row in self.rows(name):
            label, process = f'{name}[{index}]', row.get('process_id')
            scene = 'home' if idle else row.get('scene')
            samples = row.get('samples')
            if not token(process) or (not idle and scene not in STATIONARY) or not isinstance(samples, list):
                self.incomplete.append(label + '.invalid')
                continue
            cpu, rss, thread, anon = [], [], [], []
            previous = longest = 0
            high_since = None
            continuous = True
            for sample in samples:
                if (not isinstance(sample, list) or not 3 <= len(sample) <= 5
                        or not all(number(v) for v in sample[:3]) or not sample[2]):
                    continuous = False
                    high_since = None
                    continue
                elapsed, usage, kib, main, private = sample + [None] * (5-len(sample))
                if abs(elapsed - previous - 1) > 0.100001:
                    continuous = False
                    high_since = None
                elif number(main) and main >= 90:
                    if high_since is None:
                        high_since = previous
                    longest = max(longest, elapsed-high_since)
                else:
                    high_since = None
                previous = elapsed
                cpu.append(usage)
                rss.append(kib/1024)
                if number(private) and private <= kib:
                    anon.append(private/1024)
                if number(main):
                    thread.append(main)
            usage = stats(cpu)
            peak = max(rss, default=None)
            results.append(dict(index=index, process_id=process, scene=scene, elapsed_s=previous, kodi_cpu_pct=usage,
                                peak_rss_mib=peak, main_cpu_pct=stats(thread), peak_anon_mib=max(anon, default=None),
                                longest_main_at_least_90_s=longest))
            complete = continuous and len(cpu) == length and abs(previous-length) <= 0.100001
            if not complete:
                self.incomplete.append(label + '.cadence_or_length')
            if len(thread) != length or len(anon) != length:
                self.incomplete.append(label + '.thread_or_anon')
            if idle and cpu:
                if complete and usage['p50'] > 20:
                    self.failures.append(label + '.cpu')
                if peak > 350:
                    self.failures.append(label + '.rss')
            if longest >= 30:
                self.failures.append(label + '.sustained_main_cpu')
            if idle and process in measured:
                self.incomplete.append(label + '.repeated_process')
            measured.add(process if idle else scene)
        if idle and len(measured) < 3:
            self.incomplete.append('idle.under_three_processes')
        if not idle:
            self.incomplete.extend('stationary.' + scene for scene in STATIONARY if scene not in measured)
        self.result[name] = results

    def actions(self):
        groups = defaultdict(list)
        listing = dict(target=True, first_card=True, correct_focus=True, parent=False, updating=False, busy=False)
        for index, row in self.rows('actions'):
            path, action, cache = row.get('path'), row.get('action'), row.get('cache')
            if path not in PATHS or not token(action) or cache not in ('cold', 'warm'):
                self.incomplete.append(f'actions[{index}].invalid')
                continue
            groups[path, action, cache].append((index, row))
        summaries = []
        for (path, action, cache), rows in sorted(groups.items()):
            timings = {key: [] for key in ('ack', 'focus', 'ready', 'stable')}
            send_gaps, previous, dropped = [], None, 0
            for index, row in rows:
                label = f'actions[{index}]'
                steps, times = row.get('dropped'), row.get('times_ms')
                if count(steps):
                    dropped += steps
                if row.get('ok') is False or (count(steps) and steps):
                    self.failures.append(label + '.failed_or_dropped')
                if not isinstance(times, list) or len(times) != 5 or not number(times[0]):
                    self.incomplete.append(label + '.timing')
                    continue
                sent, ack, focus, ready, stable = times
                if previous is not None:
                    if sent <= previous:
                        self.incomplete.append(label + '.send_order')
                    else:
                        send_gaps.append(sent-previous)
                previous = sent
                if row.get('ok') is False or (count(steps) and steps):
                    continue
                ack_ok = (ack is None and path in ('r1', 'builtin')) or (number(ack) and ack >= sent)
                if (row.get('ok') is not True or not count(steps) or not ack_ok
                        or not all(number(t) for t in times[2:]) or not sent <= focus <= ready <= stable or stable == sent):
                    self.incomplete.append(label + '.timing_or_outcome')
                    continue
                if action == 'category' or 'directory' in row:
                    directory = row.get('directory')
                    if not isinstance(directory, dict) or not all(type(directory.get(k)) is bool for k in listing):
                        self.incomplete.append(label + '.directory')
                        continue
                    if any(directory[k] != v for k, v in listing.items()):
                        self.failures.append(label + '.directory')
                        continue
                for key, value in zip(timings, times[1:]):
                    if value is not None:
                        timings[key].append(value-sent)
            valid = len(timings['stable'])
            summaries.append(dict(path=path, action=action, cache=cache, attempted=len(rows), valid=valid,
                                  dropped=dropped, send_gap_ms=stats(send_gaps),
                                  from_send_ms={key: stats(values) for key, values in timings.items()}))
            if valid < 20:
                self.incomplete.append(f'actions.{path}.{action}.{cache}.under_20')
        for action in sorted({key[1] for key in groups} | {'category'}):
            for path in PATHS:
                for cache in ('cold', 'warm'):
                    if (path, action, cache) not in groups:
                        self.incomplete.append(f'actions.{path}.{action}.{cache}.missing')
        self.result['actions'] = summaries

    def screens(self):
        hashes = {}
        canvas = None
        for index, row in self.rows('screens'):
            label, scene = f'screens[{index}]', row.get('scene')
            if scene not in SCENES:
                self.incomplete.append(label + '.scene')
                continue
            try:
                digest, size = png_identity(local_file(self.folder, row.get('file')))
            except (OSError, ValueError):
                self.incomplete.append(label + '.missing_or_invalid_png')
                continue
            if canvas is None:
                canvas = size
            if canvas != size:
                self.failures.append(label + '.canvas')
            if digest in hashes.values() or scene in hashes or digest != row.get('sha256'):
                self.failures.append(label + '.duplicate_or_hash')
            hashes[scene] = digest
            if not row.get('sample_sha256') or row['sample_sha256'] != self.result['identity'].get('sample_sha256'):
                self.failures.append(label + '.sample')
            for key in ('clipped', 'damaged'):
                if row.get(key) is True:
                    self.failures.append(label + '.' + key)
                elif row.get(key) is not False:
                    self.incomplete.append(label + '.' + key)
            for key in (('focus', 'clock_ms') if scene == 'osd' else ('focus',)):
                actual, expected = row.get(key), row.get('expected_' + key)
                if not count(actual) or not count(expected) or (key == 'focus' and not actual):
                    self.incomplete.append(label + '.' + key)
                elif expected != actual:
                    self.failures.append(label + '.' + key)
        self.incomplete.extend('screens.' + scene for scene in SCENES if scene not in hashes)
        self.result['screens'] = hashes
        self.result['canvas_px'] = canvas

    def glass(self):
        try:
            registered = json.loads(GLASS_MANIFEST.read_bytes())['modal_dialogs']
            if not isinstance(registered, list) or not all(isinstance(v, str) for v in registered):
                raise ValueError('invalid modal manifest')
        except (OSError, ValueError, TypeError, KeyError):
            self.incomplete.append('glass.modal_manifest')
            registered = []
        live, classic = set(), set()
        opened, latest, visits, frames = {}, {}, set(), set()
        evidence, reused, fallback = [], [], []
        for index, row in self.rows('glass'):
            label, scene = f'glass[{index}]', row.get('scene')
            window, xml = row.get('window_id'), dialog_xml(row.get('xmlfile'))
            mode, elapsed = row.get('mode'), row.get('probe_ms')
            process, visit = row.get('process_id', 'session'), row.get('visit_id')
            if not token(scene) or scene not in PYTHON_DIALOGS or not count(window) or not token(process):
                self.incomplete.append(label + '.surface')
                continue
            native = scene == 'progress' and window in NATIVE_PROGRESS
            if not native and not 13000 <= window < 13100:
                self.failures.append(label + '.wrong_window')
                continue
            if not xml or (not native and '/' not in xml):
                self.incomplete.append(label + '.xmlfile')
                continue
            if (native and xml != NATIVE_PROGRESS[window]) or (not native and xml not in PYTHON_DIALOGS[scene]):
                self.failures.append(label + '.wrong_xml')
                continue
            requires_live = not native and scene != 'source'
            if not native and (xml in registered) != requires_live:
                self.incomplete.append(label + '.modal_manifest')
                continue
            key = process, window
            if not native and key in opened:
                previous, old_xml = opened[key]
                reused.append(dict(index=index, previous=previous, window_id=window, same_xml=old_xml == xml))
            opened[key] = index, xml
            if visit is not None:
                if not token(visit) and not count(visit):
                    self.incomplete.append(label + '.visit_id')
                    continue
                if (process, visit) in visits:
                    self.failures.append(label + '.replayed_visit')
                    continue
                visits.add((process, visit))
            if mode not in ('classic', 'probe', 'live'):
                self.incomplete.append(label + '.mode')
                continue
            surface = dict(index=index, scene=scene, window_id=window, xmlfile=xml)
            if not requires_live:
                # The underlying page can remain live. These counts belong to
                # the visible overlay alone, not the process-wide renderer.
                if (mode != 'classic' or any(count(row.get(k)) and row[k] for k in ('draws', 'swaps'))
                        or (number(elapsed) and elapsed > 0) or row.get('slot') is not None
                        or row.get('draw_window_id') not in (None, window)):
                    self.failures.append(label + '.invalid_classic_claim')
                elif not all(count(row.get(k)) for k in ('draws', 'swaps')):
                    self.incomplete.append(label + '.overlay_counts')
                else:
                    classic.add('native_progress' if native else scene)
                    evidence.append(dict(surface, result='classic_confirmed', draws=0, swaps=0))
                continue
            if mode != 'live':
                if mode == 'classic' and number(elapsed) and elapsed >= 4000:
                    fallback.append(dict(surface, probe_ms=elapsed))
                    self.incomplete.append(label + '.probe_timeout')
                elif mode == 'probe' and number(elapsed) and elapsed >= 4000:
                    self.failures.append(label + '.probe_overrun')
                else:
                    self.incomplete.append(label + '.unconfirmed')
                continue
            draw_xml = dialog_xml(row.get('draw_xmlfile'))
            fields = ('draw_window_id', 'slot', 'draws', 'swaps', 'swap_before', 'swap_after')
            if (not all(count(row.get(k)) for k in fields) or not number(elapsed) or '/' not in draw_xml
                    or visit is None or row.get('draw_visit_id') is None):
                self.incomplete.append(label + '.missing_draw_evidence')
                continue
            before, after = row['swap_before'], row['swap_after']
            mask = row.get('glass_slots_last_frame')
            if (row['draw_window_id'] != window or draw_xml != xml or row['draw_visit_id'] != visit
                    or type(row['draw_visit_id']) is not type(visit) or row['slot'] != 3 or elapsed >= 4000
                    or ('glass_slots_last_frame' in row and not (count(mask) and 8 <= mask <= 15))
                    or not 0 < row['swaps'] <= min(row['draws'], after-before)):
                self.failures.append(label + '.invalid_live_claim')
            elif (process, after) in frames or before < latest.get(key, 0):
                self.failures.append(label + '.replayed_frame')
            else:
                frames.add((process, after))
                latest[key] = after
                live.add(scene)
                evidence.append(dict(surface, result='live_verified', visit_id=visit, slot=3, probe_ms=elapsed,
                                     draws=row['draws'], swaps=row['swaps'], swap_before=before, swap_after=after))
        self.incomplete.extend('glass.' + role for role in ('source', 'native_progress', 'add_source', 'progress')
                               if role not in classic | live)
        self.result.update(glass_live=sorted(live), glass_classic=sorted(classic), glass_evidence=evidence,
                           glass_reuse=reused, glass_fallback=fallback)

    def sound(self):
        row = self.record.get('sound')
        if not isinstance(row, dict):
            row = {}
        stock, bobbi = 'resource.uisounds.kodi', 'resource.uisounds.bobbi-modern'
        before, selected = row.get('before'), row.get('selected')
        leaving, accepted = row.get('before_exit'), row.get('accepted')
        if 'profile_id' in row and row['profile_id'] != self.result['identity'].get('profile_id'):
            self.failures.append('sound.profile')
        mode, gain = row.get('mode'), row.get('gain')
        known = (count(mode) and mode in (0, 1, 2) and count(gain) and gain <= 100 and type(row.get('skin_kept')) is bool
                 and type(row.get('consent')) is bool)
        eligible = (known and before == stock and row['consent'] and mode > 0 and gain > 0 and row['skin_kept'])
        if not known:
            self.incomplete.append('sound.preference')
        if eligible and accepted is False:
            self.failures.append('sound.setter_rejected')
        elif eligible and accepted is not True:
            self.incomplete.append('sound.setter')
        selected_ok = eligible and accepted is True and selected == row.get('readback') == bobbi
        if not all(isinstance(row.get(key), str) for key in ('before', 'selected', 'readback')):
            self.incomplete.append('sound.selection')
        else:
            if selected != before and (before != stock or row.get('consent') is False or mode not in (1, 2) or gain == 0
                                       or row.get('skin_kept') is False):
                self.failures.append('sound.override')
            if selected != row['readback'] or (eligible and selected != bobbi):
                self.failures.append('sound.selection_or_readback')
            if not eligible:
                self.incomplete.append('sound.opt_in_unobserved')
        restored = None
        if not isinstance(leaving, str) or not isinstance(row.get('after'), str):
            self.incomplete.append('sound.exit')
        else:
            # A pre-existing theme, unconfirmed write or subsequent manual choice grants no restore right.
            expected = before if selected_ok and leaving == selected else leaving
            restored = expected == row['after']
            if not restored:
                self.failures.append('sound.exit')
        if row.get('loaded') is False and eligible:
            self.failures.append('sound.load')
        elif row.get('loaded') is not True:
            self.incomplete.append('sound.load')
        heard = row.get('heard')
        for key in ('move', 'select', 'back', 'slider'):
            value = heard.get(key) if isinstance(heard, dict) else None
            if value is False and eligible:
                self.failures.append('sound.heard.' + key)
            elif value is not True or not eligible:
                self.external.append('sound.heard.' + key)
        loaded = row.get('loaded') if type(row.get('loaded')) is bool else None
        self.result['sound'] = dict(eligible=eligible, selected_and_read_back=selected_ok,
                                    exit_matches=restored, loaded=loaded)

    def recall(self):
        measured, summaries = set(), []
        for index, row in self.rows('recall'):
            label, kind = f'recall[{index}]', row.get('kind')
            if kind not in ('fixture', 'public'):
                self.incomplete.append(label + '.kind')
                continue
            valid, available, wrong = row.get('valid_unique'), row.get('available'), row.get('wrong')
            if count(wrong) and wrong:
                self.failures.append(label + '.wrong')
            if not count(valid) or not count(wrong) or (available is not None and not count(available)):
                self.incomplete.append(label + '.counts')
                continue
            measured.add(kind)
            if available is not None and valid > available:
                self.failures.append(label + '.impossible_count')
            if kind == 'public' and (row.get('healthy') is not True or (available is not None and available < 50)):
                self.external.append(label + '.public_supply')
            elif kind == 'fixture' and (available is None or available < 80 or row.get('healthy') is False):
                self.incomplete.append(label + '.fixture_supply')
            elif valid < 50:
                self.failures.append(label + '.under_50')
            summaries.append(dict(kind=kind, available=available, valid_unique=valid, wrong=wrong,
                                  coverage=valid/available if available else None))
        if 'fixture' not in measured:
            self.incomplete.append('recall.fixture')
        if 'public' not in measured:
            self.external.append('recall.public')
        self.result['recall'] = summaries


def review(record, folder):
    if not isinstance(record, dict) or not count(record.get('schema')) or record['schema'] != 1:
        raise ValueError('expected schema 1')
    report = Review(record, folder)
    report.identity()
    report.frames()
    report.process('idle')
    report.process('stationary')
    report.actions()
    report.screens()
    report.glass()
    report.sound()
    report.recall()
    report.result['status'] = ('failed' if report.failures else 'incomplete' if report.incomplete or report.external
                               else 'measured')
    return report.result


def unique_object(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError('duplicate JSON key')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('record', type=Path)
    source = parser.parse_args(argv).record
    try:
        raw = source.read_bytes()
        result = review(json.loads(raw, object_pairs_hook=unique_object), source.resolve().parent)
    except (OSError, ValueError, RecursionError):
        print(json.dumps(dict(status='invalid', error='unreadable or invalid schema 1 JSON')))
        return 2
    result['record_sha256'] = hashlib.sha256(raw).hexdigest()
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(result['status'] != 'measured')


if __name__ == '__main__':
    raise SystemExit(main())
