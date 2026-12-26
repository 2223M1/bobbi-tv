"""One-shot focus for foreground video directories."""


def mark_results(handle, *, empty_state=''):
    """Hand off once. Kodi may already be closing this script when the panel becomes visible."""
    import xbmc
    import xbmcplugin
    from os import urandom
    setter = getattr(xbmcplugin, 'setProperty', None)
    if handle >= 0 and callable(setter):
        if empty_state:
            setter(handle, 'Bobbi.Search.State', empty_state)
        if getattr(xbmc, 'getSkinDir', lambda: '')() == 'skin.bobbi.cinema':
            setter(handle, 'Bobbi.FirstCard', urandom(16).hex())


def finish_results(handle, *, empty_state='', cache_to_disc=False):
    import xbmcplugin
    mark_results(handle, empty_state=empty_state)
    return xbmcplugin.endOfDirectory(handle, cacheToDisc=cache_to_disc)


def delivery(xbmcplugin, handle, current, stopped, *, probe=False):
    from bobbi_platform.directory import DirectoryDelivery
    return DirectoryDelivery(
        lambda rows: xbmcplugin.addDirectoryItems(handle, rows),
        lambda ok: xbmcplugin.endOfDirectory(handle, succeeded=ok, cacheToDisc=False),
        stopped, current,
        probe=(lambda: xbmcplugin.addDirectoryItems(handle, [])) if probe and handle >= 0 else None,
    )
