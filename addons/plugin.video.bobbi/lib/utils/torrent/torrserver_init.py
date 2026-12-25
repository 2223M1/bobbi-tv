"""Lazy, config-keyed TorrServer client accessor (zero import-time IO/addon calls)."""

_torrserver_api = None
_torrserver_config = None


def reset_torrserver_api():
    """Clear the cached TorrServer client instance."""
    global _torrserver_api, _torrserver_config
    _torrserver_api = None
    _torrserver_config = None


def get_torrserver_api():
    """Return a TorrServer client matching current settings, or None if unavailable."""
    global _torrserver_api, _torrserver_config

    from lib.utils.kodi import utils as kodi_utils

    if not kodi_utils.JACKTORR_ADDON:
        _torrserver_api = None
        _torrserver_config = None
        return None

    from lib.utils.general.utils import (
        get_password,
        get_port,
        get_service_host,
        get_username,
        ssl_enabled,
    )

    config = (
        get_service_host(),
        get_port(),
        get_username(),
        get_password(),
        ssl_enabled(),
    )
    if _torrserver_api is None or _torrserver_config != config:
        from lib.api.jacktorr.jacktorr import TorrServer

        _torrserver_api = TorrServer(*config)
        _torrserver_config = config
    return _torrserver_api
