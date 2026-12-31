"""Select and restore Cinema navigation sounds for one Kodi profile.

The installer and the running service share this module and the installation
lock. Volume, sound mode and player settings are read-only here. Pending
or contradictory receipts cannot authorize a later setter.
"""
import re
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


def _restorable(value):
    return (isinstance(value, str) and value != BOBBI and '..' not in value
            and re.fullmatch(r'resource\.uisounds\.[A-Za-z0-9_.-]{1,100}', value) is not None)


def _enabled(settings):
    theme, mode, gain = settings
    return (_restorable(theme) and type(mode) is int and mode in (1, 2)
            and type(gain) is int and 0 < gain <= 100)


def _changed(status, settings, raw):
    from .updates import _json
    return ((status == 'active' and settings[0] != BOBBI)
            or (status == 'released' and (not _enabled(settings) or settings[0] != _json(raw)['target'])))


def pin_upgrade_choice(host, state):
    """Called under installation.lock before temporarily leaving Cinema."""
    from .updates import _json
    try:
        theme = SoundTheme(host)
        raw = theme.file.read()
        if (theme._status(raw) == 'active' and host.skin() == host.xbmc.getSkinDir() == CINEMA
                and theme.selected()):
            state['sound_choice'] = dict(tx=state['tx'], id=_json(raw)['id'])
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass  # The optional theme cannot prevent a program upgrade.


def upgrade_offer(binding, state=None):
    """Pin a completed Cinema upgrade before the attended skin change."""
    from .ce_installer import installed_sequence, read_installation
    from .profile_files import ProfileFile
    try:
        if state is None:
            state = read_installation(installation_root())
        if not installed_sequence(state) or state['phase'] != 'complete':
            return None
        items = {row['id']: row['had_old'] for row in state['items']}
        if (items.get(CINEMA) and BOBBI in items and 'plugin.video.bobbi' in items
                and binding.is_current() and ProfileFile(binding.root(), RECEIPT).read() is None):
            return state
    except (OSError, RuntimeError, ValueError):
        pass  # Optional prompts cannot block entry or replace an unreadable receipt.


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

    def _record(self, status, *, before=None, target=None, accepted=None, readback=None, choice=None):
        import json
        from uuid import uuid4
        other = before if target == BOBBI else target
        schema = 2 if _restorable(other) and other != KODI else 1
        return json.dumps(dict(schema=schema, profile=self.owner, id=choice or uuid4().hex, status=status,
                               before=before, target=target, accepted=accepted, readback=readback),
                          sort_keys=True, separators=(',', ':')).encode()

    def _status(self, raw):
        if raw is None:
            return None
        from .updates import _json
        data = _json(raw)
        if (not isinstance(data, dict) or type(data.get('schema')) is not int or data['schema'] not in (1, 2)
                or data.get('profile') != self.owner or type(data.get('id')) is not str
                or len(data['id']) != 32 or any(c not in '0123456789abcdef' for c in data['id'])
                or set(data) != {'schema', 'profile', 'id', 'status', 'before', 'target', 'accepted', 'readback'}):
            raise ValueError('SOUND_RECEIPT_INVALID')
        status = data['status']
        if status in ('active', 'released'):
            original = data['before'] if status == 'active' else data['target']
            if not _restorable(original) or (data['schema'] == 1) != (original == KODI):
                raise ValueError('SOUND_RECEIPT_INVALID')
            before, target = (original, BOBBI) if status == 'active' else (BOBBI, original)
            if (data['accepted'] is not True or data['before'] != before
                    or data['target'] != target or data['readback'] != target):
                raise ValueError('SOUND_RECEIPT_INVALID')
        elif status not in ('declined', 'pending', 'uncertain', 'off'):
            raise ValueError('SOUND_RECEIPT_INVALID')
        return status

    def _settings(self):
        return _theme(), _read(MODE), _read(GAIN)

    def _switch(self, raw, skin, target, status, *, snapshot=None, removing=False, choice=None):
        from .updates import _json
        before = snapshot[0] if target == BOBBI else BOBBI
        original = before if target == BOBBI else target
        if (not _restorable(original) or (target != BOBBI and
                (self._status(raw) != 'active' or target != _json(raw)['before']))):
            raise ValueError('SOUND_RECEIPT_INVALID')
        if ((self.host.details(original) or {}).get('enabled') is not True or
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
                                      accepted=accepted, readback=readback, choice=choice if confirmed else None)
                self.file.replace(pending, result, self.valid)
        if not confirmed or not self.valid():
            raise ValueError('SOUND_CHANGE_UNCONFIRMED')
        return result

    def preview(self, first=None):
        """For a first sound choice, require the same installation and no receipt."""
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
            from .updates import _json
            return _json(raw)['before'], state, raw, settings
        if _changed(status, settings, raw):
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
                and (self.host.details(settings[0]) or {}).get('enabled') is True):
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
                if _changed(status, observed, raw):
                    self.file.replace(raw, self._record('off'), self.valid)
                if consent is not True:
                    return
                raise ValueError('SOUND_PREVIEW_CHANGED')
            if consent is not True:
                if first or status == 'released':
                    self.file.replace(raw, self._record('declined'), self.valid)
            else:
                self._switch(raw, CINEMA, target, 'active' if target == BOBBI else 'off', snapshot=settings)

    def reconcile(self, skin, *, entered=False, initial=False):
        """One settled visit. Only a prior opt-in can follow a return to Cinema."""
        from .ce_installer import installed_sequence, read_installation
        from .updates import _Lock, _json
        raw = self.file.read()
        status = self._status(raw)
        if status not in ('active', 'released'):
            return
        with _Lock(self.work / 'installation.lock'):
            state = read_installation(self.work)
            if not installed_sequence(state) or raw != self.file.read():
                return
            self._check(skin)
            # The service can start on Estuary during installation, release
            # sounds, then restart on Cinema before seeing the return. Only
            # that handoff keeps the original choice ID across the release.
            choice = None
            if initial and state['phase'] == 'complete' and state.get('previous_skin') == CINEMA:
                identity = _json(raw)['id']
                if state.get('sound_choice') == dict(tx=state['tx'], id=identity):
                    choice = identity
            if status == 'active':
                if _theme() != BOBBI:
                    self.file.replace(raw, self._record('off'), self.valid)
                elif skin != CINEMA:
                    self._switch(raw, skin, _json(raw)['before'], 'released', choice=choice if skin == 'skin.estuary' else None)
            elif status == 'released':
                settings = self._settings()
                if _changed(status, settings, raw):
                    self.file.replace(raw, self._record('off'), self.valid)
                elif skin == CINEMA and (entered or choice):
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
            from .updates import _json
            raw = self._switch(raw, skin, _json(raw)['before'], 'off', removing=True)
        self.file.replace(raw, None, self.valid)


def prompt_theme(dialog, host, binding, text, *, entry=None):
    """First entry is silent. The settings menu can revise the preference."""
    title = text(32117, '影院导航音效', 'Cinema navigation sounds')
    asked = False
    try:
        binding = binding or ProfileBinding()
        theme = SoundTheme(host, binding)
        preview = theme.preview(entry)
        if preview is None:
            if entry is None and theme.valid() and host.xbmc.getSkinDir() == CINEMA:
                if theme.selected():
                    message = text(32128, '已使用波比音效', 'Bobbi sounds are already on')
                else:
                    message = text(32122, '请在 Kodi 中开启界面音效', 'Enable GUI sounds in Kodi')
                if theme.valid() and host.xbmc.getSkinDir() == CINEMA:
                    dialog.notification(title, message)
            return
        if entry is not None:
            theme.choose(preview, True, first=True)
            return
        if preview[0] == BOBBI:
            message = text(32118, '在影院使用波比导航音效？', 'Use Bobbi sounds in Cinema?')
            no = text(32119, '取消', 'Cancel')
            yes = text(32120, '使用波比', 'Use Bobbi')
        else:
            message = text(32121, '恢复之前的导航音效？', 'Restore the previous navigation sounds?')
            no = text(32124, '取消', 'Cancel')
            yes = text(32125, '恢复', 'Restore')
        # Translations can race another dialog, playback or a profile switch.
        theme._check(CINEMA)
        asked = True
        consent = dialog.yesno(title, message, no, yes)
        if theme.valid() and host.xbmc.getSkinDir() == CINEMA:
            theme.choose(preview, consent)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        if ((asked or entry is None) and not host.monitor.abortRequested()
                and binding is not None and binding.is_current() and host.xbmc.getSkinDir() == CINEMA
                and not host.xbmc.Player().isPlaying() and not host.xbmc.getCondVisibility('System.HasVisibleModalDialog')):
            dialog.ok(title, text(32123, '请在 Kodi 中检查界面音效。', 'Check GUI sounds in Kodi.'))


def visit(root, current, *, entered, initial=False):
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
    ready = started + 1  # Allow the initial reload to post the stock prompt.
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
            theme.reconcile(skin, entered=entered, initial=initial)
        except (Busy, _VisitBusy):
            # A temporary upgrade handoff, playback or a newly opened modal
            # can defer the decision without granting a new visit.
            due = now + 1
            return True
        return False
    return tick
