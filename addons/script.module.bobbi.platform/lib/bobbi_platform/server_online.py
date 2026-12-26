"""Online server selection. No scan, account switch or retained credentials."""
from bobbi_core.server_ref import PROVIDERS
from .pan_accounts import PanError


def connection(source):
    """Read the selected source, never the provider's current default account."""
    if (source.kind != 'media_server' or source.metadata.get('provider') not in PROVIDERS
            or not source.password):
        raise PanError('PAN_ACCOUNT_CHANGED')
    saved = dict(provider=source.metadata['provider'], location=source.location, token=source.password,
                 server_id=source.metadata['server_id'], user_id=source.metadata['user_id'])
    if saved['provider'] == 'plex':
        saved['device_id'] = source.id
    return saved


def online_client(saved, *, session=None, emby_factory=None):
    """Both adapters project server metadata into the same bounded directory rows."""
    if saved['provider'] == 'plex':
        from .server_plex import Client
        return Client(saved, session=session)
    if emby_factory is None:
        from .server_emby import Client
        emby_factory = Client
    return emby_factory(saved['provider'], saved, **({'session': session} if session is not None else {}))


def initial_progress(detail):
    """A missing or malformed user record is unknown, never an implicit zero."""
    user = detail.get('UserData')
    if isinstance(user, dict):
        ticks, played = user.get('PlaybackPositionTicks'), user.get('Played')
        if type(ticks) is int and 0 <= ticks < 2**63 and type(played) is bool:
            return dict(initial_ticks=str(ticks), initial_played='1' if played else '0')
    return {}
