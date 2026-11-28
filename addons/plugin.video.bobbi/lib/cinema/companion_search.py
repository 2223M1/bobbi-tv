"""Explicit handoff to an installed Kodi video source, with the title only."""
from urllib.parse import urlencode


def juku_search(title):
    import xbmc
    if not isinstance(title, str) or not title.strip() or len(title) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in title):
        return []
    if not getattr(xbmc, 'getCondVisibility', lambda k: False)('System.AddonIsEnabled(plugin.video.juku)'):
        return []
    from lib.utils.kodi.utils import translation
    label = translation(91879) or '在聚库中搜索此片'
    url = 'plugin://plugin.video.juku/?' + urlencode({'action': 'search', 'q': title.strip()})
    return [(label, 'ActivateWindow(Videos,"' + url + '",return)')]
