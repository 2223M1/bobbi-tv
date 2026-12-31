"""Make at most one independent audio and subtitle choice per verified playback."""
import re
from threading import Event
from bobbi_platform.standard_session import matches_path
from lib.services.native_streams import (
    TRACK_FIELDS, LocalProjection, ass_script_hint, external_marker, mounted_ass_scripts, selected_stream,
    snapshot, startup_default, track_command,
)
from bobbi_core.subtitle_language import CHINESE_CODES, chinese_track, dialogue_track


_OBSERVATION_ERRORS = (ImportError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError)
_AUDIO_WINDOW = 2.0
_EMBEDDED_GRACE = 1.5
_DEFAULT_VISIBILITY_WINDOW = 3.0
_COMMENTARY = re.compile(r'\bcommentary\b|评论|評論|导演解说|導演解說', re.I)
_CAPTION_FILE = re.compile(r'[a-f0-9]{32}(?:\.zh)?\.(?:ass|ssa|srt|vtt)', re.I)


def preferred_subtitle():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.settings import subtitle_automation_enabled
    from lib.utils.kodi.utils import get_setting
    if not subtitle_automation_enabled():
        return None
    value = str(get_setting('subtitle_language') or 'None')
    return 'zho' if value.casefold() == 'none' else get_language_code(value)


def _choice(kind, rows, language):
    """Break ties in stream order. A named language is an explicit preference."""
    from lib.clients.subtitle.utils import subtitle_language_matches
    options = [row for row in rows if row.get('isforced') is not True
               and not _COMMENTARY.search(str(row.get('name') or ''))]
    if language != 'original':
        options = [row for row in options if subtitle_language_matches(row.get('language'), language)]
    if kind == 'subtitle':
        return next((row for row in options if dialogue_track(row)), None)

    def priority(row):
        codec = re.sub('[^a-z0-9]', '', str(row.get('codec') or '').casefold())
        lossless = codec.startswith(('pcm', 'flac', 'truehd', 'mlp', 'alac', 'dtshdma', 'dtsma'))
        channels = row.get('channels')
        return (row.get('isoriginal') is True, lossless, channels if type(channels) is int else 0)

    return max((row for row in options if row.get('isimpaired') is not True), key=priority, default=None)


def _chinese_rows(rows, data, marker, scripts):
    """Recover Kodi's external labels without changing the observed stream table."""
    supplied = set()
    if not rows:
        return rows, supplied
    marker = marker.casefold()
    files = (data.get('subtitles_path') or []) if data.get('_auto_subtitles') is True else []
    attached = {path.replace('\\', '/').rsplit('/', 1)[-1].casefold() for path in files if isinstance(path, str)}
    hashes = {name[:32] for name in attached if _CAPTION_FILE.fullmatch(name)}
    tv = data.get('tv_data')
    episode = None
    if isinstance(tv, dict) and all(re.fullmatch('[0-9]{1,5}', str(tv.get(k))) for k in ('season', 'episode')):
        episode = int(tv['season']), int(tv['episode'])
    eligible, labels, sardinian = {}, set(), []
    for row in rows:
        if row['index'] in scripts:
            eligible[row['index']] = dict(row, language=scripts[row['index']])
            continue
        name = str(row.get('name') or '').strip().casefold()
        label = name[:-len(marker)].strip() if name.endswith(marker) else None
        if label is None and name.endswith(('.ass', '.ssa', '.srt', '.vtt')):
            label = name.rsplit('.', 1)[0].replace('.', ' ')
        if episode and label is not None:
            from bobbi_core.filename_semantics import parse_filename
            pairs = parse_filename(name).episode_pairs()
            if pairs and episode not in pairs:
                continue  # A stale external track cannot satisfy this episode.
        if label is not None:
            language = str(row.get('language') or '').casefold()
            if language == 'srd':
                sardinian.append((row['index'], label[:-3] if label.endswith(' sc') else label))
            elif language in ('', 'und', 'unknown') or language in CHINESE_CODES:
                if hashes and re.fullmatch('[a-f0-9]{32}', label):
                    if label not in hashes:
                        continue  # Kodi can retain the previous item's cache name.
                    supplied.add(row['index'])
                    row = dict(row, language='zho')
                elif label in ('gb', 'big5', 'sc', 'tc', 'chs', 'cht') and any(
                        name.rsplit('.', 1)[0].endswith('.' + label) for name in attached):
                    supplied.add(row['index'])
                labels.add(label)
        eligible[row['index']] = row

    # Prepared files need the resident receipt above. Other sources may
    # identify a pair by a shared release label or a supplied attachment.
    if len(sardinian) == 1:
        index, label = sardinian[0]
        if not label and any(path.endswith(('.sc.ass', '.sc.ssa', '.sc.srt')) for path in attached):
            supplied.add(index)
        if index in supplied or (not data.get('prepared_resource_id') and (label + ' tc').strip() in labels):
            eligible[index] = dict(eligible[index], language='sc')
    return list(eligible.values()), supplied


def _reordered_caption(row, table, supplied):
    """A worker appends its caption last. Kodi puts the same ListItem attachment first on replay."""
    rows = table['rows']
    if (not supplied or not table['visible'] or supplied != {rows[0]['index']}
            or table['current'] != len(rows) - 1 or any(r['index'] != i for i, r in enumerate(rows))
            or not any(r.get('isdefault') is True for r in rows[1:-1])):
        return False
    paths = row.data.get('subtitles_path') or []
    if len(paths) != 1 or not isinstance(paths[0], str):
        return False
    filename = paths[0].replace('\\', '/').rsplit('/', 1)[-1].casefold()
    language = str(rows[-1].get('language') or '').casefold().replace('_', '-')
    if (not _CAPTION_FILE.fullmatch(filename)
            or not str(rows[0].get('name') or '').strip().casefold().startswith(filename[:32])
            or language in ('', 'und', 'unknown') or language in CHINESE_CODES or rows[-1].get('isimpaired') is True
            or not chinese_track(rows[:1]) or chinese_track(rows[1:])):
        return False
    from bobbi_core.prepared_transport import verified_playback
    return verified_playback(row)


def _mounted_attachment(row, table, supplied, scripts):
    """Prefer the verified UTF-8 copy over Kodi's auto-scanned script tags."""
    if not scripts or len(supplied) != 1 or (table['visible'] and table['current'] not in scripts):
        return None
    paths = row.data.get('subtitles_path') or []
    if len(paths) != 1 or not isinstance(paths[0], str) or not paths[0].endswith('.zh.ass'):
        return None
    candidate = next(r for r in table['rows'] if r['index'] in supplied)
    if (candidate.get('isforced') is not True
            and str(candidate.get('language') or '').casefold() in ('chi', 'zho', 'zh')):
        return candidate


def _audio():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.utils import get_setting
    if get_setting('auto_audio') is True:
        language = str(get_setting('auto_audio_language') or 'None')
        return 'original' if language.casefold() == 'none' else get_language_code(language)


class PlaybackSubtitleController:
    """Only the owner thread may change tracks. Workers publish inspected files."""
    def __init__(self, now):
        self.created = self.started = self.due = now
        self.settled = False
        self.revision = None
        self.baseline = None
        self.opening_default = None
        self.empty_visible = None
        self.restoring = {}
        self.resuming = False
        self.waiting_for_worker = False
        self.audio_language = self.subtitle_language = None
        self.stop = Event()
        self.audio_checked = self.searched = self.candidate_seen = False
        self.failures = set()

    def finish(self):
        self.stop.set()

    def observe(self, owner, row):
        if row.tracks.pending:
            from lib.services.playback_history import confirm_choices
            confirm_choices(owner, row)
        if self.audio_checked and self.stop.is_set() and 'audio' not in self.restoring:
            return
        now = owner.session.clock()
        if not self.settled:
            clock = row.clock
            # Wait for Kodi to finish opening the demuxer (valid duration) and
            # leave position zero on a verified resume seek before starting the
            # track window or sending a one-shot subtitle command.
            opening = (clock is not None and (
                clock._progress_at is None
                or (clock.resume_target is not None and clock.resume_target > 0 and clock.position == 0)))
            if opening:
                if now - self.created > 32:
                    self.audio_checked = True
                    self.finish()
                return
            self.settled = True
            self.started = self.due = now
        if self.revision is None:
            from bobbi_platform.kodi import resume_position
            choices = row.tracks.personal
            if choices and row.facts_av is not None:
                return  # Do not race a remembered choice with the general defaults.
            if choices or row.tracks.precise:
                self.restoring = dict.fromkeys(('audio', 'subtitle'))
            self.resuming = any(resume_position(row.data))
        age = now - self.started
        if self.resuming or age > _AUDIO_WINDOW or row.tracks.manual_audio:
            self.audio_checked = True
        if age > _AUDIO_WINDOW and self.revision is not None:
            self.restoring.pop('audio', None)
        # Continue watching an outstanding candidate, but stop polling once
        # discovery has completed and the startup track window has closed.
        # A slow worker can finish after the short startup window with no match.
        # Let its owner make the final embedded fallback decision once.
        pending = self.waiting_for_worker or (self.searched and not self.stop.is_set())
        if age > (32 if pending else 8):
            self.finish()
            return
        # Wake once for a ready file. An index that lags its table should
        # not turn a cached result into an RPC poll on every playback tick.
        ready = age >= _EMBEDDED_GRACE and row.tracks.candidate and not self.stop.is_set()
        if self.revision == owner.stream_revision and now < self.due and (self.candidate_seen or not ready):
            return
        self.candidate_seen = bool(ready)
        self.due = now + (.35 if age < 4 else .8)
        if age < _EMBEDDED_GRACE:
            self.due = min(self.due, self.started + _EMBEDDED_GRACE)
        self.revision = owner.stream_revision
        try:
            self._check(owner, row, age)
        except _OBSERVATION_ERRORS as error:
            reason = type(error).__name__
            if reason not in self.failures:
                self.failures.add(reason)
                owner.host.report('SUBTITLE_STARTUP_' + reason)

    def _choose_audio(self, read, rpc, current):
        language = _audio()
        if not language or self.audio_language not in (None, language):
            self.audio_checked = True
            return
        self.audio_language = language
        audio = read('audio')
        selected = selected_stream(audio)
        if selected is None:
            return  # Kodi's current index can trail the decoder's table by one second.
        self.audio_checked = True
        chosen = _choice('audio', audio['rows'], language)
        default = selected.get('isdefault') is True or (
            selected is audio['rows'][0] and all(r.get('isdefault') in (None, False) for r in audio['rows']))
        if (default and chosen and chosen['index'] != audio['current']
                and read('audio')['proof'] == audio['proof'] and _audio() == language and current()):
            rpc(*track_command('audio', audio['player'], chosen['index']))

    def _startup_selection(self, row, table, supplied, *, opening=False, normalize=False):
        """A switch after the first real index wins, including a phone selecting a default."""
        visible, index, rows = table['visible'], table['current'], table['rows']
        # Off wins even if the first tracks arrive in that same observation.
        if self.baseline is None and self.empty_visible not in (None, visible) and (not rows or not visible):
            self.finish()
            return False
        if not rows and self.baseline is None:
            self.empty_visible = visible
            return True
        selected = selected_stream(table)
        # Kodi may first show its foreign default on fullscreen entry, after
        # discovery has already started. Only a default observed hidden at
        # zero qualifies. Off and actual stream changes always win.
        initial = None
        if (opening and not self.resuming and selected and selected is rows[0]
                and row.clock.position <= _EMBEDDED_GRACE and not row.clock.paused
                and selected.get('isforced') is not True
                and str(selected.get('language') or '').casefold().replace('_', '-')
                not in CHINESE_CODES | {'', 'und', 'unknown'}):
            initial = tuple(selected.get(k) for k in TRACK_FIELDS)
        if self.baseline is not None:
            was_visible, previous = self.baseline
            enabled_at_open = visible and not was_visible and initial is not None and initial == self.opening_default
            if (visible != was_visible and not enabled_at_open) or (selected and index != previous):
                self.finish()
                return False
        elif not visible and initial is not None and row.clock.position == 0:
            self.opening_default = initial
        if not selected:
            # The selected index can lag a populated table or briefly disappear.
            return False
        self.baseline = visible, index
        if normalize:
            # Kodi selected the verified first external SC track even though
            # a later embedded track declares itself the default.
            return True
        if not visible and not self.resuming and index in supplied:
            return True  # Kodi selected this request's automatic attachment but left it hidden.
        if not startup_default(selected, rows):
            if _reordered_caption(row, table, supplied):
                return True
            self.finish()
            return False
        return True

    def _check(self, owner, row, age):
        from bobbi_platform.kodi import rpc
        from bobbi_platform.standard_subtitle_ui import request_id

        data = row.data
        projection = None

        def current():
            if (owner.session.current is not row or row.data is not data or owner.closed
                    or owner.bound != row.request_id or owner.bound_epoch != row.generation
                    or owner.host.stopping.is_set() or not owner.host.check_profile()
                    or not owner.player.isPlayingVideo()):
                return False
            if projection is None:
                same = (matches_path(data, owner.player.getPlayingFile())
                        and request_id(owner.player) == row.request_id)
            else:
                same = projection.current(owner, row)
            return (same and owner.session.current is row and owner.session.current_request(row.request_id)
                    and owner.stream_revision == self.revision and owner.host.check_profile())

        def path_matches(path):
            nonlocal projection
            if projection is not None:
                return path == projection.label
            if matches_path(data, path):
                return True
            projection = LocalProjection.capture(row, path)
            return projection is not None and current()

        def read(kind):
            result = snapshot(rpc, kind, 'standard', path_matches=path_matches)
            if projection is not None and not current():
                raise ValueError('VIDEO_FILE_CHANGED')
            return result

        profile_current = getattr(owner.host, 'check_profile', None)
        if owner.session.current is not row or not callable(profile_current) or not profile_current():
            self.audio_checked = True
            self.finish()
            return
        if self.restoring:
            from lib.services.playback_history import restore_choices
            restored, self.restoring = restore_choices(owner, row, read, rpc, current, self.restoring)
            if 'audio' in restored:
                self.audio_checked = True
            if 'subtitle' in restored:
                self.finish()
        if not self.audio_checked and 'audio' not in self.restoring:
            try:
                self._choose_audio(read, rpc, lambda: not row.tracks.manual_audio and current()
                                   and owner.session.clock() - self.started <= _AUDIO_WINDOW)
            except _OBSERVATION_ERRORS as error:
                self.audio_checked = True  # No replay after an uncertain setter.
                owner.host.report('AUDIO_STARTUP_' + type(error).__name__)
        if ('subtitle' in self.restoring or self.stop.is_set() or owner.stream_revision != self.revision
                or owner.session.current is not row or not owner.host.check_profile()):
            return

        def permitted(language):
            if (not language or self.subtitle_language not in (None, language) or self.stop.is_set()
                    or (self.resuming and language.casefold() not in CHINESE_CODES)
                    or row.tracks.manual_subtitle or data.get('_manual_subtitles')
                    or (data.get('subtitles_path') and data.get('_auto_subtitles') is not True)):
                self.finish()
                return False
            return True

        language = preferred_subtitle()
        if not permitted(language):
            return
        self.subtitle_language = language
        before = read('subtitle')
        chinese = language.casefold() in CHINESE_CODES
        rows, supplied, scripts = before['rows'], (), {}
        if chinese and rows:
            marker = external_marker()
            scripts = mounted_ass_scripts(row, rows, marker)
            rows, supplied = _chinese_rows(rows, data, marker, scripts)
        normalize = bool(scripts and before['visible']
                         and before['current'] == next(r['index'] for r in before['rows'] if r['index'] not in supplied)
                         and scripts.get(before['current']) == 'sc'
                         and (supplied or any(r.get('isdefault') is True for r in before['rows'][1:])))
        if not self._startup_selection(row, before, supplied, opening=chinese and age < _DEFAULT_VISIBILITY_WINDOW,
                                       normalize=normalize):
            return
        # A restored hidden dialogue track is remembered Off. An absent
        # subtitle, foreign default or forced-only stream can still need help.
        current_index = before['current'] if before['visible'] or self.resuming else None
        choice = (chinese_track(rows, current=current_index, upgrade_traditional=before['visible'])
                  if chinese else _choice('subtitle', rows, language))
        if scripts and not (self.resuming and not before['visible']):
            if (not supplied and age < _EMBEDDED_GRACE and data.get('_auto_subtitles')
                    and data.get('subtitles_path')):
                return  # Kodi can report directory tracks before the ListItem attachment.
            tagged = _mounted_attachment(row, before, supplied, scripts)
            choice = tagged if normalize else tagged or choice
        candidate = row.tracks.candidate
        discovery_done = self.searched and owner.subtitle_worker is None and age >= _DEFAULT_VISIBILITY_WINDOW
        if not choice and not candidate and (not chinese or discovery_done):
            if not self.resuming and not normalize:
                choice = next((r for r in rows if dialogue_track(r)), None)
            if not choice and discovery_done:
                self.finish()
                return
        if choice:
            # An unverified pair cannot justify switching in either direction.
            if current_index == choice['index'] or (
                    chinese and data.get('prepared_resource_id') and not scripts
                    and ass_script_hint(selected_stream(before) or {}, marker) == 'sc'
                    and ass_script_hint(choice, marker) == 'tc'):
                self.finish()
                return
        elif not chinese:
            return
        elif not candidate:
            # An empty first table is common with slow demuxers. Overlap the
            # lookup with startup but keep the full embedded-track window.
            if self.waiting_for_worker and owner.subtitle_worker is not None:
                return
            if (not self.searched and (not before['rows'] or age >= _EMBEDDED_GRACE)
                    and permitted(preferred_subtitle()) and current()):
                self.searched = owner.start_discovery(row, self.stop, **({'mounted_only': True} if normalize else {}))
                # A cancelled predecessor can still occupy the one worker.
                # Keep this episode's original deadline while waiting for it.
                self.waiting_for_worker = not self.searched and owner.subtitle_worker is not None
            return
        elif age < _EMBEDDED_GRACE:
            return
        if not choice:
            from bobbi_core.manual_subtitle import matches
            if not permitted(preferred_subtitle()) or not current():
                return
            if (row.tracks.candidate is not candidate or not owner._candidate_current(candidate)
                    or not matches(candidate['file'], candidate)):
                self.finish()
                owner.host.report('SUBTITLE_CANDIDATE_CHANGED')
                return
        # Read again after file verification. Yatse can switch tracks without
        # going through the OSD or waiting for the next AVChange callback.
        after = read('subtitle')
        if not self._startup_selection(row, after, supplied, normalize=normalize) or after['proof'] != before['proof']:
            return
        if scripts and scripts != mounted_ass_scripts(row, after['rows'], marker):
            self.finish()
            return
        if not choice and (row.tracks.candidate is not candidate or not owner._candidate_current(candidate)):
            self.finish()
            return
        if not permitted(preferred_subtitle()) or not current():
            return
        # Never replay an uncertain setter. A user action after this point wins.
        self.finish()
        if choice:
            rpc(*track_command('subtitle', before['player'], choice['index']))
            owner.host.report('SUBTITLE_EMBEDDED_ENABLED')
        else:
            owner.player.setSubtitles(candidate['file'])
            owner.host.report('SUBTITLE_EXTERNAL_ATTACHED')
            import xbmcgui
            from bobbi_platform.i18n import addon_po_string
            xbmcgui.Dialog().notification(addon_po_string('plugin.video.bobbi', 92307),
                                          addon_po_string('plugin.video.bobbi', 92250), time=1800, sound=False)
