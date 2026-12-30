"""File-bound 115 episode positions in the profile's existing title history."""
from bobbi_core.account_scope import AccountError, validate_snapshot
from bobbi_core.next_episode_summary import media
from bobbi_core.playback_completion import PlaybackClock
from bobbi_core.playback_request import torrent_file_identity
from bobbi_core.torrent_subtitles import checked_context
from bobbi_core.video_context import checked_video, digest

from .frontend_contract import history_digest, history_owner_prefix


def episode_key(data):
    """A renewable URL or a title cannot distinguish two files from the same pack."""
    if (data.get('selection_policy') != 'exact' or data.get('resolved_backend')
            or data.get('file_evidence') not in (None, 'AUTO_VERIFIED_FILE')
            or any(data.get(k) for k in ('_pan_file', '_mounted_path', '_owned_source', '_share',
                                         'direct_cloud_key', 'direct_cloud_required'))):
        return None
    try:
        validate_snapshot(data['_account'], authenticated=True)
        resource = digest(data['prepared_resource_id'])
        video = checked_video(data['video_context'])
        selected = video['selected']
        source = selected['source_info_hash']
        if (video['media_id'] != media(data) or video['release_key'] != data['prepared_version_key']
                or source != data['prepared_source_info_hash'] or data.get('info_hash') and data['info_hash'] != source):
            return None
        identity = torrent_file_identity(source, selected['torrent_file_id'],
                                         selected['torrent_path'], selected['torrent_file_bytes'])
        checked_context(data['_torrent'], identity)
        return history_digest([resource, video['key']])
    except (AccountError, KeyError, TypeError, ValueError):
        return None


def _latest(data, profile_root, pending):
    def matches(row):
        return (isinstance(row, dict) and row.get('_account') == data['_account']
                and row.get('prepared_resource_id') == data['prepared_resource_id'])

    # A rapid return can precede the old terminal's disk commit. The writer
    # and the on-disk dictionary both order reports by insertion, newest last.
    for row in reversed(pending):
        if matches(row):
            return row
    if not profile_root:
        return
    from lib.db.pickle_db import title_history_snapshot
    for key, row in reversed(title_history_snapshot(profile_root).items()):
        if matches(row):
            return row if isinstance(key, str) and key.startswith(history_owner_prefix(row)) else None


def bookmark(data, *, profile_root=None, pending=()):
    """Read the exact position, without granting a playback start or changing the selection."""
    if data.get('_bobbi_start_over') or '_resume_offset_seconds' in data:
        return
    target = episode_key(data)
    if not target:
        return
    try:
        row = _latest(data, profile_root, pending)
    except Exception:
        return  # Corrupt or unavailable legacy history cannot block playback.
    if (not row or row.get('completed') is not False or row.get('terminal_reason') == 'NATURAL_EOF'
            or row.get('lifecycle_evidence') != 'standard-kodi-observation'
            or row.get('file_evidence') != 'AUTO_VERIFIED_FILE'
            or row.get('_episode_history_key', target) != target or episode_key(row) != target):
        return
    position, duration = row.get('current_time'), row.get('total_time')
    if PlaybackClock.valid(position, duration) and 0 < position < duration:
        return position


def restore_position(data, *, profile_root, pending=()):
    """A manually resolved neighbour keeps only its own playhead."""
    position = bookmark(data, profile_root=profile_root, pending=pending)
    if position is not None:
        data['_resume_offset_seconds'] = position
