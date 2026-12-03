"""Entrypoints to Kodi plugins. Bobbi does not proxy their directories, dialogs or playback."""
from functools import wraps
import json
import sys
from urllib.parse import urlencode

from .video_addons import Preferences, PreferencesBusy, available, enabled_rows, destination, inventory, valid_id, valid_title

BASE = 'plugin://plugin.video.bobbi/?'


def _text(key):
    import xbmcaddon
    return xbmcaddon.Addon('plugin.video.bobbi').getLocalizedString(key)


def _rpc(method, params):
    import xbmc
    data = json.loads(xbmc.executeJSONRPC(json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params))))
    return data.get('result') or {}


def _prefs():
    from bobbi_platform.paths import ProfileBinding
    return Preferences(ProfileBinding())


def _cmd(action, **params):
    return 'RunPlugin("' + BASE + urlencode(dict(action=action, **params)) + '")'


def search_menu(title):
    # The directory render is offline/O(1) per card. Discovery occurs only after an explicit click.
    if not valid_title(title):
        return []
    return [(_text(91879), _cmd('bobbi_plugin_search', title=title.strip()))]


def attach_search(item, title):
    add_menu = getattr(item, 'addContextMenuItems', None)
    if callable(add_menu):
        entries = search_menu(title)
        if entries:
            add_menu(entries)


def listing(params):
    import xbmcgui
    import xbmcplugin
    handle = int(sys.argv[1])
    prefs = _prefs()
    only_pins = params.get('pins') == '1'
    xbmcplugin.setPluginCategory(handle, _text(91882 if only_pins else 91880))
    try:
        saved = prefs.all()
    except PreferencesBusy:
        saved = None
    present = enabled_rows(_rpc, saved or {}, pinned=only_pins)
    prefs.binding.require_current()
    for row in present:
        key = row['addonid']
        item = xbmcgui.ListItem(label=row.get('name') or key)
        item.setArt({'icon': row.get('thumbnail') or 'DefaultAddonVideo.png'})
        if saved is not None:
            pin = saved.get(key, (False, ''))[0]
            item.addContextMenuItems([(_text(91884 if pin else 91883), _cmd('bobbi_plugin_pref', addon=key, op='unpin' if pin else 'pin')),
                                      (_text(91885), _cmd('bobbi_plugin_pref', addon=key, op='map'))])
        # Give Kodi the real plugin folder: it owns its history stack, service, scraper and player.
        xbmcplugin.addDirectoryItem(handle, 'plugin://' + key + '/', item, isFolder=True)
    if saved is None:
        item = xbmcgui.ListItem(label=_text(91991))
        item.setProperty('IsPlayable', 'false')
        target = BASE + urlencode(dict(action='bobbi_video_addons', pins=int(only_pins)))
        xbmcplugin.addDirectoryItem(handle, target, item, isFolder=True)
    elif not present:
        item = xbmcgui.ListItem(label=_text(91889 if only_pins else 91890))
        item.setProperty('IsPlayable', 'false')
        xbmcplugin.addDirectoryItem(handle, BASE + 'action=bobbi_plugin_browser', item, isFolder=False)
    prefs.binding.require_current()
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def browser(params):
    import xbmc
    xbmc.executebuiltin('ActivateWindow(AddonBrowser)')


def retry_busy(action):
    @wraps(action)
    def run(params):
        try:
            return action(params)
        except PreferencesBusy:
            import xbmcgui
            xbmcgui.Dialog().notification(_text(91880), _text(91991))
    return run


@retry_busy
def preference(params):
    import xbmc
    import xbmcgui
    key, op = params.get('addon'), params.get('op')
    prefs = _prefs()
    if not valid_id(key) or key not in inventory(_rpc) or op not in ('pin', 'unpin', 'map'):
        return
    if op == 'map':
        dialog = xbmcgui.Dialog()
        previous = prefs.all().get(key, (False, ''))[1]
        # The keyboard returns an empty string on cancellation; clearing is a separate, explicit action.
        if previous:
            choice = dialog.select(_text(91885), [_text(91886), _text(91887)])
            if choice not in (0, 1) or not prefs.binding.is_current():
                return
        else:
            choice = 0
        pattern = '' if choice == 1 else dialog.input(_text(91886), defaultt=previous)
        if choice == 0 and not pattern or not prefs.binding.is_current() or key not in inventory(_rpc):
            return
        try:
            prefs.save(key, search=pattern)
        except ValueError:
            if prefs.binding.is_current():
                dialog.ok(_text(91885), _text(91888))
        return
    has_pins = prefs.save(key, pinned=op == 'pin')
    prefs.binding.require_current()
    xbmc.executebuiltin('Skin.SetBool(BobbiHasPinnedPlugins)' if has_pins else 'Skin.Reset(BobbiHasPinnedPlugins)')
    xbmc.executebuiltin('Container.Refresh')


@retry_busy
def search(params):
    import xbmc
    import xbmcgui
    title = params.get('title')
    if not valid_title(title):
        return
    prefs = _prefs()
    choices = available(_rpc, prefs, search=True)
    dialog = xbmcgui.Dialog()
    if not choices:
        dialog.ok(_text(91879), _text(91891))
        return
    index = dialog.select(_text(91879), [r.get('name') or r['addonid'] for r in choices])
    if not 0 <= index < len(choices) or not prefs.binding.is_current():
        return
    target = destination(_rpc, prefs, choices[index]['addonid'], title)
    if target:
        if xbmc.getCondVisibility('Window.IsActive(videos)'):
            xbmc.executebuiltin('Container.Update("' + target + '")')
        else:
            xbmc.executebuiltin('ActivateWindow(Videos,"' + target + '",return)')
