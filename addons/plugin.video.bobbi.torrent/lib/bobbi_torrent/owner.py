"""Use the one current bobbi owner; properties convey cancellation, never rights."""
from contextlib import contextmanager
import hashlib
import json
import math
import re

from .backend import BackendError, MAX_DIAGNOSTIC_NUMBER


class Owner:
    def __init__(self, request_id, protocol=None, window=None, monitor=None, *, prepared_session=None):
        if not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{32}', request_id):
            raise BackendError('TORRENT_REQUEST_INVALID', 'invalid_request')
        if window is None or monitor is None:
            import xbmc
            import xbmcgui
            window = window or xbmcgui.Window(10000)
            monitor = monitor or xbmc.Monitor()
        self.request_id, self.protocol = request_id, protocol
        self.window, self.monitor = window, monitor
        self.failure_attempted = False
        self.cancel_probe = lambda: False
        self._dialog = None
        self._show_dialog = False
        self.force_picker = False
        self.ready_probe = None
        self.prepared_session = prepared_session

    def prepared_source_ready(self, request, info_hash, file, deadline):
        if 'ready_context' not in request or self.prepared_session is None:
            return False
        self.active()
        try:
            from bobbi_core.prepared_retry import ReadyProbe, decode_context
            if self.ready_probe is None:
                self.ready_probe = ReadyProbe(decode_context(request['ready_context'], self.request_id),
                                              verify=self.prepared_session.verified_entry)
            ready = self.ready_probe.poll(info_hash, file, self.cancelled, deadline)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            ready = False  # Optional lookup failure leaves ordinary buffering intact.
        self.active()  # Cancellation or a new selection always wins the poll.
        return ready

    def cancelled(self):
        return (self.monitor.abortRequested() or self.cancel_probe()
            or (self.window.getProperty('bobbi.portable_selection') or self.window.getProperty('bobbi_active_player_session')) != self.request_id
            or self.window.getProperty('bobbi_cinema_cancel') == self.request_id)

    def active(self):
        if self.monitor.abortRequested():
            raise BackendError('TORRENT_ABORTED', 'aborted')
        if self.cancel_probe() or (self._dialog is not None and self._dialog.iscanceled()):
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        if self.window.getProperty('bobbi_cinema_cancel') == self.request_id:
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        if (self.window.getProperty('bobbi.portable_selection') or self.window.getProperty('bobbi_active_player_session')) != self.request_id:
            raise BackendError('TORRENT_SUPERSEDED', 'superseded')
        if self.protocol is None:
            raise BackendError('TORRENT_OWNER_UNAVAILABLE', 'superseded')
        # Window properties can cancel, only the captured stock owner can admit.
        try:
            return self.protocol.owned_state(self.request_id)
        except (OSError, RuntimeError, ValueError):
            raise BackendError('TORRENT_OWNER_UNAVAILABLE', 'superseded') from None

    def wait(self, seconds):
        try:
            finite = type(seconds) in (int, float) and math.isfinite(seconds)
        except OverflowError:
            finite = False
        if not finite:
            raise BackendError('TORRENT_WAIT_INVALID', 'invalid_request')
        # Kodi treats zero/negative timeouts as an unbounded wait. A deadline
        # can expire between the resolver's last check and this call; let the
        # original loop report that timeout after checking current ownership.
        if seconds > 0 and self.monitor.waitForAbort(seconds):
            raise BackendError('TORRENT_ABORTED', 'aborted')
        self.active()

    @contextmanager
    def show_progress(self):
        """Only inline stock resolution owns a modal, never a second player."""
        self._show_dialog = True
        try:
            self._paint('download', 0)
            yield
        finally:
            self._show_dialog = False
            self._close_progress()

    def _close_progress(self):
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.close()

    def _paint(self, phase, percent):
        if not self._show_dialog:
            return
        import xbmcgui
        messages = {
            'download': (32006, '正在连接 BT 后台', 'Connecting to BT backend'),
            'metadata': (32007, '正在读取文件列表', 'Reading file list'),
            'buffering': (32008, '正在缓冲所选文件', 'Buffering selected file'),
        }
        message = _tr(*messages[phase])
        if self._dialog is None:
            self._dialog = xbmcgui.DialogProgress()
            self._dialog.create(_tr(32009, '正在准备片源', 'Preparing source'), message)
        self._dialog.update(max(0, min(100, int(percent))), message)

    def progress(self, phase, percent=0):
        self.active()
        self._paint(phase, percent)
        self.window.setProperty('bobbi_cinema_progress', json.dumps(dict(
            session=self.request_id, request_id=self.request_id,
            phase=phase, percent=max(0, min(100, int(percent))))))

    def selected(self, info_hash, file, final_url=None):
        self.active()
        payload = dict(session=self.request_id, request_id=self.request_id,
            source_info_hash=info_hash, torrent_file_id=file['id'],
            torrent_path=file['path'], torrent_file_bytes=file['length'])
        name = 'bobbi_cinema_preparation_target'
        if final_url is not None:
            payload['url_sha256'] = hashlib.sha256(final_url.encode('utf-8')).hexdigest()
            name = 'bobbi_cinema_target'
        self.window.setProperty(name, json.dumps(payload))

    def diagnostic(self, detail):
        import xbmc
        from .entry import failure_log
        xbmc.log(failure_log(BackendError('TORRENT_STAGE_OBSERVED', diagnostic=detail),
                            self.request_id), xbmc.LOGINFO)

    @staticmethod
    def cache_chunk_size():
        import xbmc
        try:
            reply = json.loads(xbmc.executeJSONRPC(json.dumps(dict(jsonrpc='2.0', id=1,
                method='Settings.GetSettingValue', params={'setting':'filecache.chunksize'}))))
            return reply['result']['value']
        except (ValueError, TypeError, KeyError, RuntimeError):
            return None

    def wait_for_buffer(self, detail):
        import xbmcgui
        self.active()
        self.diagnostic(dict(detail, stage='buffering'))
        speed = detail.get('download_bps')
        rate = ('{:,} B/s'.format(speed) if type(speed) is int
                and 0 <= speed <= MAX_DIAGNOSTIC_NUMBER else _tr(32000, '未知', 'unknown'))
        self._close_progress()
        answer = xbmcgui.Dialog().yesno(
            _tr(32001, 'BT 下载较慢', 'Slow BT Buffering'),
            _tr(32002,
                '所选视频仍在缓冲，是否再等一轮？\n种子总下载速度 %s，不代表当前视频的速度。\n等待期间不换片源、不降画质。',
                'Selected video is still buffering. Wait another round?\nTotal swarm speed %s (not exact file rate).\nSource and quality are never changed while waiting.') % rate,
            nolabel=_tr(32003, '返回选源', 'Back to Sources'),
            yeslabel=_tr(32004, '继续等待', 'Keep Waiting'),
            autoclose=30000,
        )
        self.active()  # A newer selection/stop while the dialog was up wins.
        return answer

    def choose_file(self, files):
        import xbmcgui
        from bobbi_core.torrent_startup import FILE_CHOICE_SECONDS
        self.active()
        # No preselection or timeout default. A choice means this file only,
        # never an assertion that its release/episode has been auto-verified.
        self._close_progress()
        choice = xbmcgui.Dialog().select(
            _tr(32005, '请选择正片文件（本次不自动续播）', 'Select Main Feature File (No Auto-Continue)'),
            ['%s  ·  %.2f GiB' % (f['path'].replace('[', '［').replace(']', '］'),
                                  f['length'] / 1024**3) for f in files], autoclose=FILE_CHOICE_SECONDS * 1000)
        self.active()
        return dict(files[choice]) if type(choice) is int and 0 <= choice < len(files) else None

    def bind(self, item, info_hash, file, url, resolution, file_evidence='AUTO_VERIFIED_FILE'):
        self.active()
        paths = self.protocol.register(dict(info_hash=info_hash, file=file, url=url,
                                            resolution=resolution, file_evidence=file_evidence))
        self.active()
        item.setProperty('bobbi.standard.request', self.request_id)
        tag = item.getVideoInfoTag()
        if hasattr(tag, 'setUniqueID'):
            tag.setUniqueID(self.request_id, 'bobbi_request')
        if paths:
            item.setSubtitles(paths[:4])

    def failure(self, category):
        if self.failure_attempted or self.protocol is None:
            return False
        self.failure_attempted = True
        try:
            return self.protocol.cancel()
        except (OSError, RuntimeError, ValueError):
            return False  # An old result cannot retire a new request.


def _tr(msg_id, zh_text, en_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(msg_id, zh_text, en_text, addon_id='plugin.video.bobbi.torrent')
    except Exception:
        return zh_text
