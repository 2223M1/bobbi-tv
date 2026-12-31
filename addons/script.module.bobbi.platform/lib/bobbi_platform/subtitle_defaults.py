"""One explicit Cinema visit may own Kodi's two subtitle defaults independently."""
from hashlib import sha256
import json
import os
import re
from uuid import uuid4

from . import kodi
from .paths import ProfileBinding, installation_root


CINEMA = 'skin.bobbi.cinema'
SERVICE = 'script.bobbi.opensubtitles'
SETTINGS = ('subtitles.movie', 'subtitles.tv')
RECEIPT = 'subtitle-defaults.json'


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._-]{0,256}', value)


def _read(key):
    result = kodi.rpc('Settings.GetSettingValue', dict(setting=key))
    if not isinstance(result, dict) or not _valid_id(result.get('value')):
        raise ValueError('SUBTITLE_SETTING_UNKNOWN')
    return result['value']


class SubtitleDefaults:
    def __init__(self, host, binding=None, current=lambda: True):
        from .profile_files import ProfileFile
        self.host = host
        self.binding = binding or ProfileBinding()
        self.current = current
        self.work = installation_root()
        root = self.binding.root()
        self.file = ProfileFile(root, RECEIPT)
        self.owner = sha256(os.fsencode(root)).hexdigest()

    def valid(self):
        return (not self.host.monitor.abortRequested() and self.current() and self.binding.is_current()
                and self.work == installation_root())

    def _check(self, skin, removing=False):
        host = self.host
        if (not self.valid() or not isinstance(skin, str) or not skin.startswith('skin.')
                or host.xbmc.getSkinDir() != skin or host.skin() != skin
                or host.xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')
                or (not removing and host.xbmc.getCondVisibility('System.HasVisibleModalDialog'))
                or host.xbmc.Player().isPlaying() or not self.valid()):
            raise ValueError('SUBTITLE_VISIT_CHANGED')

    def _owned(self, raw):
        if raw is None:
            return {}
        from .updates import _json
        row = _json(raw)
        if (type(row) is not dict or set(row) != {'schema', 'profile', 'nonce', 'target', 'confirmed'}
                or type(row['schema']) is not int or row['schema'] != 1 or row['profile'] != self.owner
                or type(row['nonce']) is not str or not re.fullmatch('[a-f0-9]{32}', row['nonce'])
                or row['target'] != SERVICE or type(row['confirmed']) is not dict
                or any(key not in SETTINGS or not _valid_id(value) or value == SERVICE
                       for key, value in row['confirmed'].items())):
            raise ValueError('SUBTITLE_RECEIPT_INVALID')
        return row['confirmed']

    def _save(self, raw, owned, *, pending=False):
        data = None
        if owned or pending:
            data = json.dumps(dict(schema=1, profile=self.owner, nonce=uuid4().hex,
                                   target=SERVICE, confirmed=owned), sort_keys=True).encode()
        self.file.replace(raw, data, self.valid)
        return data

    def _switch(self, raw, key, before, target, skin, removing=False):
        # A failed or unanswered setter must never authorize another write.
        owned = self._owned(raw)
        if target == SERVICE:
            if before == SERVICE or (self.host.details(SERVICE) or {}).get('enabled') is not True:
                raise ValueError('SUBTITLE_SERVICE_UNAVAILABLE')
        elif before != SERVICE or owned.get(key) != target:
            raise ValueError('SUBTITLE_RECEIPT_INVALID')
        self._check(skin, removing)
        owned.pop(key, None)
        pending = self._save(raw, owned, pending=True)
        if _read(key) != before or self.file.read() != pending:
            raise ValueError('SUBTITLE_SETTING_CHANGED')
        self._check(skin, removing)
        if (kodi.rpc('Settings.SetSettingValue', dict(setting=key, value=target)) is not True
                or not self.valid() or _read(key) != target or not self.valid()):
            raise ValueError('SUBTITLE_CHANGE_UNCONFIRMED')
        if target == SERVICE:
            owned[key] = before
        return self._save(pending, owned)

    def _release(self, raw, skin, *, removing=False):
        for key, previous in self._owned(raw).items():
            if _read(key) == SERVICE:
                raw = self._switch(raw, key, SERVICE, previous, skin, removing)
        if raw is not None:
            self._save(raw, {})  # Changed or unconfirmed settings no longer belong to this visit.

    def choose(self, dialog, text):
        from .ce_installer import installed_sequence, read_installation
        from .updates import _Lock
        state = read_installation(self.work)
        self._check(CINEMA)
        if not installed_sequence(state):
            raise ValueError('SUBTITLE_INSTALLATION_UNKNOWN')
        raw = self.file.read()
        snapshot = {key: _read(key) for key in SETTINGS}
        owned = self._owned(raw)
        release = any(snapshot[key] == SERVICE for key in owned)
        title = text(32129, '默认字幕服务', 'Default Subtitle Service')
        if release:
            question = text(32131, '恢复原来的字幕服务？', 'Restore previous subtitle services?')
        elif all(value == SERVICE for value in snapshot.values()):
            dialog.notification(title, text(32132, '已使用波比 TV', 'Already using Bobbi TV'))
            return
        else:
            question = text(32130, '电影和剧集都使用波比 TV 字幕服务？',
                            'Use Bobbi TV subtitles for movies and TV shows?')
        if not self.valid() or dialog.yesno(title, question) is not True:
            return
        with _Lock(self.work / 'installation.lock'):
            self._check(CINEMA)
            if (read_installation(self.work) != state or self.file.read() != raw
                    or any(_read(key) != value for key, value in snapshot.items())):
                raise ValueError('SUBTITLE_PREVIEW_CHANGED')
            if release:
                self._release(raw, CINEMA)
                return
            if raw is not None:
                raw = self._save(raw, {})
            self._bind(snapshot)

    def initialize(self, first):
        """The first confirmed Cinema visit may fill only still-empty settings."""
        from .ce_installer import read_installation
        from .updates import _Lock
        with _Lock(self.work / 'installation.lock'):
            self._check(CINEMA)
            if self.file.read() is not None or read_installation(self.work) != first:
                return
            self._bind({key: '' for key in SETTINGS if _read(key) == ''})

    def _bind(self, snapshot):
        raw = None
        for key, value in snapshot.items():
            if value != SERVICE:
                try:
                    raw = self._switch(raw, key, value, SERVICE, CINEMA)
                except (OSError, RuntimeError, ValueError, TypeError):
                    # Kodi has no multi-setting transaction. If the second write
                    # failed, undo just the first confirmed one, never the uncertain one.
                    if raw and self.valid():
                        pending = self.file.read()
                        if self._owned(pending) == self._owned(raw):
                            self._release(pending, CINEMA)
                    raise

    def remove(self):
        """The installer holds installation.lock before disabling any programs."""
        try:
            raw = self.file.read()
            self._owned(raw)
        except (OSError, RuntimeError, TypeError, ValueError):
            return
        if raw is not None:
            skin = self.host.xbmc.getSkinDir()
            if skin == CINEMA:
                raise ValueError('SUBTITLE_VISIT_CHANGED')
            self._check(skin, removing=True)
            self._release(raw, skin, removing=True)

    def reconcile(self, skin):
        from .ce_installer import installed_sequence, read_installation
        from .updates import _Lock
        raw = self.file.read()
        if raw is None:
            return
        owned = self._owned(raw)
        release = skin != CINEMA or (self.host.details(SERVICE) or {}).get('enabled') is not True
        if not release and owned and all(_read(key) == SERVICE for key in owned):
            return
        with _Lock(self.work / 'installation.lock'):
            self._check(skin)
            if raw != self.file.read() or not installed_sequence(read_installation(self.work)):
                return
            if release:
                self._release(raw, skin)
            else:
                self._save(raw, {key: value for key, value in owned.items() if _read(key) == SERVICE})


def observe(root, current, skin):
    """Only an existing, profile-bound receipt warrants a Kodi read. Never auto-bind."""
    if not (root / RECEIPT).is_file() or not current():
        return
    from .ce_kodi_host import KodiHost
    host = KodiHost()
    if host.xbmc.Player().isPlaying() or host.xbmc.getCondVisibility('System.HasVisibleModalDialog'):
        return
    defaults = SubtitleDefaults(host, current=current)
    if defaults.file.path.parent == root and defaults.valid():
        defaults.reconcile(skin)
