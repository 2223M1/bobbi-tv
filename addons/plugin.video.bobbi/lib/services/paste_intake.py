"""The single native keyboard entry. No source text crosses plugin routing or window properties."""
from contextlib import closing, suppress
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

from bobbi_platform.i18n import action_labels, tr
from bobbi_platform.paths import ProfileBinding


def _t(zh, en):
    return tr(None, zh, en)


def _confirm(dialog, kind, address):
    names = {'emby': 'Emby', 'jellyfin': 'Jellyfin', 'plex': 'Plex', 'stremio': 'Stremio'}
    name = names.get(kind)
    if not name:
        name = _t(*{
            'server': ('媒体服务器', 'Media server'), 'code': ('片库分享码', 'Library code'),
            'library': ('在线源库', 'Online source library'), 'video': ('直链影片', 'Video link'),
            'url': ('订阅或片库', 'Subscription or library'),
            'share115': ('115 分享', '115 share'), 'magnet': ('磁力链接', 'Magnet link'),
        }[kind])
    if kind == 'magnet':
        detail = _t('使用已配对的本机 BT 助手选片播放。', 'Choose a file using the paired local BT helper.')
    elif kind == 'share115':
        detail = _t('使用当前 115 账号浏览分享并选择文件，不转存。', 'Browse and play with your current 115 account. No cloud copy.')
    elif kind == 'code':
        detail = _t('选择 WebDAV 目录后读取共享片库。', 'Choose a WebDAV folder to read the shared library.')
    else:
        # Never display paths, query parameters, codes or the pasted payload.
        parts = urlsplit(address)
        detail = parts.scheme + '://' + parts.netloc
    return dialog.yesno(_t('继续添加或打开？', 'Add or open this source?'), name + '\n' + detail,
                        *action_labels('继续', 'Continue'))


def _share_choice(dialog, address, rpc, binding, account):
    from bobbi_core.sharelib_catalog import share_url
    from bobbi_platform.source_library_ui import operation
    share, parent, fid = share_url(address)
    if not share['password']:
        from bobbi_platform.library_ui import _credential_input
        code = _credential_input(_t('115 提取码 · 无需提取码可留空', '115 access code · Leave blank if not required'),
                                 hidden=True)
        if code is None:
            return None
        share, _, _ = share_url(share['code'], code)
    stack = [(parent or '0', 0)]
    while stack:
        parent, offset = stack[-1]
        query = dict(account=account, share=share, parent=parent, offset=offset)
        binding.require_current()
        page = operation(lambda end, stop: rpc('share_paste', query, timeout=9),
                         heading=_t('115 分享', '115 share'),
                         message_text=_t('正在读取分享目录，可按返回取消。', 'Reading the shared folder. Press Back to cancel.'))
        if page is None:
            return None
        binding.require_current()
        rows = [row for row in page['rows'] if not fid or (row['fid'] == fid and not row['directory'])]
        labels = [(_t('文件夹 · ', 'Folder · ') if row['directory'] else '') +
                  row['title'].replace('[', '［').replace(']', '］') for row in rows]
        more = page.get('next_offset')
        if more is not None:
            labels.append(_t('下一页', 'Next page'))
        if not labels:
            dialog.ok(_t('115 分享', '115 share'), _t('此页没有可播放的文件。', 'No playable files on this page.'))
            stack.pop()
            continue
        selected = dialog.select(_t('选择分享文件', 'Choose a shared file'), labels)
        binding.require_current()
        if not 0 <= selected < len(labels):
            stack.pop()
        elif selected == len(rows):
            stack.append((parent, more))
        elif rows[selected]['directory']:
            folder = rows[selected]['fid']
            if len(stack) >= 128 or any(item[0] == folder for item in stack):
                raise ValueError('SHARE_FOLDER_INVALID')
            stack.append((folder, 0))
        else:
            return dict(query, choice=rows[selected]['key']), rows[selected]
    return None


def _register_share(rpc, choice, row, request_id):
    result = rpc('share_paste', dict(choice, request_id=request_id), timeout=9)
    url = urlsplit(result['url'])
    if (result.get('state') != 'ready' or result.get('request_id') != request_id
            or result.get('guid') != row['key'] or result.get('bytes') != row['size']
            or url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port
            or url.username is not None or url.password is not None or url.query or url.fragment
            or not re.fullmatch(r'/stream/[0-9a-f]{32}/video\.[a-z0-9]+', url.path)):
        raise ValueError('SHARE_SELECTION_CHANGED')
    return row['key'], dict(url=result['url'], title=row['title'].replace('[', '［').replace(']', '］'))


def _play(dialog, kind, address, binding):
    import xbmc
    from bobbi_platform.kodi import standard_handoff
    from bobbi_platform.playback import UnsupportedPlayback
    from bobbi_platform.runtime import bind_call
    from bobbi_platform.torrserver import Cancelled, TorrServerError
    rpc = bind_call(binding.root() / 'runtime.json')
    binding.require_current()
    account = rpc('account_status', {})
    if kind == 'share115':
        if not account.get('authenticated'):
            from bobbi_platform.pan_ui import login
            if not dialog.yesno(_t('登录 115', 'Sign in to 115'),
                                _t('使用 115 官方扫码登录后浏览本次分享？', 'Sign in with the official 115 app to browse this share?'),
                                *action_labels('登录', 'Sign In')):
                return False
            binding.require_current()
            row = next((row for row in rpc('pan_status', {})['providers'] if row['provider'] == '115'), None)
            if not row or not login(row, dialog):
                return False
            binding.require_current()
            account = rpc('account_status', {})
            if not account.get('authenticated'):
                return False
        picked = _share_choice(dialog, address, rpc, binding, account)
        if not picked:
            return False

    from uuid import uuid4
    request_id = uuid4().hex
    monitor = xbmc.Monitor()

    def control(operation, **values):
        binding.require_current()
        return rpc('standard_playback', dict(operation=operation, request_id=request_id, **values))

    def current():
        return binding.is_current() and not monitor.abortRequested()

    def ready():
        return current() and control('current').get('current') is True and current()

    handoff = None
    opened = False
    try:
        control('select', account=account)
        if not ready():
            return False
        if kind == 'magnet':
            from bobbi_core.source_intake import magnet_hash
            from lib.portable import resolve_torrent
            source = SimpleNamespace(url=address, guid='', infoHash=magnet_hash(address), title='BT')
            identity, data = resolve_torrent(source, current, force_picker=True)
        else:
            identity, data = _register_share(rpc, *picked, request_id)
        data.update(request_id=request_id, _account=account)
        if not ready() or not control('register', data=data).get('accepted'):
            return False
        handoff = standard_handoff(identity, -1, ready=ready)
        opened = handoff.submit(identity, data)['opened']
        return opened
    except Cancelled:
        return False
    except UnsupportedPlayback:
        dialog.ok(_t('BT 播放', 'BT playback'),
                  _t('请在「影院设置 → BT 播放」检查现有后台或连接助手，再重试。',
                     'Check your BT backend or connect Helper in Cinema Settings → BT playback.'))
        return False
    except TorrServerError as error:
        from bobbi_platform.onboarding import engine_message
        dialog.ok(_t('BT 播放', 'BT playback'), engine_message(error.code))
        return False
    finally:
        if not opened and binding.is_current() and (handoff is None or handoff.state != 'submission_unknown'):
            with suppress(OSError, RuntimeError, ValueError):
                control('cancel')


def add_source(params):
    """Give an empty Home card the same local picker as Setup, without a second script."""
    if set(params) - {'action'}:
        return False
    from bobbi_platform.source_sections import start_add
    return start_add(_prompt)


def open_keyboard(params):
    """An action-only route for TV, Yatse and Kodi Remote. Never accept URL parameters."""
    if set(params) - {'action'}:
        return False
    return _prompt()


def _prompt(binding=None):
    import xbmc
    import xbmcgui
    dialog = xbmcgui.Dialog()
    try:
        binding = binding or ProfileBinding()
        binding.require_current()
        value = dialog.input(_t('粘贴地址或分享码 · 可用 Yatse 或 Kodi 遥控器',
                                'Paste a link or code · Yatse or Kodi Remote'))
        if not value:
            return False
        binding.require_current()
        from bobbi_core import source_intake, t4
        kind, address = source_intake.address(value)
        if kind in ('url', 'stremio', 'video'):
            address, upgrade = t4.subscription_url(address)
            if upgrade:
                kind, address = source_intake.address(address)
                if not dialog.yesno(_t('改用 HTTPS 连接？', 'Use HTTPS instead?'), urlsplit(address).netloc,
                                    *action_labels('改用 HTTPS', 'Use HTTPS')):
                    return False
                binding.require_current()
        share = kind in ('smb', 'nfs', 'webdav', 'alist')
        if not share and not _confirm(dialog, kind, address):
            return False
        binding.require_current()
        if kind in ('magnet', 'share115'):
            return _play(dialog, kind, address, binding)
        if kind == 'stremio':
            from lib.clients.stremio.addon_selection import install_manifest
            changed = install_manifest(dialog, address, binding)
        elif share:
            from bobbi_platform.library_ui import paste_share
            changed = paste_share(dialog, binding, kind, address)
        else:
            from bobbi_platform import library_ui, source_setup, source_libraries
            with closing(library_ui.registry_for(binding)) as store:
                changed = source_setup.connect(dialog, store, binding, kind, address,
                                               source_libraries.capture(binding))
        if changed and binding.is_current():
            xbmc.executebuiltin('Container.Refresh')
            return True
    except (ValueError, KeyError, OSError, RuntimeError, TypeError, ImportError) as error:
        from bobbi_platform import library_ui
        if getattr(error, 'code', '') == 'INVALID_LOCATION':
            message = _t('请粘贴一行完整地址或分享码。账号和密码请在连接时单独输入。',
                         'Paste a complete link or code on one line. Enter sign-in details separately.')
        else:
            message = library_ui.message(error)
        dialog.ok(_t('未能打开来源', 'Could not open source'), message)
    return False
