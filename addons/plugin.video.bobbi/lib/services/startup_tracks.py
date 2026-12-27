"""Observe Kodi's startup tracks and apply at most one subtitle decision per video."""
from threading import Event
from bobbi_platform.standard_session import matches_path
from lib.services.native_streams import snapshot
from bobbi_core.subtitle_language import CHINESE_CODES, chinese_track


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
               (row.get('isoriginal') is True if language == 'original'
                else subtitle_language_matches(row.get('language'), language))]
    return options[0] if len(options) == 1 else None



def _audio():
    from lib.clients.subtitle.utils import get_language_code
    from lib.utils.kodi.utils import get_setting
    if get_setting('auto_audio'):
        language = str(get_setting('auto_audio_language') or 'None')
        return 'original' if language.casefold() == 'none' else get_language_code(language)


class PlaybackSubtitleController:
    """Only the owner thread may change tracks. Workers publish inspected files."""
    def __init__(self, now):
        self.started = self.due = now
        self.revision = None
        self.baseline = None
        self.stop = Event()
        self.audio_checked = self.searched = False
        self.failures = set()

    def finish(self):
        self.stop.set()

    def observe(self, owner, row):
        now = owner.session.clock()
        if self.stop.is_set():
            return
        # Continue watching an outstanding candidate, but stop polling once
        # discovery has completed and the startup track window has closed.
        pending = self.searched and (owner.subtitle_worker is not None or row.get('subtitle'))
        if now - self.started > (32 if pending else 8):
            self.finish()
            return
        if self.revision == owner.stream_revision and now < self.due and not row.get('subtitle'):
            return
        self.due = now + (.35 if now - self.started < 4 else .8)
        self.revision = owner.stream_revision
        try:
            self._check(owner, row, now - self.started)
        except (ImportError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            reason = type(error).__name__
            if reason not in self.failures:
                self.failures.add(reason)
                owner.host.report('SUBTITLE_STARTUP_' + reason)

    def _check(self, owner, row, age):
        from bobbi_platform.kodi import rpc
        from bobbi_platform.standard_subtitle_ui import request_id

        data = row['data']
        def current():
            return (owner.session.current is row and not owner.closed and owner.host.check_profile()
                    and owner.stream_revision == self.revision and owner.session.current_request(row['request_id'])
                    and owner.player.isPlayingVideo() and matches_path(data, owner.player.getPlayingFile())
                    and request_id(owner.player) == row['request_id'])

        if not self.audio_checked:
            self.audio_checked = True
            language = _audio()
            if language:
                audio = snapshot(rpc, 'audio', 'standard')
                chosen = _choice('audio', audio['rows'], language)
                default = any(r['index'] == audio['current'] and r.get('isdefault') for r in audio['rows'])
                if (default and chosen and chosen['index'] != audio['current']
                        and snapshot(rpc, 'audio', 'standard')['proof'] == audio['proof'] and current()):
                    rpc('Player.SetAudioStream', dict(playerid=audio['player'], stream=chosen['index']))
        language = preferred_subtitle()
        if not language or data.get('_manual_subtitles') or data.get('subtitles_path'):
            self.finish()
            return
        before = snapshot(rpc, 'subtitle', 'standard')
        state = before['visible'], before['current']
        # An empty table can precede libass initialization. The first populated
        # table establishes the baseline, even when the default is hidden.
        if self.baseline is not None and state != self.baseline:
            self.finish()
            return
        if before['rows']:
            self.baseline = state
        choice = _choice('subtitle', before['rows'], language)
        candidate = row.get('subtitle')
        if choice:
            if state == (True, choice['index']):
                self.finish()
                return
        elif language.casefold() not in CHINESE_CODES:
            return
        elif not candidate:
            if not self.searched and age >= 1.5:
                self.searched = owner.start_discovery(row, self.stop)
            return
        if snapshot(rpc, 'subtitle', 'standard')['proof'] != before['proof'] or not current():
            return
        # Never replay an uncertain setter. A user action after this point wins.
        self.finish()
        if choice:
            rpc('Player.SetSubtitle', dict(playerid=before['player'], subtitle=choice['index'], enable=True))
            owner.host.report('SUBTITLE_EMBEDDED_ENABLED')
        else:
            from bobbi_core.manual_subtitle import matches
            if not (owner._candidate_current(candidate) and matches(candidate['file'], candidate) and current()):
                owner.host.report('SUBTITLE_CANDIDATE_CHANGED')
                return
            owner.player.setSubtitles(candidate['file'])
            owner.host.report('SUBTITLE_EXTERNAL_ATTACHED')
            import xbmcgui
            xbmcgui.Dialog().notification('Bobbi TV', '已加载中文字幕', time=1800, sound=False)
