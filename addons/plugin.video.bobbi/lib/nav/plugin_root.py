"""Read-only, folder-only entry for Kodi and remote Files.GetDirectory clients."""
import os

from bobbi_platform.i18n import addon_po_string, current_locale
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.remote_commands import COMMANDS

_ROOT = 'plugin://plugin.video.bobbi/?action='
_LIBRARY = 'plugin://plugin.video.bobbi.library/'


def _folders(addon, locale):
    # No history reads just to show a link. A selected directory owns its data.
    names = {key: en if locale == 'en_gb' else zh for key, zh, en, _ in COMMANDS}
    yield 90200, 'continue_watching', _ROOT + 'continue_watching_menu'
    yield names['works'], 'movies', _ROOT + 'personal_catalog&wall=1'
    yield names['library'], 'library', _LIBRARY
    yield 90006, 'search', _ROOT + 'search_menu'
    yield 90007, 'tv', _ROOT + 'tv_shows_items'
    yield 90008, 'movies', _ROOT + 'movies_items'
    yield 90009, 'anime', _ROOT + 'anime_menu'
    yield 90010, 'tv', _ROOT + 'tv_menu'

    def enabled(name):
        return addon.getSetting(name + '_enabled') == 'true'

    if enabled('simkl'):
        from lib.api.simkl import is_simkl_authenticated
        if is_simkl_authenticated():
            yield 'Simkl Continue Watching', 'continue_watching', _ROOT + 'simkl_continue_watching'
    if enabled('trakt'):
        from lib.api.trakt.trakt_utils import is_trakt_auth
        if is_trakt_auth():
            yield 'Trakt Continue Watching', 'continue_watching', _ROOT + 'trakt_continue_watching'
    if enabled('nuvio'):
        from lib.api.nuvio import is_nuvio_progress_sync_enabled
        if is_nuvio_progress_sync_enabled():
            yield 91038, 'nuvio', _ROOT + 'nuvio_menu'
    yield 90201, 'library', _ROOT + 'library_menu'
    yield 90012, 'magnet2', _ROOT + 'torrents'
    if enabled('jackgram'):
        yield 90013, 'telegram', _ROOT + 'telegram_menu'
    yield 90014, 'cloud2', _ROOT + 'cloud'
    yield 90015, 'download2', _ROOT + 'downloads_menu'
    yield 90016, 'settings', _ROOT + 'settings_menu'


def publish(handle):
    import xbmc
    import xbmcaddon
    import xbmcgui
    import xbmcplugin

    if handle < 0:
        return False
    succeeded = False
    try:
        binding, monitor = ProfileBinding(), xbmc.Monitor()
        addon = xbmcaddon.Addon('plugin.video.bobbi')
        locale = current_locale()
        resources = os.path.join(addon.getAddonInfo('path'), 'resources')

        def label(value):
            if isinstance(value, str):
                return value
            return addon.getLocalizedString(value) or addon_po_string('plugin.video.bobbi', value, lang=locale)

        rows = []
        for name, icon, uri in _folders(addon, locale):
            text = label(name)
            item = xbmcgui.ListItem(label=text, offscreen=True)
            item.getVideoInfoTag().setTitle(text)
            art = os.path.join(resources, 'img', icon + '.png')
            item.setArt(dict(icon=art, thumb=art, fanart=os.path.join(resources, 'welcome-coast.jpg')))
            rows.append((uri, item, True))
        if monitor.abortRequested() or not binding.is_current():
            return False
        xbmcplugin.setPluginCategory(handle, label(90069))
        xbmcplugin.setContent(handle, 'videos')
        accepted = xbmcplugin.addDirectoryItems(handle, rows, len(rows))
        succeeded = accepted is not False and not monitor.abortRequested() and binding.is_current()
        return succeeded
    finally:
        xbmcplugin.endOfDirectory(handle, succeeded=succeeded, cacheToDisc=False)
