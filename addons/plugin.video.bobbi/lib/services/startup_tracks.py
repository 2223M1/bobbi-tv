"""Make at most one independent audio and subtitle choice per verified playback."""
import re
from threading import Event
from bobbi_platform.standard_session import matches_path
from lib.services.native_streams import snapshot
from bobbi_core.subtitle_language import CHINESE_CODES, chinese_track


_OBSERVATION_ERRORS = (ImportError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError)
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
    if kind == 'subtitle' and language.casefold() in CHINESE_CODES:
        return chinese_track(rows)
    options = [row for row in rows if row.get('isforced') is not True and
               (kind != 'audio' or (row.get('isimpaired') is not True and
                                    not _COMMENTARY.search(str(row.get('name') or '')))) and
               (row.get('isoriginal') is True if language == 'original'
                else subtitle_language_matches(row.get('language'), language))]
    return options[0] if len(options) == 1 else None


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
            if any(resume_position(row['data'])):
                # A resume can restore a manual track or Off. Do not reset either.
                self.audio_checked = True
                self.finish()
                return
        now = owner.session.clock()
        age = now - self.started
        if age > 2 or row.get('manual_audio'):
            self.audio_checked = True
        # Continue watching an outstanding candidate, but stop polling once
        # discovery has completed and the startup track window has closed.
        pending = self.searched and (owner.subtitle_worker is not None or row.get('subtitle'))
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
        if not audio['rows']:
            return  # A first empty table can precede decoder initialization.
        self.audio_checked = True
        chosen = _choice('audio', audio['rows'], language)
        default = type(audio['current']) is int and any(
            r['index'] == audio['current'] and r.get('isdefault') is True and r.get('isimpaired') is not True
            for r in audio['rows'])
        if (default and chosen and chosen['index'] != audio['current']
                and read('audio')['proof'] == audio['proof'] and _audio() == language and current()):
            rpc('Player.SetAudioStream', dict(playerid=audio['player'], stream=chosen['index']))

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
                self._choose_audio(read, rpc, lambda: not row.get('manual_audio') and current())
            except _OBSERVATION_ERRORS as error:
                self.audio_checked = True  # No replay after an uncertain setter.
                owner.host.report('AUDIO_STARTUP_' + type(error).__name__)
        if (self.stop.is_set() or owner.stream_revision != self.revision
                or owner.session.current is not row or not owner.host.check_profile()):
            return

        def permitted(language):
            if (not language or self.subtitle_language not in (None, language) or self.stop.is_set()
                    or row.get('manual_subtitle') or data.get('_manual_subtitles') or data.get('subtitles_path')):
                self.finish()
                return False
            return True

        language = preferred_subtitle()
        if not permitted(language):
            return
        self.subtitle_language = language
        before = read('subtitle')
        state = before['visible'], before['current']
        # Kodi caches the current index separately from the stream list. A
        # populated list with no matching index is still initializing.
        index = before['current']
        indexed = type(index) is int and any(r['index'] == index for r in before['rows'])
        if self.baseline is not None:
            visible, previous = self.baseline
            if before['visible'] != visible or (indexed and index != previous):
                self.finish()
                return
        if indexed:
            self.baseline = state
        elif before['rows'] or self.baseline is not None:
            return  # A truly empty table can still use external discovery.
        default_indices = {r['index'] for r in before['rows'] if r.get('isdefault') is True}
        if before['visible'] and default_indices and before['current'] not in default_indices:
            self.finish()  # Kodi already has a visible non-default choice.
            return
        choice = _choice('subtitle', before['rows'], language)
        candidate = row.get('subtitle')
        if choice:
            if state == (True, choice['index']):
                self.finish()
                return
        elif language.casefold() not in CHINESE_CODES:
            return
        elif not candidate:
            # An empty first table is common with slow demuxers. Overlap the
            # lookup with startup but keep the full embedded-track window.
            if (not self.searched and (not before['rows'] or age >= _EMBEDDED_GRACE)
                    and permitted(preferred_subtitle()) and current()):
                self.searched = owner.start_discovery(row, self.stop)
            return
        elif age < _EMBEDDED_GRACE:
            return
        if read('subtitle')['proof'] != before['proof']:
            return
        if not permitted(preferred_subtitle()) or not current():
            return
        if not choice:
            from bobbi_core.manual_subtitle import matches
            if (row.get('subtitle') is not candidate or not owner._candidate_current(candidate)
                    or not matches(candidate['file'], candidate)):
                self.finish()
                owner.host.report('SUBTITLE_CANDIDATE_CHANGED')
                return
            if not current() or not permitted(preferred_subtitle()):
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
