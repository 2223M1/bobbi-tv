"""One TV-approved, profile-bound LAN session for each file drop or catalog review."""
from contextlib import suppress
import re
from threading import Event, Thread
from uuid import uuid4

from bobbi_core.typed_ref import KINDS as PATH_KINDS
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.i18n import tr
from bobbi_platform.qr import write_png
from lib.gui.qr_progress_dialog import QRProgressDialog
from lib.services.webserver import PhoneServer, get_local_ip
from lib.utils.kodi.utils import ADDON_PATH, translation


_SERVER_PORT = 8081
_FMT_RE = re.compile(r'%[sdif%]')


def _tr(po_id, zh_text):
    val = translation(po_id)
    if isinstance(val, str) and val and val != str(po_id):
        if _FMT_RE.findall(val) == _FMT_RE.findall(zh_text):
            return val
    return zh_text


class CompanionDrop:
    """Create a listener only for the lifetime of the authorised modal dialog."""

    def __init__(self):
        self.binding = ProfileBinding()

    def present(self, dialog, expected, scopes, title, *, review=None, current=None):
        from lib.services.phone_management import PhoneManagement
        self.binding.require_current()
        ip = get_local_ip()
        if not ip:
            dialog.ok(_tr(91279, '手机管理暂不可用'), tr(None,
                      '请将电视和手机接入同一家庭局域网后再试。',
                      'Connect your phone and TV to the same home network and try again.'))
            return None
        manager = PhoneManagement(expected, f'http://{ip}:{_SERVER_PORT}', scopes=scopes,
                                  profile_binding=self.binding, target_current=current)
        server = PhoneServer(port=_SERVER_PORT, phone_management=manager)
        server.start()
        if not server.is_running:
            manager.revoke()
            dialog.ok(_tr(91279, '手机管理暂不可用'), _tr(91280, '端口可能已被使用，请关闭原手机管理窗口后重试。'))
            return None
        done = Event()
        qr_path = self.binding.root('plugin.video.bobbi') / ('drop-' + uuid4().hex + '.png')
        try:
            write_png(manager.pairing_url, qr_path)
            qr = QRProgressDialog('qr_dialog.xml', ADDON_PATH)
            if review:
                qr.button_label = _tr(91957, '核对上传')
                qr.on_review = lambda: review(manager, qr)
            qr.setup(title=title, qr_code=str(qr_path), url=manager.origin + '/manage',
                     user_code='', is_debrid=False, custom_message=tr(None,
                         '在同一家庭网络中用手机扫码。授权最多 15 分钟，关闭此窗口即撤销。',
                         'Scan on the same home network. Access ends after 15 minutes or when you close this window.'))

            def watch():
                while not done.wait(.25):
                    live = manager.active()
                    if not live or manager.committed_subtitle is not None:
                        with suppress(RuntimeError):
                            qr.close()
                        if not live:
                            server.stop()
                        return

            self.binding.require_current()
            watcher = Thread(target=watch, name='bobbi-companion-drop', daemon=True)
            watcher.start()
            try:
                qr.doModal()
            finally:
                done.set()
                watcher.join()
                qr.on_review = None
            if not manager.active():
                return None
            if current and getattr(qr, 'iscanceled', False):
                manager.discard_committed_subtitle()
                return None
            return manager
        except Exception:
            manager.discard_committed_subtitle()
            manager.reject_committed_import()
            raise
        finally:
            server.stop()
            with suppress(OSError):
                qr_path.unlink(missing_ok=True)


def receive_subtitle(window, source):
    """Grant one selected file one subtitle. Never publish its locator to the phone."""
    import xbmcgui
    from bobbi_core.source_candidates import candidate_key
    from lib.cinema.source_facets import plain_label
    from lib.services.phone_management import SUBTITLE_UPLOAD_SCOPES
    from lib.utils.kodi.utils import get_property

    dialog = xbmcgui.Dialog()
    try:
        drop = CompanionDrop()
        key = candidate_key(source)
        selection = getattr(window, "source_session", None)
        session = get_property('bobbi_active_player_session')
        prepared = getattr(window, 'prepared_session', None)
        account = prepared.account if prepared is not None else None
        target = uuid4().hex

        def current():
            return (not getattr(window, '_selection_locked', False)
                    and get_property('bobbi_active_player_session') == session
                    and (account is None or prepared.account_current(account))
                    and getattr(window, 'source_session', None) is selection
                    and not getattr(selection, 'cancelled', False)
                    and candidate_key(source) == key and drop.binding.is_current())

        title = plain_label(getattr(source, 'title', ''))[:160]
        if '://' in title or 'magnet:' in title.lower():
            title = ''
        if not current():
            return None
        manager = drop.present(dialog, dict(local_scope='subtitle_upload', target_id=target,
                               source_key=key, title=title), SUBTITLE_UPLOAD_SCOPES,
                               translation(90748), current=current)
        if manager:
            item = manager.consume_committed_subtitle(target, key)
            return item and item['path']
    except (ValueError, RuntimeError, OSError, TypeError):
        dialog.ok(_tr(91286, '手机上传暂不可用'), translation(90744))
    return None


def catalog_manage_phone(expected):
    """Explicit optional TV approval; close QR dialog to revoke the session."""
    import xbmcgui
    from lib.services.phone_management import SCOPES
    dialog = xbmcgui.Dialog()
    drop = CompanionDrop()
    mounted = expected.get('reference_kind') in PATH_KINDS
    description = (
        _tr(91269, '仅授权此已登记本地来源及其 namespace，不授权其他挂载或网盘账号。\n来源：%s\n范围：%s\n')
        % (expected['source_id'], expected['namespace'])
    ) if mounted else _tr(91270, '仅授权当前原生网盘账号。\n')
    if not dialog.yesno(
        _tr(91271, '允许手机管理当前片库？'),
        description + _tr(
            91272,
            '仅在可信局域网使用。扫码者可查看所选片库的索引、整理作品和取消扫描，不能读取网盘登录信息。播放控制请使用 Kodi 遥控器。'
            '授权最多 15 分钟，关闭二维码窗口立即撤销。后台扫描会继续。',
        ),
    ):
        return False
    return drop.present(dialog, expected, SCOPES, _tr(91281, '手机片库管理 · 关闭即撤销')) is not None


def _review_phone_catalog(dialog, binding, committed, manager=None):
    from contextlib import closing
    import xbmc, xbmcvfs
    from bobbi_platform.source_setup import personal_source
    from bobbi_core.library_contract import LibraryError
    from bobbi_platform import library_ui
    from bobbi_platform.catalog_transfer import import_source, snapshot
    uid = committed['upload_id']
    def finish(state):
        return manager.finish_import_review(uid, state) if manager else state
    try:
        binding.require_current()
        if not committed.get('raw_bytes'):
            raise LibraryError(committed['diagnosis']['error_code'])
        source = personal_source(committed['raw_bytes'], committed['file_name'], committed.get('origin', ''))
        with closing(library_ui.registry(xbmcvfs.translatePath)) as store:
            expected = snapshot(store, source.id)
            if expected[0] is not None and expected[0].kind != 'catalog':
                raise LibraryError('CATALOG_AUTHORITY_CHANGED')
            apply = (lambda write: manager.finish_import_review(uid, 'saved', write) == 'saved') if manager else None
            if not import_source(dialog, store, source, expected, binding.require_current, apply=apply):
                return finish('unchanged' if expected[0] == source else 'declined')
        xbmc.executebuiltin('Container.Refresh')
        return 'saved'
    except (ValueError, OSError, RuntimeError) as exc:
        dialog.ok(_tr(91288, '片库未更改'), library_ui.message(exc))
        return finish('failed')


def _review_phone_import(dialog, binding, committed, manager=None):
    """Use the same TV preview for paired review and the legacy QR-close handoff."""
    from contextlib import closing
    import xbmc, xbmcvfs
    from bobbi_platform import library_ui, t4_ui
    from lib.services.phone_management import PhoneError

    diag = committed['diagnosis']
    if diag.get('personal_catalog'):
        return _review_phone_catalog(dialog, binding, committed, manager)

    def finish(state, write=None):
        if manager:
            return manager.finish_import_review(committed['upload_id'], state, write)
        if write:
            write()
        return state

    def services():
        binding.require_current()
        with closing(library_ui.registry(xbmcvfs.translatePath)) as store:
            return t4_ui.saved_services(store)

    try:
        binding.require_current()
        raw = committed.get('raw_bytes')
        base = committed.get('base_url') or ''
        prepared = t4_ui.prepare_import(dialog, raw, base, diag,
                                        addresses=committed.get('addresses'), services=services)
        if not prepared:
            return finish('declined' if diag.get('ok') else 'failed')
        parsed, location, diag, _ = prepared
        binding.require_current()
        with closing(library_ui.registry(xbmcvfs.translatePath)) as store:
            expected = t4_ui.import_snapshot(store, location, parsed)
            if not t4_ui.confirm_import(dialog, parsed, diag, expected[0]):
                return finish('declined')

            def write():
                binding.require_current()
                store.save(parsed.source(location, expected[0]), expected_snapshot=expected)

            result = finish('saved', write)
    except PhoneError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        dialog.ok(_tr(91288, '片库未更改'), library_ui.message(exc))
        return finish('failed')
    if result == 'saved':
        xbmc.executebuiltin('Container.Refresh')
        if not manager:
            dialog.ok(_tr(91299, 'TVBox 站点已保存'), _tr(91550, '打开“资料库”可按站点浏览与搜索。'))
    return result


def source_import_manage_phone(params):
    """Paired phone upload for TVBox and personal catalogs with TV-side final confirmation."""
    import xbmc
    import xbmcgui
    import xbmcvfs
    from bobbi_platform import library_ui, server_ui
    from lib.services.phone_management import PhoneError, SOURCE_IMPORT_SCOPES

    dialog = xbmcgui.Dialog()
    drop = CompanionDrop()
    if not dialog.yesno(
        _tr(91284, '允许手机上传文件？'),
        _tr(
            91285,
            '仅允许在可信局域网内上传片库或订阅文件。请在电视上核对。粘贴地址请用 Kodi 遥控器键盘。关闭二维码即结束授权。',
        ),
    ):
        return False

    binding = drop.binding
    reviewed = []

    def review(manager, qr):
        try:
            committed = manager.review_import()
            if not committed:
                if reviewed:
                    return False
                dialog.notification(_tr(91957, '核对上传'), _tr(91958, '等待手机发送片库或订阅文件。'))
                return True
            state = _review_phone_import(dialog, binding, committed, manager)
            reviewed.append(state)
            qr.getControl(12001).setLabel(_tr(91959, '已保存到电视') if state == 'saved' else
                                         _tr(91960, '电视片库未更改'))
            qr.getControl(12003).setLabel(_tr(91961, '完成'))
            return True
        except PhoneError:
            manager.reject_committed_import()
            return False

    try:
        manager = drop.present(dialog, {'local_scope': 'source_import'}, SOURCE_IMPORT_SCOPES,
                               _tr(91962, '手机上传 · 在电视核对'), review=review)
    except (ValueError, OSError, RuntimeError):
        dialog.ok(_tr(91286, '手机上传暂不可用'), _tr(91960, '电视片库未更改'))
        return 'saved' in reviewed
    committed = manager.consume_committed_import() if manager else None
    if not committed:
        return 'saved' in reviewed

    result = _review_phone_import(dialog, binding, committed)
    diag = committed['diagnosis']
    if result == 'declined' and not diag.get('can_save'):
        if diag.get('pending_spiders'):
            nxt = dialog.select(
                _tr(91290, '后续操作建议'),
                [
                    _tr(91291, '暂不添加（保持原片库不变）'),
                    _tr(91292, '改连原生 WebDAV / AList 网盘'),
                    _tr(91293, '改连原生 Emby / Jellyfin 媒体服'),
                ],
            )
            if nxt in (1, 2):
                binding.require_current()
                store = library_ui.registry(xbmcvfs.translatePath)
                try:
                    if nxt == 1:
                        src = library_ui._network(dialog, 'webdav')
                        if src is not None and dialog.yesno(
                                _tr(91294, '添加“%s”') % src.name,
                                _tr(91295, '%s\n仅保存到本机。') % src.location):
                            binding.require_current()
                            store.save(src)
                            xbmc.executebuiltin('Container.Refresh')
                            return True
                    else:
                        if server_ui.add(dialog, store, current=binding.require_current):
                            xbmc.executebuiltin('Container.Refresh')
                            return True
                finally:
                    store.close()
    return result == 'saved' or 'saved' in reviewed
