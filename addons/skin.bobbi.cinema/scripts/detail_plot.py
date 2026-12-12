"""Read the active native video info plot without routing or fetching metadata."""

import xbmc
import xbmcgui


if (xbmcgui.getCurrentWindowDialogId() == 12003
        and xbmc.getCondVisibility('Control.HasFocus(986)')):
    plot = xbmc.getInfoLabel('ListItem.Plot')
    if plot.strip():
        # Skin strings live in Kodi's GUI label table, not the add-on dictionary.
        xbmcgui.Dialog().textviewer(xbmc.getInfoLabel('Control.GetLabel(986)'), plot)
