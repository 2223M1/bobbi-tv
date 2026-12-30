"""Short-lived, presentation-only copies of the four public Home shelves.

Only the canonical page-one routes may participate. A miss falls back to the
normal provider. No search, selection, playback grant, directory handle or
Kodi object survives a visit. A page can be consumed by another interpreter.
"""
import json
import os
import re
import time

from bobbi_core.rail_properties import RailProperties as Keys

# query, shelf id, content, label, next. Kodi's legacy anime action increments
# the *current* page. Movie/TV actions expect the *next* page instead.
_STREAM = 'action=am6b_streaming_catalog&section='
_ANIME = 'action=search_item&api=tmdb&mode=anime&submode='
_PAGES = {
    _STREAM + 'movie&page=1': ('popular_movies', 'movies', '电影', _STREAM + 'movie&page=2'),
    _STREAM + 'tv&page=1': ('popular_tv', 'tvshows', '电视剧', _STREAM + 'tv&page=2'),
    _ANIME + 'tv&category=Anime_Current_Quarter': (
        'current_anime', 'tvshows', '本季度动漫',
        'action=next_page_anime&mode=anime&submode=tv&category=Anime_Current_Quarter&page=1'),
    _ANIME + 'movies&category=Anime_Movies_New': (
        'anime_movies', 'movies', '动漫电影',
        'action=next_page_anime&mode=anime&submode=movies&category=Anime_Movies_New&page=1'),
}
_PREFIX = 'plugin://plugin.video.bobbi/?'
_LIMIT = 128 * 1024
_SECONDS = 180
_IMAGE = re.compile(r'/[A-Za-z0-9_-]{1,128}\.(?:jpg|jpeg|png|webp)')
_MISS = (ImportError, ValueError, OSError, RuntimeError, TypeError, KeyError,
         AttributeError, OverflowError, RecursionError, IndexError)


def invalidate(window=None):
    """Retire in-flight fills too, including those still building their first card."""
    try:
        if window is None:
            import xbmcgui
            window = xbmcgui.Window(10000)
        if window.getProperty(Keys.PUBLIC_VISIT):
            window.setProperty(Keys.PUBLIC_VISIT, os.urandom(16).hex())
    except _MISS:
        return


def _fits(cards, content):
    if not isinstance(cards, list) or not 1 <= len(cards) <= 20:
        return False
    movie = content == 'movies'
    for card in cards:
        if (type(card['id']) is not int or not 0 < card['id'] <= 999999999
                or card['kind'] != ('movie' if movie else 'tv')
                or card['dbtype'] != ('movie' if movie else 'tvshow')
                or card['season'] is not None or card['episode'] is not None):
            return False
        cover = card['cover']
        if cover and (movie or type(cover['season']) is not int or not 1 <= cover['season'] <= 100):
            return False
        # Never carry a loopback URL, stored token or arbitrary image origin
        # into another invocation. Only raw TMDb names are allowed.
        for value in (card['poster'], card['fanart'], cover and cover['poster']):
            if value and not _IMAGE.fullmatch(value):
                return False
    return True


class Page:
    def __init__(self, page, shelf, monitor, window, visit):
        from bobbi_platform.paths import ProfileBinding
        self.key, self.content, self.label, self.next = page
        self.shelf = shelf
        self.monitor, self.window = monitor, window
        self.binding = ProfileBinding()
        import hashlib
        self.profile = hashlib.sha256(os.fsencode(self.binding.root_name())).hexdigest()
        self.slot = Keys.PUBLIC_PREFIX + self.key
        self.stamp = self._stamp(visit)
        self.cards = []

    def _stamp(self, visit):
        import xbmc
        return (visit, self.profile, self.window.getProperty(Keys.revision_key(self.key)),
                xbmc.getLanguage(xbmc.ISO_639_1))

    def current(self):
        try:
            return (self.binding.is_current() and not self.monitor.abortRequested()
                    and self.window.getProperty('Bobbi.CancelRead') != 'true'
                    and self.stamp == self._stamp(self.window.getProperty(Keys.PUBLIC_VISIT)))
        except _MISS:
            return False

    def add(self, display):
        import xbmcgui
        from lib.catalog_cards import wall_row
        self.cards.append(display)
        return wall_row(display, xbmcgui.ListItem)

    def save(self, count, more):
        try:
            if len(self.cards) != count or not _fits(self.cards, self.content) or not self.current():
                return
            raw = json.dumps([self.stamp, time.monotonic(), more, self.cards],
                             ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            if len(raw) <= _LIMIT and self.current():
                self.window.setProperty(self.slot, raw)
                return True
        except _MISS:
            return  # Optional acceleration never owns directory completion.

    def rows(self):
        import xbmcgui
        raw = self.window.getProperty(self.slot)
        if not raw or len(raw) > _LIMIT:
            return
        stamp, born, more, cards = json.loads(raw)
        if (stamp != list(self.stamp) or not 0 <= time.monotonic() - born <= _SECONDS
                or type(more) is not bool or not _fits(cards, self.content) or not self.current()):
            return
        from bobbi_core.artwork import image_batch
        from lib.catalog_cards import wall_row
        with image_batch(self.binding.root_name(), is_current=self.binding.is_current):
            result = [wall_row(card, xbmcgui.ListItem) for card in cards]
        for _, item, _ in result:
            item.setProperty(Keys.STATE, 'ready')
            item.setProperty(Keys.SCOPE, 'public')
        if more and not self.shelf:
            item = xbmcgui.ListItem(label='下一页', offscreen=True)
            item.setProperty('Bobbi.NextPage', 'true')
            result.append((_PREFIX + self.next, item, True))
        return result


def cached_shelves(window, monitor):
    """Let the existing, cancellable worker prepare only visible public shelves."""
    import xbmc
    visit = window.getProperty(Keys.PUBLIC_VISIT)
    if not visit:
        return
    for spec in _PAGES.values():
        if monitor.abortRequested() or window.getProperty(Keys.PUBLIC_VISIT) != visit:
            break
        if not xbmc.getCondVisibility(f'Skin.HasSetting(BobbiHideRail_{spec[0]})'):
            yield Page(spec, True, monitor, window, visit)


def capture(argv):
    """Unrelated routes may fall through. A superseded visit must finish here."""
    if len(argv) < 3 or argv[0] != _PREFIX[:-1] or not argv[1].isdecimal() or not argv[2].startswith('?'):
        return
    query, rail, params = argv[2][1:].partition('&rail=')
    spec = _PAGES.get(query)
    if not spec or rail and not params.startswith(spec[0] + '&revision='):
        return
    import xbmc
    import xbmcgui
    if xbmc.getSkinDir() != 'skin.bobbi.cinema':
        return
    monitor, window = xbmc.Monitor(), xbmcgui.Window(10000)
    visit = window.getProperty(Keys.PUBLIC_VISIT)
    if not visit:
        return
    page = Page(spec, bool(rail), monitor, window, visit)
    if rail and params != f'{page.key}&revision={page.stamp[2]}':
        raise ValueError('PUBLIC_RAIL_CHANGED')
    return page


def serve(argv):
    """On a genuine miss the normal route keeps this page and its original visit."""
    import xbmcplugin
    from lib.utils.kodi.directory_focus import delivery, finish_results
    try:
        page = capture(argv)
    except _MISS:
        delivery(xbmcplugin, int(argv[1]), lambda: False, lambda: True).finish()
        return True, None
    if not page:
        return False, None
    handle = int(argv[1])
    rows = None
    if page.current():
        try:
            rows = page.rows()
        except _MISS:
            pass
        if not rows and page.current():
            return False, page
    listing = delivery(xbmcplugin, handle, page.current, page.monitor.abortRequested, probe=not page.shelf)
    if rows and not listing.cancelled(boundary=True):
        xbmcplugin.setContent(handle, page.content)
        xbmcplugin.setPluginCategory(handle, page.label)
        xbmcplugin.setProperty(handle, 'Bobbi.PublicPage', 'warm')
        listing.publish(rows, completion=None if page.shelf else lambda: finish_results(handle))
    else:
        listing.finish()
    return True, None
