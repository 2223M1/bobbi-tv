"""Select and restore Cinema navigation sounds for one Kodi profile.

The installer and the running service share this module and the installation
lock. Volume, sound mode and player settings are read-only here. Pending
or contradictory receipts cannot authorize a later setter.
"""
import time

from . import kodi
from .paths import ProfileBinding, installation_root


CINEMA = 'skin.bobbi.cinema'
KODI = 'resource.uisounds.kodi'
BOBBI = 'resource.uisounds.bobbi-modern'
THEME = 'lookandfeel.soundskin'
MODE = 'audiooutput.guisoundmode'
GAIN = 'audiooutput.guisoundvolume'
RECEIPT = 'ui-sound-theme.json'


class _VisitBusy(ValueError):
    """An otherwise current visit is waiting for the player or a dialog."""


def _read(key):
    result = kodi.rpc('Settings.GetSettingValue', {'setting': key})
    if not isinstance(result, dict) or 'value' not in result:
        raise ValueError('SOUND_SETTING_UNAVAILABLE')
    return result['value']


def _theme():
    value = _read(THEME)
    if type(value) is not str or len(value) > 256:
        raise ValueError('SOUND_THEME_UNKNOWN')
    return value


def _enabled(settings):
    theme, mode, gain = settings
    return (theme == KODI and type(mode) is int and mode in (1, 2)
            and type(gain) is int and 0 < gain <= 100)


def _changed(status, settings):
    return ((status == 'active' and settings[0] != BOBBI)
            or (status == 'released' and not _enabled(settings)))


class SoundTheme:
    def __init__(self, host, binding=None, *, current=lambda: True):
        from hashlib import sha256
        import os
        from .profile_files import ProfileFile
        self.host = host
        self.binding = binding or ProfileBinding()
        root = self.binding.root()
        self.file = ProfileFile(root, RECEIPT)
        self.owner = sha256(os.fsencode(root)).hexdigest()
        self.work = installation_root()
        self.current = current

    def valid(self):
        return (not self.host.monitor.abortRequested() and self.current() and self.binding.is_current()
                and installation_root() == self.work)

    def selected(self):
        return self.valid() and _theme() == BOBBI and self.valid()

    def _check(self, skin, *, removing=False):
        xbmc = self.host.xbmc
        if (not self.valid() or not isinstance(skin, str) or not skin.startswith('skin.')
                or xbmc.getSkinDir() != skin or self.host.skin() != skin):
            raise ValueError('SOUND_VISIT_CHANGED')
        if (xbmc.getCondVisibility('Window.IsVisible(yesnodialog)')
                or (not removing and xbmc.getCondVisibility('System.HasVisibleModalDialog'))
                or xbmc.Player().isPlaying()):
            raise _VisitBusy('SOUND_VISIT_BUSY')
        if not self.valid():
            raise ValueError('SOUND_VISIT_CHANGED')

    def _record(self, status, *, before=None, target=None, accepted=None, readback=None):
        import json
        from uuid import uuid4
        return json.dumps(dict(schema=1, profile=self.owner, id=uuid4().hex, status=status,
                               before=before, target=target, accepted=accepted, readback=readback),
                          sort_keys=True, separators=(',', ':')).encode()

    def _status(self, raw):
        if raw is None:
            return None
        from .updates import _json
        data = _json(raw)
        if (not isinstance(data, dict) or type(data.get('schema')) is not int or data['schema'] != 1
                or data.get('profile') != self.owner or type(data.get('id')) is not str
                or len(data['id']) != 32 or any(c not in '0123456789abcdef' for c in data['id'])
                or set(data) != {'schema', 'profile', 'id', 'status', 'before', 'target', 'accepted', 'readback'}):
            raise ValueError('SOUND_RECEIPT_INVALID')
        status = data['status']
        if status in ('active', 'released'):
            before, target = (KODI, BOBBI) if status == 'active' else (BOBBI, KODI)
            if (data['accepted'] is not True or data['before'] != before
                    or data['target'] != target or data['readback'] != target):
                raise ValueError('SOUND_RECEIPT_INVALID')
        elif status not in ('declined', 'pending', 'uncertain', 'off'):
            raise ValueError('SOUND_RECEIPT_INVALID')
        return status

    def _settings(self):
        return _theme(), _read(MODE), _read(GAIN)

    def _switch(self, raw, skin, target, status, *, snapshot=None, removing=False):
        before = KODI if target == BOBBI else BOBBI
        if target == KODI and self._status(raw) != 'active':
            raise ValueError('SOUND_RECEIPT_INVALID')
        if ((self.host.details(KODI) or {}).get('enabled') is not True or
                (target == BOBBI and (self.host.details(BOBBI) or {}).get('enabled') is not True)):
            raise ValueError('SOUND_THEME_UNAVAILABLE')
        self._check(skin, removing=removing)
        # Drop the previous authority *before* crossing the RPC boundary.
        # If Kodi exits here, a matching theme alone proves nothing.
        pending = self._record('pending', before=before, target=target)
        self.file.replace(raw, pending, self.valid)
        try:
            if target == BOBBI:
                observed = self._settings()
                if not _enabled(observed) or observed != snapshot:
                    raise ValueError('SOUND_SETTINGS_CHANGED')
            if _theme() != before or self.file.read() != pending:
                raise ValueError('SOUND_THEME_CHANGED')
            self._check(skin, removing=removing)
        except _VisitBusy:
            # No setter has been sent. Preserve the exact receipt so the
            # same visit can recheck it when idle. Never retry after dispatch.
            self.file.replace(pending, raw, self.valid)
            raise
        accepted = readback = None
        try:
            accepted = kodi.rpc('Settings.SetSettingValue', dict(setting=THEME, value=target)) is True
            if self.valid():
                readback = _theme()
        finally:
            confirmed = accepted is True and readback == target
            if self.valid():
                result = self._record(status if confirmed else 'uncertain', before=before, target=target,
                                      accepted=accepted, readback=readback)
                self.file.replace(pending, result, self.valid)
        if not confirmed or not self.valid():
            raise ValueError('SOUND_CHANGE_UNCONFIRMED')
        return result

    def preview(self, first=None):
        """Read before a foreground choice. Never hold an installation lock over a dialog."""
        from .ce_installer import installed_sequence, read_installation
        from .updates import _Lock
        state = read_installation(self.work)
        if not installed_sequence(state) or (first is not None and state != first):
            return None
        raw = self.file.read()
        if first is not None and raw is not None:
            return None
        self._check(CINEMA)
        status, settings = self._status(raw), self._settings()
        if status == 'active' and settings[0] == BOBBI:
            return KODI, state, raw, settings
        if _changed(status, settings):
            # The settings page has seen a manual change. Even if the user
            # later selects Bobbi again, this earlier write no longer owns it.
            with _Lock(self.work / 'installation.lock'):
                self._check(CINEMA)
                if state != read_installation(self.work):
                    raise ValueError('SOUND_PREVIEW_CHANGED')
                retired = self._record('off')
                self.file.replace(raw, retired, self.valid)
                raw = retired
        if (_enabled(settings) and (self.host.details(BOBBI) or {}).get('enabled') is True
                and (self.host.details(KODI) or {}).get('enabled') is True):
            self._check(CINEMA)
            return BOBBI, state, raw, settings
        return None

    def choose(self, preview, consent, *, first=False):
        from .ce_installer import read_installation
        from .updates import _Lock
        target, state, raw, settings = preview
        status = self._status(raw)
        if consent is not True and not first and status not in ('released', 'active'):
            return
        with _Lock(self.work / 'installation.lock'):
            self._check(CINEMA)
            if state != read_installation(self.work) or self.file.read() != raw:
                raise ValueError('SOUND_PREVIEW_CHANGED')
            observed = self._settings()
            if observed != settings:
                if _changed(status, observed):
                    self.file.replace(raw, self._record('off'), self.valid)
                if consent is not True:
                    return
                raise ValueError('SOUND_PREVIEW_CHANGED')
            if consent is not True:
                if first or status == 'released':
                    self.file.replace(raw, self._record('declined'), self.valid)
            else:
                self._switch(raw, CINEMA, target, 'active' if target == BOBBI else 'off', snapshot=settings)

    def reconcile(self, skin, *, entered=False):
        """One settled visit. Only a prior opt-in can follow a return to Cinema."""
        from .ce_installer import installed_sequence, read_installation
        from .updates import _Lock
        raw = self.file.read()
        status = self._status(raw)
        if status not in ('active', 'released'):
            return
        with _Lock(self.work / 'installation.lock'):
            if not installed_sequence(read_installation(self.work)) or raw != self.file.read():
                return
            self._check(skin)
            if status == 'active':
                if _theme() != BOBBI:
                    self.file.replace(raw, self._record('off'), self.valid)
                elif skin != CINEMA:
                    self._switch(raw, skin, KODI, 'released')
            elif status == 'released':
                settings = self._settings()
                if not _enabled(settings):
                    self.file.replace(raw, self._record('off'), self.valid)
                elif skin == CINEMA and entered:
                    self._switch(raw, skin, BOBBI, 'active', snapshot=settings)

    def remove(self):
        """Caller holds installation.lock and has already confirmed the skin exit."""
        try:
            raw = self.file.read()
            status = self._status(raw)
        except (OSError, RuntimeError, TypeError, ValueError):
            return  # A redirected, edited or foreign file grants no ownership.
        if status is None:
            return
        skin = self.host.xbmc.getSkinDir()
        if skin == CINEMA:
            raise ValueError('SOUND_VISIT_CHANGED')
        if status == 'active' and self.host.monitor.waitForAbort(.35):
            raise ValueError('SOUND_VISIT_CHANGED')
        self._check(skin, removing=True)
        if status == 'active' and _theme() == BOBBI:
            raw = self._switch(raw, skin, KODI, 'off', removing=True)
        self.file.replace(raw, None, self.valid)


def visit(root, current, *, entered):
    """Observe a native skin change without blocking playback or opening dialogs."""
    if not (root / RECEIPT).is_file() or not current():
        return None
    from .ce_kodi_host import KodiHost
    from .updates import Busy
    host = KodiHost()
    theme = SoundTheme(host, current=current)
    raw = theme.file.read()
    if theme.file.path.parent != root or theme._status(raw) not in ('active', 'released'):
        return None
    skin = host.xbmc.getSkinDir()
    started = time.monotonic()
    ready = started + 12  # Same missed-prompt guard as KodiHost.wait_for_skin.
    due = started

    def tick():
        nonlocal due, ready
        now = time.monotonic()
        if now < due:
            return True
        if not theme.valid() or host.xbmc.getSkinDir() != skin:
            return False
        # A user can leave another modal open as long as they like. Reduce
        # the probing rate, but keep the pending release until a settled visit.
        due = now + (.2 if now - started <= 45 else 1.)
        if host._is_keep_skin_dialog(skin):
            ready = due + .35  # Closing the dialog can precede Kodi's rollback.
            return True
        if host.xbmc.getCondVisibility('System.HasVisibleModalDialog'):
            ready = max(ready, due + .35)
            return True
        if now < ready:
            return True
        if host.xbmc.Player().isPlaying():
            due = now + 1
            return True
        if theme.file.read() != raw:
            return False  # A foreground decision superseded this visit.
        try:
            theme.reconcile(skin, entered=entered)
        except (Busy, _VisitBusy):
            # A temporary upgrade handoff, playback or a newly opened modal
            # can defer the decision without granting a new visit.
            due = now + 1
            return True
        return False
    return tick
