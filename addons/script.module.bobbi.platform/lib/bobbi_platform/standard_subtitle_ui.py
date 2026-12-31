"""Manual subtitle picks for the current stock Kodi file and track selection."""
import re


def request_id(player):
    if callable(getattr(player, 'getPlayingItem', None)):
        value = player.getPlayingItem().getProperty('bobbi.standard.request')
        if value:
            return value
    return player.getVideoInfoTag().getUniqueID('bobbi_request')


class SubtitleVisit:
    """Pin asynchronous lookup and final loading to one owner observation."""

    def __init__(self, player, call, expected=''):
        self.player = player
        self.call = call
        self.path = player.getPlayingFile()
        self.request = request_id(player)
        self.metadata = self._read(True)
        self.key = self.metadata.get('proof')
        if not isinstance(self.key, str) or not re.fullmatch('[a-f0-9]{64}', self.key) or (
                expected and expected != self.key):
            raise ValueError('PLAYBACK_CHANGED')

    def _read(self, metadata=False):
        result = self.call('standard_playback', dict(operation='subtitle_context', metadata=metadata), timeout=.8)
        if not isinstance(result, dict):
            raise ValueError('PLAYBACK_CHANGED')
        return result

    def current(self):
        try:
            return self._read().get('proof') == self.key and self._same_item()
        except (AttributeError, RuntimeError, ValueError, TypeError, OSError):
            return False

    def _same_item(self):
        return (self.player.isPlayingVideo() and request_id(self.player) == self.request
                and self.path == self.player.getPlayingFile())

    def claim(self):
        """Consume this exact observation before a script or Kodi loads the file."""
        if self.request:
            try:
                if not self._same_item():
                    return False
                reply = self.call('standard_playback', dict(operation='subtitle_manual',
                                  request_id=self.request, proof=self.key), timeout=.8)
                if (not isinstance(reply, dict) or reply.get('accepted') is not True
                        or reply.get('proof') != self.key or not self._same_item()):
                    return False
            except (AttributeError, RuntimeError, ValueError, TypeError, OSError):
                return False  # Never replay an uncertain handoff.
        elif not self.current():
            return False
        return True

    def load(self, file):
        if not self.claim():
            return False
        self.player.setSubtitles(str(file))
        return True


def offer(player, dialog, call, current=lambda: True):
    try:
        request = request_id(player)
        if not request:
            return False
        candidate = call('standard_playback', dict(operation='subtitle_candidate', request_id=request))
        if not candidate or not current():
            return False
        visit = SubtitleVisit(player, call)
        if visit.request != request:
            return False
        from .i18n import tr
        def label(code):
            return tr(code, addon_id='script.bobbi.opensubtitles')
        choice = dialog.select(label(32027), [label(32031), label(32029)])
        if choice == 1:
            return False
        if choice == 0:
            # This is the user's own action, not a late automatic retry. Stock
            # Kodi lacks atomic conditional setters; never queue/retry it.
            confirmed = call('standard_playback', dict(operation='subtitle_candidate', request_id=request))
            from bobbi_core.manual_subtitle import matches
            if confirmed == candidate and matches(candidate.get('file'), candidate) and current():
                if visit.load(candidate['file']):
                    dialog.notification(label(32027), label(32028), time=4500, sound=False)
        return True
    except (AttributeError, ValueError, RuntimeError, OSError):
        return False


class SelectedSubtitle:
    """A pre-play choice. Keep its proof out of URLs, history and later episodes."""

    def __init__(self, path, origin, request, account):
        from bobbi_core.manual_subtitle import create
        from .paths import ProfileBinding
        self.binding = ProfileBinding()
        if isinstance(path, str) and path.startswith('special://'):
            import xbmcvfs
            path = xbmcvfs.translatePath(path)
        self.proof = create(path, request, origin=origin, account_scope=account)
        self.binding.require_current()
        if not self.proof:
            raise ValueError('SUBTITLE_SELECTION_INVALID')

    def apply(self, data):
        self.binding.require_current()
        if (self.proof['request_id'] != data.get('request_id')
                or self.proof['account_scope'] != data.get('_account')):
            raise ValueError('SUBTITLE_SELECTION_CHANGED')
        data.update(subtitles_path=[self.proof['path']], _manual_subtitles=True)

    def current(self, data):
        from bobbi_core.manual_subtitle import checked
        return (self.binding.is_current() and data.get('subtitles_path') == [self.proof['path']]
                and checked(self.proof, data.get('request_id'),
                            account_current=lambda scope: data.get('_account') == scope) is not None
                and self.binding.is_current())
