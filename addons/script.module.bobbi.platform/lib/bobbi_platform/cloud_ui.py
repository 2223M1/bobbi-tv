"""QR rendered locally; no login material sent to third-party QR services."""
from threading import Event, Lock
from bobbi_core.account_scope import validate_snapshot
from .account_dialog import failure_details, login_dialog, render_qr, offer_qr_refresh
from .cloud115 import Login, CloudError
from .environment import private_path
from .i18n import tr
from .login_flow import refresh_account_view, can_refresh_expired
from .runtime import call


class _LoginAdapter:
    """115 protocol stays separate; only the account owner can persist it."""
    def __init__(self, flow, expected, *, send=None):
        self.flow, self.expected = flow, expected
        self.send = send
        self.cancelled, self.lock, self._saved = Event(), Lock(), None

    @property
    def phase(self):
        return getattr(self.flow, 'phase', 'confirm')

    def begin(self):
        qr = self.flow.begin()
        if self.cancelled.is_set():
            self.flow.cancel()  # A late begin must not revive an abandoned token.
            return dict(state='cancelled')
        return dict(state='waiting', qr=qr)

    def poll(self):
        state, value = self.flow.poll()
        with self.lock:
            if self.cancelled.is_set():
                return dict(state='cancelled')
            if state == 'confirmed':
                self._saved = value
                return dict(state='ready')  # Credentials never enter the runner/UI result.
        if state not in ('waiting', 'scanned'):
            raise CloudError('INVALID_REPLY')
        return dict(state=state)

    def retryable(self, error):
        # The protocol claims its one-use exchange before sending it. A lost
        # exchange reply must not be replaced by another poll or exchange.
        return not getattr(self.flow, 'terminal', False)

    def commit(self):
        with self.lock:
            if self.cancelled.is_set() or self._saved is None:
                raise CloudError('QR_FINISHED')
            value = self._saved
        reply = (self.send or call)('account_install', dict(credentials=value, expected=self.expected))
        validate_snapshot(reply, authenticated=True)
        return dict(state='committed')

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            self._saved = None
        self.flow.cancel()


_refresh_account_view = refresh_account_view


def choose_client(dialog, root):
    import os
    from tempfile import NamedTemporaryFile
    from .cloud115 import CLIENTS
    from .i18n import tr
    path = root / '115-login-client.txt'
    zh = ('支付宝小程序（推荐）','微信小程序','115 Android','115 iOS','115 iPad','电视端','网页端')
    en = ('Alipay Mini Program (recommended)','WeChat Mini Program','115 Android','115 iOS','115 iPad','TV','Web')
    names = [tr(None, z, e) for z, e in zip(zh, en)]
    previous = CLIENTS[0]
    try:
        if not path.is_symlink() and path.stat().st_size <= 32:
            value = path.read_text('ascii').strip()
            if value in CLIENTS:
                previous = value
    except (OSError, UnicodeError):
        pass
    index = dialog.select(tr(None, '选择 115 扫码端类型', 'Choose 115 sign-in client'),
                          names, preselect=CLIENTS.index(previous))
    if not 0 <= index < len(CLIENTS):
        return None
    selected = CLIENTS[index]
    tmp = None
    try:
        with NamedTemporaryFile('w', encoding='ascii', dir=root, prefix='.115-client-', delete=False) as f:
            tmp = f.name
            f.write(selected)
        os.replace(tmp, path)
        tmp = None
    except OSError:
        pass  # A read-only preference store does not prevent this login.
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return selected, names[index]


def login(*, qr_only=False):
    """Keep sign-out in the 115 management entry; a named QR action skips that menu."""
    import xbmcgui
    import xbmcvfs
    dialog = xbmcgui.Dialog()
    path = private_path(xbmcvfs.translatePath, '115-os_linux.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        expected = validate_snapshot(call('account_status', {}))
    except (ValueError, OSError, RuntimeError):
        dialog.ok(tr(None, '115 暂时无法登录', '115 Sign-In Unavailable'),
                  tr(None, '请稍等片刻再试，已有账号保留。', 'Try again shortly. Your saved account is kept.'))
        return False
    if expected['authenticated'] and not qr_only:
        choice = dialog.select(tr(None, '115 分享播放', '115 Share Playback'),
                               [tr(None, '扫码切换或重新登录', 'Scan to Switch or Sign In Again'),
                                tr(None, '退出登录', 'Sign Out')])
        if choice < 0:
            return False
        if choice == 1:
            if not dialog.yesno(tr(None, '退出 115？', 'Sign Out of 115?'),
                                tr(None, '将停止此账号的播放和待处理任务，网盘文件保留。',
                                   'Stops playback and pending tasks for this account. Cloud files are kept.')):
                return False
            try:
                call('account_logout', {'expected': expected})
            except (ValueError, OSError, RuntimeError):
                dialog.ok(tr(None, '未确认退出结果', 'Sign-Out Outcome Unconfirmed'),
                          tr(None, '请重新打开账号管理查看当前状态。', 'Reopen Account Management to check current status.'))
                return False
            refresh_account_view()
            dialog.ok(tr(None, '已退出 115', 'Signed Out of 115'),
                      tr(None, '本机登录已移除，网盘文件保留。', 'Local sign-in removed. Cloud files are kept.'))
            return True

    selected = choose_client(dialog, path.parent)
    if not selected:
        return False
    app, label = selected
    while True:
        result = _login_once(path, dialog, app, label, expected)
        if result != 'refresh':
            return result


def _login_once(path, dialog, app, label, expected):
    from .login_flow import LoginFlowError
    adapter, runner_ref = _LoginAdapter(Login(app=app), expected), [None]
    expired = False
    try:
        try:
            with login_dialog(path.parent, 'bobbi-qr-', title='115 · ' + label) as (window, runner, image):
                runner_ref[0] = runner
                committed = bool(runner.run(adapter, lambda state: render_qr(window, image, state)))
            if committed:
                refresh_account_view()
                dialog.ok(tr(None, '115 登录成功', '115 Sign-In Saved'),
                          tr(None, '已保存到这台设备，可以返回选片。', 'Saved on this device. You can return to browsing.'))
                return True
        except Exception as error:
            # An IPC timeout can follow a successful atomic save. Never claim
            # unchanged state or repeat the account exchange in that case.
            code = error.code if isinstance(error, (CloudError, LoginFlowError)) else ''
            expired = can_refresh_expired(runner_ref[0], error)
            if expired:
                pass  # Close and cancel the old attempt before offering a new QR.
            elif code in ('QR_EXPIRED', 'QR_CANCELLED', 'EXPIRED') and not getattr(runner_ref[0], 'commit_sent', False):
                dialog.ok(tr(None, '已取消登录', 'Sign-In Cancelled') if code == 'QR_CANCELLED' else
                          tr(None, '二维码已过期', 'QR Code Expired'),
                          tr(None, '请重新扫码，当前账号保留。', 'Scan again. Your current account is kept.'))
            else:
                detail = (failure_details(runner_ref[0], error, '115') if runner_ref[0] is not None else
                          tr(None, '登录界面暂不可用。', 'Sign-in screen unavailable.'))
                dialog.ok(tr(None, '未确认登录结果', 'Sign-In Outcome Unconfirmed'),
                          detail + tr(None, '\n请重新打开账号管理查看状态。',
                                      '\nReopen Account Management to check current status.'))
    finally:
        adapter.cancel()
    if expired and offer_qr_refresh(dialog):
        return 'refresh'
    return False
