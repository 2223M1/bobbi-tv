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
from .i18n import is_english, tr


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
        return tr(None, '扫码账号与原账号不一致，未切换账号。请用原账号重新扫码。',
                  'The scanned account differs from the saved one. Scan again with the original account.')
    if code == 'PAN_115_OFFLINE_UNAUTHORIZED':
        return tr(None, '115 仍未授权读取离线任务，请稍后再试。',
                  '115 still denied access to offline tasks. Please try again later.')
    if is_english():
        return {
            'PAN_EMBY_DIRECT_AUTH_REQUIRED': 'This media requires private credentials or has no direct same-origin URL for Kodi. No transcoding or public sharing occurred.',
            'PAN_SERVER_UNAUTHORIZED': 'Server rejected sign-in. Check your username, password, or token.',
            'PAN_SERVER_FORBIDDEN': 'This user does not have permission to access the item.',
            'PAN_SERVER_NOT_FOUND': 'Server endpoint not found. Check the URL and path prefix.',
            'PAN_SERVER_RESUME_UNAVAILABLE': 'Server watch history is for reference only; choose Play from Start explicitly.',
            'PAN_MULTIPART_RESUME_UNAVAILABLE': 'Multi-part media does not support chaining or auto-resume yet; select parts individually.',
            'PAN_MEDIA_UNSUPPORTED': 'Only finite direct files are supported; live TV, multi-part chaining, transcoding, and HLS are not enabled.',
            'PAN_ACCOUNT_CHANGED': 'Account changed; please reopen this cloud drive.',
            'PAN_CREDENTIALS_CHANGED': 'Account changed; please reopen this cloud drive.',
            'PAN_LOGIN_REQUIRED': 'Sign-in expired; scan the QR code again in Cloud Management.',
            'PAN_QR_EXPIRED': 'QR code expired; please scan again.',
            'PAN_ATTEMPT_EXPIRED': 'QR code expired; please scan again.',
            'PAN_QR_FINISHED': 'This QR session has ended; reopen sign-in to try again.',
            'PAN_LOGIN_FAILED': 'Sign-in did not complete; waiting stopped. Please try again later.',
            'PAN_QR_EXCHANGE_FAILED': 'Cloud provider did not complete QR authorization; please scan again.',
            'PAN_CREDENTIALS_INVALID': 'Incomplete sign-in data returned; existing saved account was kept.',
            'PAN_ACCOUNT_ID_INVALID': 'Incomplete sign-in data returned; existing saved account was kept.',
            'PAN_API_REJECTED': 'Cloud provider rejected the request; please try again later.',
            'PAN_HTTP_REJECTED': 'Cloud service is temporarily rejecting connections; please try again later.',
            'PAN_REPLY_INVALID': 'Cloud response could not be verified safely; operation stopped.',
            'PAN_CHALLENGE_REQUIRED': 'Additional verification is required. Complete verification in the official app first, then scan again.',
            'PAN_CRYPTO_UNAVAILABLE': 'Required sign-in component is missing; repair via Cinema Setup and retry.',
            'PAN_ROUTE_REJECTED': 'This account region is not adapted yet; credentials were not sent to an unknown host.',
            'PAN_REDIRECT_REJECTED': 'Cloud requested an unverified redirect; request stopped and saved sign-in is kept.',
            'PAN_DOWNLOAD_ORIGIN_REJECTED': 'Download origin failed verification; playback stopped and saved sign-in is kept.',
            'PAN_LOGIN_BUSY': 'Another QR sign-in is already active; close the existing QR window first.',
            'PAN_FILE_CHANGED': 'File changed; refresh the folder and select again.',
            'PAN_PLAY_EXPIRED': 'Selection expired; return to the folder and select the file again.',
            'PAN_SELECTION_CANCELLED': 'Selection expired; return to the folder and select the file again.',
            'PAN_PAGE_EXPIRED': 'Folder pagination expired; refresh the folder and try again.',
            'PAN_INCOMPLETE_PAGE': 'Cloud returned an incomplete page; refresh the folder and try again.',
            'PAN_ITEM_TOO_LARGE': 'Item metadata exceeded local safety limits and cannot be displayed; file was not deleted.',
            'PAN_RATE_LIMITED': 'Cloud service rate-limited the request; retry this folder shortly.',
            'PAN_BUDGET_EXHAUSTED': 'Read time or request budget reached; retry this position.',
        }.get(code, 'Connection or API temporarily unavailable; saved sign-in is kept.')
    if code == 'PAN_EMBY_DIRECT_AUTH_REQUIRED':
        return '此原片需要私密凭据，或没有可直接交给 Kodi 的同源原片地址。未转码、未公开分享。'
    if code in ('PAN_SERVER_UNAUTHORIZED', 'PAN_SERVER_FORBIDDEN', 'PAN_SERVER_NOT_FOUND'):
        return {'PAN_SERVER_UNAUTHORIZED': '服务器拒绝登录，请检查用户名、密码或令牌。',
                'PAN_SERVER_FORBIDDEN': '用户没有此项目的访问权限。',
                'PAN_SERVER_NOT_FOUND': '服务器接口不存在，请核对地址及服务前缀。'}[code]
    if code == 'PAN_SERVER_RESUME_UNAVAILABLE':
        return '服务器观看记录仅供查看，尚不能核验文件内容是否被替换；请明确选择从头播放，不继承旧进度。'
    if code == 'PAN_MULTIPART_RESUME_UNAVAILABLE':
        return '这是多分卷媒体，尚未支持串联或自动续播；请回到服务器目录逐卷选择。'
    if code == 'PAN_MEDIA_UNSUPPORTED':
        return '当前仅支持有限原文件直放；直播、分卷串联、转码与 HLS 尚未开放。'
    if code in ('PAN_ACCOUNT_CHANGED', 'PAN_CREDENTIALS_CHANGED'):
        return '账号已变更，请重新打开此网盘。'
    if code == 'PAN_LOGIN_REQUIRED':
        return '登录已失效，请在网盘管理重新扫码。'
    if code in ('PAN_QR_EXPIRED', 'PAN_ATTEMPT_EXPIRED'):
        return '二维码已失效，请重新扫码。'
    if code == 'PAN_QR_FINISHED':
        return '本次扫码已结束，请重新打开登录。'
    if code == 'PAN_LOGIN_FAILED':
        return '本次登录未完成，已停止等待。请稍后重试。'
    if code == 'PAN_QR_EXCHANGE_FAILED':
        return '网盘未完成本次扫码授权，请重新扫码。'
    if code in ('PAN_CREDENTIALS_INVALID', 'PAN_ACCOUNT_ID_INVALID'):
        return '网盘返回的登录信息不完整，本次未替换已保存的账号。'
    if code == 'PAN_API_REJECTED':
        return '网盘未接受本次请求，请稍后重试。'
    if code == 'PAN_HTTP_REJECTED':
        return '网盘服务暂不接受连接，请稍后重试。'
    if code == 'PAN_REPLY_INVALID':
        return '网盘返回的信息无法安全识别，本次操作已停止。'
    if code == 'PAN_CHALLENGE_REQUIRED':
        return '网盘要求额外验证，请先在官方 App 完成验证，再重新扫码。'
    if code == 'PAN_CRYPTO_UNAVAILABLE':
        return '缺少登录组件，请通过影院安装入口修复组件后重试。'
    if code == 'PAN_ROUTE_REJECTED':
        return '此账号的网盘分区尚未适配，未向未知地址发送登录信息。'
    if code == 'PAN_REDIRECT_REJECTED':
        return '网盘要求跳转到尚未适配的地址，本次请求已停止；已保存的登录保留。'
    if code == 'PAN_DOWNLOAD_ORIGIN_REJECTED':
        return '网盘返回的下载地址未通过校验，本次播放已停止；已保存的登录保留。'
    if code == 'PAN_LOGIN_BUSY':
        return '已有扫码任务，请先关闭原来的扫码窗口。'
    if code == 'PAN_FILE_CHANGED':
        return '文件已变化，请刷新目录后重新选择。'
    if code in ('PAN_PLAY_EXPIRED', 'PAN_SELECTION_CANCELLED'):
        return '本次选择已失效，请回到目录重新选择文件。'
    if code == 'PAN_PAGE_EXPIRED':
        return '此目录分页已失效，请刷新目录后重试。'
    if code == 'PAN_INCOMPLETE_PAGE':
        return '网盘返回的分页条数不完整，请刷新目录后重试。'
    if code == 'PAN_ITEM_TOO_LARGE':
        return '此文件信息超出本地消息上限，无法安全显示；文件未被删除。'
    if code == 'PAN_RATE_LIMITED':
        return '网盘暂时限流，请稍后重试当前位置。'
    if code == 'PAN_BUDGET_EXHAUSTED':
        return '本次读取已达到时间或调用上限，请重试当前位置。'
    return '连接或接口暂不可用，已保存的登录不会被清除。'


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


_CANCEL_WAIT_CANCELLED = object()


def _cancel_async(action, body, wait_expired=False, *, send=None):
    """Close QR UI first; ordinary cancellation has a local 50ms budget.

    A late worker may finish the IPC but never touches windows or temporary QR
    files. Management re-reads Host status, so no stale receipt revives a UI.
    Confirmed expiry alone permits a cancellable, callback-pumping 1s wait.
    """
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
    if done.is_set() or not wait_expired:
        return job.get('result')
    # Natural expiry may need a little more time to acknowledge the old
    # attempt. Ordinary Back keeps the 50ms budget above. Pump Kodi callbacks
    # throughout this optional wait, and never restart on a late receipt.
    import xbmc
    import xbmcgui
    monitor, progress = xbmc.Monitor(), xbmcgui.DialogProgress()
    try:
        progress.create(
            tr(None, '正在结束过期二维码', 'Closing Expired QR Session'),
            tr(None, '正在确认旧登录已关闭，可按返回结束等待。',
               'Waiting for the previous sign-in to close. Press Back to stop waiting.'),
        )
        deadline = started + 1.0
        while True:
            if monitor.abortRequested() or progress.iscanceled():
                return _CANCEL_WAIT_CANCELLED
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if monitor.waitForAbort(min(.05, remaining)):
                return _CANCEL_WAIT_CANCELLED
            if monitor.abortRequested() or progress.iscanceled():
                return _CANCEL_WAIT_CANCELLED
            if done.is_set():
                return job.get('result')
            done.wait(min(.001, remaining))  # Also yield for nonblocking test monitors.
    finally:
        progress.close()


def login(row, dialog):
    if 'qr_login' not in row.get('capabilities', []):
        dialog.ok(
            tr(None, '扫码登录尚未接入', 'QR Sign-In Unavailable'),
            tr(None, '此网盘尚未接入扫码登录。已有挂载与登录状态不会因此改变。',
               'QR sign-in is not wired for this provider. Existing mounts and saved sign-in are unchanged.'),
        )
        return False
    # Keep the original account generation across explicit QR refreshes. A
    # different account saved elsewhere must not be overwritten by this page.
    expected = scope(row['account'], row['provider'])
    while True:
        result = _login_once(row, dialog, expected)
        if result != 'refresh':
            return result


def _login_once(row, dialog, expected):
    import xbmcvfs
    from .account_dialog import failure_details, login_dialog, render_qr, offer_qr_refresh
    from .login_flow import LoginFlowError, refresh_account_view, can_refresh_expired
    from .environment import private_path
    en = is_english()
    provider = row['provider']
    disp_name = provider_display_name(provider)
    attempt = uuid4().hex
    body = dict(provider=provider, attempt=attempt)
    committed, started, runner_ref = False, False, [None]
    expired, cancel_reply = False, None
    adapter = _NativeLogin(body, expected)
    root = private_path(xbmcvfs.translatePath, 'pan-accounts-v1.json').parent
    if en:
        instruction = ('Scan with WeChat or the 123 Pan app' if provider == '123'
                       else f'Scan with the {disp_name} app')
        win_title = f'Sign in to {disp_name}'
    else:
        instruction = ('用微信或「123 云盘」App 扫码' if provider == '123'
                       else '用「' + NAMES[provider] + '」App 扫码')
        win_title = '登录 ' + NAMES[provider]
    try:
        try:
            with login_dialog(root, 'bobbi-pan-qr-', win_title, instruction) as (window, runner, image):
                # Mark before IPC. A lost begin reply still has a known cancel ID.
                started = True
                runner_ref[0] = runner
                committed = bool(runner.run(adapter, lambda state: render_qr(window, image, state)))
            if committed:
                refresh_account_view()
                if en:
                    part1 = ('Open “My Files” to browse.'
                             if 'list_files' in row.get('capabilities', []) else
                             'Folder browsing is unavailable for this provider.')
                    part2 = ('' if 'personal_play' in row.get('capabilities', []) else
                             ' Original files cannot be played from source selection.')
                    dialog.ok(f'Saved {disp_name} Sign-In', part1 + part2)
                else:
                    dialog.ok('已保存 ' + NAMES[provider] + ' 登录',
                              ('可在“我的文件”浏览目录。'
                               if 'list_files' in row.get('capabilities', []) else
                               '此网盘暂不支持浏览目录。') +
                              ('' if 'personal_play' in row.get('capabilities', []) else
                               '暂不支持在选源页播放原文件。'))
                return True
        except Exception as error:
            # A UI boundary, not an error dump: unknown failures get only the
            # fixed fallback, never exception messages or upstream bodies.
            expired = can_refresh_expired(runner_ref[0], error)
            if not expired:
                message = (('QR code expired; please scan again.' if en else '二维码已失效，请重新扫码。')
                           if isinstance(error, LoginFlowError) and error.code == 'EXPIRED'
                           else _failure(error))
                detail = '\n' + failure_details(runner_ref[0], error, provider) if runner_ref[0] is not None else ''
                dialog.ok(
                    tr(None, '未确认登录结果', 'Sign-In Outcome Unconfirmed'),
                    message + detail + ('\nCheck current status in Cloud Management.' if en else '\n请在网盘管理确认当前状态。'),
                )
    finally:
        if started and not committed:
            cancel_reply = _cancel_async('pan_login_cancel', body, wait_expired=expired)
            if cancel_reply is _CANCEL_WAIT_CANCELLED:
                expired = False
            elif type(cancel_reply) is dict and cancel_reply.get('state') == 'committed':
                expired = False
                refresh_account_view()
                dialog.ok(
                    tr(None, '登录已保存', 'Sign-In Saved'),
                    tr(None, '取消前后台已经完成保存，请在网盘管理确认当前账号。',
                       'Sign-in finished saving right before cancellation; verify the active account in Cloud Management.'),
                )
    if expired:
        closed = (type(cancel_reply) is dict and cancel_reply.get('attempt') == attempt
                  and cancel_reply.get('state') in ('cancelled', 'cancel_requested'))
        if closed:
            if offer_qr_refresh(dialog):
                return 'refresh'
        else:
            dialog.ok(
                tr(None, '尚未确认旧二维码已关闭', 'Previous QR Session Unconfirmed'),
                tr(None, '请返回网盘管理稍后重试，当前页面不会再发起登录。',
                   'Return to Cloud Management and retry later. This page will not start another sign-in.'),
            )
    return False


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
                    tr(None, '可按返回取消，不影响已保存的登录。', 'Press Back to cancel; saved sign-in is unaffected.'),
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
        dialog.ok(title, tr(None, '无法核对 115 账号，请稍后重试。', 'Could not verify the 115 account.'))
        return
    if not row['account']['authenticated']:
        dialog.ok(title, tr(None, '请先登录 115。', 'Sign in to 115 first.'))
        return
    return offline_tasks(row, dialog, xbmc.Monitor())


def _delete_offline_task(task, expected, delete_files, dialog, monitor, send):
    from http.client import HTTPException
    if delete_files:
        title = tr(None, '删除任务及文件', 'Delete Task and Files')
        warning = tr(None, '将同时删除 115 网盘中该任务的全部文件，可能包含整季或多部影片。确认删除？',
                     'Delete the task and all its files from 115? This may include a whole season or several movies.')
    else:
        title = tr(None, '仅删除任务', 'Delete Task Only')
        warning = tr(None, '将移除这条离线任务，保留已保存到 115 网盘的文件。确认删除？',
                     'Remove this offline task and keep files already saved to 115?')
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
            message = tr(None, '任务已变化或选择已过期，未提交删除。请重新核对任务。',
                         'The task changed or the selection expired. No deletion was sent.')
        else:
            message = tr(None, '未能确认删除结果。请先核对 115 任务和网盘文件，本次不会自动重试。',
                         'Deletion unconfirmed. Check your 115 tasks and files. No automatic retry.')
    else:
        message = tr(None, '115 已接收删除请求，请核对任务列表和网盘文件。',
                     '115 accepted the request. Check the task list and files in your drive.')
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
                labels.append('Add Folder to Library' if en else '将此目录加入片库')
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
                        action = dialog.select(
                            item['name'],
                            ['Play Original File', 'View File Info'] if en else ['播放原文件', '查看文件信息'],
                        )
                        if action == 0:
                            result = call('pan_prepare_play', dict(expected=expected, selected=item))
                            ticket = result.get('ticket')
                            if type(ticket) is not str or len(ticket) != 32 or any(c not in '0123456789abcdef' for c in ticket):
                                raise PanError('PAN_REPLY_INVALID')
                            xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=pan_play&ticket=' + ticket + ')')
                            return True
                        if action != 1:
                            continue
                    if en:
                        detail = ('Plays the selected original file directly without auto-matching, transferring, or switching sources.'
                                  if 'personal_play' in row.get('capabilities', []) else
                                  'Browsing only; direct playback is not wired yet.')
                        dialog.ok('File Info', item['name'] + '\nSize %d bytes\n' % item['size'] + detail)
                    else:
                        detail = ('手选原文件播放，不自动匹配作品、转存或切换其他源。'
                                  if 'personal_play' in row.get('capabilities', []) else
                                  '当前仅开放浏览，播放接入尚未完成。')
                        dialog.ok('文件信息', item['name'] + '\n大小 %d 字节\n' % item['size'] + detail)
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
                    ('Folder Pagination Expired · ' if en else '目录分页已失效 · ') + title,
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
                (['Use Existing CD2 Mount · No QR Needed'] + [provider_display_name(r['provider']) + ' · Native Sign-In' for r in rows] + ['Native Cloud Sign-In / Manage'])
                if en else
                (['使用已有 CD2 网盘 · 无需扫码'] + [NAMES[r['provider']] + ' · 原生登录' for r in rows] + ['原生网盘登录 / 管理'])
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
                tr(None, '原生连接不可用，已有挂载不受影响', 'Native Cloud Unavailable; Existing Mounts Unaffected'),
                (['Use Existing CD2 Mount · No QR Needed', 'Back'] if en else ['使用已有 CD2 网盘 · 无需扫码', '返回']),
            ) == 0:
                return open_existing_cd2(dialog)


def _manual_login(row, dialog, monitor):
    import xbmcgui
    from .login_flow import LoginRunner, refresh_account_view
    from .paths import ProfileBinding
    from .runtime import bind_call
    from .private_input import keyboard_input_allowed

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
        if not keyboard_input_allowed():
            dialog.ok(title, tr(None, '为保护登录信息，请先关闭 Kodi 调试日志，再试手工登录；也可以直接扫码。',
                                'Turn off Kodi debug logging before entering sign-in details, or use QR sign-in.'))
            return
        supplied = dialog.input(title + ' · ' + field, option=xbmcgui.ALPHANUM_HIDE_INPUT)
        if not supplied or monitor.abortRequested():
            return
        binding.require_current()
        progress = xbmcgui.DialogProgress()
        progress.create(title, tr(None, '正在向网盘确认账号，可按返回取消。',
                                  'Verifying the account with the provider. Press Back to cancel.'))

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
            dialog.ok(title, tr(None, '登录已保存，可在「浏览我的文件」中打开网盘。',
                                'Sign-in saved. Choose Browse My Files to open the drive.'))
    except (ValueError, OSError, RuntimeError):
        if progress is not None:
            progress.close()
            progress = None
        if runner is not None and runner.commit_sent:
            message = tr(None, '未收到保存回执，请在网盘管理确认当前账号。',
                         'Save was not confirmed. Check the current account in Cloud Management.')
        else:
            message = tr(None, '网盘账号未通过核验，未保存此次输入。请检查登录信息或改用扫码。',
                         'Account verification did not finish. Check your sign-in details or scan a QR code.')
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
                tr(None, '当前能力尚不可用', 'No Available Action'),
                tr(None, '此网盘尚未接入登录，已列出的目录或播放能力需要先有有效账号。',
                   'Sign-in is not wired for this provider; folder and playback access require a valid account.'),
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
            tr(None, '仅移除此网盘在本机保存的登录，取消待登录任务；其他网盘和云端文件保留。',
               'Removes only the saved local sign-in for this drive and cancels pending QR sessions; other drives and cloud files are kept.'),
        ):
            try:
                call('pan_logout', {'expected': row['account']})
            except (ValueError, OSError, RuntimeError):
                dialog.ok(
                    tr(None, '未确认退出结果', 'Sign-Out Outcome Unconfirmed'),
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
                tr(None, '原生网盘后台暂不可用', 'Native Cloud Service Unavailable'),
                tr(None, '原有 115 和 CD2 入口保持不变，请稍后再试。',
                   'Existing 115 and CD2 entries remain available; please try again later.'),
            )
            if mounted:
                from .library_ui import open_existing_cd2
                if dialog.select(
                    tr(None, '已有挂载不受原生登录影响', 'Existing Mounts Unaffected by Native Sign-In'),
                    (['Use Existing CD2 Mount · No QR Needed', 'Back'] if en else ['使用已有 CD2 网盘 · 无需扫码', '返回']),
                ) == 0:
                    return open_existing_cd2(dialog)
            return
        rows = [row for row in all_rows if row['capabilities']]
        labels = [
            provider_display_name(row['provider']) + ' · ' +
            (('Sign-in saved' if en else '已保存登录') if row['account']['authenticated']
             else ('Not signed in' if en else '原生未登录'))
            for row in rows
        ]
        labels.append('Available Cloud Drive Actions' if en else '各网盘可用操作')
        if mounted:
            labels.append('Use Existing CD2 Mount · No QR Needed' if en else '使用已有 CD2 网盘 · 无需扫码')
        keys = [row['provider'] for row in rows] + ['scope'] + (['mounted'] if mounted else [])
        choice = select_returning(dialog, tr(32087, '原生网盘账号', 'Native Cloud Accounts'),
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
                ('personal_play', '播放原文件', 'Play original files'), ('share_play', '分享播放', 'Play shares'),
            )
            lines = []
            for row in all_rows:
                caps = row['capabilities']
                actions = [eng if en else zh for key, zh, eng in features if key in caps]
                if row['provider'] == '115' and 'share_play' in caps:
                    actions.append('Offline tasks' if en else '离线任务')
                lines.append(provider_display_name(row['provider']) + ' · ' +
                             ((' / ' if en else '、').join(actions) or ('Unavailable' if en else '暂无可用操作')))
            note = ('Saved sign-in can expire. CD2 / WebDAV mounts are independent: browse an existing '
                    'mount without scanning again. Detecting a mount does not verify its account or files.'
                    if en else '已保存的登录可能过期。原生登录与 CD2 / WebDAV 挂载相互独立。'
                    '使用已有挂载无需在这里再次扫码；发现挂载不代表账号已验证或文件可读。')
            dialog.textviewer(labels[len(rows)], '\n'.join(lines) + '\n\n' + note)
            continue
        if _manage_provider(dialog, rows[choice], monitor):
            return True
