"""Use the one current bobbi owner; properties convey cancellation, never rights."""
from contextlib import contextmanager
import hashlib
import json
import math
import re

from .backend import BackendError, MAX_DIAGNOSTIC_NUMBER
from .stock import Selection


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
        self.offline_data = None
        self.renew_115 = None
        self.torrent_policy = None
        self.ready_probe = None
        self.prepared_session = prepared_session
        if isinstance(protocol, Selection):
            protocol.bind_cancel_check(self.check_cancelled)

    def prepared_source_ready(self, request, info_hash, file, deadline):
        if self.prepared_session is None or (self.ready_probe is None and 'ready_context' not in request):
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
        try:
            self.check_cancelled()
            return False
        except BackendError:
            return True

    def bind_offline_torrent(self, info_hash, raw):
        """Only verified public v1 bytes can enable a transfer for this selected URL."""
        if not raw or not self.torrent_policy or self.torrent_policy.verified != info_hash:
            # Private torrents and redirects to magnets stay in local playback.
            self.offline_data = self.prepared_session = None
            return
        self.active()
        if self.prepared_session.account_current(self.offline_data['_account']) is not True:
            raise BackendError('TORRENT_OFFLINE_ACCOUNT_CHANGED', 'superseded')
        self.protocol.bind_offline_hash(info_hash, self.torrent_policy.release_bytes)
        self.offline_data.update(info_hash=info_hash, _offline_transport=self.protocol.source)
        self.active()

    def check_cancelled(self):
        if self.monitor.abortRequested():
            raise BackendError('TORRENT_ABORTED', 'aborted')
        if self.cancel_probe() or (self._dialog is not None and self._dialog.iscanceled()):
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        if self.window.getProperty('bobbi_cinema_cancel') == self.request_id:
            raise BackendError('TORRENT_CANCELLED', 'cancelled')
        if (self.window.getProperty('bobbi.portable_selection') or self.window.getProperty('bobbi_active_player_session')) != self.request_id:
            raise BackendError('TORRENT_SUPERSEDED', 'superseded')

    def active(self):
        self.check_cancelled()
        if self.protocol is None:
            raise BackendError('TORRENT_OWNER_UNAVAILABLE', 'superseded')
        # Window properties can cancel, only the captured stock owner can admit.
        try:
            return self.protocol.owned_state(self.request_id)
        except BackendError:
            self.check_cancelled()
            raise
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
    def show_progress(self, *, cloud=False, metainfo=False):
        """Only inline stock resolution owns a modal, never a second player."""
        self._show_dialog = True
        try:
            if cloud:
                self.progress('offline', {'state': 'lookup'})
            elif metainfo:
                self.progress('metainfo')
            else:
                self._paint('download', 0)
            yield
        finally:
            self._show_dialog = False
            self._close_progress()

    def _close_progress(self):
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.close()

    def _paint(self, phase, percent, message=None):
        if not self._show_dialog:
            return
        import xbmcgui
        messages = {
            'download': (32006, '正在连接 BT 后台', 'Connecting to BT backend'),
            'metainfo': (None, '正在核验种子文件', 'Verifying torrent file'),
            'metadata': (32007, '正在读取文件列表', 'Reading file list'),
            'buffering': (32008, '正在缓冲所选文件', 'Buffering selected file'),
            'local': (None, '正在用本机 BT 缓冲所选文件', 'Buffering the selected file via local BitTorrent'),
        }
        message = message or _tr(*messages[phase])
        if self._dialog is None:
            self._dialog = xbmcgui.DialogProgress()
            self._dialog.create(_tr(32009, '正在准备片源', 'Preparing source'), message)
        self._dialog.update(max(0, min(100, int(percent))), message)

    def progress(self, phase, percent=0):
        self.active()
        message = None
        if phase == 'offline':
            percent, message = _offline_status(percent)
        elif phase == 'buffering' and isinstance(percent, dict):
            percent, message = _buffer_status(percent)
        self._paint(phase, percent, message)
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
        from .opening import current_span
        self.active()
        self.diagnostic(dict(detail, stage='buffering'))
        span = current_span(detail)
        if detail.get('reserve_seconds'):
            message = _tr(32017,
                '当前片源的下载跟不上播放。已缓冲 %.1f MiB，继续等待最多再缓冲 %d 秒。也可返回换源。',
                'This source is slower than playback. Buffered %.1f MiB. Wait up to %d more seconds or choose another source.'
            ) % (detail['selected_opening_bytes'] / 1048576, detail['reserve_seconds'])
        elif span and detail.get('wait_reason') == 'underfed':
            from bobbi_core.torrent_startup import CONTINUE_SECONDS
            message = _tr(None,
                '片头下载较慢，已读取 %.1f MiB。可返回换源，或再等待 %d 秒。',
                'Slow start. Read %.1f MiB. Choose another source or wait %d more seconds.'
            ) % (span['bytes'] / 1048576, CONTINUE_SECONDS)
        elif span and detail.get('wait_reason') == 'stalled':
            message = _tr(32014,
                '所选视频已有 %d 秒没有收到新数据。继续等待会保留当前片源和画质。',
                'No new data for the selected video for %d seconds. Keep waiting to stay on this source and quality.'
            ) % (span['idle_ms'] // 1000)
        elif span:
            message = _tr(32015,
                '所选视频仍在缓冲，已读取 %.1f MiB。继续等待会保留当前片源和画质。',
                'Still buffering the selected video. Read %.1f MiB. Keep waiting to stay on this source and quality.'
            ) % (detail['selected_opening_bytes'] / 1048576)
        else:
            speed = detail.get('download_bps')
            rate = ('{:,} B/s'.format(speed) if type(speed) is int
                    and 0 <= speed <= MAX_DIAGNOSTIC_NUMBER else _tr(32000, '未知', 'unknown'))
            message = _tr(32002,
                '所选视频仍在缓冲，是否再等一轮？\n种子总下载速度 %s，不代表当前视频的速度。\n等待期间不换片源、不降画质。',
                'Selected video is still buffering. Wait another round?\nTotal swarm speed %s (not exact file rate).\nSource and quality are never changed while waiting.') % rate
        if detail.get('slow_limit'):
            message += '\n' + _tr(32018, '若实测仍跟不上播放，额外缓冲总计最多 %d 秒。',
                'If the file still downloads too slowly, the additional wait is capped at %d seconds.') % detail['slow_limit']
        self._close_progress()
        dialog = xbmcgui.Dialog()
        title = _tr(32001, 'BT 下载较慢', 'Slow BT Buffering')
        options = dict(nolabel=_tr(32003, '返回选源', 'Back to Sources'),
                       yeslabel=_tr(32004, '继续等待', 'Keep Waiting'), autoclose=30000)
        choose = getattr(dialog, 'yesnocustom', None)
        if callable(choose):
            answer = choose(title, message, _tr(32016, '取消播放', 'Cancel Playback'), **options)
            self.active()
            if type(answer) is int and answer == 1:
                return True
            if answer == 2:
                # Revoke only this selection. Back to Sources instead lets
                # the caller retire it and restore its existing picker.
                self.failure('cancelled')
                raise BackendError('TORRENT_CANCELLED', 'cancelled')
            raise BackendError('TORRENT_BACK_TO_SOURCES', 'cancelled')
        answer = dialog.yesno(title, message, **options)
        self.active()  # A newer selection/stop while the dialog was up wins.
        return answer

    def renew_login(self, ticket, clock, deadline):
        """Release the progress modal and keep the same selection through the QR."""
        self.check_cancelled()
        self._close_progress()

        def current():
            return clock() < deadline and self.active() == ticket

        def cancelled():
            return clock() >= deadline or self.cancelled()

        try:
            success = self.renew_115(current, cancelled)
        except BackendError:
            raise
        except (ImportError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
            self.active()
            raise BackendError('TORRENT_OFFLINE_LOGIN_FAILED', 'offline_login') from None
        if not current():
            raise BackendError('TORRENT_OFFLINE_TIMEOUT', 'offline_timeout')
        if success is not True:
            raise BackendError('TORRENT_CANCELLED', 'cancelled')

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
        registered = self.protocol.register(dict(info_hash=info_hash, file=file, url=url,
                                                 resolution=resolution, file_evidence=file_evidence))
        self.active()
        item.setProperty('bobbi.standard.request', self.request_id)
        tag = item.getVideoInfoTag()
        if hasattr(tag, 'setUniqueID'):
            tag.setUniqueID(self.request_id, 'bobbi_request')
        if registered.get('subtitles_path'):
            item.setSubtitles(registered['subtitles_path'][:4])
        if registered['url'] != url:
            item.setPath(registered['url'])
        return registered['url']

    def failure(self, category):
        if self.failure_attempted or self.protocol is None:
            return False
        self.failure_attempted = True
        try:
            return self.protocol.cancel()
        except (OSError, RuntimeError, ValueError):
            return False  # An old result cannot retire a new request.


def _speed(rate):
    return f'{rate/1048576:.2f} MiB/s' if rate >= 1048576 else f'{rate/1024:.1f} KiB/s'


def _buffer_status(update):
    span = update['span']
    label = _tr(None, '本机 BT · 已读取 %.1f MiB', 'Local BT · Read %.1f MiB') % (update['received'] / 1048576)
    elapsed = span.get('elapsed_ms', 0)
    if span.get('idle_ms', 0) >= 2000:
        label += _tr(None, ' · 等待数据 %d 秒', ' · Waiting %d s') % (span['idle_ms'] // 1000)
    elif elapsed >= 1000 and span.get('bytes'):
        label += _tr(None, ' · 平均 ', ' · Avg ') + _speed(span['bytes'] * 1000 / elapsed)
    return update['percent'], label


def _offline_status(task):
    state = task.get('state')
    if state == 'lookup':
        return 0, _tr(None, '正在查找 115 已有文件', 'Checking for an existing file on 115')
    if state in ('mapping', 'checking', 'ready'):
        return 100, _tr(None, '115 下载完成，正在核验文件', '115 download complete, checking the file')
    label = _tr(None, '等待 115 离线下载', 'Waiting for 115 offline download')
    progress, rate = task.get('progress_percent'), task.get('download_bps')
    if type(progress) in (float, int) and 0 <= progress <= 100:
        label += f'  {progress:.1f}%'
    else:
        progress = 0
    if type(rate) is int and rate >= 0:
        label += _tr(None, '  约 ', '  ~') + _speed(rate)
    return int(progress), label + _tr(None, ' · 取消等待后已提交的任务会继续', ' · Cancel keeps submitted tasks')


def _tr(msg_id, zh_text, en_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(msg_id, zh_text, en_text, addon_id='plugin.video.bobbi.torrent')
    except Exception:
        return zh_text
