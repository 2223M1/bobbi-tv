"""Single standard handoff, observed by the resident StandardPlayback service."""
from threading import Event
from bobbi_platform.kodi import standard_handoff
from bobbi_platform.playback import (
    selected_identity,
    UnsupportedPlayback,
    compact_subtitle_data,
    compact_standard_register_data,
)
_CAPTURE_PREPARED = object()
_CAPTURE_HOST = object()


class LocalSourceUnavailable(UnsupportedPlayback):
    """A missing torrent link or timeout, before file choice or cancellation."""


def _restore_bt_position(history, data):
    """Restore a position only after this request resolved the same exact file."""
    from bobbi_core.torrent_subtitles import checked_context
    from lib.cinema.frontend_contract import history_digest, history_torrent_identity
    if (history.get('_bobbi_start_over') or history.get('completed') is True
            or history.get('_account') != data['_account']):
        return
    identity = history_torrent_identity(history)
    if not identity or ('_bt_history_key' in history and history['_bt_history_key'] != history_digest(identity)):
        return
    if data.get('prepared_resource_id'):
        # A verified prepared hit carries the selected tuple without local stream aliases.
        try:
            checked_context(data.get('_torrent'), identity)
        except ValueError:
            return
    elif history_torrent_identity(data) != identity:
        return
    for key in ('_bobbi_resume_percent', '_resume_offset_seconds', 'trakt_resume_progress',
                'simkl_resume_progress', 'nuvio_resume_percent'):
        if key in history:
            data.pop('_bobbi_start_over', None)
            data[key] = history[key]


def resolve_bt_selection(data, call, cancelled, prepared_session, *, choose_file=False, offline_115=False,
                         renew_115=None):
    """Consume the adapter URL once. Kodi only receives a resolved playable file."""
    from bobbi_torrent.entry import resolve_for_stock, failure_log
    from bobbi_torrent.backend import BackendError
    from bobbi_platform.i18n import tr
    from bobbi_platform.torrserver import Cancelled
    import xbmc

    try:
        options = {'offline_115': True} if offline_115 else {}
        if offline_115 and renew_115:
            options['renew_115'] = renew_115
        media = resolve_for_stock(data, call, cancelled, prepared_session, choose_file=choose_file, **options)
    except BackendError as error:
        if error.category in ('cancelled', 'aborted', 'superseded'):
            xbmc.log(failure_log(error, data['request_id']), xbmc.LOGINFO)
            raise Cancelled('SELECTION_CHANGED') from None
        xbmc.log(failure_log(error, data['request_id']), xbmc.LOGWARNING)
        episode = data.get('mode') in ('tv', 'anime', 'episode')
        reason = {
            'offline_login': (None, '请重新登录 115。',
                              'Sign in to 115 again.'),
            'offline_timeout': (None, '115 等待超时，请换源。',
                                '115 timed out. Try another source.'),
            'offline_unavailable': (None, '115 无法播放，请换源。',
                                    'Cannot play on 115. Try another source.'),
            'metadata_timeout': (32010, '读取文件超时，请换源。',
                                 'File list timed out. Try another source.'),
            'torrent_download_timeout': (None, '下载种子超时，请换源。',
                                         'Torrent timed out. Try another source.'),
            'target_unresolved': ((32011, '找不到这集，请换源。',
                                   'Episode unavailable. Try another source.')
                                  if episode else (None, '找不到正片，请换源。',
                                                   'Feature unavailable. Try another source.')),
            'startup_timeout': (None, '播放超时，请重试或换源。',
                                'Playback timed out. Retry or change source.'),
            'buffer_timeout': (32012, '缓冲超时，请换源。',
                               'Buffering timed out. Try another source.'),
        }.get(error.category, (32013, '文件打不开，请换源。',
                                'Cannot open file. Try another source.'))
        gone = error.category == 'torrent_download_failed' and error.code == 'TORRENT_LINK_GONE'
        if gone:
            reason = (None, '链接失效，请换源。', 'Link expired. Try another source.')
        message = tr(*reason, addon_id='plugin.video.bobbi.torrent')
        if (not offline_115 and not choose_file
                and (gone or error.category in ('metadata_timeout', 'buffer_timeout', 'torrent_download_timeout'))
                and 'file_choice_ms' not in error.diagnostic
                and error.diagnostic.get('wait_choice') not in ('cancel', 'sources')):
            raise LocalSourceUnavailable(message) from None
        raise UnsupportedPlayback(message) from None
    data.update(media)
    for flag in ('magnet', 'is_pack', 'is_torrent', 'require_catalog_episode_binding'):
        data.pop(flag, None)
    return data


class JacktookPLayer:
    """Keep importer compatibility, without pretending native receipt support."""
    def __init__(self, on_started=None, on_error=None, cancel_event=None,
                 on_progress=None, on_handoff=None, prepared_session=_CAPTURE_PREPARED,
                 host_call=_CAPTURE_HOST, **kwargs):
        from bobbi_platform.playback_client import capture_transport, unavailable_host_call
        binding = None
        if host_call is _CAPTURE_HOST:
            binding, _, host_call = capture_transport()
        self.host_call = unavailable_host_call if host_call is None else host_call
        if prepared_session is _CAPTURE_PREPARED:
            prepared_session = None
            if binding is not None:
                try:
                    from bobbi_platform.prepared_sessions import PreparedSession
                    account = self.host_call('account_status', {}, timeout=.1)
                    prepared_session = PreparedSession(binding.root('plugin.video.bobbi'),
                        self.host_call, account, binding.is_current)
                except (ImportError, OSError, ValueError, TypeError, RuntimeError):
                    pass  # Optional preparation never rediscovers a Host or blocks plain media.
        self.prepared_session = prepared_session
        self._cinema_cancel = cancel_event or Event()
        self._resolution_answered = False
        self._handoff_confirmed = False
        self._startup_failure_category = None
        self._cinema_prepare_intent = None
        self.on_error = on_error

    def run(self, data, *, bt_history=None):
        from lib.utils.kodi.utils import get_addon_handle
        if self._cinema_cancel.is_set():
            return
        from uuid import uuid4
        call = self.host_call
        from lib.services.standard_playback import resolve_selected
        data = dict(data)
        request = data.get('request_id') or uuid4().hex
        account = data.get('_account') or call('account_status', {})
        data.update(request_id=request, _account=account, selection_policy='exact')
        selected = data.pop('_manual_subtitle_file', None)
        manual = None
        if selected:
            from bobbi_platform.standard_subtitle_ui import SelectedSubtitle
            manual = SelectedSubtitle(*selected, request, account)
        if data.get('_ui_reserved_request') == request:
            if call('standard_playback', dict(operation='current', request_id=request)).get('current') is not True:
                return
        else:
            call('standard_playback', dict(operation='select', request_id=request, account=account))
        if str(data.get('url', '')).startswith('plugin://plugin.video.bobbi.torrent/'):
            resolve_bt_selection(data, call, self._cinema_cancel.is_set, self.prepared_session)
            if bt_history is not None:
                _restore_bt_position(bt_history, data)
        if not manual:
            call('standard_playback', dict(operation='subtitle_start', request_id=request,
                                           data=compact_subtitle_data(data)))
        if manual:
            data['_manual_subtitles'] = True
        data = resolve_selected(data, self._cinema_cancel.is_set, session=self.prepared_session)
        if manual:
            manual.apply(data)
        result = call('standard_playback', dict(operation='register', request_id=request,
                                                data=compact_standard_register_data(data, request_id=request)))
        if not result.get('accepted'):
            return
        from bobbi_platform.kodi import apply_registration
        apply_registration(data, result)
        identity = selected_identity(data.get('url'))
        handle = -1 if data.get('direct_playback_handoff') else get_addon_handle()
        def ready():
            if self._cinema_cancel.is_set() or (manual and not manual.current(data)):
                return False
            current = call('standard_playback', dict(operation='current', request_id=request))
            return current.get('current') is True and not self._cinema_cancel.is_set()

        handoff = standard_handoff(identity, handle, ready=ready)
        try:
            result = handoff.submit(identity, data)
            self._resolution_answered = result['opened']
        except Exception:
            # A lost Kodi acknowledgement is not permission to resolve again.
            if handoff.state == 'submission_unknown':
                self._resolution_answered = handle >= 0
                self._startup_failure_category = 'submission_unknown'
            raise
        # No on_started/on_handoff callbacks: standard submission is not a
        # scoped AV-start or fullscreen confirmation. Kodi controls playback.
