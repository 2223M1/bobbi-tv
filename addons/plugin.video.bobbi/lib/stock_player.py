"""Single standard handoff, observed by the resident StandardPlayback service."""
from threading import Event
from bobbi_platform.kodi import standard_handoff
from bobbi_platform.playback import (
    selected_identity,
    compact_subtitle_data,
    compact_standard_register_data,
)
_CAPTURE_PREPARED = object()
_CAPTURE_HOST = object()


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

    def run(self, data):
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
            from bobbi_torrent.entry import resolve_for_stock
            data.update(resolve_for_stock(data, call, self._cinema_cancel.is_set, self.prepared_session))
            for flag in ('magnet', 'is_pack', 'is_torrent', 'require_catalog_episode_binding'):
                data.pop(flag, None)
        if not manual and not data.get('_pan_file'):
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
        if result.get('subtitles_path'):
            data['subtitles_path'] = result['subtitles_path']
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
