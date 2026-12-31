"""QR rendered locally; no login material sent to third-party QR services."""
from threading import Event, Lock
from bobbi_core.account_scope import validate_snapshot
from .account_dialog import login_dialog, scan
from .cloud115 import Login, CloudError
from .environment import private_path
from .i18n import tr, toast
from .login_flow import refresh_account_view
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
        self._saved = None
        return dict(state='committed')

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            self._saved = None
        self.flow.cancel()


_refresh_account_view = refresh_account_view


def renew_offline_login(dialog, monitor, send, expected, *, selected=None, cancelled=lambda: False):
    """One attended renewal for this 115 account and the interrupted read."""
    from .account_manager import account_id
    from .pan_115_accounts import legacy_scope, projected
    from .pan_accounts import PanError, scope

    binding = dialog.binding
    previous = legacy_scope(scope(expected, '115', authenticated=True))

    class Visit:
        def abortRequested(self):
            return monitor.abortRequested() or not binding.is_current() or cancelled()

        def waitForAbort(self, delay):
            return monitor.waitForAbort(delay) or not binding.is_current() or cancelled()

    visit = Visit()

    def current():
        return (not visit.abortRequested() and projected(send('account_status', {})) == expected
                and (selected is None or selected()) and not visit.abortRequested())

    if not current():
        return False
    def install(action, body):
        # An expired cookie can still have a valid local account scope. Verify
        # the scanned UID before the sole writer sees any new credentials.
        if action != 'account_install' or body['expected'] != previous:
            raise PanError('PAN_ACCOUNT_CHANGED')
        if account_id(body['credentials']) != previous['account_id']:
            raise PanError('PAN_115_OFFLINE_WRONG_USER')
        binding.require_current()
        if not current() or window.cancelled:
            raise PanError('PAN_SELECTION_CANCELLED')
        receipt = send(action, body)
        if projected(receipt) != expected:  # A same-user renewal preserves the epoch.
            raise PanError('PAN_ACCOUNT_CHANGED')
        return receipt

    with login_dialog(binding.root(), 'bobbi-offline-qr-', '115', monitor=visit) as (window, runner, image):
        return scan_115(dialog, binding.root(), previous, window, runner, image, install) and current()


def scan_115(dialog, root, expected, window, runner, image, send):
    client = choose_client(dialog, root)

    def switch(sheet):
        nonlocal client
        client = choose_client(dialog, root, choose=True) or client

    def attempt():
        app, label = client
        if hasattr(window, 'set_title'):
            window.set_title('115 · ' + label)
        adapter = _LoginAdapter(Login(app=app), expected, send=send)
        return adapter, adapter.cancel

    return scan(window, runner, image, attempt, change_client=switch)


def choose_client(dialog, root, *, choose=False):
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
    if not choose:
        return previous, names[CLIENTS.index(previous)]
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
                  tr(None, '请稍后重试。', 'Try again later.'))
        return False
    if expected['authenticated'] and not qr_only:
        choice = dialog.select(tr(None, '115 分享播放', '115 Share Playback'),
                               [tr(None, '扫码切换或重新登录', 'Scan to Switch or Sign In Again'),
                                tr(None, '退出登录', 'Sign Out')])
        if choice < 0:
            return False
        if choice == 1:
            if not dialog.yesno(tr(None, '退出 115？', 'Sign Out of 115?'),
                                tr(None, '退出后将停止播放和待处理任务。',
                                   'Signing out stops playback and pending tasks.')):
                return False
            try:
                call('account_logout', {'expected': expected})
            except (ValueError, OSError, RuntimeError):
                dialog.ok(tr(None, '请刷新账号状态', 'Refresh account status'),
                          tr(None, '请重新打开账号管理查看当前状态。', 'Reopen Account Management to check current status.'))
                return False
            refresh_account_view()
            toast(dialog, tr(None, '已退出 115', 'Signed out of 115'))
            return True

    try:
        with login_dialog(path.parent, 'bobbi-qr-', title='115') as (window, runner, image):
            if scan_115(dialog, path.parent, expected, window, runner, image, call):
                refresh_account_view()
                toast(dialog, tr(None, '115 登录成功', 'Signed in to 115'))
                return True
    except (ValueError, OSError, RuntimeError) as error:
        if isinstance(error, CloudError) and error.code == 'QR_CANCELLED':
            toast(dialog, tr(None, '已取消登录', 'Sign-in cancelled'))
        else:
            toast(dialog, tr(None, '请刷新 115 登录状态', 'Refresh 115 sign-in status'))
    return False
