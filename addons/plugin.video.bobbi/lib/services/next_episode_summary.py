"""One read-only OSD projection; no worker, timer, search or playback action."""
from copy import deepcopy
from bobbi_core.next_episode_summary import label
from bobbi_core.ui_properties import OsdProperties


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
