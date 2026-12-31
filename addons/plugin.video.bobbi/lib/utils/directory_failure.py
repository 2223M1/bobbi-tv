"""Finish failed navigation handles, without closing unrelated widget dialogs."""
from bobbi_platform.i18n import addon_po_string
import sys


def fail_directory(message="资料请求失败，可重试"):
    import xbmcgui
    import xbmcplugin

    try:
        handle = int(sys.argv[1])
    except (IndexError, TypeError, ValueError):
        handle = -1
    # Notify only after notifying Kodi that its pending directory is finished.
    # A failed directory retains the parent, so the same card can be retried.
    if handle >= 0:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
    xbmcgui.Dialog().notification(addon_po_string('plugin.video.bobbi', 92307), message, time=4000, sound=False)
    return False
