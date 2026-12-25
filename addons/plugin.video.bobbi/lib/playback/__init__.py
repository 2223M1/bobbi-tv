"""Focused playback domain modules extracted from native_player.JacktookPLayer.

All external Kodi/tracker dependencies are resolved lazily (or via an explicit
`env` mapping supplied by the caller/facade) so every module stays lightweight
at import time and independently unit-testable without Kodi globals.
"""
from time import monotonic as _default_monotonic

PLAYBACK_START_TIMEOUT_SECONDS = 90.0
HANDOFF_CONFIRMATION_TIMEOUT_SECONDS = 1.0
HANDOFF_CONFIRMATION_POLL_MS = 50
TERMINAL_RECONCILIATION_SECONDS = 3.0
AUTOPLAY_CONTEXT_NEXT_EPISODE = 1
ACTIVE_PLAYER_SESSION_PROPERTY = "bobbi_active_player_session"
PLAYNEXT_ACTION_PROPERTY = "bobbi_next_dialog_action"
VIDEO_FULLSCREEN_CHECK = "Window.IsActive(fullscreenvideo)"


def env_get(env, name, loader):
    """Return a caller-injected binding from `env` if present, else call `loader()`."""
    if env is not None and name in env:
        return env[name]
    return loader()


def env_value(env, name, default):
    """Return a caller-injected value from `env` if present, else `default`."""
    if env is not None and name in env:
        return env[name]
    return default


def get_xbmc(env=None):
    def _load():
        import xbmc
        return xbmc
    return env_get(env, 'xbmc', _load)


def get_kodilog(env=None):
    def _load():
        from lib.jacktook.utils import kodilog
        return kodilog
    return env_get(env, 'kodilog', _load)


def get_notification(env=None):
    def _load():
        from lib.utils.kodi.utils import notification
        return notification
    return env_get(env, 'notification', _load)


def get_setting_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import get_setting
        return get_setting
    return env_get(env, 'get_setting', _load)


def get_property_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import get_property
        return get_property
    return env_get(env, 'get_property', _load)


def set_property_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import set_property
        return set_property
    return env_get(env, 'set_property', _load)


def clear_property_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import clear_property
        return clear_property
    return env_get(env, 'clear_property', _load)


def get_visibility_fn(env=None):
    def _load():
        from xbmc import getCondVisibility
        return getCondVisibility
    return env_get(env, 'get_visibility', _load)


def get_sleep_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import sleep
        return sleep
    return env_get(env, 'sleep', _load)


def get_monotonic_fn(env=None):
    return env_value(env, 'monotonic', _default_monotonic)


def get_translation_fn(env=None):
    def _load():
        from lib.utils.kodi.utils import translation
        return translation
    return env_get(env, 'translation', _load)
