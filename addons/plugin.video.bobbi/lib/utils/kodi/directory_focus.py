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
        visible = xbmc.getCondVisibility
        delivered = False
        for turn in range(13):
            if monitor.abortRequested():
                return
            if xbmc.getInfoLabel('Container.Property(Bobbi.FirstCard)') == ticket:
                delivered = True
                if visible(
                    'Window.IsActive(videos) + !System.HasModalDialog + !Container.IsUpdating + '
                    '[Control.HasFocus(50) | Control.HasFocus(9080)] + '
                    'String.IsEqual(Container.Property(Bobbi.FirstCard),' + ticket + ')'
                ):
                    if empty_state:
                        if visible('Control.IsVisible(9080)'):
                            xbmc.executebuiltin('SetFocus(9080)')
                            return
                    elif visible('Integer.IsGreater(Container(50).NumItems,0)'):
                        if visible('ListItem.IsParentFolder'):
                            xbmc.executebuiltin('SetFocus(50,1,absolute)')
                        elif visible('Control.HasFocus(9080)'):
                            # A refresh can leave focus on the now-hidden button.
                            xbmc.executebuiltin('SetFocus(50,0,absolute)')
                        return
            elif delivered:
                return  # another directory took over
            # Kodi can publish the ticket before removing its busy dialog or
            # laying out the empty-state button. Never wait on a user's dialog.
            if (delivered or turn >= 2) and not visible(
                    'Window.IsActive(videos) + [Window.IsVisible(busydialog) | '
                    'Window.IsVisible(busydialognocancel) | [!System.HasModalDialog + '
                    '[Control.HasFocus(50) | Control.HasFocus(9080) | String.IsEmpty(System.CurrentControlID)]]]'):
                return
            if turn < 2:
                xbmc.executebuiltin('noop', True)
            elif turn < 12 and monitor.waitForAbort(.025):
                return
    except RuntimeError:
        # The user closed the window after Kodi accepted the result.
        return
