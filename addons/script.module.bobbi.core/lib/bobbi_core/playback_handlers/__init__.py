"""Explicit operation dispatch tables for PlaybackAuthority."""
from bobbi_core.playback_handlers import continuation, session, subtitles_segments, windows

# Operations resolved before calling PlaybackAuthority.refresh().
PRE_REFRESH_HANDLERS = {
    'capabilities': session.handle_capabilities,
    'resource_snapshot': session.handle_resource_snapshot,
    'return_anchor_state': session.handle_return_anchor_state,
    'next_summary': continuation.handle_next_summary,
    'playback_presentation': session.handle_playback_presentation,
    'playback_receipt': session.handle_playback_receipt,
    'playback_command': session.handle_playback_command,
}

# Operations resolved after PlaybackAuthority.refresh(reconcile_windows=...).
POST_REFRESH_HANDLERS = {
    'segment_register': subtitles_segments.handle_segments,
    'segment_status': subtitles_segments.handle_segments,
    'segment_action': subtitles_segments.handle_segments,
    'snapshot': session.handle_snapshot,
    'next_picker_status': continuation.handle_next_picker_status,
    'reserve_next_picker': continuation.handle_reserve_next_picker,
    'startup_failure': session.handle_startup_failure,
    'font_preflight_guard': session.handle_font_preflight_guard,
    'select': session.handle_select,
    'bind_file': session.handle_bind_file,
    'torrent_subtitle_context': subtitles_segments.handle_torrent_subtitle_context,
    'register_manual_subtitle': subtitles_segments.handle_register_manual_subtitle,
    'claim_start': session.handle_claim,
    'claim_status': session.handle_claim,
    'resolver_failed': session.handle_resolver_failed,
    'cancel': session.handle_cancel,
    'register_window': windows.handle_register_window,
    'begin_window_close': windows.handle_begin_window_close,
    'close_window': windows.handle_close_window,
    'auto_chinese_subtitle': subtitles_segments.handle_auto_chinese_subtitle,
    'apply_manual_subtitle': subtitles_segments.handle_apply_manual_subtitle,
    'transport_capture': continuation.handle_transport,
    'transport_status': continuation.handle_transport,
    'transport_stop': continuation.handle_transport,
    'authorize_next': continuation.handle_authorize_or_manual_next,
    'manual_next': continuation.handle_authorize_or_manual_next,
    'reserve_child': continuation.handle_reserve_child,
    'consume_next': continuation.handle_consume_next,
    'return_to_menu': windows.handle_return_to_menu,
    'claim_fullscreen': windows.handle_claim_fullscreen,
    'request_fullscreen': windows.handle_request_fullscreen,
    'confirm_fullscreen': windows.handle_confirm_fullscreen,
    'acquire_pause': windows.handle_pause,
    'release_pause': windows.handle_pause,
}
