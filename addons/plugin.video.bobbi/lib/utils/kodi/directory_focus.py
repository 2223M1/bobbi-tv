"""One-shot focus for search results, seasons and episodes."""


def finish_results(handle, *, empty_state='', cache_to_disc=False):
    """Skip Kodi's parent only on this delivery, never on a later focus change."""
    import xbmc
    import xbmcplugin
    from uuid import uuid4
    setter = getattr(xbmcplugin, 'setProperty', None)
    ticket = None
    if handle >= 0 and callable(setter):
        if empty_state:
            setter(handle, 'Bobbi.Search.State', empty_state)
        if getattr(xbmc, 'getSkinDir', lambda: '')() == 'skin.bobbi.cinema':
            ticket = uuid4().hex
            setter(handle, 'Bobbi.FirstCard', ticket)
    xbmcplugin.endOfDirectory(handle, cacheToDisc=cache_to_disc)
    if not ticket:
        return
    try:
        monitor = xbmc.Monitor()
        for turn in range(3):
            if monitor.abortRequested():
                return
            if xbmc.getInfoLabel('Container.Property(Bobbi.FirstCard)') == ticket:
                if xbmc.getCondVisibility(
                    'Window.IsActive(videos) + !System.HasModalDialog + !Container.IsUpdating + '
                    '[Control.HasFocus(50) | Control.HasFocus(9080)] + '
                    'String.IsEqual(Container.Property(Bobbi.FirstCard),' + ticket + ')'
                ):
                    if empty_state and xbmc.getCondVisibility('Control.IsVisible(9080)'):
                        xbmc.executebuiltin('SetFocus(9080)')
                    elif not empty_state and xbmc.getCondVisibility(
                            'ListItem.IsParentFolder + Integer.IsGreater(Container(50).NumItems,0)'):
                        xbmc.executebuiltin('SetFocus(50,1,absolute)')
                    elif not empty_state and xbmc.getCondVisibility(
                            'Control.HasFocus(9080) + Integer.IsGreater(Container(50).NumItems,0)'):
                        # Refresh can leave focus on the now-hidden retry button.
                        # With parent entries disabled, the first result is at 0.
                        xbmc.executebuiltin('SetFocus(50,0,absolute)')
                return
            if turn < 2:
                xbmc.executebuiltin('noop', True)
    except RuntimeError:
        # The user closed the window after Kodi accepted the result.
        return
