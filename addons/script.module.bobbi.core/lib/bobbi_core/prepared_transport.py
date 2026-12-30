"""Ephemeral verified CD2 addresses, independent of filesystem mounting."""
from hashlib import sha256
import re
from typing import NamedTuple
from urllib.parse import urlsplit


def verification_reason(error):
    """Keep a bounded read failure across the worker boundary, never provider text."""
    if isinstance(error, OSError):
        return 'offline'
    if not isinstance(error, RuntimeError):
        return 'unavailable'
    from .cd2 import CD2Error
    if isinstance(error, CD2Error):
        if error.status in ('16', 'http-401', 'login-rejected'):
            return 'auth_required'
        if error.status in ('4', '14', 'http-408', 'http-502', 'http-503', 'http-504'):
            return 'offline'
    return 'unavailable'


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


def exact_local_request(row):
    data = row.data
    return (data.get('selection_policy') == 'exact' and data.get('_account') == row.account
            and data.get('request_id') == row.request_id
            and not any(data.get(k) for k in ('_owned_source', '_pan_file', '_mounted_path', '_share',
                                               'direct_cloud_key', 'direct_cloud_required')))


class PlaybackBinding(NamedTuple):
    identity: tuple
    qualification: str
    verification_id: str
    mounted_ass_pair: tuple


def _identity(row):
    """Rebuild the exact media, selected file and transport without a cloud or ledger read."""
    from .account_scope import validate_snapshot
    from .playback_request import torrent_file_identity
    from .torrent_subtitles import checked_context
    from .video_context import checked_video

    data = row.data
    if (not exact_local_request(row) or data.get('resolved_backend')
            or type(row.generation) is not int or row.generation < 1):
        return None
    scope = validate_snapshot(row.account, authenticated=True)
    validate_snapshot(data['_account'], authenticated=True)
    video = checked_video(data['video_context'])
    source = video['selected']
    tmdb = data['ids']['tmdb_id']
    if data.get('mode') in ('tv', 'anime', 'episode'):
        tv = data['tv_data']
        media = 'tmdb:tv:{}:s{}:e{}'.format(tmdb, tv['season'], tv['episode'])
    elif data.get('mode') in ('movie', 'movies'):
        media = 'tmdb:movie:{}'.format(tmdb)
    else:
        return None
    digest = source['source_info_hash']
    if (video['media_id'] != media or video['release_key'] != data.get('prepared_version_key')
            or digest != data.get('prepared_source_info_hash') or row.source.info_hash not in (None, digest)
            or (data.get('info_hash') and data['info_hash'] != digest)):
        return None
    checked_context(data['_torrent'], torrent_file_identity(
        digest, source['torrent_file_id'], source['torrent_path'], source['torrent_file_bytes']))
    url = data['url']
    if url.startswith('/'):
        from .prepared_index import MOUNT_ROOT
        if not url.startswith(MOUNT_ROOT + '/115open/') or '|' in url:
            return None
        url = playback_path(MOUNT_ROOT, dict(path=url[len(MOUNT_ROOT):]))
    else:
        url = checked_url(url)
    lookup = (row.request_id, data['prepared_resource_id'], sha256(url.encode()).hexdigest())
    return lookup, video['key'], row.generation, scope['account_id'], scope['epoch'], row.source.ticket


def bind_playback(row, preparation):
    """Consume the host's completed resolve only after this registration was accepted."""
    try:
        if row.state != 'submitted' or row.cancel.is_set() or row.preparation.binding is not None:
            return
        data = row.data
        data.pop('prepared_binding', None)
        # A client-supplied HTTP status cannot replace the request's host receipt.
        if data.get('file_evidence') == 'AUTO_VERIFIED_FILE' and data['url'].lower().startswith(('http:', 'https:')):
            data.pop('file_evidence')
        if preparation is None:
            return
        identity = _identity(row)
        if not identity:
            return
        lookup, video_key = identity[:2]
        proof = preparation.claim_video(row.account, lookup, video_key)
        if not proof:
            return
        qualification, verification_id, mounted_ass_pair = proof
        if not re.fullmatch('[a-f0-9]{64}', qualification) or not re.fullmatch('[a-f0-9]{32}', verification_id):
            return
        row.preparation.binding = PlaybackBinding(identity, qualification, verification_id, mounted_ass_pair)
        if data.get('file_evidence') in (None, 'UNVERIFIED'):
            data['file_evidence'] = 'AUTO_VERIFIED_FILE'
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return  # A missing or stale optional receipt never grants playback authority.


def verified_playback(row):
    """The resident row owns the receipt. Client data cannot supply it."""
    try:
        proof = row.preparation.binding
        # A natural end retains the binding for the final continuation check.
        return (isinstance(proof, PlaybackBinding) and row.state in ('submitted', 'playing', 'ended')
                and not row.cancel.is_set() and row.data.get('file_evidence') == 'AUTO_VERIFIED_FILE'
                and _identity(row) == proof.identity)
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return False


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
    if data.get('_next_recheck') is True and data.get('video_context') is not None:
        from .video_context import checked_video
        if checked_video(data['video_context']) != context:
            raise ValueError('SELECTED_CLOUD_FILE_CHANGED')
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
