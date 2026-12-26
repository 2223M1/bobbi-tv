"""Yamtrack v1 uses a header credential and a TMDB movie/show identity."""
import ipaddress
from urllib.parse import urlsplit

from bobbi_core.library_contract import server_location


def watched_request(base, token, data, watched_at):
    base = server_location(base)
    origin = urlsplit(base)
    if origin.scheme != 'https':
        address = ipaddress.ip_address(origin.hostname)
        if not address.is_private or address.is_unspecified or address.is_link_local:
            raise ValueError('YAMTRACK_ORIGIN_INVALID')
    if not token or token in base or data.get('progress', 0) < 90:
        return None
    payload = dict(source='tmdb', media_id=str(data['ids']['tmdb_id']), end_date=watched_at)
    if data['mode'] == 'movies':
        kind = 'movie'
        payload.update(status=3, progress=1)
    elif data['mode'] == 'tv':
        kind = 'episode'
        payload.update(season_number=data['tv_data']['season'], episode_number=data['tv_data']['episode'])
    else:
        return None
    return base + '/api/v1/media/' + kind + '/', {'X-API-Key': token}, payload


def send_watched_state(data):
    """Legacy observers share the same bounded, non-redirecting write."""
    import time
    from datetime import datetime, timezone
    from lib.playback.scrobble_sync import tracking_target
    from lib.playback.watch_sync import _accounts, _post
    from bobbi_platform.paths import ProfileBinding
    binding = ProfileBinding()
    target = tracking_target(data)
    login = _accounts().get('yamtrack')
    if not target or not login or not data.get('completed'):
        return False
    request = watched_request(*login, dict(target, progress=float(data.get('progress') or 0)),
                              datetime.now(timezone.utc).isoformat())
    return bool(request and _post(request, lambda: binding.is_current() and _accounts().get('yamtrack') == login,
                                  lambda: not binding.is_current(), time.monotonic() + 3))
