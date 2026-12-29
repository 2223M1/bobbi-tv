"""Opt-in CoreELEC engine; fixed hashes, private files, no system service edits."""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import stat
import subprocess
import tempfile
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler, Request
from urllib.parse import urlsplit
from .paths import ProfileBinding, file_stamp, profile
from .profile_files import ProfileFile, read_plain
from .pairing import Pairing, load, save, engine_document
from .torrserver import TorrServerClient, TorrServerError

VERSION = 'MatriX.147'
BINARIES = {
    'arm7': (62259360, '2c70daa57ebbc390024ef5276bdf2dda905ea1cb6e61eb791ba2c706b1505f16'),
    'arm64': (60948640, 'fbe0f668a2a22801db891afb52e1b96e4ec762dcbf979bec2a45917848456a1c'),
}
# MatriX.147 server/torr/torrent.go adds retrackers to every spec in mode 1,
# before private metadata is known. Even an empty TrackersListURL uses mirrors.
# Only the public source adapter may add trackers to its own selected magnet.
_ORIGINAL_147 = {'BitTorr': dict(CacheSize=67108864, PreloadCache=50, ConnectionsLimit=25,
    TorrentDisconnectTimeout=30, ReaderReadAHead=95, ResponsiveMode=True, ShowFSActiveTorr=True,
    StoreSettingsInJson=True, StoreViewedInJson=False, RetrackersMode=0, TrackersListURL='',
    DefaultTrackers='', UseDisk=False, TorrentsSavePath='', EnableBonjour=False, EnableLPD=False,
    EnableDLNA=False, EnableRutorSearch=False, EnableTorznabSearch=False, DisableUPNP=True,
    EnableDebug=False, EnableIPv6=False)}
SETTINGS = {'BitTorr': dict(_ORIGINAL_147['BitTorr'], CacheSize=128 * 1024 ** 2,
                            ReaderReadAHead=50, ConnectionsLimit=48)}
_BACKUP_147 = 'settings.before-128MiB-MatriX.147.json'


def architecture():
    try:
        release = Path('/etc/os-release').read_text()
    except OSError:
        raise ValueError('Only CoreELEC is supported by this installer') from None
    if platform.system() != 'Linux' or ('id="coreelec"' not in release.lower() and 'id=coreelec' not in release.lower()):
        raise ValueError('Only CoreELEC is supported by this installer')
    if platform.machine().lower() not in ('aarch64', 'arm64', 'armv7l', 'armv8l'):
        raise ValueError('Unsupported CoreELEC CPU')
    return 'arm64' if ctypes.sizeof(ctypes.c_void_p) == 8 else 'arm7'


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urlsplit(newurl)
        if (parts.scheme != 'https' or parts.hostname not in
                ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com')
                or parts.username or parts.password):
            raise ValueError('Engine download redirect rejected')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _existing_settings(path):
    # An unreadable document would make MatriX fall back to its own defaults,
    # including global retrackers. Leave it intact and stop this installation.
    if path.is_symlink():
        raise ValueError('Invalid engine settings path')
    if not path.exists():
        return False
    if not path.is_file() or path.stat().st_size > 1024 ** 2:
        raise ValueError('Invalid engine settings path')
    try:
        document = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        raise ValueError('Invalid engine settings') from None
    if not isinstance(document, dict) or not isinstance(document.get('BitTorr'), dict):
        raise ValueError('Invalid engine settings')
    return True


def install(cancelled=lambda: False, progress=lambda value: None):
    arch = architecture()
    root = profile(name='engine')
    root.mkdir(exist_ok=True)
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError('Invalid engine path')
    _existing_settings(root / 'settings.json')
    target = root / ('TorrServer-' + VERSION + '-' + arch)
    size, digest = BINARIES[arch]
    if not target.exists() or target.stat().st_size != size or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        fd, temporary = tempfile.mkstemp(dir=str(root), prefix='.engine-')
        try:
            url = 'https://github.com/YouROK/TorrServer/releases/download/' + VERSION + '/TorrServer-linux-' + arch
            opener = build_opener(ProxyHandler({}), Redirect())
            hashed, total = hashlib.sha256(), 0
            with os.fdopen(fd, 'wb') as output, opener.open(Request(url), timeout=10) as response:
                while True:
                    if cancelled():
                        raise ValueError('Installation cancelled')
                    block = response.read(128 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > size:
                        raise ValueError('Engine size mismatch')
                    output.write(block)
                    hashed.update(block)
                    progress(int(100 * total / size))
                output.flush()
                os.fsync(output.fileno())
            if total != size or hashed.hexdigest() != digest:
                raise ValueError('Engine hash mismatch')
            os.chmod(temporary, 0o700)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    pair_path = profile(name='helper-pairing.json')
    if pair_path.parent != root.parent or cancelled():
        raise ValueError('Installation cancelled')
    pairing = load(pair_path)
    if pairing is None:
        pairing = Pairing('http://127.0.0.1:8090', 'bobbi_' + secrets.token_hex(6), secrets.token_hex(24))
        save(pair_path, pairing)
    elif pairing.endpoint != 'http://127.0.0.1:8090':
        raise ValueError('Existing helper configuration must be removed explicitly first')
    # Generated files belong exclusively to this addon, never ~/.config or /storage services.
    for name, value in [('accs.db', {pairing.username: pairing.password}), ('settings.json', SETTINGS)]:
        fd, temp = tempfile.mkstemp(dir=str(root), prefix='.config-')
        try:
            with os.fdopen(fd, 'w') as output:
                json.dump(value, output)
            if name == 'settings.json':
                # Atomic create only. A reinstall or a concurrent settings save
                # must keep the whole existing document, including unknown keys.
                try:
                    os.link(temp, root / name)
                except FileExistsError:
                    if not _existing_settings(root / name):
                        raise ValueError('Engine settings changed during installation') from None
            else:
                os.replace(temp, root / name)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    (root / 'enabled').write_text(arch, encoding='ascii')


@contextmanager
def _offline_database(root):
    # MatriX.147 settings/db.go opens config.db with bbolt before listening.
    # An existing instance can therefore own this profile even with a free
    # port. Take the same nonblocking flock, never create or alter its DB.
    path = root / 'config.db'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        yield lambda: not os.path.lexists(path)
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or os.name != 'posix':
            raise ValueError('Invalid engine database')
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield lambda: os.path.samestat(info, path.lstat())
    finally:
        os.close(fd)


def _migrate_original_defaults(root, arch, pairing, current):
    """One cold-start upgrade of the exact installer output. Never edit a live server."""
    if VERSION != 'MatriX.147':
        return
    settings = ProfileFile(root, 'settings.json')
    backup = ProfileFile(root, _BACKUP_147)
    before = json.dumps(_ORIGINAL_147).encode('ascii')
    # Even an extra key, a false/0 change, duplicate JSON field or an existing
    # rollback copy disqualifies the file. Restoring the backup is sticky.
    if settings.read() != before or backup.read() is not None:
        return
    document = engine_document(pairing)
    account = json.dumps({pairing.username: pairing.password}).encode('ascii')

    def owned():
        return (current() and read_plain(root / 'enabled') == arch.encode('ascii')
                and read_plain(root / 'accs.db') == account
                and engine_document(load(root.parent / 'helper-pairing.json')) == document)

    if not owned():
        return
    # ProfileFile rechecks under a directory lock and fsyncs both files and
    # their directory. Never overwrite a previous backup or concurrent edit.
    backup.replace(None, before, lambda: owned() and settings.read() == before)
    settings.replace(before, json.dumps(SETTINGS).encode('ascii'),
                     lambda: owned() and backup.read() == before)


class Engine:
    def __init__(self):
        self.process = None
        self.attempted = False

    def tick(self, cancelled=lambda: False):
        if self.attempted or cancelled():
            return
        root = profile(name='engine')
        if not (root / 'enabled').is_file():
            return
        binding = ProfileBinding()
        if root != binding.root() / 'engine':
            raise ValueError('Invalid engine path')
        self.attempted = True
        arch = architecture()
        if (root / 'enabled').read_text() != arch:
            raise ValueError('Installed engine architecture changed')
        binary = root / ('TorrServer-' + VERSION + '-' + arch)
        size, digest = BINARIES[arch]
        stamp = file_stamp(binary)
        if binary.is_symlink() or binary.stat().st_size != size or hashlib.sha256(binary.read_bytes()).hexdigest() != digest:
            raise ValueError('Installed engine does not match lock')
        if cancelled():
            return
        binding.require_current()
        pairing = load(root.parent / 'helper-pairing.json')
        try:
            TorrServerClient(engine_document(pairing)).ready()
            return  # Already running with this installation's authenticated credentials.
        except (TorrServerError, ValueError):
            pass
        with socket.socket() as check:
            check.bind(('127.0.0.1', 8090))  # Busy port is a failure, never kill another service.
            with _offline_database(root) as same_database:
                def current():
                    return (not cancelled() and binding.is_current() and same_database()
                            and not binary.is_symlink() and file_stamp(binary) == stamp)

                try:
                    _migrate_original_defaults(root, arch, pairing, current)
                except (OSError, ValueError, TorrServerError):
                    pass  # Optional upgrade failure leaves the original settings usable.
                binding.require_current()
                if not current():
                    return
        if cancelled():
            return
        self.process = subprocess.Popen([str(binary), '-i', '127.0.0.1', '-p', '8090', '-d', str(root),
            '-a', '-l', '/dev/null', '-w', '/dev/null'], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)

    def close(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
