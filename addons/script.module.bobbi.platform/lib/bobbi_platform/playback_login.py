"""One attended QR attempt for the pending file, with no directory refresh."""
import time

from .i18n import tr
from .pan_115_accounts import legacy_scope, projected
from .pan_accounts import NAMES, PanError, scope


def login_share(binding, send, dialog, request, previous, *, current=lambda: True):
    result = login_for_file(binding, send, dialog, request, projected(previous), current=current)
    if result:
        account, generation = result
        return legacy_scope(account), generation


def login_for_file(binding, send, dialog, request, previous, *, original=None, current=lambda: True):
    """Only a matching commit and readback from this Host can continue playback."""
    import xbmc
    try:
        return _attempt(binding, send, dialog, request, previous, original, current)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, ImportError) as error:
        if (binding.is_current() and not xbmc.Monitor().abortRequested()
                and not (isinstance(error, PanError) and error.args == ('PAN_SELECTION_CANCELLED',))):
            dialog.ok(tr(None, '未继续播放', 'Playback Not Resumed'),
                      tr(None, '无法确认本次登录与原文件。请在网盘管理中查看账号状态。',
                         'Could not verify this sign-in and file. Check your account in Cloud Management.'))
        return None


def _attempt(binding, send, dialog, request, previous, original, current):
    import xbmc
    from .account_dialog import login_dialog, profile_dialog
    from .pan_ui import _NativeLogin, _cancel_async, provider_display_name

    previous = scope(previous)
    provider = previous['provider']
    if previous['authenticated'] or provider not in NAMES or (not original and provider != '115'):
        raise PanError('PAN_ACCOUNT_CHANGED')
    dialog = profile_dialog(dialog, binding)
    monitor = xbmc.Monitor()

    class Visit:
        def abortRequested(self):
            return monitor.abortRequested() or not binding.is_current()

        def waitForAbort(self, delay):
            return monitor.waitForAbort(delay) or not binding.is_current()

    visit = Visit()

    def checkpoint():
        if visit.abortRequested():
            raise PanError('PAN_SELECTION_CANCELLED')
        value = send('standard_playback', dict(operation='login_checkpoint'), timeout=2).get('generation')
        if type(value) is not int or value < 0 or visit.abortRequested() or not current():
            raise PanError('PAN_SELECTION_CANCELLED')
        return value

    generation = checkpoint()
    title = tr(None, '登录 %s', 'Sign in to %s') % provider_display_name(provider)
    root = binding.root()
    task = dict(provider=provider, attempt=request)
    receipt = None

    def invoke(action, body, **kwargs):
        nonlocal receipt
        binding.require_current()
        if action not in ('account_install', 'pan_login_commit'):
            result = send(action, body, **kwargs)
            if result.get('attempt') != request:
                raise PanError('PAN_REPLY_INVALID')
            return result
        if checkpoint() != generation or window.cancelled or time.monotonic() >= deadline:
            raise PanError('PAN_SELECTION_CANCELLED')
        if action == 'account_install':
            from .account_manager import account_id
            if original and account_id(body['credentials']) != original:
                raise PanError('PAN_ACCOUNT_CHANGED')
            result = send(action, body)
            receipt = projected(result)
        else:
            result = send(action, dict(body, original_account=original))
            if result.get('attempt') != request or result.get('state') != 'committed':
                raise PanError('PAN_REPLY_INVALID')
            receipt = scope(result['account'], provider, authenticated=True)
        return result

    if checkpoint() != generation:
        return None
    deadline = time.monotonic() + 180
    instruction = tr(None, '使用「%s」扫码', 'Scan with the %s app') % provider_display_name(provider)
    with login_dialog(root, 'bobbi-play-qr-', title, instruction, monitor=visit) as (window, runner, image):
        if provider == '115':
            from .cloud_ui import scan_115
            committed = scan_115(dialog, root, legacy_scope(previous), window, runner, image, invoke)
        else:
            from .account_dialog import render_qr
            committed = False
            try:
                adapter = _NativeLogin(task, previous, send=invoke)
                committed = runner.run(adapter, lambda state: render_qr(window, image, state))
            finally:
                if not committed:
                    _cancel_async('pan_login_cancel', task, send=send)
        if not committed or window.cancelled or time.monotonic() >= deadline:
            return None
    if checkpoint() != generation:
        return None
    if (not receipt or not receipt['authenticated'] or receipt['epoch'] != previous['epoch'] + 1
            or original and receipt['account_id'] != original):
        raise PanError('PAN_ACCOUNT_CHANGED')
    if provider == '115':
        live = projected(send('account_status', {}))
    else:
        row, = (r for r in send('pan_status', {})['providers'] if r['provider'] == provider)
        live = scope(row['account'], provider, authenticated=True)
    if receipt != live or visit.abortRequested() or not current():
        raise PanError('PAN_ACCOUNT_CHANGED')
    return receipt, generation
