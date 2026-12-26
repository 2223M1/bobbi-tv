"""Probe the public Kodi playback methods used by setup and diagnostics."""
STANDARD_METHODS = frozenset({'Player.Open', 'Player.GetActivePlayers',
                               'Player.GetProperties', 'Player.GetItem'})


def probe(rpc, os_name='unknown'):
    errors = []
    try:
        app = rpc('Application.GetProperties', {'properties': ['version']})
        version = app.get('version', {})
        major = version.get('major', 0)
        if type(major) is not int:
            major = 0
    except (ValueError, TypeError, OSError, RuntimeError):
        major = 0
        errors.append('KODI_VERSION_UNAVAILABLE')
    try:
        reply = rpc('JSONRPC.Introspect', {'getdescriptions': False, 'getmetadata': False})
        methods = reply.get('methods', {})
        if not isinstance(methods, dict):
            raise ValueError('Invalid introspection')
    except (ValueError, TypeError, OSError, RuntimeError):
        methods = {}
        errors.append('RPC_INTROSPECTION_UNAVAILABLE')
    # Version/model/hash are diagnostics, never admission criteria. Probe the
    # read-only protocol too: a method name alone does not establish its ABI.
    standard = STANDARD_METHODS.issubset(methods)
    missing = sorted(STANDARD_METHODS - methods.keys())
    errors.extend('MISSING_API:' + method for method in missing)
    return {
        'schema': 1, 'platform': os_name, 'kodi_major': major,
        'standard_playback': standard,
        'automatic_continuation': standard, 'zidoo_player_verified': False,
        'bt_backend_ready': False, 'cloud_account_ready': False,
        'errors': errors,
    }


def require(capabilities, name):
    if capabilities.get(name) is not True:
        raise RuntimeError('BOBBI_CAPABILITY_UNAVAILABLE:' + name)
