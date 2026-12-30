"""One read-only OSD projection; no worker, timer, search or playback action."""
from copy import deepcopy
import re

from bobbi_core.next_episode_summary import label
from bobbi_core.ui_properties import OsdProperties


def _chapter_label(key):
    import xbmc
    try:
        return xbmc.getInfoLabel(key)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return ''


def _number(value):
    return int(value) if isinstance(value, str) and re.fullmatch('[0-9]{1,3}', value) else 0


class LastChapter:
    """Delay an eligible notice only. A chapter never authorizes a seek or handoff."""

    def __init__(self, owner):
        self.owner = owner
        self.key = None

    def __call__(self, row):
        clock = row['clock']
        key = row['generation'], clock.revision, clock.duration
        if key != self.key:
            from bobbi_platform.osd_media import chapter_marks, timeline
            count = _chapter_label('Player.ChapterCount')
            marks = chapter_marks(_chapter_label('Player.Chapters'), count, clock.duration)
            # Credits can precede a separate scene. Respect the later boundary
            # from Kodi or the selected edit, without guessing from a title.
            rows, _, _ = timeline(row['data'].get('_osd'), clock.duration)
            self.start_ms = max((at for at, kind, _ in rows if kind in ('chapter', 'credits')),
                                default=0)
            if marks:
                self.start_ms = max(self.start_ms, marks[-1])
            # The demuxer's chapter index can lead the displayed frame. Use
            # that live index only if Kodi supplied no usable range table.
            self.count = 0 if marks else _number(count)
            self.key = key
        if clock.position * 1000 < self.start_ms:
            return False
        if self.count > 1 and 0 < _number(_chapter_label('Player.Chapter')) < self.count:
            return False
        return (self.owner.session.current is row
                and clock.revision == (self.owner.stream_revision, self.owner.last_seek[0]))


class Display:
    def __init__(self, adapter):
        self.adapter, self.previous, self.revision = adapter, None, 0

    def publish(self, value):
        try:
            self._publish(value)
        except Exception:
            # A partial property write/clear is dirty even when the next value
            # returns to the previously committed summary. Force full repair.
            self.previous = False
            return

    def _publish(self, value):
        if value is None and self.previous is None:
            return
        import xbmcgui
        window = xbmcgui.Window(10000)
        if value == self.previous and (value is None or window.getProperty(OsdProperties.NEXT_ADAPTER) == self.adapter):
            return
        if value is None:
            if window.getProperty(OsdProperties.NEXT_ADAPTER) == self.adapter:
                for prop in (
                    OsdProperties.NEXT_CARD,
                    OsdProperties.NEXT_CHOICE,
                    OsdProperties.NEXT_LABEL,
                    OsdProperties.NEXT_STATE,
                    OsdProperties.NEXT_REVISION,
                    OsdProperties.NEXT_ADAPTER,
                ):
                    window.clearProperty(prop)
            self.previous = None
            return
        from bobbi_platform.i18n import is_english
        caption = label(value, english=is_english())
        # Window properties intentionally contain no owner IDs, account refs,
        # URLs or action tokens. The complete envelope remains process-local.
        window.setProperty(OsdProperties.NEXT_ADAPTER, self.adapter)
        window.clearProperty(OsdProperties.NEXT_CARD)
        if not value.get('choice'):
            window.clearProperty(OsdProperties.NEXT_CHOICE)
        window.setProperty(OsdProperties.NEXT_STATE, value['state'])
        window.setProperty(OsdProperties.NEXT_LABEL, caption)
        window.setProperty(OsdProperties.NEXT_REVISION, str(self.revision + 1))
        if value.get('choice'):
            window.setProperty(OsdProperties.NEXT_CHOICE, value['choice'])
        if value.get('card'):
            window.setProperty(OsdProperties.NEXT_CARD, value['card'])
        self.previous = deepcopy(value)
        self.revision += 1

    def clear(self):
        self.previous = False
        self.publish(None)
