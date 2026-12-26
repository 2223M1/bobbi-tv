"""Stock Kodi VFS projection shared by the TV and Files.GetDirectory clients."""
import re
from uuid import uuid4

from bobbi_core.catalog_display import filename_specs, size_label
from .directory import DirectoryDelivery
from .i18n import is_english, tr
from .pan_accounts import NAMES, NAMES_EN
from .paths import ProfileBinding
from .runtime import bind_call


def _read(rpc, entry, cancelled):
    request = dict(entry=entry, operation_id=uuid4().hex)
    try:
        return rpc('pan_directory', request, timeout=27, cancelled=cancelled)
    except OSError as error:
        try:
            rpc('pan_directory', dict(request, cancel=True), timeout=.1)
        except (OSError, ValueError, RuntimeError):
            pass
        if not isinstance(error, InterruptedError):
            raise


def _posters(rpc, binding, page):
    """One optional local index read. No TMDb searches or drive thumbnail requests."""
    observations = {row['id']: row['observation'] for row in page['items'] if not row['directory']}
    if not observations or not (binding.root() / 'media-index.sqlite3').is_file():
        return {}
    from .artwork import image_url
    result = {}
    try:
        cards = rpc('catalog_describe', dict(expected=page['expected'], file_ids=list(observations)), timeout=.12)
        for card in cards['items']:
            path = card.get('poster_path')
            if (card.get('review_state') in ('confirmed', 'auto_matched')
                    and card.get('observation_key') == observations[card['entity_id']]
                    and type(path) is str and re.fullmatch(r'/[A-Za-z0-9_-]{1,128}\.(?:jpg|png|webp)', path)):
                result[card['entity_id']] = image_url(path, 'w342', root=binding.root())
    except (KeyError, TypeError, ValueError, RuntimeError, OSError):
        pass
    return result


def _folder(item, route, name, entry, detail):
    target = route(action='pan_folder', entry=entry)
    row = item(name, target, label2=detail,
               properties={'Bobbi.Library.Kind': 'native_pan', 'Bobbi.Library.Open': target})
    if hasattr(row[1], 'addContextMenuItems'):
        add = route(action='pan_catalog', entry=entry)
        row[1].addContextMenuItems([(tr(None, '将此目录加入片库', 'Add Folder to Library'),
                                     'RunPlugin(' + add + ')')])
    return row


def open_drive(expected):
    """Account management must never redirect a stale selection to a new sign-in."""
    import xbmc
    from .pan_accounts import PanError
    binding = ProfileBinding()
    rpc = bind_call(binding.root() / 'runtime.json')
    root = rpc('pan_directory', {})
    for row in root['items']:
        entry = row['entry']
        if row['provider'] == expected['provider'] and re.fullmatch('[0-9a-f]{32}', entry):
            if rpc('pan_directory', dict(entry=entry))['expected'] == expected:
                binding.require_current()
                target = 'plugin://plugin.video.bobbi.library/?action=pan_folder&entry=' + entry
                xbmc.executebuiltin('ActivateWindow(Videos,' + target + ',return)')
                return True
    raise PanError('PAN_ACCOUNT_CHANGED')


def add_folder(entry):
    """Only a deliberate context action can opt a drive directory into indexing."""
    from .catalog_ui import add_directory
    binding = ProfileBinding()
    rpc = bind_call(binding.root() / 'runtime.json')
    folder = rpc('pan_directory', dict(entry=entry))
    expected = folder['expected']

    def invoke(action, **values):
        binding.require_current()
        result = rpc(action, dict(values, expected=expected))
        binding.require_current()
        return result

    return add_directory(expected, folder['parent'], context=(binding, invoke))


def execute(handle, params, item, route):
    import xbmc
    import xbmcplugin
    from . import cd2_mounts

    binding = ProfileBinding()
    rpc, tokens, rows = None, [], []

    def current():
        if not binding.is_current():
            return False
        try:
            if tokens and rpc('pan_directory', dict(check=tokens), timeout=.2).get('current') is not True:
                return False
        except (ValueError, OSError, RuntimeError):
            return False
        return binding.is_current()

    delivery = DirectoryDelivery(
        lambda batch: xbmcplugin.addDirectoryItems(handle, batch, len(batch)),
        lambda ok: xbmcplugin.endOfDirectory(handle, succeeded=ok, cacheToDisc=False),
        xbmc.Monitor().abortRequested, current,
        probe=lambda: xbmcplugin.addDirectoryItems(handle, [], 0))
    names = NAMES_EN if is_english() else NAMES
    category = tr(None, '我的网盘', 'Personal Cloud Drives')
    if delivery.cancelled():
        return delivery.finish()
    try:
        if params == {'action': 'native_files'}:
            try:
                rpc = bind_call(binding.root() / 'runtime.json')
                drives = rpc('pan_directory', {}, timeout=3, cancelled=delivery.cancelled)['items']
            except InterruptedError:
                return delivery.finish()
            except (OSError, RuntimeError, ValueError):
                drives = []  # Existing CD2 mounts are independent of native sign-in.
            for drive in drives:
                tokens.append(drive['entry'])
                rows.append(_folder(item, route, names[drive['provider']], drive['entry'],
                                    tr(None, '浏览网盘文件', 'Browse Drive')))
            if cd2_mounts.discover():
                rows.append(item(tr(None, '使用已有 CD2 挂载', 'Use Existing CD2 Mount'),
                                 route(action='manage', kind='cd2'), False, playable=False))
            rows.append(item(tr(None, '登录或管理网盘', 'Sign In or Manage Drives'),
                             route(action='manage', kind='drives'), False, playable=False,
                             properties={'Bobbi.Library.Manage': 'true'}))
        elif (params.get('action') == 'pan_folder' and set(params) == {'action', 'entry'}
              and re.fullmatch('[0-9a-f]{32}', params['entry'])):
            rpc = bind_call(binding.root() / 'runtime.json')
            page = _read(rpc, params['entry'], delivery.cancelled)
            if page is None or delivery.cancelled():
                return delivery.finish()
            tokens.append(params['entry'])
            provider = names[page['expected']['provider']]
            category = ' / '.join(filter(None, (provider, page['title'])))
            posters = _posters(rpc, binding, page)
            for row in page['items']:
                if delivery.cancelled():
                    return delivery.finish()
                if row['directory']:
                    rows.append(_folder(item, route, row['name'], row['entry'], provider))
                    continue
                poster = posters.get(row['id'])
                info = dict(title=row['name'], size=row['size'])
                detail = ' · '.join(filter(None, (filename_specs(row['name']), size_label(row['size']))))
                target = 'plugin://plugin.video.bobbi/?action=pan_vfs_play&entry=' + row['entry']
                position = row.get('position')
                if position:
                    stamp = '%d:%02d' % divmod(position, 60)
                    watched = tr(None, '看到 %s', 'Watched to %s') % stamp
                    detail = watched + ' · ' + detail
                card = item(row['name'], target, False, label2=detail, info=info,
                            art={'poster': poster, 'thumb': poster} if poster else None)
                if position:
                    card[1].setProperty('Bobbi.File.ResumeDetail', watched)
                    if hasattr(card[1], 'addContextMenuItems'):
                        resume = tr(None, '从 %s 继续播放', 'Resume from %s') % stamp
                        card[1].addContextMenuItems([(resume, 'PlayMedia(' + target + '&resume=true)')])
                rows.append(card)
            if page['more']:
                rows.append(item(tr(None, '下一页', 'Next Page'), route(action='pan_folder', entry=page['more']),
                                 properties={'Bobbi.NextPage': 'true'}))
            if not rows:
                category += tr(None, ' · 没有视频', ' · No Videos')
        else:
            return delivery.finish()
        xbmcplugin.setPluginCategory(handle, category)
        xbmcplugin.setContent(handle, 'videos' if tokens and 'entry' in params else 'files')
        return delivery.publish(rows)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as error:
        if not delivery.cancelled():
            import xbmcgui
            from .pan_ui import _failure
            notify = getattr(xbmcgui.Dialog(), 'notification', None)
            if notify:
                notify(category, _failure(error))
        return delivery.finish()
