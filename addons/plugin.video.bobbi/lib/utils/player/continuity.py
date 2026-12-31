"""Same-version next-episode policy; no global cache, transcode or PC dependency.

Exact autoplay requires a qualified prepared binding and the verified current
release key. Filename-family matching is legacy compatibility, never its proof.
"""
from urllib.parse import quote

from lib.cinema import _shared  # dependency bootstrap
from bobbi_core.prepared_continuity import same_version

CLOUD_ROOT = '/storage/videos/Clouddrive/CloudDrive'
HEAD_BYTES = 8 * 1024 * 1024


def specials_visible():
    try:
        from lib.utils.kodi.utils import get_setting
        return get_setting('include_tvshow_specials', False) is True
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def next_cloud_data(current, index, *, step=None, direction=None):
    from bobbi_core.prepared_continuity import episode_step
    if step is None:
        try:
            step = episode_step(current, index, direction=direction)
            if step and step.target and step.target[0] == 0 and not specials_visible():
                return None
        except (KeyError, TypeError, ValueError):
            return None
    if not step or not step.cloud:
        return None
    from lib.clients.bobbi_library import local_path
    from lib.utils.player.direct_continuity import episode_data
    entry = step.cloud
    result = episode_data(current, *step.target)
    result.update(url=local_path(index['mount_root'], entry['path']), source_title=entry['title'],
                  type='Direct', indexer='115 · CD2')
    if entry.get('state') == 'qualified':
        result.update(prepared_resource_id=entry['key'], prepared_version_key=entry['prepared_version_key'],
                      prepared_source_info_hash=entry['prepared_source_info_hash'])
        if entry.get('video_context'):
            from bobbi_core.video_context import checked_video
            result.update(video_context=checked_video(entry['video_context']), size=entry['bytes'])
    elif entry.get('subtitles'):
        from lib.clients.bobbi_library import mounted_subtitles
        paths = mounted_subtitles(result['url'], entry['subtitles'])
        if paths:
            result.update(subtitles_path=paths, _auto_subtitles=True)
    return result


def warm_cloud_head(path, cancelled, session=None):
    """One 8 MiB range read; bounded, cancellable, no persistent local media.

    This warms the existing CD2 route, not the whole episode. A failed/expired
    warmup must never cause title substitution or be reported as ready media.
    """
    import time
    import requests
    from lib.clients.bobbi_library import local_path
    cloud_path = str(path)[len(CLOUD_ROOT):] if str(path).startswith(CLOUD_ROOT + '/') else ''
    local_path(CLOUD_ROOT, cloud_path)
    if cancelled():
        return {'state': 'CANCELLED', 'bytes': 0}
    own_session = session is None
    session = session or requests.Session()
    session.trust_env = False
    # Legacy route previously observed on this box's CD2 0.8.20 and verified
    # independently by bounded media-header probes. Never export signed URLs.
    url = 'http://127.0.0.1:19798/static/http/127.0.0.1:19798/False/' + quote(cloud_path, safe='')
    started, count = time.monotonic(), 0
    try:
        with session.get(url, headers={'Range': 'bytes=0-{}'.format(HEAD_BYTES - 1)},
                         timeout=(2, 4), stream=True, allow_redirects=False) as response:
            if response.status_code != 206 or not response.headers.get('Content-Range', '').startswith('bytes 0-'):
                return {'state': 'RANGE_UNAVAILABLE', 'bytes': 0}
            for chunk in response.iter_content(65536):
                if cancelled():
                    return {'state': 'CANCELLED', 'bytes': count}
                if time.monotonic() - started > 16:
                    return {'state': 'TIME_BUDGET', 'bytes': count}
                count += min(len(chunk), HEAD_BYTES - count)
                if count >= HEAD_BYTES:
                    break
        return {'state': 'HEAD_READ_NOT_PLAYBACK_PROOF', 'bytes': count,
                'seconds': round(time.monotonic() - started, 3)}
    except (requests.RequestException, OSError):
        return {'state': 'UNAVAILABLE', 'bytes': count}
    finally:
        if own_session:
            session.close()
