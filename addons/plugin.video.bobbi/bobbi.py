#!/usr/bin/env python3
"""One Kodi plugin call. Keep the interpreter, retire the application imports."""
import __future__
from _thread import allocate_lock
from importlib import invalidate_caches
from importlib.machinery import PathFinder, SourceFileLoader
import os
import sys
from types import SimpleNamespace


# Kodi runs this file again in the same __main__ dictionary. Keep one small
# record there. No imported application module or active profile lives in it.
if '_bobbi' not in globals():
    _bobbi = SimpleNamespace(running=False, installation=None, code={}, lock=allocate_lock(),
                             libraries={}, history=None, pending=None, shutdown_registered=False)
if _bobbi.running:
    raise RuntimeError('Kodi plugin entry already running')


_PACKAGES = frozenset(('lib', 'bobbi_core', 'bobbi_platform', 'bobbi_catalog', 'bobbi_mdsub', 'bobbi_phone_l10n'))
_DEPENDENCIES = frozenset(('requests', 'urllib3', 'certifi', 'chardet', 'idna', 'routing', 'infotagger', 'jurialmunkey'))
_MAX_MODULES = 96
_MAX_SOURCE_BYTES = 1024 * 1024


def _stamp(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _library_identity(name):
    path = getattr(sys.modules.get(name), '__file__', None)
    if path:
        try:
            return path, _stamp(path)
        except OSError:
            return None


class _Source(SourceFileLoader):
    """Cache only compiled Bobbi source. Execute it in a fresh module each time."""

    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        if fullname.partition('.')[0] not in _PACKAGES:
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec and type(spec.loader) is SourceFileLoader:
            spec.loader = cls(fullname, spec.origin)
            spec.loader_state = 'bobbi.plugin'
        return spec

    def get_code(self, fullname):
        if fullname in ('lib', 'lib.boot_gate'):
            # Always consult the currently installed gate before looking up code.
            return self.source_to_code(self.get_data(self.path), self.path)
        stamp = _stamp(self.path)
        with _bobbi.lock:
            old = _bobbi.code.pop(self.path, None)
            if old and old[0] == stamp:
                _bobbi.code[self.path] = old
                return old[1]
        # Read the installed source, even if an old .pyc has the same size and
        # whole-second timestamp. Never write into an installed add-on.
        # Postpone annotations. typing.List[RequestClass] otherwise pins the
        # class and its entire module through the interpreter's type cache.
        flags = 0 if 'vendor' in fullname else __future__.annotations.compiler_flag
        code = compile(self.get_data(self.path), self.path, 'exec', flags=flags, dont_inherit=True)
        if stamp[-1] <= _MAX_SOURCE_BYTES:
            with _bobbi.lock:
                _bobbi.code[self.path] = stamp, code
                size = sum(row[0][-1] for row in _bobbi.code.values())
                while len(_bobbi.code) > _MAX_MODULES or size > _MAX_SOURCE_BYTES:
                    size -= _bobbi.code.pop(next(iter(_bobbi.code)))[0][-1]
        return code


def prepare_catalog():
    import xbmc
    if xbmc.getSkinDir() != 'skin.bobbi.cinema':
        from lib.utils.kodi.utils import load_saved_view_properties
        load_saved_view_properties()


def _release_resources():
    """Close only opened resources. Services have a separate interpreter."""
    def release(name, owner, method):
        module = sys.modules.get(name)
        if module is None:
            return
        target = vars(module).get(owner) if owner else module
        callback = getattr(target, method, None)
        if callback is None:
            return
        try:
            return callback()
        except Exception:
            # Still close independent owners and preserve the route exception.
            return

    release('lib.db.cached', 'cache', 'close')
    release('lib.db.cached', 'RuntimeCache', 'clear')
    release('lib.db.pickle_db', 'pickle_db', 'reset')
    release('lib.utils.kodi.utils', '_LAZY_PROGRESS_DIALOG', 'close')
    release('lib.utils.kodi.utils', '_read_settings', 'cache_clear')
    release('lib.clients.portable_http', None, '_close_all_pools')
    release('lib.api.fanart.fanart', 'session', 'close')
    release('lib.api.tmdbv3api.tmdb', 'TMDb', 'reset')
    release('lib.utils.torrent.torrserver_init', None, 'reset_torrserver_api')


def _shutdown():
    if _bobbi.pending:
        _release_resources()


def _cleanup_request_state(imports, path):
    _release_resources()

    # A failed history save belongs to its original profile. Only staged
    # operations survive, never a connection, a callback or old program code.
    history = sys.modules.get('lib.db.pickle_db')
    if history is not None and 'lib.db.pickle_db' not in imports:
        _bobbi.history = history.pickle_db.suspend()

    added = set(sys.path) - set(path)
    external = tuple(os.path.join(p, '') for p in added if p)
    sys.path[:] = path
    if external:
        for key in tuple(sys.path_importer_cache):
            if key in added or key.startswith(external):
                sys.path_importer_cache.pop(key, None)
    # Kodi owns this interpreter exclusively. A fresh package import also
    # refreshes from-imports (paths, clients, translated labels) and the boot
    # gate after an installer swap. Never remove modules supplied by the host.
    for name in sys.modules.keys() - imports:
        package = name.partition('.')[0]
        if package not in _PACKAGES and not (
            external and str(getattr(sys.modules.get(name), '__file__', '')).startswith(external)
        ):
            if package in _DEPENDENCIES:
                _bobbi.libraries[name] = _library_identity(name) if name == package else None
            continue
        module = sys.modules.pop(name, None)
        parent, _, child = name.rpartition('.')
        owner = sys.modules.get(parent)
        if module is not None and owner is not None and vars(owner).get(child) is module:
            delattr(owner, child)


def _workers():
    threading = sys.modules.get('threading')
    if threading is None:
        return set()
    return set(threading.enumerate()) - {threading.current_thread()}


def _invoke():
    # Kodi waits for all child threads before reusing this exact __main__.
    # An interrupted search can still have a DNS worker at script return.
    # Never unload modules or close its handles underneath that worker.
    pending = _bobbi.pending
    if pending:
        if _workers() - pending[2]:
            raise RuntimeError('Previous Kodi invocation is still running')
        _cleanup_request_state(*pending[:2])
        _bobbi.pending = None
    imports, path, workers = set(sys.modules), sys.path[:], _workers()
    try:
        if PathFinder in sys.meta_path:
            sys.meta_path.insert(sys.meta_path.index(PathFinder), _Source)
        from lib.boot_gate import ready
        installation = ready()
        if not installation:
            import xbmcgui
            xbmcgui.Dialog().ok('波比 TV', '安装尚未完成，请打开“波比 TV · 开始使用”恢复或重试。')
            raise SystemExit(0)

        if installation != _bobbi.installation or any(
            _library_identity(name) != identity for name, identity in _bobbi.libraries.items() if '.' not in name
        ):
            # A managed update may also replace bundled HTTP dependencies.
            # Forget only the imports acquired by this plugin interpreter.
            for name in _bobbi.libraries:
                sys.modules.pop(name, None)
                imports.discard(name)
            if _bobbi.installation is not None:
                invalidate_caches()
            _bobbi.libraries.clear()
            _bobbi.code.clear()
            _bobbi.installation = installation
        if _bobbi.history:
            from lib.db.pickle_db import pickle_db
            pickle_db.resume(_bobbi.history)
            _bobbi.history = None
        if len(sys.argv) > 2 and sys.argv[2].startswith(('?action=am6b_streaming_catalog&', '?action=search_item&api=tmdb&mode=anime&')):
            from lib.public_page import serve
            if serve(sys.argv):
                return
        from lib.router import addon_router
        addon_router(prepare_catalog=prepare_catalog)
    finally:
        if _Source in sys.meta_path:
            sys.meta_path.remove(_Source)
        if _workers() - workers:
            _bobbi.pending = imports, path, workers
            if not _bobbi.shutdown_registered:
                import atexit
                atexit.register(_shutdown)
                _bobbi.shutdown_registered = True
        else:
            _cleanup_request_state(imports, path)


_bobbi.running = True
try:
    _invoke()
finally:
    _bobbi.running = False
