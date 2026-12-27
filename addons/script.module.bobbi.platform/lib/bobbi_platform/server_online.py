"""Online server selection. No scan, account switch or retained credentials."""
from collections import namedtuple
import re
from urllib.parse import urlencode

from bobbi_core.library_contract import LibraryError
from bobbi_core.server_ref import PROVIDERS
from .pan_accounts import PanError


# Only 'added' IDs can trigger an authenticated membership check. Frames
# never contain authoritative filenames, directory membership or progress.
ServerEvent = namedtuple('ServerEvent', 'kind items refresh added', defaults=((), ()))


class MediaBrowser:
    """Shared behavior of Emby and Jellyfin. No instance stores a login."""
    protocols = ('File', 'Http')
    favorites = True
    account_header = 'X-Emby-Authorization'
    socket_path = '/embywebsocket'
    application_heartbeat = True
    ticks_per_unit = 1
    timeline = None
    pairing = False
    original_path = re.compile(r'/Videos/[a-zA-Z0-9_-]{1,128}/stream\?Static=true&MediaSourceId=[a-zA-Z0-9_-]{1,128}')

    @staticmethod
    def progress(item):
        user = item.get('UserData', {})
        if type(user) is not dict:
            raise PanError('PAN_REPLY_INVALID')
        return user.get('PlaybackPositionTicks'), item.get('RunTimeTicks'), user.get('Played')

    @staticmethod
    def client(saved, session, factory):
        if factory is None:
            from .server_emby import Client as factory
        return factory(saved['provider'], saved, **({'session': session} if session is not None else {}))

    @classmethod
    def headers(cls, secret, device):
        if secret is None:
            return {cls.account_header: 'MediaBrowser Client="BobbiTV", Device="Kodi", DeviceId="' + device + '", Version="1"'}
        return {'X-Emby-Token': secret}

    @classmethod
    def socket_paths(cls, source_id):
        return (cls.socket_path + '?' + urlencode({'deviceId': 'bobbitv-' + source_id[:16]}),)

    @classmethod
    def notification(cls, message, expected_user):
        from .server_emby import notification
        return notification(message, expected_user, cls.same_user)

    @staticmethod
    def same_user(left, right):
        return left == right

    @staticmethod
    def primary_info(client, item):
        return client.session.request('/Users/' + client.saved['user_id'] + '/Items/' + item,
                                      query={'EnableImageTypes': 'Primary', 'ImageTypeLimit': 1})

    @staticmethod
    def poster(base, item, tag):
        from .server_http import address
        return address(base, '/Items/' + item + '/Images/Primary') + '?' + urlencode({
            'tag': tag, 'MaxWidth': 440, 'MaxHeight': 660})

    @staticmethod
    def original(base, item, media, target):
        from .server_emby import static_original_url
        return static_original_url(base, item, media)


class Jellyfin(MediaBrowser):
    socket_path = '/socket'
    account_header = 'Authorization'

    @staticmethod
    def same_user(left, right):
        if left == right:
            return True
        if type(left) is not str or type(right) is not str:
            return False
        from uuid import UUID
        try:
            return UUID(left) == UUID(right)
        except ValueError:
            return False

    @classmethod
    def headers(cls, secret, device):
        if secret is None:
            return super().headers(secret, device)
        return {'Authorization': 'MediaBrowser Token="' + secret + '"'}


class Plex:
    protocols = ('File',)
    favorites = False
    application_heartbeat = False
    ticks_per_unit = 10_000
    timeline = '/:/timeline'
    pairing = True
    original_path = re.compile(r'/library/parts/([A-Za-z0-9_-]{1,128})/[0-9]{1,20}/[A-Za-z0-9._~-]{1,255}')

    @staticmethod
    def progress(item):
        count = item.get('viewCount')
        if count is not None and (type(count) is not int or not 0 <= count < 2**31):
            raise PanError('PAN_REPLY_INVALID')
        return item.get('viewOffset'), item.get('duration'), count > 0 if count is not None else None

    @staticmethod
    def client(saved, session, factory):
        from .server_plex import Client
        return Client(saved, session=session)

    @staticmethod
    def headers(secret, device):
        fields = {}
        if device:
            fields.update({'X-Plex-Product': 'Bobbi TV', 'X-Plex-Platform': 'Kodi',
                           'X-Plex-Client-Identifier': device, 'X-Plex-Version': '1'})
        if secret is not None:
            fields['X-Plex-Token'] = secret
        return fields

    @staticmethod
    def socket_paths(source_id):
        return ('/:/websockets/notifications', '/:/websocket/notifications')

    @staticmethod
    def notification(message, expected_user):
        from .server_plex import notification
        return notification(message, expected_user)

    @staticmethod
    def primary_info(client, item):
        return client._item(item)

    @staticmethod
    def poster(base, item, tag):
        from .server_http import address
        return address(base, '/library/metadata/' + item + '/thumb/' + tag)

    @classmethod
    def original(cls, base, item, media, target):
        from .server_http import at_origin
        match = cls.original_path.fullmatch(target[len(base):]) if at_origin(base, target) else None
        if not match or match[1] != media:
            raise LibraryError('SOURCE_STREAM_CHANGED')
        return target


_SERVERS = {'emby': MediaBrowser, 'jellyfin': Jellyfin, 'plex': Plex}


def protocol(provider):
    try:
        return _SERVERS[provider]
    except (KeyError, TypeError):
        raise PanError('PAN_PROVIDER_INVALID') from None


def progress_ticks(provider, value):
    unit = protocol(provider).ticks_per_unit
    return value // unit * unit


def connection(source):
    """Read the selected source, never the provider's current default account."""
    if (source.kind != 'media_server' or source.metadata.get('provider') not in PROVIDERS
            or not source.password):
        raise PanError('PAN_ACCOUNT_CHANGED')
    saved = dict(provider=source.metadata['provider'], location=source.location, token=source.password,
                 server_id=source.metadata['server_id'], user_id=source.metadata['user_id'])
    if protocol(saved['provider']).pairing:
        saved['device_id'] = source.id
    return saved


def online_client(saved, *, session=None, emby_factory=None):
    """Both adapters project server metadata into the same bounded directory rows."""
    return protocol(saved['provider']).client(saved, session, emby_factory)


def initial_progress(detail):
    """A missing or malformed user record is unknown, never an implicit zero."""
    user = detail.get('UserData')
    if isinstance(user, dict):
        ticks, played = user.get('PlaybackPositionTicks'), user.get('Played')
        if type(ticks) is int and 0 <= ticks < 2**63 and type(played) is bool:
            return dict(initial_ticks=str(ticks), initial_played='1' if played else '0')
    return {}


def playback_projection(client, detail, media_source_id):
    """Optional segment metadata belongs only to a confirmed playback handoff."""
    from .osd_media import server_projection
    hints = server_projection(detail, media_source_id)
    fetch = getattr(client, 'media_segments', None)
    if (fetch and hints.get('versions') == 1 and detail.get('Id')
            and detail.get('Type') in ('Movie', 'Episode') and not hints['markers']
            and 'MediaSegments' not in detail and 'MediaSegments' not in detail['MediaSources'][0]):
        rows = fetch(detail)
        if rows:
            hints = server_projection(dict(detail, MediaSegments=rows), media_source_id)
    return hints
