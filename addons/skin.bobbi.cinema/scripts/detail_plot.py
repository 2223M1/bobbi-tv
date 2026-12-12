"""Read the active native video info plot without routing or fetching metadata."""

import xbmc
import xbmcaddon
import xbmcgui


if (xbmcgui.getCurrentWindowDialogId() == 12003
        and xbmc.getCondVisibility('Control.HasFocus(986)')):
    plot = xbmc.getInfoLabel('ListItem.Plot')
    skin = xbmcaddon.Addon('skin.bobbi.cinema')
    if plot.strip():
        xbmcgui.Dialog().textviewer(skin.getLocalizedString(32409), plot)
