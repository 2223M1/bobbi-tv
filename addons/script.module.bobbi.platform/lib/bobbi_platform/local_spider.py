"""Bounded request to an optional, explicitly installed Kodi companion. No listening port."""
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import BoundedSemaphore, Event, Thread
import time

from bobbi_core import t4
from bobbi_core.library_contract import MAX_CATALOG_BYTES, LibraryError, _json, _text

ADDON = 'script.module.bobbi.spiders'
_CAPACITY = BoundedSemaphore(3)


def _installation():
    import xbmc
    if not xbmc.getCondVisibility('System.AddonIsEnabled(' + ADDON + ')'):
        return None
    import xbmcaddon
    import xbmcvfs
    addon = xbmcaddon.Addon(ADDON)
    root = Path(xbmcvfs.translatePath(addon.getAddonInfo('path'))).resolve()
    if root.name != ADDON or not (root / 'worker.py').is_file():
        return None
    # sys.executable is usually Kodi itself inside an embedded interpreter.
    if os.name == 'nt':
        exe = Path(sys.executable)
        if exe.name.lower() != 'python.exe':
            return None
    else:
        exe = Path('/usr/bin/python3')
    if not exe.is_file() or not os.access(exe, os.X_OK):
        return None
    return root, exe


def _registry(root):
    with (root / 'sites.json').open('rb') as f:
        raw = f.read(65537)
    if len(raw) > 65536:
        raise ValueError()
    manifest = _json(raw)
    if not isinstance(manifest, dict) or manifest.get('schema') != 1:
        raise ValueError()
    rows = manifest.get('sites')
    if not isinstance(rows, dict) or not 1 <= len(rows) <= t4.MAX_SITES:
        raise ValueError()
    digest = hashlib.sha256(raw).hexdigest()
    return {_text(key, 128): digest for key, runtime in rows.items()
            if runtime == 'python' or (runtime == 'node' and Path('/usr/bin/node').is_file())}


def installed_sites():
    try:
        installation = _installation()
        return _registry(installation[0]) if installation else {}
    except (ImportError, AttributeError, RuntimeError, OSError, ValueError):
        return {}


def _stop(child):
    try:
        if os.name == 'posix':
            os.killpg(child.pid, signal.SIGKILL)
        else:
            child.kill()
    except OSError:
        pass
    try:
        child.wait(timeout=.4)
    except subprocess.TimeoutExpired:
        pass


def _exchange(child, request, check):
    done, replies = Event(), []

    def communicate():
        try:
            with child.stdout as stream:
                with child.stdin as sink:
                    sink.write(request)
                replies.append(stream.read(MAX_CATALOG_BYTES + 1))
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    thread = Thread(target=communicate, name='bobbi-spider-io', daemon=True)
    try:
        thread.start()
        while not done.wait(.04):
            check()
        check()
        if not replies or not replies[0] or len(replies[0]) > MAX_CATALOG_BYTES:
            raise LibraryError('T4_LOCAL_FAILED')
        while child.poll() is None:
            check()
            time.sleep(.01)
        if child.returncode:
            raise LibraryError('T4_LOCAL_FAILED')
        return replies[0]
    finally:
        if child.poll() is None or not done.is_set():
            _stop(child)
        if thread.is_alive():
            thread.join(.2)


def invoke(site, query, deadline, cancelled):
    end = min(deadline, time.monotonic() + 7)

    def check():
        if cancelled():
            raise LibraryError('T4_CANCELLED')
        if time.monotonic() >= end:
            raise LibraryError('T4_TIMEOUT')

    check()
    try:
        installed = _installation()
        if not installed:
            raise ValueError()
        root, exe = installed
        digest = _registry(root).get(site['key'])
        if not digest or site['api'] != t4.LOCAL_PREFIX + digest:
            raise ValueError()
    except (AttributeError, ImportError, OSError, ValueError, RuntimeError):
        raise LibraryError('T4_LOCAL_UNAVAILABLE') from None
    request = t4.compact(dict(key=site['key'], query=query, digest=digest)).encode('utf-8')
    if len(request) > 65536:
        raise LibraryError('T4_LIMIT')
    while not _CAPACITY.acquire(timeout=.04):
        check()
    try:
        check()
        child = subprocess.Popen([str(exe), '-I', '-B', str(root / 'worker.py')],
                                 cwd=str(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, close_fds=True,
                                 start_new_session=os.name == 'posix',
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return _exchange(child, request, check)
    except (OSError, subprocess.SubprocessError):
        raise LibraryError('T4_LOCAL_FAILED') from None
    finally:
        _CAPACITY.release()
