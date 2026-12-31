"""Runtime adapters. Kodi modules are imported only inside the Kodi entrypoint."""
import json


def rpc(method, params=None):
    import xbmc
    response = json.loads(xbmc.executeJSONRPC(json.dumps({
        'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {},
    })))
    if 'error' in response or 'result' not in response:
        raise RuntimeError('Kodi RPC failed: ' + method)
    return response['result']


def preferred_version(specs, *, resumable=()):
    """Initial focus only. A prior file takes precedence over preferred resolution."""
    if resumable:
        return resumable[0] if len(resumable) == 1 else None
    from bobbi_core.resolution import preferred_resolution, resolution_class
    try:
        import xbmcaddon
        settings = xbmcaddon.Addon('plugin.video.bobbi')
        if settings.getSettingBool('auto_play') is not True:
            return None
        requested = preferred_resolution(settings.getSetting('auto_play_quality'))
    except (ImportError, RuntimeError, AttributeError, TypeError, ValueError):
        return None
    if requested:
        matches = [i for i, spec in enumerate(specs) if resolution_class(spec) == requested]
        if len(matches) == 1:
            return matches[0]


def _resume_percent(data):
    """A selected Continue Watching row may supply a percentage before AV start."""
    if (data.get('selection_policy') != 'exact' or any(data.get(k) for k in
            ('_pan_file', '_owned_source', '_mounted_path', '_bobbi_start_over', 'playnext_context', 'autoplay'))):
        return None
    fields = [('_bobbi_resume_percent', 100)] if '_bobbi_resume_percent' in data else [
        (k, cap) for k, cap in (('trakt_resume_progress', 80), ('simkl_resume_progress', 100),
                                ('nuvio_resume_percent', 95)) if k in data]
    if len(fields) != 1:
        return None
    key, limit = fields[0]
    try:
        percent = float(data[key]) if type(data[key]) in (str, int, float) else 0
    except (ValueError, OverflowError):
        return None
    return percent if 0 < percent < limit else None


def resume_position(data):
    """The exact offset submitted to stock Kodi, in seconds or percent."""
    if data.get('_bobbi_start_over') is True:
        return None, None
    if data.get('_mounted_path'):
        from bobbi_core.typed_ref import LibraryFile
        if not LibraryFile.for_playback(data):
            return None, None
    seconds = data.get('_resume_offset_seconds')
    if seconds is None and data.get('_pan_file'):
        seconds = data.get('_file_resume_position', 0)
    if seconds is None:
        return None, _resume_percent(data)
    if type(seconds) in (int, float) and 0 < seconds <= 864000:
        return seconds, None
    return None, None


def torrent_input(url, metadata):
    """Only an exact local TorrServer file can use the native seek path."""
    from ipaddress import ip_address
    from urllib.parse import quote, urlsplit
    from bobbi_core.playback_request import torrent_file_identity
    from bobbi_core.torrent_subtitles import checked_context
    try:
        parts = urlsplit(url)
        file = metadata['file']
        path, index, btih = file['path'], file['id'], metadata['info_hash']
        if (parts.scheme != 'http' or not parts.port or '@' in parts.netloc
                or not ip_address(parts.hostname).is_loopback
                or not path.lower().endswith(('.mkv', '.mp4', '.m4v', '.webm'))
                or url != f'http://{parts.netloc}/stream/{quote(path)}?link={btih}&index={index}&play'):
            return
        checked_context(metadata, torrent_file_identity(btih, index, path, file['length']))
    except (KeyError, ValueError, AttributeError, TypeError):
        return
    return parts


def seek_url(url, port):
    """The resident may substitute only a local port, never a new media target."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if (type(port) is not int or not 1024 <= port <= 65535 or parts.scheme != 'http'
            or parts.netloc != f'127.0.0.1:{parts.port}'):
        raise ValueError('INVALID_TORRENT_SEEK_PORT')
    return parts._replace(netloc=f'127.0.0.1:{port}').geturl()


def apply_registration(data, receipt):
    if 'seek_port' in receipt:
        if data.get('resolved_backend') != 'local_torrserver' or not torrent_input(data['url'], data.get('_torrent')):
            raise ValueError('INVALID_TORRENT_SEEK_TARGET')
        data['url'] = seek_url(data['url'], receipt['seek_port'])
    if receipt.get('subtitles_path'):
        data['subtitles_path'] = receipt['subtitles_path']
    if 'resume_seconds' in receipt:
        data['_resume_offset_seconds'] = receipt['resume_seconds']


def configure_torrent_input(item, url, metadata):
    """Use VideoPlayer's abortable AVIO, avoiding a blocked CFileCache on Stop."""
    if not torrent_input(url, metadata):
        return
    item.setProperty('inputstream', 'inputstream.ffmpeg')
    item.setContentLookup(False)
    # The handoff only requests the input path. Actual codec, timing and
    # playback are still confirmed by the player and its callbacks.
    try:
        import xbmc
        xbmc.log('[BOBBI-TORRENT] input_requested=internal_ffmpeg', xbmc.LOGINFO)
    except (ImportError, AttributeError, RuntimeError):
        pass


def _prepared_input(url, data):
    # Only complete, verified CD2 video contexts can opt into the built-in
    # input. LAN, share, mounted and arbitrary HTTP sources keep Kodi defaults.
    from bobbi_core.prepared_transport import checked_url
    from bobbi_core.video_context import checked_video
    try:
        selected = checked_video(data['video_context'])
        source = selected['selected']
        return (data.get('selection_policy') == 'exact' and checked_url(url) == data['url']
                and selected['release_key'] == data['prepared_version_key']
                and source['source_info_hash'] == data['prepared_source_info_hash']
                and source['torrent_path'].lower().endswith(('.mkv', '.mp4', '.m4v', '.webm')))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def make_item(url, data):
    import xbmcgui
    item = xbmcgui.ListItem(label=data.get('title', 'bobbi'), path=url, offscreen=True)
    item.setProperty('IsPlayable', 'true')
    if isinstance(data.get('mime'), str) and data['mime']:
        if hasattr(item, 'setContentLookup'):
            item.setContentLookup(False)
        if hasattr(item, 'setMimeType'):
            item.setMimeType(data['mime'])
    if data.get('resolved_backend') == 'local_torrserver' and not data.get('prepared_resource_id'):
        configure_torrent_input(item, url, data.get('_torrent'))
    elif data.get('prepared_resource_id') and _prepared_input(url, data):
        item.setContentLookup(False)
        item.setProperty('inputstream', 'inputstream.ffmpeg')
    video_info = dict(data.get('video_info') or {})
    if data.get('title') and 'title' not in video_info:
        video_info['title'] = data['title']
    if video_info and hasattr(item, 'setInfo'):
        item.setInfo('video', video_info)
    tag = item.getVideoInfoTag()
    if data.get('title') and hasattr(tag, 'setTitle'):
        tag.setTitle(data['title'])
    tv = data.get('tv_data') or {}
    for key, setter in (('season', 'setSeason'), ('episode', 'setEpisode')):
        value = tv.get(key)
        if type(value) is int and value >= 0 and hasattr(tag, setter):
            getattr(tag, setter)(value)
    art = {key: data[key] for key in ('poster', 'fanart', 'thumb')
           if isinstance(data.get(key), str) and data[key]}
    if art and hasattr(item, 'setArt'):
        item.setArt(art)
    subtitles = data.get('subtitles_path') or []
    if isinstance(subtitles, list) and subtitles and hasattr(item, 'setSubtitles'):
        item.setSubtitles(subtitles)
    request = data.get('request_id')
    if request:
        item.setProperty('bobbi.standard.request', request)
        if hasattr(tag, 'setUniqueID'):
            tag.setUniqueID(request, 'bobbi_request')
    resume_pos, percent = resume_position(data)
    pointer = (data.get('_owned_source') or {}).get('provider') == 'strm'
    if data.get('_bobbi_start_over') is True or (data.get('_mounted_path') or pointer) and resume_pos is None:
        # Never inherit a native path bookmark from an older file or proxy.
        item.setProperty('StartOffset', '0')
        if hasattr(tag, 'setResumePoint'):
            try:
                tag.setResumePoint(0.0, 0.0)
            except TypeError:
                tag.setResumePoint(0.0)
    elif resume_pos is not None:
        item.setProperty('StartOffset', str(resume_pos))
        if hasattr(tag, 'setResumePoint'):
            raw_dur = video_info.get('duration')
            total_dur = (
                float(raw_dur)
                if isinstance(raw_dur, (int, float)) and raw_dur > resume_pos
                else float(resume_pos) + 60.0
            )
            try:
                tag.setResumePoint(float(resume_pos), total_dur)
            except TypeError:
                tag.setResumePoint(float(resume_pos))
    elif percent is not None:
        item.setProperty('StartPercent', str(percent))
    # The resident checks this request and its actual streams before using
    # plugin language preferences. No system settings change here.
    return item


def standard_handoff(identity, handle, ready=lambda: True):
    import xbmc
    import xbmcplugin
    from .playback import Handoff
    return Handoff(identity, handle, xbmcplugin.setResolvedUrl, xbmc.Player().play, make_item, ready)
