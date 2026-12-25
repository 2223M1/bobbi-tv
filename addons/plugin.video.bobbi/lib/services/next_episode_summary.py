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
                    OsdProperties.NEXT_LABEL,
                    OsdProperties.NEXT_STATE,
                    OsdProperties.NEXT_REVISION,
                    OsdProperties.NEXT_ADAPTER,
                ):
                    window.clearProperty(prop)
            self.previous = None
            return
        caption = label(value)
        # Window properties intentionally contain no owner IDs, account refs,
        # URLs or action tokens. The complete envelope remains process-local.
        window.setProperty(OsdProperties.NEXT_ADAPTER, self.adapter)
        window.setProperty(OsdProperties.NEXT_STATE, value['state'])
        window.setProperty(OsdProperties.NEXT_LABEL, caption)
        window.setProperty(OsdProperties.NEXT_REVISION, str(self.revision + 1))
        self.previous = deepcopy(value)
        self.revision += 1

    def clear(self):
        self.previous = False
        self.publish(None)
