"""Portable paths and explicit configuration; importing does not touch the disk."""
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

ADDON_ID = 'script.module.bobbi.platform'
DEFAULTS = {
    'schema': 1, 'profile': 'kodi', 'update_channel': 'preview',
    'automatic_updates': False, 'source_selection': 'manual',
    'audio': 'original', 'subtitles': 'zh', 'transcode': False,
    'library_root': '', 'cd2_url': '', 'helper_url': '',
}


def coreelec(os_release=Path('/etc/os-release')):
    """Identify the host without importing installation or update code."""
    if sys.platform != 'linux':
        return False
    try:
        return any(line.strip().lower() in ('id=coreelec', 'id="coreelec"', "id='coreelec'")
                   for line in os_release.read_text(encoding='utf-8').splitlines())
    except (OSError, UnicodeError):
        return False


class DeviceSession:
    """Hold the profile and skin that opened this dialog, including during confirmation."""

    def __init__(self):
        import xbmc
        import xbmcvfs
        from .i18n import is_english
        from .kodi import rpc
        from .paths import ProfileBinding

        self.binding = ProfileBinding()
        self._translate = xbmcvfs.translatePath
        self.profile = self._root('profile')
        self.master = self._root('masterprofile')
        self.english = is_english()
        self.info = xbmc.getInfoLabel
        self.rpc = rpc
        self.execute = xbmc.executebuiltin
        self._skin = xbmc.getSkinDir
        self.skin = self._skin()
        self._visible = xbmc.getCondVisibility
        self._abort = xbmc.Monitor().abortRequested
        self._playing = xbmc.Player().isPlaying
        self._revoked = False

    def _root(self, key):
        path = Path(self._translate('special://' + key + '/'))
        if not path.is_absolute():
            raise ValueError('PROFILE_UNAVAILABLE')
        return path.resolve()

    def text(self, zh, en):
        return en if self.english else zh

    def current(self):
        if self._revoked:
            return False
        try:
            self._revoked = (self._abort() or self._skin() != self.skin
                             or self._root('profile') != self.profile or self._root('masterprofile') != self.master
                             or not self.binding.is_current())
        except (OSError, RuntimeError, ValueError):
            self._revoked = True
        return not self._revoked

    def unlocked(self):
        if not self.current():
            return False
        unlocked = self._visible('System.HasLocks') is False or self._visible('System.IsMaster') is True
        return unlocked and self.current()

    def writable(self):
        return self.unlocked() and not self._playing() and self.current()

    def can_eject(self, path):
        if self.profile != self.master or not self.unlocked():
            return False
        if self._playing():
            import xbmc
            try:
                item = xbmc.Player().getPlayingFile()
            except (AttributeError, OSError, RuntimeError):
                return False
            if not item:
                return False
            from urllib.parse import unquote
            normalized = unquote(item).replace('\\', '/')
            if normalized == path or path + '/' in normalized:
                return False
        return self.current()

    def can_manage_device(self):
        return self.profile == self.master and self.writable()


def private_path(translate, relative=''):
    translated = Path(translate('special://profile/addon_data/' + ADDON_ID))
    if not translated.is_absolute():
        raise ValueError('Kodi profile must resolve to an absolute local directory')
    root = translated.resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise ValueError('Path outside bobbi profile')
    return target


def validate_config(value):
    if (not isinstance(value, dict) or set(value) != set(DEFAULTS)
            or type(value['schema']) is not int or value['schema'] != 1):
        raise ValueError('Unknown bobbi configuration schema')
    if value['profile'] not in ('kodi', 'coreelec', 'android'):
        raise ValueError('Unknown platform')
    if value['update_channel'] not in ('preview', 'stable'):
        raise ValueError('Unknown update channel')
    if type(value['automatic_updates']) is not bool:
        raise ValueError('Invalid update preference')
    if (value['source_selection'] != 'manual' or value['audio'] != 'original'
            or value['subtitles'] != 'zh' or value['transcode'] is not False):
        raise ValueError('Unsupported playback policy')
    for key in ('library_root', 'cd2_url', 'helper_url'):
        if not isinstance(value[key], str) or len(value[key]) > 2048 or any(ord(c) < 32 for c in value[key]):
            raise ValueError('Invalid configured endpoint')
    for key in ('cd2_url', 'helper_url'):
        if not value[key]:
            continue
        url = urlsplit(value[key])
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username
                or url.password or url.fragment or url.query):
            raise ValueError('Endpoint must not embed credentials or query parameters')
        if key == 'helper_url' and url.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('Android helper is device-local')
    return dict(value)


def load_config(path):
    path = Path(path)
    if not path.exists():
        return dict(DEFAULTS)
    if path.is_symlink() or path.stat().st_size > 16384:
        raise ValueError('Invalid configuration file')
    return validate_config(json.loads(path.read_text(encoding='utf-8')))


def save_config(path, value):
    data = json.dumps(validate_config(value), ensure_ascii=False, indent=2) + '\n'
    path = Path(path)
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('Symlink configuration path')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.config-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
