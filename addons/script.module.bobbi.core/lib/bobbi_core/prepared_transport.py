"""Ephemeral verified CD2 addresses, independent of filesystem mounting."""
from urllib.parse import urlsplit


def checked_url(value, endpoint=None):
    if not isinstance(value, str) or len(value) > 16384 or any(ord(c) < 32 for c in value) or '\\' in value:
        raise ValueError('PREPARED_PLAYBACK_ADDRESS')
    p = urlsplit(value)
    if (p.scheme != 'http' or p.hostname != '127.0.0.1' or not p.port or
            p.username or p.password or p.fragment or not p.path.startswith('/') or '|' in value):
        raise ValueError('PREPARED_PLAYBACK_ADDRESS')
    if endpoint is not None and p.netloc != urlsplit(endpoint).netloc:
        raise ValueError('PREPARED_PLAYBACK_ENDPOINT')
    return value


def resolve_address(provider, item, qualifier):
    # Called only on the existing IO lane, after file identity is revalidated.
    return checked_url(qualifier.download_url(provider, item), qualifier.endpoint)


def playback_path(root, entry):
    if entry.get('_playback_url'):
        return checked_url(entry['_playback_url'])
    if (root != '/storage/videos/Clouddrive/CloudDrive' or not isinstance(entry.get('path'), str)
            or not entry['path'].startswith('/115open/') or '\x00' in entry['path']
            or any(p in {'.', '..'} for p in entry['path'].split('/'))):
        raise ValueError('PREPARED_PLAYBACK_PATH')
    return root + entry['path']


def project_verified(data, root, entry):
    """Carry the exact selected file through picker, replay and continuation."""
    context = entry.get('video_context')
    if context:
        from .video_context import checked_video
        context = checked_video(context)
        selected = context['selected']
        if (data.get('prepared_source_info_hash') != entry.get('prepared_source_info_hash')
                or data.get('prepared_version_key') != entry.get('prepared_version_key')
                or selected['source_info_hash'] != data['prepared_source_info_hash']
                or context['release_key'] != data['prepared_version_key']
                or selected['torrent_file_bytes'] != entry['bytes']):
            raise ValueError('SELECTED_CLOUD_FILE_CHANGED')
        metadata = dict(info_hash=selected['source_info_hash'],
                        file=dict(id=selected['torrent_file_id'], path=selected['torrent_path'],
                                  length=selected['torrent_file_bytes']))
        if data.get('_torrent', metadata) != metadata:
            raise ValueError('SELECTED_CLOUD_FILE_CHANGED')
        data['_torrent'] = metadata
    data.update(url=playback_path(root, entry), source_title=entry['title'], video_context=context)
    # Never hand a prepared card's historical FUSE path to Kodi. The current
    # resolve receipt provides a profile export or a worker-owned CD2 lookup.
    data.pop('_auto_subtitles', None)
    if not data.get('_manual_subtitles'):
        data.pop('subtitles_path', None)
    data.setdefault('subtitles_path', [])
