"""Read the open video's full headline and the plot Kodi permits on this screen."""

import xbmc
import xbmcgui


if (xbmcgui.getCurrentWindowDialogId() == 12003
        and xbmc.getCondVisibility('Control.HasFocus(986)')):
    plot = xbmc.getInfoLabel('ListItem.Plot').strip()
    if plot == xbmc.getLocalizedString(20370):
        plot = ''
    title = ''
    if xbmc.getInfoLabel('ListItem.Property(Bobbi.Title.Wide)'):
        # Use the same unabridged labels as the dialog, before font clipping.
        names = (xbmc.getInfoLabel(label).strip() for label in
                 ('$VAR[TitlePrimary]', '$VAR[TitleSecondary]', '$VAR[EpisodeTitle]'))
        title = '\n'.join(dict.fromkeys(filter(None, names)))
    body = '\n\n'.join(filter(None, (title, plot)))
    if body:
        xbmcgui.Dialog().textviewer(xbmc.getInfoLabel('Control.GetLabel(986)'), body)
