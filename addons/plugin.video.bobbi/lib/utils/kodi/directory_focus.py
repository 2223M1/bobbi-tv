"""One-shot focus for search results, seasons and episodes."""


def finish_results(handle, *, empty_state='', cache_to_disc=False):
    """Hand off once. Kodi may already be closing this script when the panel becomes visible."""
    import xbmc
    import xbmcplugin
    from uuid import uuid4
    setter = getattr(xbmcplugin, 'setProperty', None)
    if handle >= 0 and callable(setter):
        if empty_state:
            setter(handle, 'Bobbi.Search.State', empty_state)
        if getattr(xbmc, 'getSkinDir', lambda: '')() == 'skin.bobbi.cinema':
            setter(handle, 'Bobbi.FirstCard', uuid4().hex)
    return xbmcplugin.endOfDirectory(handle, cacheToDisc=cache_to_disc)
