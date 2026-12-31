"""Optional account details. Only implemented actions are offered as actions."""
from pathlib import Path
import json
import re
import tempfile
from threading import Event, Thread
import time
from uuid import uuid4

from .pan_accounts import NAMES, ALL_NAMES, NAMES_EN, SERVER_PROVIDERS, PanError, scope
from .runtime import call
from .pan_providers import descriptor
from . import cd2_mounts
from .i18n import is_english, tr, toast


def provider_display_name(provider):
    if is_english():
        return NAMES_EN.get(provider, ALL_NAMES.get(provider, str(provider)))
    return ALL_NAMES.get(provider, str(provider))


def _navigation_path(provider):
    import xbmcvfs
    from .environment import private_path
    return private_path(xbmcvfs.translatePath, 'pan-navigation-' + provider + '.json').with_name(
        'pan-navigation-' + provider + '.json')


def _navigation_frame(row):
    """Navigation hints are never a saved selected-file/play capability."""
    if type(row) is not dict or set(row) != {'parent', 'title', 'position', 'focus'}:
        raise ValueError('PAN_NAVIGATION_INVALID')
    for key, maximum in (('parent', 4096), ('title', 1024)):
        if (type(row[key]) is not str or not 0 < len(row[key]) <= maximum
                or '://' in row[key] or re.search(r'[\x00-\x1f\x7f]', row[key])):
            raise ValueError('PAN_NAVIGATION_INVALID')
    position = row['position']
    if (type(position) is not dict or not {'page', 'cursor'} <= set(position) <= {'page', 'cursor', 'continuation'}
            or type(position['page']) is not int or not 1 <= position['page'] <= 10000
            or type(position['cursor']) is not str or len(position['cursor']) > 2048
            or '://' in position['cursor'] or re.search(r'[\x00-\x1f\x7f]', position['cursor'])
            or 'continuation' in position and (type(position['continuation']) is not str
                or not re.fullmatch(r'[0-9a-f]{32}\.[0-9]{1,5}', position['continuation']))
            or type(row['focus']) is not int or not 0 <= row['focus'] <= 24):
        raise ValueError('PAN_NAVIGATION_INVALID')
    return dict(parent=row['parent'], title=row['title'], page=1, positions={1: dict(position)},
                refresh=False, focus=row['focus'])


def _load_navigation(expected):
    try:
        path = _navigation_path(expected['provider'])
        if (path.is_symlink() or not path.is_file() or path.stat().st_size > 65536
                or any(p.is_symlink() for p in path.parents)):
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if (type(data) is not dict or set(data) != {'version', 'expected', 'frames'}
                or type(data['version']) is not int or data['version'] != 1
                or data['expected'] != expected or type(data['frames']) is not list or not 1 <= len(data['frames']) <= 8):
            return None
        return [_navigation_frame(frame) for frame in data['frames']]
    except (ValueError, OSError, KeyError, TypeError, ImportError):
        return None


def _save_navigation(expected, stack):
    try:
        from .account_manager import _write
        frames = [dict(parent=f['parent'], title=f['title'], position=f['positions'][f['page']],
                       focus=f['focus']) for f in stack[-8:]]
        for frame in frames:
            _navigation_frame(frame)
        value = dict(version=1, expected=expected, frames=frames)
        if len(json.dumps(value, separators=(',', ':')).encode('utf-8')) <= 65536:
            _write(_navigation_path(expected['provider']), value)
    except (ValueError, OSError, KeyError, TypeError, ImportError):
        pass  # Optional navigation hints must not prevent cloud browsing.


def _failure(error):
    code = str(error) if isinstance(error, PanError) else ''
    if code == 'PAN_115_OFFLINE_WRONG_USER':
        return tr(None, '账号不符，请用原账号扫码。',
                  'Scan with the original account.')
    if code == 'PAN_115_OFFLINE_UNAUTHORIZED':
        return tr(None, '请稍后再查看 115 离线任务。',
                  'Check 115 offline tasks later.')
    if is_english():
        return {
            'PAN_EMBY_DIRECT_AUTH_REQUIRED': 'Cannot play directly. Choose another version.',
            'PAN_SERVER_UNAUTHORIZED': 'Check your username and password.',
            'PAN_SERVER_FORBIDDEN': 'This account cannot play the video.',
            'PAN_SERVER_NOT_FOUND': 'Check the server address and path.',
            'PAN_SERVER_RESUME_UNAVAILABLE': 'Cannot resume. Play from the beginning.',
            'PAN_MULTIPART_RESUME_UNAVAILABLE': 'Cannot resume. Select the part again.',
            'PAN_MEDIA_UNSUPPORTED': 'Choose a different version to play.',
            'PAN_ACCOUNT_CHANGED': 'Account changed. Reopen the drive.',
            'PAN_CREDENTIALS_CHANGED': 'Account changed. Reopen the drive.',
            'PAN_LOGIN_REQUIRED': 'Sign-in expired. Scan again.',
            'PAN_QR_EXPIRED': 'QR code expired. Scan again.',
            'PAN_ATTEMPT_EXPIRED': 'QR code expired. Scan again.',
            'PAN_QR_FINISHED': 'Scan again to sign in.',
            'PAN_LOGIN_FAILED': 'Sign-in failed. Try again later.',
            'PAN_QR_EXCHANGE_FAILED': 'Sign-in failed. Scan again.',
            'PAN_CREDENTIALS_INVALID': 'Incomplete sign-in details. Sign in again.',
            'PAN_ACCOUNT_ID_INVALID': 'Incomplete sign-in details. Sign in again.',
            'PAN_API_REJECTED': 'Request declined. Try again later.',
            'PAN_HTTP_REJECTED': 'Drive unavailable. Try again later.',
            'PAN_REPLY_INVALID': 'Invalid drive response. Try again later.',
            'PAN_CHALLENGE_REQUIRED': 'Verify in the drive app, then scan again.',
            'PAN_CRYPTO_UNAVAILABLE': 'Missing sign-in component. Reinstall Bobbi TV.',
            'PAN_ROUTE_REJECTED': 'Sign-in unavailable in this region.',
            'PAN_REDIRECT_REJECTED': 'Drive address unavailable. Try again later.',
            'PAN_DOWNLOAD_ORIGIN_REJECTED': 'Invalid playback link. Choose the video again.',
            'PAN_LOGIN_BUSY': 'Close the other QR code window.',
            'PAN_FILE_CHANGED': 'File changed. Refresh the folder.',
            'PAN_PLAY_EXPIRED': 'Choose the file again.',
            'PAN_SELECTION_CANCELLED': 'Choose the file again.',
            'PAN_PAGE_EXPIRED': 'Refresh the drive folder.',
            'PAN_INCOMPLETE_PAGE': 'Refresh the drive folder.',
            'PAN_ITEM_TOO_LARGE': 'File information too long. Choose another file.',
            'PAN_RATE_LIMITED': 'Too many requests. Try again later.',
            'PAN_BUDGET_EXHAUSTED': 'Request timed out. Try again.',
        }.get(code, 'Drive unavailable. Try again later.')
    if code == 'PAN_EMBY_DIRECT_AUTH_REQUIRED':
        return '无法直连，请更换播放版本。'
    if code in ('PAN_SERVER_UNAUTHORIZED', 'PAN_SERVER_FORBIDDEN', 'PAN_SERVER_NOT_FOUND'):
        return {'PAN_SERVER_UNAUTHORIZED': '登录失败，请检查账号和密码。',
                'PAN_SERVER_FORBIDDEN': '此账号无权播放该影片。',
                'PAN_SERVER_NOT_FOUND': '请检查服务器地址和路径。'}[code]
    if code == 'PAN_SERVER_RESUME_UNAVAILABLE':
        return '无法续播，请从头播放。'
    if code == 'PAN_MULTIPART_RESUME_UNAVAILABLE':
        return '无法续播，请重新选择分卷。'
    if code == 'PAN_MEDIA_UNSUPPORTED':
        return '此版本无法播放，请更换版本。'
    if code in ('PAN_ACCOUNT_CHANGED', 'PAN_CREDENTIALS_CHANGED'):
        return '账号已切换，请重新打开网盘。'
    if code == 'PAN_LOGIN_REQUIRED':
        return '登录已过期，请重新扫码。'
    if code in ('PAN_QR_EXPIRED', 'PAN_ATTEMPT_EXPIRED'):
        return '二维码已过期，请重新扫码。'
    if code == 'PAN_QR_FINISHED':
        return '请重新扫码登录。'
    if code == 'PAN_LOGIN_FAILED':
        return '登录失败，请稍后重试。'
    if code == 'PAN_QR_EXCHANGE_FAILED':
        return '登录失败，请重新扫码。'
    if code in ('PAN_CREDENTIALS_INVALID', 'PAN_ACCOUNT_ID_INVALID'):
        return '登录信息不全，请重新登录。'
    if code == 'PAN_API_REJECTED':
        return '网盘拒绝请求，请稍后重试。'
    if code == 'PAN_HTTP_REJECTED':
        return '网盘连接失败，请稍后重试。'
    if code == 'PAN_REPLY_INVALID':
        return '网盘数据有误，请稍后重试。'
    if code == 'PAN_CHALLENGE_REQUIRED':
        return '请在网盘应用完成验证后重新扫码。'
    if code == 'PAN_CRYPTO_UNAVAILABLE':
        return '缺少登录组件，请重新安装波比 TV。'
    if code == 'PAN_ROUTE_REJECTED':
        return '此账号所在地区暂不支持登录。'
    if code == 'PAN_REDIRECT_REJECTED':
        return '网盘地址不可用，请稍后重试。'
    if code == 'PAN_DOWNLOAD_ORIGIN_REJECTED':
        return '播放地址无效，请重新选片。'
    if code == 'PAN_LOGIN_BUSY':
        return '请先关闭已有的扫码窗口。'
    if code == 'PAN_FILE_CHANGED':
        return '文件已更改，请刷新目录。'
    if code in ('PAN_PLAY_EXPIRED', 'PAN_SELECTION_CANCELLED'):
        return '请重新选择文件。'
    if code == 'PAN_PAGE_EXPIRED':
        return '请刷新网盘目录。'
    if code == 'PAN_INCOMPLETE_PAGE':
        return '请刷新网盘目录。'
    if code == 'PAN_ITEM_TOO_LARGE':
        return '文件信息过长，请选择其他文件。'
    if code == 'PAN_RATE_LIMITED':
        return '请求频繁，请稍后重试。'
    if code == 'PAN_BUDGET_EXHAUSTED':
        return '读取超时，请重试。'
    return '网盘连接失败，请稍后重试。'


def _status(servers=False):
    # Interactive loopback read; cold AM6B+ replies can take just over one second.
    value = call('pan_status', {}, timeout=3)
    if type(value) is not dict or type(value.get('providers')) is not list:
        raise PanError('PAN_STATUS_INVALID')
    rows = value['providers']
    keys = {r.get('provider') for r in rows if type(r) is dict}
    if len(keys) != len(rows) or keys not in (set(NAMES), set(ALL_NAMES)):
        raise PanError('PAN_STATUS_INVALID')
    for row in rows:
        scope(row['account'], row['provider'])
        if type(row.get('capabilities')) is not list:
            raise PanError('PAN_STATUS_INVALID')
    return [row for row in rows if (row['provider'] in dict(SERVER_PROVIDERS)) == servers]


class _NativeLogin:
    """Thin Host IPC adapter; account authority and credentials stay in Host."""
    def __init__(self, body, expected, *, send=None):
        self.body, self.expected, self.phase = body, expected, 'prepare'
        self.send = send

    def _call(self, action, body, timeout=28):
        try:
            return (self.send or call)(action, body, timeout=timeout)
        except PanError as error:
            phase = getattr(error, 'login_phase', None)
            if phase in ('confirm', 'exchange', 'identity'):
                self.phase = phase
            raise

    def begin(self):
        value = self._call('pan_login_begin', dict(self.body, expected=self.expected), timeout=20)
        self.phase = 'confirm'
        return value

    def poll(self):
        value = self._call('pan_login_poll', self.body)
        if value.get('phase') in ('confirm', 'exchange', 'identity'):
            self.phase = value['phase']
        if value.get('state') in ('failed', 'account_changed', 'cancelled'):
            raise PanError({'failed': 'PAN_LOGIN_FAILED', 'account_changed': 'PAN_ACCOUNT_CHANGED',
                            'cancelled': 'PAN_QR_FINISHED'}[value['state']])
        return value

    def commit(self):
        return (self.send or call)('pan_login_commit', self.body)


def _cancel_async(action, body, *, send=None):
    """A cancelled attempt cannot commit. Its own ID can finish closing off screen."""
    done, job = Event(), {}
    started = time.monotonic()
    def cancel():
        try:
            job['result'] = (send or call)(action, body, timeout=3)
        except Exception:
            # Cancellation is best-effort; never print an unknown worker error
            # that could contain transport URLs or credentials.
            pass
        finally:
            done.set()
    Thread(target=cancel, name='bobbi-pan-cancel', daemon=True).start()
    done.wait(.05)
    return job.get('result')


def login(row, dialog):
    from .account_dialog import login_dialog, scan
    from .login_flow import refresh_account_view
    from .environment import private_path
    import xbmcvfs
    if 'qr_login' not in row.get('capabilities', []):
        toast(dialog, tr(None, '请使用其他登录方式', 'Choose another sign-in method'))
        return False
    provider = row['provider']
    expected = scope(row['account'], provider)
    name = provider_display_name(provider)
    root = private_path(xbmcvfs.translatePath, 'pan-accounts-v1.json').parent
    title = tr(None, '登录 %s', 'Sign in to %s') % name
    instruction = (tr(None, '用微信或「123 云盘」扫码', 'Scan with WeChat or 123 Pan') if provider == '123'
                   else tr(None, '使用「%s」扫码', 'Scan with the %s app') % name)
    saved = False

    def attempt():
        body = dict(provider=provider, attempt=uuid4().hex)

        def cancel():
            nonlocal saved
            reply = _cancel_async('pan_login_cancel', body)
            saved = bool(reply and reply.get('attempt') == body['attempt'] and reply.get('state') == 'committed')
        return _NativeLogin(body, expected), cancel

    try:
        with login_dialog(root, 'bobbi-pan-qr-', title, instruction) as args:
            success = scan(*args, attempt)
    except Exception as error:
        if not saved:
            toast(dialog, title, _failure(error))
            return False
        success = True
    if not (success or saved):
        return False
    refresh_account_view()
    toast(dialog, name, tr(None, '登录成功', 'Signed in'))
    return True


def _read_directory(body, title, monitor, action='pan_list_files', *, send=None):
    """Cancellable UI wait. Worker only returns data; late replies cannot navigate."""
    import xbmcgui
    done, job = Event(), {}
    body = dict(body, operation_id=uuid4().hex)
    def read():
        try:
            job['result'] = (send or call)(action, body, timeout=28)
        except Exception as error:
            job['error'] = error
        finally:
            done.set()
    worker = Thread(target=read, name='bobbi-pan-directory', daemon=True)
    worker.start()
    started, progress = time.monotonic(), None
    try:
        while not done.wait(.05):
            if monitor.abortRequested() or progress is not None and progress.iscanceled():
                return None
            elapsed = time.monotonic() - started
            if elapsed >= 29:
                raise PanError('PAN_NETWORK_ERROR')
            if elapsed >= .15 and progress is None:
                progress = xbmcgui.DialogProgress()
                progress.create(
                    ('Reading · ' if is_english() else '正在读取 · ') + title,
                    tr(None, '按返回键取消', 'Press Back to cancel'),
                )
        if monitor.abortRequested() or progress is not None and progress.iscanceled():
            return None
        if 'error' in job:
            raise job['error']
        return job['result']
    finally:
        if progress is not None:
            progress.close()
        if not done.is_set():
            _cancel_async('pan_cancel_operation', dict(expected=body['expected'], operation_id=body['operation_id']),
                          send=send)


def open_offline_tasks(dialog):
    import xbmc
    title = tr(None, '115 离线任务', '115 Offline Tasks')
    try:
        row = next(item for item in _status() if item['provider'] == '115')
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, StopIteration):
        dialog.ok(title, tr(None, '请重新登录 115。', 'Sign in to 115 again.'))
        return
    if not row['account']['authenticated']:
        dialog.ok(title, tr(None, '请先登录 115。', 'Sign in to 115 first.'))
        return
    return offline_tasks(row, dialog, xbmc.Monitor())


def _delete_offline_task(task, expected, delete_files, dialog, monitor, send):
    from http.client import HTTPException
    if delete_files:
        title = tr(None, '删除任务及文件', 'Delete Task and Files')
        warning = tr(None, '删除此任务及其在 115 的全部文件？可能包含整季或多部影片。',
                     'Delete this task and all its files on 115? This may include a season or several movies.')
    else:
        title = tr(None, '仅删除任务', 'Delete Task Only')
        warning = tr(None, '仅移除离线任务？115 网盘中的文件会保留。',
                     'Remove just the task? Files on 115 will be kept.')
    if (dialog.yesno(title, warning + '\n' + task['name'],
                     nolabel=tr(None, '取消', 'Cancel'), yeslabel=title) is not True
            or monitor.abortRequested()):
        return
    # A confirmed write may finish even if its response is lost. No read
    # retry, login recovery or background cancellation for this request.
    try:
        result = send('pan_delete_offline_task', dict(expected=expected, ticket=task['delete_ticket'],
                                                      delete_files=delete_files), timeout=24)
        if type(result) is not dict or result.get('accepted') is not True:
            raise PanError('PAN_REPLY_INVALID')
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, HTTPException) as error:
        if isinstance(error, PanError) and str(error) in ('PAN_SELECTION_CANCELLED', 'PAN_FILE_CHANGED'):
            message = tr(None, '任务已更改，请刷新列表。',
                         'Task changed. Refresh the list.')
        else:
            message = tr(None, '删除结果未知，请刷新任务和网盘文件。',
                         'Deletion status unknown. Refresh tasks and files.')
    else:
        message = tr(None, '已提交删除请求，请刷新列表。',
                     'Deletion requested. Refresh the list.')
    if not monitor.abortRequested():
        dialog.ok(title, message)


def offline_tasks(row, dialog, monitor):
    from .account_dialog import profile_dialog
    from .runtime import bind_call
    try:
        dialog = profile_dialog(dialog)
        send = bind_call(dialog.binding.root() / 'runtime.json')
        return _offline_tasks(row, dialog, monitor, send)
    except (ValueError, RuntimeError, OSError, TypeError, KeyError) as error:
        if (not monitor.abortRequested() and getattr(dialog, 'binding', None) and dialog.binding.is_current()
                and not (isinstance(error, PanError) and error.args == ('PAN_SELECTION_CANCELLED',))):
            dialog.ok(tr(None, '115 离线任务', '115 Offline Tasks'), _failure(error))


def _offline_tasks(row, dialog, monitor, send):
    from .cloud_ui import renew_offline_login
    expected = scope(row['account'], '115', authenticated=True)
    page = 1
    focus = 0
    selected_key = None
    attempted_login = False
    title = tr(None, '115 离线任务', '115 Offline Tasks')
    while not monitor.abortRequested():
        dialog.binding.require_current()
        try:
            result = _read_directory(dict(expected=expected, page=page), title, monitor,
                                     'pan_offline_tasks', send=send)
        except PanError as error:
            if attempted_login or error.args != ('PAN_115_OFFLINE_UNAUTHORIZED',):
                raise
            attempted_login = True
            if not renew_offline_login(dialog, monitor, send, expected):
                return
            # Re-read only this page, with a fresh operation ID and no prior selection.
            focus, selected_key = 0, None
            continue
        if result is None:
            return
        lines = []
        for task in result['items']:
            parts = [task['name'] or tr(None, '未命名任务', 'Unnamed task')]
            if task['status'] == 2:
                parts.append(tr(None, '已完成', 'Completed'))
            if task['percent'] is not None:
                parts.append(str(task['percent']) + '%')
            lines.append(' · '.join(parts))
        buttons = [('refresh', tr(None, '刷新本页', 'Refresh page'))]
        if result['has_more']:
            buttons.insert(0, ('next', tr(None, '下一页', 'Next page')))
        if page > 1:
            buttons.append(('previous', tr(None, '上一页', 'Previous page')))
        choices = lines + [label for _, label in buttons]
        keys = [(t.get('key'), t.get('name'), t.get('destination')) if not t.get('key')
                else (t['key'],) for t in result['items']]
        if selected_key is not None:
            # New tasks may have been inserted at the top while the drive browser was open.
            focus = keys.index(selected_key) if keys.count(selected_key) == 1 else 0
        heading = title + ' · ' + (str(page) if lines else tr(None, '暂无任务', 'No tasks'))
        selected = dialog.select(heading, choices, preselect=min(focus, len(choices)-1))
        if not 0 <= selected < len(choices):
            return
        focus = selected
        selected_key = keys[selected] if selected < len(keys) else None
        if selected < len(lines):
            task = result['items'][selected]
            actions = [('info', tr(None, '查看任务信息', 'Task information'))]
            if task.get('destination') is not None:
                actions.insert(0, ('open', tr(None, '打开保存目录', 'Open destination folder')))
            if task.get('delete_ticket'):
                actions.extend([('task', tr(None, '仅删除任务', 'Delete Task Only')),
                                ('files', tr(None, '删除任务及文件', 'Delete Task and Files'))])
            choice = dialog.select(lines[selected], [label for _, label in actions]) if len(actions) > 1 else 0
            if not 0 <= choice < len(actions) or monitor.abortRequested():
                continue
            action = actions[choice][0]
            if action == 'open':
                # Keep the scope captured by the task list. The ordinary drive
                # browser validates it on each request and before playback.
                if browse(dict(row, entry_parent=task['destination'], entry_title=task['name'] or title), dialog):
                    return True
            elif action == 'info':
                dialog.ok(title, lines[selected])
            else:
                _delete_offline_task(task, expected, action == 'files', dialog, monitor, send)
            continue
        change = {'next': 1, 'previous': -1, 'refresh': 0}[buttons[selected-len(lines)][0]]
        page += change
        if change:
            focus = 0


def browse(row, dialog):
    import xbmc
    expected = scope(row['account'], row['provider'], authenticated=True)
    if (row['provider'] in NAMES and 'entry_parent' not in row
            and getattr(xbmc, 'getCondVisibility', lambda _: False)('System.HasAddon(plugin.video.bobbi.library)')):
        from .pan_directory_ui import open_drive
        try:
            return open_drive(expected)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
            dialog.ok(tr(None, '目录暂不可用', 'Folder Temporarily Unavailable'), _failure(error))
            return
    monitor = xbmc.Monitor()
    layout = descriptor(row['provider'])
    def frame(parent, title):
        return dict(parent=parent, title=title, page=1,
                    positions={1: dict(page=1, cursor='')}, refresh=False, focus=0)
    explicit = 'entry_parent' in row
    stack = ([frame(row['entry_parent'], row['entry_title'])] if explicit else
             _load_navigation(expected) or [frame(row.get('root', layout.root), provider_display_name(row['provider']))])
    while stack and not monitor.abortRequested():
        en = is_english()
        current = stack[-1]
        parent, title, page = current['parent'], current['title'], current['page']
        try:
            position = current['positions'][page]
            body = dict(expected=expected, parent=parent, page=position['page'])
            if row.get('pagination', layout.pagination) == 'cursor':
                body['cursor'] = position['cursor']
            if position.get('continuation'):
                body['continuation'] = position['continuation']
            if current['refresh']:
                body['refresh'] = True
            result = _read_directory(body, title, monitor)
            if result is None:
                return  # User cancelled; an in-flight read has no UI authority.
            current['refresh'] = False
            items = result['items']
            folder_prefix = 'Folder · ' if en else '文件夹 · '
            labels = [(folder_prefix if item['directory'] else '') + item['name'] for item in items]
            actions = []
            if result['has_more']:
                labels.append('Next Page' if en else '下一页')
                actions.append('next')
            if page > 1:
                labels.append('Previous Page' if en else '上一页')
                actions.append('previous')
            labels.append('Refresh Folder' if en else '刷新当前目录')
            actions.append('refresh')
            if not parent.startswith('view:'):
                labels.append('Add to library' if en else '加入资料库')
                actions.append('catalog')
            excluded = result.get('excluded_versions', {})
            if en:
                details = ''.join(' · %d %s' % (excluded[key], reason) for key, reason in
                                  (('unsupported', 'unsupported versions'), ('unverified', 'incomplete version records')) if key in excluded)
                page_suffix = ' · Empty folder' if not items else ' · Page %d' % page
            else:
                details = ''.join(' · %d 个%s' % (excluded[key], reason) for key, reason in
                                  (('unsupported', '版本暂不支持'), ('unverified', '版本资料不完整')) if key in excluded)
                page_suffix = ' · 目录为空' if not items else ' · 第 %d 页' % page
            choice = dialog.select(title + page_suffix + details, labels, preselect=current['focus'])
            if choice >= 0:
                current['focus'] = choice
            if not explicit:
                _save_navigation(expected, stack)
            if choice < 0 or choice >= len(labels):
                stack.pop()
                if stack and not explicit:
                    _save_navigation(expected, stack)
            elif choice < len(items):
                item = items[choice]
                if item['directory']:
                    stack.append(frame(item[row.get('parent_field', layout.parent_field)], item['name']))
                else:
                    from .pan_stream import EXTENSIONS
                    if ('personal_play' in row.get('capabilities', [])
                            and item['name'].rsplit('.', 1)[-1].lower() in EXTENSIONS):
                        result = call('pan_prepare_play', dict(expected=expected, selected=item))
                        ticket = result.get('ticket')
                        if type(ticket) is not str or len(ticket) != 32 or any(c not in '0123456789abcdef' for c in ticket):
                            raise PanError('PAN_REPLY_INVALID')
                        xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=pan_play&ticket=' + ticket + ')')
                        return True
                    dialog.ok('File Info' if en else '文件信息', item['name'] + '\n%.1f MB' % (item['size'] / 1e6))
            else:
                action = actions[choice - len(items)]
                if action == 'next':
                    current['positions'][page + 1] = (
                        dict(position, continuation=result['continuation']) if result.get('continuation') else
                        dict(page=position['page'] + 1, cursor=result.get('next_cursor', '')))
                    current['page'] += 1
                    current['focus'] = 0
                elif action == 'previous':
                    current['page'] -= 1
                    current['focus'] = 0
                elif action == 'catalog':
                    from .catalog_ui import add_directory
                    add_directory(expected, parent)
                else:
                    # A refreshed marker sequence starts at page one; old
                    # cursors must never skip/duplicate a modified directory.
                    current.update(page=1, positions={1: dict(page=1, cursor='')}, refresh=True, focus=0)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
            if monitor.abortRequested():
                return
            code = str(error) if isinstance(error, PanError) else ''
            if code in ('PAN_PAGE_EXPIRED', 'PAN_INCOMPLETE_PAGE'):
                if dialog.select(
                    ('Refresh folder · ' if en else '请刷新目录 · ') + title,
                    ['Refresh Folder', 'Back to Cloud Management'] if en else ['刷新目录', '返回网盘管理'],
                ) == 0:
                    current.update(page=1, positions={1: dict(page=1, cursor='')}, refresh=True, focus=0)
                    continue
                return
            if isinstance(error, OSError) or code in ('PAN_NETWORK_ERROR', 'PAN_OPERATION_BUSY', 'PAN_RATE_LIMITED', 'PAN_BUDGET_EXHAUSTED'):
                choice = dialog.select(
                    ('Connection Temporarily Unavailable · ' if en else '连接暂不可用 · ') + title,
                    (['Retry Current Position', 'Parent Folder', 'Back to Cloud Management']
                     if en else ['重试当前位置', '返回上级目录', '返回网盘管理']),
                )
                if choice == 0:
                    continue  # Preserve folder, page, cursor and focused item.
                if choice == 1:
                    stack.pop()
                    continue
                return
            dialog.ok(tr(None, '目录暂不可用', 'Folder Temporarily Unavailable'), _failure(error))
            return


def choose_files(dialog):
    """Direct personal files, separate from account setup."""
    import xbmc
    has_addon = getattr(xbmc, 'getCondVisibility', None)
    if has_addon and has_addon('System.HasAddon(plugin.video.bobbi.library)'):
        xbmc.executebuiltin('ActivateWindow(Videos,plugin://plugin.video.bobbi.library/?action=native_files,return)')
        return True
    en = is_english()
    try:
        mounted = bool(cd2_mounts.discover())
        all_rows = _status()
        rows = [r for r in all_rows if 'list_files' in r['capabilities'] and r['account']['authenticated']]
        if mounted:
            labels = (
                (['Open CD2'] + [provider_display_name(r['provider']) for r in rows] + ['Manage drives'])
                if en else
                (['打开 CD2 网盘'] + [NAMES[r['provider']] for r in rows] + ['管理网盘'])
            )
            choice = dialog.select(tr(32088, '我的网盘文件', 'My Cloud Files'), labels)
            if not 0 <= choice < len(labels):
                return
            if choice == 0:
                from .library_ui import open_existing_cd2
                return open_existing_cd2(dialog)
            if choice == len(labels) - 1:
                return manage(dialog)
            return browse(rows[choice - 1], dialog)
        if not rows:
            # Immediate transition with no intervening input. Only reuse this first
            # display; every later menu iteration and account operation revalidates.
            return manage(dialog, first_rows=all_rows)
        choice = 0 if len(rows) == 1 else dialog.select(
            tr(32088, '我的网盘文件', 'My Cloud Files'),
            [provider_display_name(r['provider']) for r in rows],
        )
        if 0 <= choice < len(rows):
            return browse(rows[choice], dialog)
    except (ValueError, OSError, RuntimeError) as error:
        dialog.ok(tr(None, '网盘暂不可用', 'Cloud Drive Unavailable'), _failure(error))
        if cd2_mounts.discover():
            from .library_ui import open_existing_cd2
            if dialog.select(
                tr(None, '网盘连接失败', 'Cannot connect to the drive'),
                (['Open CD2', 'Back'] if en else ['打开 CD2 网盘', '返回']),
            ) == 0:
                return open_existing_cd2(dialog)


def _manual_login(row, dialog, monitor):
    import xbmcgui
    from .login_flow import LoginRunner, refresh_account_view
    from .paths import ProfileBinding
    from .runtime import bind_call
    from .private_input import prompt

    provider = row['provider']
    field = descriptor(provider).manual_field
    if not field or 'manual_login' not in row['capabilities']:
        return
    title = provider_display_name(provider) + tr(None, ' · 手工登录', ' · Manual sign-in')
    body = dict(provider=provider, attempt=uuid4().hex)
    pending = runner = progress = send = None
    try:
        binding = ProfileBinding()
        send = bind_call(binding.root() / 'runtime.json')
        expected = scope(row['account'], provider)
        supplied = prompt(dialog, title + ' · ' + field)
        if not supplied or monitor.abortRequested():
            return
        binding.require_current()
        progress = xbmcgui.DialogProgress()
        progress.create(title, tr(None, '正在验证账号',
                                  'Verifying account'))

        class Window:
            @property
            def cancelled(self):
                return progress.iscanceled() or not binding.is_current()

        class Verification:
            def begin(self):
                return send('pan_login_manual', dict(body, expected=expected, secret=supplied), timeout=20)

            def commit(self):
                binding.require_current()
                return send('pan_login_commit', body)

        runner = LoginRunner(Window(), monitor)
        pending = True
        if runner.run_manual(Verification()):
            pending = False
            progress.close()
            progress = None
            refresh_account_view()
            toast(dialog, title, tr(None, '登录成功', 'Signed in'))
    except (ValueError, OSError, RuntimeError):
        if progress is not None:
            progress.close()
            progress = None
        if runner is not None and runner.commit_sent:
            message = tr(None, '保存超时，请刷新查看。',
                         'Save timed out. Refresh to check.')
        else:
            message = tr(None, '登录失败，请检查账号或扫码登录。',
                         'Check your account or scan the QR code.')
        dialog.ok(title, message)
    finally:
        if progress is not None:
            progress.close()
        if pending:
            _cancel_async('pan_login_cancel', body, send=send)


def _manage_provider(dialog, row, monitor):
    from .account_dialog import select_returning
    provider = row['provider']
    previous = None
    while row is not None and not monitor.abortRequested():
        en = is_english()
        disp_name = provider_display_name(provider)
        actions = ([('login', 'QR Sign-In / Switch Account' if en else '扫码登录 / 切换账号')]
                   if 'qr_login' in row['capabilities'] else [])
        if 'manual_login' in row['capabilities'] and descriptor(provider).manual_field:
            actions.append(('manual', 'Manual Sign-In' if en else '手工登录'))
        if row['account']['authenticated']:
            if 'list_files' in row['capabilities']:
                actions.append(('browse', 'Browse My Files' if en else '浏览我的文件'))
            if provider == '115':
                actions.append(('offline', 'View Offline Tasks' if en else '查看离线任务'))
            actions.append(('logout', 'Sign Out of This Cloud Drive' if en else '退出此网盘'))
        if not actions:
            dialog.ok(
                tr(None, '暂时无法登录', 'Sign-in unavailable'),
                tr(None, '请先在网盘管理中登录。',
                   'Sign in under Cloud drives.'),
            )
            return
        keys = [key for key, _ in actions]
        action = select_returning(dialog, disp_name, [label for _, label in actions], keys, previous)
        if not 0 <= action < len(actions) or monitor.abortRequested():
            return
        selected = previous = keys[action]
        if selected == 'login':
            if provider == '115':
                from .cloud_ui import login as existing_login
                existing_login(qr_only=True)
            else:
                login(row, dialog)
        elif selected == 'manual':
            _manual_login(row, dialog, monitor)
        elif selected == 'offline':
            if offline_tasks(row, dialog, monitor):
                return True
        elif selected == 'browse':
            if browse(row, dialog):
                return True
        elif dialog.yesno(
            (f'Sign Out of {disp_name}?' if en else '退出 ' + NAMES[provider] + '？'),
            tr(None, '退出此网盘账号并取消扫码登录？',
               'Sign out of this drive and cancel QR sign-in?'),
        ):
            try:
                call('pan_logout', {'expected': row['account']})
            except (ValueError, OSError, RuntimeError):
                dialog.ok(
                    tr(None, '请刷新账号状态', 'Refresh account status'),
                    tr(None, '请重新打开网盘管理查看状态。', 'Reopen Cloud Management to check current status.'),
                )

        if monitor.abortRequested():
            return
        # Rebuild actions from the current owner snapshot. A switch or sign-out
        # can change both the visible actions and the next operation's scope.
        try:
            row = next((current for current in _status()
                        if current['provider'] == provider and current['capabilities']), None)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError):
            return  # The parent list handles an unavailable backend.


def manage(dialog, *, first_rows=None):
    import xbmc
    from .account_dialog import select_returning
    monitor = xbmc.Monitor()
    previous = None
    while not monitor.abortRequested():
        en = is_english()
        mounted = bool(cd2_mounts.discover())
        try:
            all_rows = first_rows if first_rows is not None else _status()
            first_rows = None
        except (ValueError, OSError, RuntimeError, KeyError, TypeError):
            dialog.ok(
                tr(None, '无法连接网盘', 'Cannot connect to cloud drives'),
                tr(None, '请稍后重试。',
                   'Try again later.'),
            )
            if mounted:
                from .library_ui import open_existing_cd2
                if dialog.select(
                    tr(None, '已连接 CD2', 'CD2 mounts'),
                    (['Open CD2', 'Back'] if en else ['打开 CD2 网盘', '返回']),
                ) == 0:
                    return open_existing_cd2(dialog)
            return
        rows = [row for row in all_rows if row['capabilities']]
        labels = [
            provider_display_name(row['provider']) + ' · ' +
            (('Signed in' if en else '已登录') if row['account']['authenticated']
             else ('Not signed in' if en else '未登录'))
            for row in rows
        ]
        labels.append('Available Cloud Drive Actions' if en else '各网盘可用操作')
        if mounted:
            labels.append('Open CD2' if en else '打开 CD2 网盘')
        keys = [row['provider'] for row in rows] + ['scope'] + (['mounted'] if mounted else [])
        choice = select_returning(dialog, tr(32087, '网盘账号', 'Cloud accounts'),
                                  labels, keys, previous)
        if choice < 0 or choice >= len(labels):
            return
        previous = keys[choice]
        if mounted and choice == len(rows) + 1:
            from .library_ui import open_existing_cd2
            if open_existing_cd2(dialog):
                return True
            continue
        if choice == len(rows):
            features = (
                ('qr_login', '扫码登录', 'QR sign-in'), ('list_files', '浏览个人文件', 'Browse files'),
                ('personal_play', '播放视频', 'Play original files'), ('share_play', '分享播放', 'Play shares'),
            )
            lines = []
            for row in all_rows:
                caps = row['capabilities']
                actions = [eng if en else zh for key, zh, eng in features if key in caps]
                if row['provider'] == '115' and 'share_play' in caps:
                    actions.append('Offline tasks' if en else '离线任务')
                lines.append(provider_display_name(row['provider']) + ' · ' +
                             ((' / ' if en else '、').join(actions) or ('Unavailable' if en else '暂无可用操作')))
            note = ('Sign in to a drive or browse files with CD2.'
                    if en else '选择网盘登录，或打开 CD2 浏览文件。')
            dialog.textviewer(labels[len(rows)], '\n'.join(lines) + '\n\n' + note)
            continue
        if _manage_provider(dialog, rows[choice], monitor):
            return True
