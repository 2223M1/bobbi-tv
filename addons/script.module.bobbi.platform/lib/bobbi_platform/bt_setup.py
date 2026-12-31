"""Read-only setup view of the cinema's existing optional torrent adapter.

No persisted setup state, service startup, torrent operation or pairing copy.
The adapter is loaded lazily from its own installed package, without adding an
optional addon or its entrypoint to the setup script's startup dependencies.
"""
from pathlib import Path

ADAPTER_ID = 'plugin.video.bobbi.torrent'


class _CheckCancelled(Exception):
    pass


def _backend_module():
    import importlib.util
    import sys
    import xbmcaddon
    import xbmcvfs

    addon = xbmcaddon.Addon(ADAPTER_ID)
    root = Path(xbmcvfs.translatePath(addon.getAddonInfo('path')))
    if not root.is_absolute():
        raise ValueError('Adapter path unavailable')
    package = root/'lib/bobbi_torrent'
    namespace = '_bobbi_setup_existing_torrent'
    missing = object()
    previous = {name: sys.modules.get(name, missing) for name in
                (namespace, namespace+'.backend', namespace+'.http_io')}
    try:
        # Only the addon ID, backend and its inert IO guard are loaded. Do not run the
        # plugin entry, resolver, player owner or an engine installer.
        spec = importlib.util.spec_from_file_location(namespace, package/'__init__.py',
                                                     submodule_search_locations=[str(package)])
        parent = importlib.util.module_from_spec(spec)
        sys.modules[namespace] = parent
        spec.loader.exec_module(parent)
        spec = importlib.util.spec_from_file_location(namespace+'.backend', package/'backend.py')
        backend = importlib.util.module_from_spec(spec)
        sys.modules[namespace+'.backend'] = backend
        spec.loader.exec_module(backend)
        return backend
    finally:
        for name, value in previous.items():
            if value is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def _configured(translate):
    """Existence/validation is local; it never constructs a network client."""
    try:
        path = Path(translate('special://profile/addon_data/'+ADAPTER_ID+'/backend.json'))
        if not path.is_absolute():
            return 'adapter_unavailable', None, None
        if not path.exists() and not path.is_symlink():
            return None, None, None
        backend = _backend_module()
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
        return 'adapter_unavailable', None, None
    try:
        config = backend.load_config(path)
    except backend.BackendError as error:
        return (None if error.code == 'TORRENT_BACKEND_NOT_CONFIGURED' else 'adapter_invalid'), None, None
    except (OSError, ValueError):
        return 'adapter_invalid', None, None
    return 'adapter_configured', backend, config


def adapter_state(translate):
    """First-paint and mutation guards must not wait on optional BT connectivity."""
    return _configured(translate)[0]


def helper_state(translate, pairing_path):
    state = adapter_state(translate)
    if state is not None:
        return state
    from .pairing import load
    try:
        return 'paired' if load(pairing_path) is not None else 'not_paired'
    except (ValueError, OSError):
        return 'invalid'


def adapter_status(translate, cancelled=lambda: False):
    """Explicit read-only connection check, separate from configured ownership."""
    state, backend, config = _configured(translate)
    if backend is None:
        return state
    client = None
    def active():
        if cancelled():
            raise _CheckCancelled()
    try:
        active()
        client = backend.Backend(config)
        # The adapter's bounded ready() performs only GET /echo and validates
        # exactly the same supported engine versions used by cinema playback.
        client.ready(active)
        return 'adapter_ready'
    except _CheckCancelled:
        return 'adapter_configured'
    except backend.BackendError:
        return 'adapter_offline'
    except (ImportError, OSError, RuntimeError, ValueError):
        return 'adapter_unavailable'
    finally:
        if client is not None:
            try:
                client.close()
            except (OSError, RuntimeError):
                pass


class AdapterRepair:
    """An explicit adapter takes precedence over helper pairing. Set it aside
    only after a working replacement has been saved in this same profile."""
    def __init__(self, binding):
        from .profile_files import ProfileFile
        self.binding = binding
        self.folder = binding.root().parent / ADAPTER_ID
        self.config = ProfileFile(self.folder, 'backend.json')
        self.snapshot = self.config.read()

    def current(self):
        return self.binding.is_current() and self.config.read() == self.snapshot

    def finish(self):
        from .profile_files import ProfileFile
        from uuid import uuid4
        if not self.current():
            raise ValueError('ADAPTER_CHANGED')
        if self.snapshot is None:
            return
        backup = ProfileFile(self.folder, 'backend-' + uuid4().hex + '.bak')
        # Move, rather than reserializing potentially broken credential data.
        # Do not touch the user's external server or any media.
        if not self.current() or backup.read() is not None:
            raise ValueError('ADAPTER_CHANGED')
        self.config.path.rename(backup.path)


def adapter_message(state):
    from .i18n import is_english
    messages = {
        'adapter_ready': ('已连接 BT 后台', 'Connected to BT'),
        'adapter_offline': ('无法连接，请检查 BT 后台。', 'Check the BT connection.'),
        'adapter_invalid': ('请重新配置 BT 后台。', 'Set up BT again.'),
        'adapter_unavailable': ('请重启 Kodi 后重试。', 'Restart Kodi and try again.'),
        'adapter_configured': ('已配置 BT 后台', 'BT configured'),
    }
    return messages.get(state, ('请检查 BT 连接。', 'Check the BT connection.'))[int(is_english())]
