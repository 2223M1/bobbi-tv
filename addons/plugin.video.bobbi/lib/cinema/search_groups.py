"""Choose where to search. Listing groups never sends the title to a provider."""
from contextlib import closing
import json
import sys
from urllib.parse import urlencode

from .companion_search import BASE, _rpc, _text, retry_busy
from .video_addons import Preferences, PreferencesBusy, available, destination, valid_title


def query_text(value):
    return value.strip() if valid_title(value) and len(value.strip()) <= 120 else ''


def local_query(media, title):
    """Kodi reads the smart playlist filter and owns the matching items and navigation."""
    if media not in ('movies', 'tvshows') or not query_text(title):
        raise ValueError('search_query')
    xsp = {'type': media, 'rules': {'and': [
        {'field': 'title', 'operator': 'contains', 'value': [title]}]}}
    return 'videodb://%s/titles/?'%media + urlencode({'xsp': json.dumps(xsp, ensure_ascii=False, separators=(',',':'))})


def route(action, **params):
    return BASE + urlencode(dict(action=action, **params))


def finish_results(handle, *, empty_state=''):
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
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)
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
                    'Control.HasFocus(50) + String.IsEqual(Container.Property(Bobbi.FirstCard),' + ticket + ')'
                ):
                    if empty_state and xbmc.getCondVisibility('Control.IsVisible(9080)'):
                        xbmc.executebuiltin('SetFocus(9080)')
                    elif not empty_state and xbmc.getCondVisibility(
                            'ListItem.IsParentFolder + Integer.IsGreater(Container(50).NumItems,0)'):
                        xbmc.executebuiltin('SetFocus(50,1,absolute)')
                return
            if turn < 2:
                xbmc.executebuiltin('noop', True)
    except RuntimeError:
        # The user closed the window after Kodi accepted the result.
        return


def registered(store, profile, query, group):
    """Build the same scoped routes that the library uses; never return connection details."""
    from bobbi_platform.emby_dynamic import link, _profile_tag
    for row in store.sources():
        if group == 'servers' and row.kind == 'media_server' and row.metadata.get('provider') == 'emby':
            current, revision = store.source_snapshot(row.id)
            if current == row:
                yield row.name, link(action='emby_page', source=row.id, revision=revision,
                                     profile=_profile_tag(profile), parent='search', term=query), True
        elif group == 'sources' and row.kind == 't4':
            current, revision = store.source_snapshot(row.id)
            if current == row:
                searchable = [(i, s) for i, s in enumerate(row.metadata.get('sites', ())) if s.get('searchable')]
                from bobbi_platform.tvbox_search import searchable_indices
                count = len(searchable_indices(row.metadata['sites']))
                if count > 1:
                    from bobbi_platform.i18n import tr
                    yield row.name + tr(None, ' · 搜索全部 %d 个站点', ' · Search all %d sites') % count, link(
                        action='t4_search', source=row.id, rev=revision, site='all', q=query), True
                for index, site in searchable:
                    label = site['name'] if row.name == site['name'] else row.name + ' · ' + site['name']
                    yield label, link(action='t4_search', source=row.id, rev=revision, site=str(index), q=query), True
        elif group == 'sources' and row.kind == 'catalog':
            current, revision = store.source_snapshot(row.id)
            if current == row:
                yield row.name, link(action='catalog_search', source=row.id, rev=revision, q=query), True


def _registered_rows(binding, query, *groups):
    from bobbi_platform.libraries import Registry
    root = binding.root()
    path = root / 'libraries.sqlite3'
    if path.is_file():
        with closing(Registry(path, read_only=True, timeout=.2)) as store:
            for group in groups:
                yield from registered(store, root, query, group)


def choose_destination(query, binding, dialog):
    """One local chooser. Resolve a third-party route only after explicit selection."""
    from bobbi_platform.libraries import LibraryError
    if not query_text(query):
        return None
    prefs = Preferences(binding)
    while binding.is_current():
        rows = [(_text(91931) + ' · ' + _text(label), local_query(media, query), None)
                for media, label in [('movies', 91934), ('tvshows', 91935)]]
        try:
            targets = list(_registered_rows(binding, query, 'servers', 'sources'))
            rows.extend((name, target, None) for name, target, _ in targets)
        except LibraryError:
            rows.append((_text(91938), None, None))
        try:
            for addon in available(_rpc, prefs, search=True):
                rows.append((addon.get('name') or addon['addonid'], None, addon['addonid']))
        except PreferencesBusy:
            rows.append((_text(91991), None, None))
        if not binding.is_current():
            return None
        choice = dialog.select(_text(92002), [row[0] for row in rows])
        if not 0 <= choice < len(rows) or not binding.is_current():
            return None
        _, target, addon = rows[choice]
        if target:
            return target
        if addon:
            try:
                url = destination(_rpc, prefs, addon, query)
            except PreferencesBusy:
                dialog.notification(_text(92002), _text(91991))
                continue
            if url:
                return url
            dialog.notification(_text(92002), _text(91891))
    return None


@retry_busy
def open_plugin(params):
    """Resolve the currently enabled addon only after the user selects its row."""
    import xbmc
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.emby_dynamic import _profile_tag
    binding = ProfileBinding()
    query = query_text(params.get('query'))
    if not query or params.get('profile') != _profile_tag(binding.root()):
        return
    url = destination(_rpc, Preferences(binding), params.get('addon'), query)
    binding.require_current()
    if url:
        xbmc.executebuiltin('Container.Update("' + url + '")')
    else:
        xbmc.executebuiltin('Container.Refresh')


def listing(params):
    import xbmcgui
    import xbmcplugin
    from bobbi_platform.paths import ProfileBinding
    binding = ProfileBinding()
    query = query_text(params.get('query'))
    group = params.get('group','')
    handle = int(sys.argv[1])
    if not query or group not in ('','kodi','servers','sources','plugins'):
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    rows = []
    if not group:
        rows.append((_text(91930), route('am6b_streaming_search', section='multi', query=query, page=1), True))
        rows.extend((_text(label), route('bobbi_search_groups', group=key, query=query), True)
                    for key,label in [('kodi',91931),('servers',91932),('sources',91933)])
        # Registration is local. No installed plugin receives even the title until explicitly chosen.
        try:
            show_plugins = bool(available(_rpc, Preferences(binding), search=True))
        except PreferencesBusy:
            show_plugins = True  # This optional group can be retried; the local rows still work.
        if show_plugins:
            rows.append((_text(91879), route('bobbi_search_groups', group='plugins', query=query), True))
    elif group == 'kodi':
        rows = [(_text(label),local_query(media,query),True) for media,label in [('movies',91934),('tvshows',91935)]]
    elif group == 'plugins':
        try:
            choices = available(_rpc, Preferences(binding), search=True)
        except PreferencesBusy:
            choices = []
            rows.append((_text(91991), route('bobbi_search_groups', group=group, query=query), True))
        if choices:
            from bobbi_platform.emby_dynamic import _profile_tag
            tag = _profile_tag(binding.root())
        for addon in choices:
            url = route('bobbi_search_open_plugin', addon=addon['addonid'], query=query,
                        profile=tag)
            rows.append((addon.get('name') or addon['addonid'], url, False))
    else:
        if group == 'sources':
            from bobbi_platform.emby_dynamic import _profile_tag
            rows.append((_text(91936), route('personal_catalog', mode='search_scopes', text=query,
                         view='works', profile=_profile_tag(binding.root())), True))
        from bobbi_platform.libraries import LibraryError
        try:
            rows.extend(_registered_rows(binding, query, group))
        except LibraryError:
            # Keep storage error distinct from a successful, empty discovery.
            rows.append((_text(91938),route('bobbi_search_groups',group=group,query=query),True))
        if group=='servers' and not rows:
            rows.append((_text(91937),'plugin://plugin.video.bobbi.library/?action=root&kind=media_server',True))
    binding.require_current()
    xbmcplugin.setPluginCategory(handle,query)
    xbmcplugin.setContent(handle,'files')
    batch = []
    for label,target,folder in rows:
        item=xbmcgui.ListItem(label=label)
        item.setProperty('IsPlayable','false')
        item.setArt({'icon':'DefaultFolder.png'})
        batch.append((target,item,folder))
    xbmcplugin.addDirectoryItems(handle,batch,len(batch))
    xbmcplugin.endOfDirectory(handle,cacheToDisc=False)
