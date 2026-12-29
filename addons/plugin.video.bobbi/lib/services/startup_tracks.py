"""Make at most one independent audio and subtitle choice per verified playback."""
import re
from threading import Event
from bobbi_platform.standard_session import matches_path
from lib.services.native_streams import snapshot
from bobbi_core.subtitle_language import CHINESE_CODES, chinese_track


_OBSERVATION_ERRORS = (ImportError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError)
_AUDIO_WINDOW = 2.0
_EMBEDDED_GRACE = 1.5
_COMMENTARY = re.compile(r'\bcommentary\b|评论音轨|評論音軌|导演解说|導演解說', re.I)


def preferred_subtitle():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.settings import subtitle_automation_enabled
    from lib.utils.kodi.utils import get_setting
    if not subtitle_automation_enabled():
        return None
    value = str(get_setting('subtitle_language') or 'None')
    return 'zho' if value.casefold() == 'none' else get_language_code(value)


def _choice(kind, rows, language):
    from lib.clients.subtitle.utils import subtitle_language_matches
    options = [row for row in rows if row.get('isforced') is not True and
               (kind != 'audio' or (row.get('isimpaired') is not True and
                                    not _COMMENTARY.search(str(row.get('name') or '')))) and
               (row.get('isoriginal') is True if language == 'original'
                else subtitle_language_matches(row.get('language'), language))]
    return options[0] if len(options) == 1 else None


def _selected_stream(table):
    index = table['current']
    if type(index) is int:
        return next((row for row in table['rows'] if row['index'] == index), None)


def _chinese_rows(rows, data):
    """Recover Kodi's external labels without changing the observed stream table."""
    supplied = set()
    if not rows:
        return rows, supplied
    import xbmc

    marker = (getattr(xbmc, 'getLocalizedString', lambda _: '')(21602) or '(External)').casefold()
    files = (data.get('subtitles_path') or []) if data.get('_auto_subtitles') is True else []
    attached = {path.replace('\\', '/').rsplit('/', 1)[-1].casefold() for path in files if isinstance(path, str)}
    hashes = {name[:32] for name in attached if re.fullmatch(r'[a-f0-9]{32}(?:\.zh)?\.(?:ass|ssa|srt|vtt)', name)}
    tv = data.get('tv_data')
    episode = None
    if isinstance(tv, dict) and all(re.fullmatch('[0-9]{1,5}', str(tv.get(k))) for k in ('season', 'episode')):
        episode = int(tv['season']), int(tv['episode'])
    eligible, labels, sardinian = {}, set(), []
    for row in rows:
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

    # Stock Kodi consumes .sc as ISO 639-1 Sardinian. Require a companion
    # .tc with the same external label or the actual automatic .sc attachment.
    if len(sardinian) == 1:
        index, label = sardinian[0]
        if not label and any(path.endswith(('.sc.ass', '.sc.ssa', '.sc.srt')) for path in attached):
            supplied.add(index)
        if index in supplied or (label + ' tc').strip() in labels:
            eligible[index] = dict(eligible[index], language='sc')
    return list(eligible.values()), supplied


def _audio():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.utils import get_setting
    if get_setting('auto_audio') is True:
        language = str(get_setting('auto_audio_language') or 'None')
        return 'original' if language.casefold() == 'none' else get_language_code(language)


def _local_bt_projection(row, path):
    """Kodi's library can return a path without TorrServer's query on replay."""
    data = row['data']
    if (data.get('resolved_backend') != 'local_torrserver' or data.get('selection_policy') != 'exact'
            or any(data.get(k) for k in ('_owned_source', '_pan_file', '_mounted_path', '_share',
                                          'prepared_resource_id', 'direct_cloud_key', 'direct_cloud_required'))
            or data.get('_account') != row['account'] or data.get('request_id') != row['request_id']):
        return None
    from lib.cinema.frontend_contract import history_torrent_identity, local_stream_path
    identity = history_torrent_identity(data)
    selected = row.get('torrent_selection')
    if not identity or not isinstance(selected, str) or (
            selected != 'bt:' + data['info_hash'] and not re.fullmatch('transport:[0-9a-f]{64}', selected)):
        return None
    base = local_stream_path(data)
    if base is not None and path == base:
        return base, data['url'], identity, selected, row['request_id'], row['generation']
    return None


class PlaybackSubtitleController:
    """Only the owner thread may change tracks. Workers publish inspected files."""
    def __init__(self, now):
        self.started = self.due = now
        self.revision = None
        self.baseline = None
        self.empty_visible = None
        self.resuming = False
        self.waiting_for_worker = False
        self.audio_language = self.subtitle_language = None
        self.stop = Event()
        self.audio_checked = self.searched = self.candidate_seen = False
        self.failures = set()

    def finish(self):
        self.stop.set()

    def observe(self, owner, row):
        if self.audio_checked and self.stop.is_set():
            return
        if self.revision is None:
            from bobbi_platform.kodi import resume_position
            self.resuming = any(resume_position(row['data']))
        now = owner.session.clock()
        age = now - self.started
        if self.resuming or age > _AUDIO_WINDOW or row.get('manual_audio'):
            self.audio_checked = True
        # Continue watching an outstanding candidate, but stop polling once
        # discovery has completed and the startup track window has closed.
        pending = self.waiting_for_worker or (self.searched and (
            owner.subtitle_worker is not None or row.get('subtitle')))
        if age > (32 if pending else 8):
            self.finish()
            return
        # Wake once for a ready file. An index that lags its table should
        # not turn a cached result into an RPC poll on every playback tick.
        ready = age >= _EMBEDDED_GRACE and row.get('subtitle') and not self.stop.is_set()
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
        selected = _selected_stream(audio)
        if selected is None:
            return  # Kodi's current index can trail the decoder's table by one second.
        self.audio_checked = True
        chosen = _choice('audio', audio['rows'], language)
        default = selected.get('isdefault') is True and selected.get('isimpaired') is not True
        if (default and chosen and chosen['index'] != audio['current']
                and read('audio')['proof'] == audio['proof'] and _audio() == language and current()):
            rpc('Player.SetAudioStream', dict(playerid=audio['player'], stream=chosen['index']))

    def _startup_selection(self, table, supplied):
        """A switch after the first real index wins, including a phone selecting a default."""
        visible, index, rows = table['visible'], table['current'], table['rows']
        # Off wins even if the first tracks arrive in that same observation.
        if self.baseline is None and self.empty_visible not in (None, visible) and (not rows or not visible):
            self.finish()
            return False
        if not rows and self.baseline is None:
            self.empty_visible = visible
            return True
        selected = _selected_stream(table)
        if self.baseline is not None:
            was_visible, previous = self.baseline
            if visible != was_visible or (selected and index != previous):
                self.finish()
                return False
        if not selected:
            # The selected index can lag a populated table or briefly disappear.
            return False
        self.baseline = visible, index
        if not visible and not self.resuming and index in supplied:
            return True  # Kodi selected this request's automatic attachment but left it hidden.
        # Kodi may automatically show a non-default forced stream. Without a
        # declared default only the first ordinary row is a plausible fallback.
        if (selected.get('isforced') is not True and selected.get('isdefault') is not True
                and (selected is not rows[0] or any(r.get('isdefault') is True for r in rows))):
            self.finish()
            return False
        return True

    def _check(self, owner, row, age):
        from bobbi_platform.kodi import rpc
        from bobbi_platform.standard_subtitle_ui import request_id

        data = row['data']
        projection = None

        def current():
            if (owner.session.current is not row or row['data'] is not data or owner.closed
                    or owner.bound != row['request_id'] or owner.bound_epoch != row['generation']
                    or owner.host.stopping.is_set() or not owner.host.check_profile()
                    or not owner.player.isPlayingVideo()):
                return False
            if projection is None:
                same = (matches_path(data, owner.player.getPlayingFile())
                        and request_id(owner.player) == row['request_id'])
            else:
                # The bare RPC label never grants control. Require both live
                # full paths and the actual item's request, without tag fallback.
                item = owner.player.getPlayingItem()
                same = (_local_bt_projection(row, projection[0]) == projection
                        and item.getProperty('bobbi.standard.request') == row['request_id']
                        and item.getPath() == owner.player.getPlayingFile() == projection[1])
            return (same and owner.session.current is row and owner.session.current_request(row['request_id'])
                    and owner.stream_revision == self.revision and owner.host.check_profile())

        def path_matches(path):
            nonlocal projection
            if matches_path(data, path):
                return True
            value = _local_bt_projection(row, path)
            if value is None or (projection is not None and projection != value):
                return False
            projection = value
            return current()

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
        if not self.audio_checked:
            try:
                self._choose_audio(read, rpc, lambda: not row.get('manual_audio') and current()
                                   and owner.session.clock() - self.started <= _AUDIO_WINDOW)
            except _OBSERVATION_ERRORS as error:
                self.audio_checked = True  # No replay after an uncertain setter.
                owner.host.report('AUDIO_STARTUP_' + type(error).__name__)
        if (self.stop.is_set() or owner.stream_revision != self.revision
                or owner.session.current is not row or not owner.host.check_profile()):
            return

        def permitted(language):
            if (not language or self.subtitle_language not in (None, language) or self.stop.is_set()
                    or (self.resuming and language.casefold() not in CHINESE_CODES)
                    or row.get('manual_subtitle') or data.get('_manual_subtitles')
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
        rows, supplied = _chinese_rows(before['rows'], data) if chinese else (before['rows'], ())
        if not self._startup_selection(before, supplied):
            return
        # A restored hidden dialogue track is remembered Off. An absent
        # subtitle, foreign default or forced-only stream can still need help.
        current_index = before['current'] if before['visible'] or self.resuming else None
        choice = (chinese_track(rows, current=current_index, upgrade_traditional=before['visible'])
                  if chinese else _choice('subtitle', rows, language))
        candidate = row.get('subtitle')
        if choice:
            if current_index == choice['index']:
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
                self.searched = owner.start_discovery(row, self.stop)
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
            if (row.get('subtitle') is not candidate or not owner._candidate_current(candidate)
                    or not matches(candidate['file'], candidate)):
                self.finish()
                owner.host.report('SUBTITLE_CANDIDATE_CHANGED')
                return
        # Read again after file verification. Yatse can switch tracks without
        # going through the OSD or waiting for the next AVChange callback.
        after = read('subtitle')
        if not self._startup_selection(after, supplied) or after['proof'] != before['proof']:
            return
        if not choice and (row.get('subtitle') is not candidate or not owner._candidate_current(candidate)):
            self.finish()
            return
        if not permitted(preferred_subtitle()) or not current():
            return
        # Never replay an uncertain setter. A user action after this point wins.
        self.finish()
        if choice:
            rpc('Player.SetSubtitle', dict(playerid=before['player'], subtitle=choice['index'], enable=True))
            owner.host.report('SUBTITLE_EMBEDDED_ENABLED')
        else:
            owner.player.setSubtitles(candidate['file'])
            owner.host.report('SUBTITLE_EXTERNAL_ATTACHED')
            import xbmcgui
            xbmcgui.Dialog().notification('Bobbi TV', '已加载中文字幕', time=1800, sound=False)
