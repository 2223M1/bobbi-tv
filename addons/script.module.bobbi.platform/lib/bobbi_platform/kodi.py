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


def make_item(url, data):
    import xbmcgui
    raw_url = url.partition('|')[0]
    item = xbmcgui.ListItem(label=data.get('title', 'bobbi'), path=url)
    item.setProperty('IsPlayable', 'true')
    if isinstance(data.get('mime'), str) and data['mime']:
        if hasattr(item, 'setContentLookup'):
            item.setContentLookup(False)
        if hasattr(item, 'setMimeType'):
            item.setMimeType(data['mime'])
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
    owner_claim = data.get('_owner_claim')
    if isinstance(owner_claim, dict):
        if isinstance(owner_claim.get('request_id'), str) and owner_claim['request_id']:
            item.setProperty('bobitv.request_id', owner_claim['request_id'])
        if isinstance(owner_claim.get('file_identity'), str) and owner_claim['file_identity']:
            item.setProperty('bobitv.file_identity', owner_claim['file_identity'])
    resume_pos = data.get('_resume_offset_seconds')
    if data.get('_pan_file') and resume_pos is None:
        resume_pos = data.get('_file_resume_position', 0)
    if data.get('_mounted_path') or data.get('_bobbi_start_over') is True:
        # Mounted stat is not a strong resume identity. Do not inherit Kodi's
        # old same-path offset after remount/replacement.
        item.setProperty('StartOffset', '0')
        if hasattr(tag, 'setResumePoint'):
            try:
                tag.setResumePoint(0.0, 0.0)
            except TypeError:
                tag.setResumePoint(0.0)
    elif type(resume_pos) in (int, float) and 0 < resume_pos <= 864000:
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
    elif resume_pos is None:
        percent = _resume_percent(data)
        if percent is not None:
            item.setProperty('StartPercent', str(percent))
    # Do not override global audio/HDR/codec/refresh-rate/OSD settings. Original
    # language and Chinese preference are a first-run user-confirmed setting.
    _ = raw_url
    return item


def standard_handoff(identity, handle, ready=lambda: True):
    import xbmc
    import xbmcplugin
    from .playback import Handoff
    return Handoff(identity, handle, xbmcplugin.setResolvedUrl, xbmc.Player().play, make_item, ready)
