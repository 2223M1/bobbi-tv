"""Shared login presentation; protocols and account authority stay separate."""
from contextlib import contextmanager
from functools import partial
from uuid import uuid4


def _tr(msg_id, zh_text, en_text):
    from .i18n import tr
    return tr(msg_id, zh_text, en_text)


class ProfileDialog:
    """A native dialog answer belongs to the profile that opened the menu.

    Modal Kodi calls can span a profile switch. Check before displaying old
    data and again before returning any answer, including cancellation. Keep
    the same binding through nested menus so returning to A cannot revive it.
    """

    def __init__(self, dialog, binding):
        self._dialog = dialog
        self.binding = binding

    def ask(self, prompt, *args, **kwargs):
        self.binding.require_current()
        result = prompt(*args, **kwargs)
        self.binding.require_current()
        return result

    def __getattr__(self, name):
        return partial(self.ask, getattr(self._dialog, name))


def profile_dialog(dialog, binding=None):
    from .paths import ProfileBinding
    if isinstance(dialog, ProfileDialog):
        dialog.binding.require_current()
        return dialog
    return ProfileDialog(dialog, binding or ProfileBinding())


def select_returning(dialog, heading, labels, keys, previous):
    """Focus the entry the user opened, even if rows were inserted or renamed."""
    if previous in keys:
        # Kodi Dialog.select: autoclose=0, preselect=current index.
        return dialog.select(heading, labels, 0, keys.index(previous))
    return dialog.select(heading, labels)


def safe_close(window):
    """A dismissed Kodi control must not change an acknowledged login outcome."""
    if window is not None:
        try:
            window.close()
        except RuntimeError:
            pass  # Kodi may already have disposed this window's controls.


def scan(window, runner, image, make_login, *, change_client=None):
    """One visible sheet. Only a fresh, independent attempt may replace the QR."""
    from .login_flow import LoginRunner, can_refresh_expired
    monitor = runner.monitor
    auto_refresh = True
    if change_client:
        window.switch_client = True
        if hasattr(window, 'show_switch'):
            window.show_switch()
    while not window.cancelled and not monitor.abortRequested():
        window.qr_command = None
        adapter, release = make_login()
        committed = False
        try:
            try:
                committed = runner.run(adapter, lambda state: render_qr(window, image, state))
            except Exception as exc:
                if not can_refresh_expired(runner, exc):
                    raise
                if auto_refresh:
                    auto_refresh = False
                    window.qr_command = 'refresh'
                else:
                    window.set_status(_tr(None, '二维码已过期，请刷新', 'QR code expired. Refresh to try again.'))
                    return False
        finally:
            if not committed or hasattr(adapter, 'cancel'):
                release()
        if committed:
            return not window.cancelled
        if runner.commit_sent or window.cancelled or monitor.abortRequested() or not window.qr_command:
            return False
        if window.qr_command == 'switch' and change_client:
            change_client(window)
        if hasattr(window, 'set_image'):
            window.set_image('')
        image = image.with_name('login-' + uuid4().hex + '.png')
        runner = LoginRunner(window, monitor)
    return False


@contextmanager
def login_dialog(root, prefix, title=None, instruction=None, monitor=None):
    """Single QR window and temporary image lifecycle; protocols and commits stay with callers."""
    from pathlib import Path
    import tempfile
    import xbmc
    from .login_flow import LoginRunner
    if title is None:
        title = _tr(32000, '登录 115 分享播放', 'Sign in to 115 Share Playback')
    if instruction is None:
        instruction = _tr(32001, '用「115 生活」App 扫码', 'Scan with the 115 Life app')
    Path(root).mkdir(parents=True, exist_ok=True)
    monitor = monitor or xbmc.Monitor()
    with tempfile.TemporaryDirectory(prefix=prefix, dir=str(root)) as directory:
        # Kodi may keep a texture after the previous login dialog closes.
        image = Path(directory) / ('login-' + uuid4().hex + '.png')
        window = None
        try:
            window = create('', title, instruction)
            window.message = _tr(32002, '正在准备二维码，可按返回取消。', 'Preparing QR code; press Back to cancel.')
            window.show()
            runner = LoginRunner(window, monitor)
            yield window, runner, image
        finally:
            safe_close(window)


def render_qr(window, image, state):
    """Only the UI thread writes the temporary image and touches Kodi controls."""
    import base64
    from .pan_accounts import PanError
    from .qr import write_png
    if type(state.get('qr')) is str:
        write_png(state['qr'], image, scale=10, border=4, micro=False)
    elif type(state.get('qr_png')) is str and len(state['qr_png']) <= 10924:
        raw = base64.b64decode(state['qr_png'], validate=True)
        if not raw.startswith(b'\x89PNG\r\n\x1a\n') or len(raw) > 8192:
            raise PanError('PAN_QR_IMAGE_INVALID')
        image.write_bytes(raw)
    else:
        raise PanError('PAN_QR_UNAVAILABLE')
    window.set_image(image)


def failure_details(runner, error, provider):
    """Fixed local categories only; never log exception text or credentials."""
    from .pan_accounts import NAMES
    value = runner.diagnostic(error)
    provider = provider if provider in NAMES else 'unknown'
    phase_map = {
        'prepare': (32005, '准备二维码', 'Preparing QR code'),
        'confirm': (32006, '等待手机确认', 'Waiting for phone confirmation'),
        'exchange': (32007, '获取登录信息', 'Fetching sign-in token'),
        'identity': (32008, '核验登录信息', 'Verifying account identity'),
        'commit': (32009, '保存登录', 'Saving sign-in'),
        'complete': (32010, '完成', 'Completed'),
        'cancelled': (32011, '已取消', 'Cancelled'),
    }
    phase = _tr(*phase_map.get(value['phase'], (32012, '登录', 'Sign-in')))
    try:
        import xbmc
        xbmc.log('[Bobbi login] provider=%s phase=%s code=%s commit_sent=%s commit_ack=%s' %
            (provider, value['phase'], value['code'], value['commit_sent'], value['commit_acknowledged']),
            xbmc.LOGWARNING)
    except (ImportError, AttributeError, RuntimeError):
        pass
    if value['commit_sent']:
        return _tr(None, '保存超时，请刷新查看', 'Refresh to check your sign-in.')
    return _tr(None, '%s失败，请重试', '%s failed. Try again.') % phase


def create(image, title=None, instruction=None):
    import xbmc
    import xbmcaddon
    import xbmcgui
    resolved_title = _tr(32000, '登录 115 分享播放', 'Sign in to 115 Share Playback') if title is None else title
    resolved_instruction = _tr(32001, '用「115 生活」App 扫码', 'Scan with the 115 Life app') if instruction is None else instruction

    class AccountQR(xbmcgui.WindowXMLDialog):
        def onInit(self):
            from .i18n import set_window_labels
            set_window_labels(self, 'script.module.bobbi.platform', (32116,))
            cinema = xbmc.getSkinDir() == 'skin.bobbi.cinema'
            self.getControl(100).setLabel(self.title, font='Head40' if cinema else 'font24')
            self.getControl(102).setLabel(resolved_instruction, font='Head34' if cinema else 'font24')
            # Kodi may deliver onInit after the asynchronous QR request has
            # already published its image. Never restore the initial blank.
            self.getControl(101).setImage(self.image, False)
            self.getControl(103).setLabel(self.message, font='Body26' if cinema else 'font20')
            self.getControl(9001).setLabel(_tr(32003, '取消', 'Cancel'), font='Button28' if cinema else 'font20')
            self.getControl(9002).setLabel(_tr(None, '刷新二维码', 'Refresh code'))
            self.getControl(9003).setLabel(_tr(None, '切换扫码端', 'Change app'))
            self.show_switch()
            self.setFocusId(9001)

        def show_switch(self):
            try:
                self.getControl(9003).setVisible(self.switch_client)
            except RuntimeError:
                pass

        def set_title(self, value):
            self.title = value
            try:
                self.getControl(100).setLabel(value)
            except RuntimeError:
                pass

        def set_status(self, value):
            self.message = value
            try:
                self.getControl(103).setLabel(value)
            except RuntimeError:
                pass  # onInit applies the saved state when controls exist.

        def set_image(self, value):
            self.image = str(value)
            try:
                self.getControl(101).setImage(self.image, False)
            except RuntimeError:
                pass

        def onClick(self, control_id):
            if control_id == 9002 or control_id == 9003 and self.switch_client:
                self.qr_command = 'refresh' if control_id == 9002 else 'switch'
            elif control_id == 9001:
                self.cancelled = True
                self.close()

        def onAction(self, action):
            if action.getId() in (9, 10, 13, 92, 216):
                self.cancelled = True
                self.close()

    window = AccountQR('account-login.xml',
        xbmcaddon.Addon('script.module.bobbi.platform').getAddonInfo('path'), 'Default', '1080i')
    window.cancelled = window.switch_client = False
    window.qr_command = None
    window.title = resolved_title
    window.image = str(image)
    window.message = _tr(32004, '请在手机上确认登录。', 'Confirm sign-in on your phone.')
    return window
