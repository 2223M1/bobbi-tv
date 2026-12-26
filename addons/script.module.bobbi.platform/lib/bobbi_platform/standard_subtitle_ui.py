"""User-confirmed manual subtitles for the current stock Kodi file and track selection."""
import re


def request_id(player):
    if callable(getattr(player, 'getPlayingItem', None)):
        value = player.getPlayingItem().getProperty('bobbi.standard.request')
        if value:
            return value
    return player.getVideoInfoTag().getUniqueID('bobbi_request')


class SubtitleVisit:
    """Pin asynchronous lookup and final confirmation to one owner observation."""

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
            return (self._read().get('proof') == self.key and self.player.isPlayingVideo()
                    and request_id(self.player) == self.request and self.path == self.player.getPlayingFile())
        except (AttributeError, RuntimeError, ValueError, TypeError, OSError):
            return False

    def load(self, file):
        if not self.current():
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
        choice = dialog.select('中文字幕', ['加载已找到的字幕', '搜索其他字幕'])
        if choice == 1:
            return False
        if choice == 0:
            # This is the user's own action, not a late automatic retry. Stock
            # Kodi lacks atomic conditional setters; never queue/retry it.
            confirmed = call('standard_playback', dict(operation='subtitle_candidate', request_id=request))
            if (confirmed == candidate and current() and player.isPlayingVideo() and request_id(player) == request
                    and player.getPlayingFile() == candidate['url'].partition('|')[0]):
                player.setSubtitles(candidate['file'])
        return True
    except (AttributeError, ValueError, RuntimeError, OSError):
        return False
