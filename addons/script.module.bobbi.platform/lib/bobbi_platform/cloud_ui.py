"""QR rendered locally; no login material sent to third-party QR services."""
from threading import Event, Lock
from bobbi_core.account_scope import validate_snapshot
from .account_dialog import failure_details, login_dialog, render_qr
from .cloud115 import Login, CloudError
from .environment import private_path
from .login_flow import refresh_account_view
from .runtime import call


class _LoginAdapter:
    """115 protocol stays separate; only the account owner can persist it."""
    def __init__(self, flow, expected):
        self.flow, self.expected = flow, expected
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
        reply = call('account_install', dict(credentials=value, expected=self.expected))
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


def login():
    import xbmcgui
    import xbmcvfs
    dialog = xbmcgui.Dialog()
    path = private_path(xbmcvfs.translatePath, '115-os_linux.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        expected = validate_snapshot(call('account_status', {}))
    except (ValueError, OSError, RuntimeError):
        dialog.ok('115 暂时无法登录', '请稍等片刻再试，已有账号保留。')
        return False
    if expected['authenticated']:
        choice = dialog.select('115 分享播放', ['扫码切换或重新登录', '退出登录'])
        if choice < 0:
            return False
        if choice == 1:
            if not dialog.yesno('退出 115？', '将停止此账号的播放和待处理任务，网盘文件保留。'):
                return False
            try:
                call('account_logout', {'expected': expected})
            except (ValueError, OSError, RuntimeError):
                dialog.ok('未确认退出结果', '请重新打开账号管理查看当前状态。')
                return False
            refresh_account_view()
            dialog.ok('已退出 115', '本机登录已移除，网盘文件保留。')
            return True

    from .login_flow import LoginFlowError
    selected = choose_client(dialog, path.parent)
    if not selected:
        return False
    app, label = selected
    adapter, runner_ref = _LoginAdapter(Login(app=app), expected), [None]
    try:
        try:
            with login_dialog(path.parent, 'bobbi-qr-', title='115 · ' + label) as (window, runner, image):
                runner_ref[0] = runner
                committed = bool(runner.run(adapter, lambda state: render_qr(window, image, state)))
            if committed:
                refresh_account_view()
                dialog.ok('115 登录成功', '已保存到这台设备，可以返回选片。')
                return True
        except Exception as error:
            # An IPC timeout can follow a successful atomic save. Never claim
            # unchanged state or repeat the account exchange in that case.
            code = error.code if isinstance(error, (CloudError, LoginFlowError)) else ''
            if code in ('QR_EXPIRED', 'QR_CANCELLED', 'EXPIRED'):
                dialog.ok('已取消登录' if code == 'QR_CANCELLED' else '二维码已过期',
                          '请重新扫码，当前账号保留。')
            else:
                detail = failure_details(runner_ref[0], error, '115') if runner_ref[0] is not None else '登录界面暂不可用。'
                dialog.ok('未确认登录结果', detail + '\n请重新打开账号管理查看状态。')
    finally:
        adapter.cancel()
    return False
