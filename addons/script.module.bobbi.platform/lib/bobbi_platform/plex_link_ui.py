"""Kodi side of Plex linking. Only the host sees account and PMS tokens."""
import time
from uuid import uuid4

from .i18n import action_labels, tr
from .pan_accounts import PanError
from .runtime import bind_call
from .source_library_ui import operation


def _t(zh, en):
    return tr(None, zh, en)


def link(dialog, store, previous, current, address, discovered, *, quick):
    import xbmcgui
    from .pan_ui import _failure
    from .private_input import keyboard_input_allowed

    attempt = uuid4().hex
    send, saving = None, False

    def request(step, **values):
        current()
        result = send('pan_plex_link', dict(attempt=attempt, step=step, **values), timeout=26 if step == 'poll' else 17)
        current()
        return result

    def wait(deadline, cancelled):
        while time.monotonic() < deadline:
            for _ in range(10):
                if cancelled():
                    return None
                time.sleep(.1)
            reply = request('poll')
            if not reply.get('waiting'):
                return reply
        raise PanError('PAN_QR_EXPIRED')

    try:
        current()
        send = bind_call(store.path.parent / 'runtime.json')
        _, binding = store.server_binding('plex')
        old, generation = store.source_snapshot(previous.id) if previous else (None, None)
        if old != previous:
            raise PanError('PAN_ACCOUNT_CHANGED')
        pin = operation(lambda *_: request('start', source_id=old.id if old else None, generation=generation,
                        binding=list(binding), address=address, discovered_id=discovered.identity if discovered else ''),
                        heading='Plex', message_text=_t('正在获取登录短码…', 'Requesting a TV code…'))
        if not pin:
            return False
        prompt = _t('请在手机打开 plex.tv/link，输入电视短码', 'Open plex.tv/link on your phone and enter the code')
        result = operation(wait, heading='Plex', message_text=prompt + '\n[B]' + pin['code'] + '[/B]',
                           timeout=pin['expires'] + 2)
        if not result:
            return False
        users = result['users']
        labels = [u['name'] + (' · PIN' if u['protected'] else '') for u in users]
        selected = 0 if len(users) == 1 else dialog.select(_t('选择 Plex 用户', 'Choose a Plex user'), labels)
        if not 0 <= selected < len(users):
            return False
        secret = ''
        if users[selected]['protected']:
            current()
            if not keyboard_input_allowed():
                dialog.ok('Plex', _t('请关闭 Kodi 调试日志后再输入 PIN。', 'Turn off Kodi debug logging before entering your PIN.'))
                return False
            secret = dialog.input(users[selected]['name'] + ' · PIN', option=xbmcgui.ALPHANUM_HIDE_INPUT)
            if not secret:
                return False
        result = operation(lambda *_: request('user', index=selected, pin=secret), heading='Plex',
                           message_text=_t('正在查找此用户的服务器…', 'Finding servers for this user…'))
        if not result:
            return False
        servers = result['servers']
        labels = [s['name'] + ' · ' + s['address'] for s in servers]
        selected = 0 if len(servers) == 1 else dialog.select(_t('选择 Plex 服务器', 'Choose a Plex server'), labels)
        if not 0 <= selected < len(servers):
            return False
        target = servers[selected]
        name = old.name if old else target['name']
        if not quick:
            name = dialog.input(_t('服务器显示名称', 'Server display name'), defaultt=name)
            if not name:
                return False
        message = labels[selected] + '\n' + _t(
            '当前 Kodi 档案将保存此用户的服务器登录并同步播放进度。', 'This Kodi profile will retain server access for this user and sync progress.')
        if target['address'].startswith('http:'):
            message += _t('\nHTTP 没有加密，请只在可信局域网使用。', '\nHTTP is unencrypted. Use it only on a trusted LAN.')
        if not dialog.yesno(_t('连接并保存 Plex？', 'Connect and save Plex?'), message,
                            *action_labels('连接', 'Connect')):
            return False
        result = operation(lambda *_: request('probe', index=selected, name=name),
                           heading='Plex', message_text=_t('正在核对服务器和片库权限…', 'Verifying the server and library access…'))
        if not result or not result.get('verified'):
            return False
        current()
        saving = True
        if not request('save').get('saved'):
            raise PanError('PAN_LOGIN_NOT_READY')
        dialog.ok('Plex', _t('已连接。打开“资料库”即可浏览和播放。', 'Connected. Open Library to browse and play.'))
        return True
    except (OSError, ValueError, RuntimeError) as error:
        if saving:
            message = _t('未收到保存回执，请在服务器列表核对当前账号。', 'Save was not confirmed. Check the active account in Servers.')
        elif str(error) in ('PAN_ATTEMPT_EXPIRED', 'PAN_QR_EXPIRED'):
            message = _t('登录短码已失效。重新打开 Plex 获取新短码。', 'The code expired. Reopen Plex to request another one.')
        elif str(error) in ('PAN_SERVER_FORBIDDEN', 'PAN_CREDENTIALS_INVALID'):
            message = _t('请核对所选用户的 PIN 和服务器权限。', 'Check this user’s PIN and server permissions.')
        elif str(error) in ('PAN_ACCOUNT_CHANGED', 'PAN_ACCOUNT_ID_INVALID'):
            message = _t('服务器或账号发生变化，请重新选择。', 'The server or user changed. Choose again.')
        elif str(error) == 'PAN_SERVER_NOT_FOUND':
            message = _t('此用户没有可用的直连服务器，请核对地址和共享权限。', 'No matching direct connection. Check the address and sharing permissions.')
        else:
            message = _failure(error)
        dialog.ok('Plex', message)
        return False
    finally:
        if send and not saving:
            try:
                send('pan_plex_link', dict(attempt=attempt, step='cancel'), timeout=.5)
            except (OSError, ValueError, RuntimeError):
                pass
