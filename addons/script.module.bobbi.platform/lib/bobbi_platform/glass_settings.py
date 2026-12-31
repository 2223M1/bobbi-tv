"""Cinema appearance, CoreELEC launcher and per-window renderer observation."""
import hashlib
import json
from functools import lru_cache
import os
from pathlib import Path
import tempfile
import time
import xml.etree.ElementTree as ET

from . import ce_glass_boot as boot, ce_glass_host as glass_host
from .ce_glass_units import GUARD_HASH, OLD_UNITS, UNIT, recognize
from .ce_update_notice import coreelec
from .paths import ProfileBinding

# Deprecated compatibility forwarding: home rail/space metadata and preferences
# live in home_rails_meta / home_preferences, never eagerly imported here.
_LEGACY_HOME_RAIL_EXPORTS = frozenset((
    'HOME_DEFAULT_VISIBLE_SPACE_KEYS',
    'HOME_OPTIONAL_SPACE_KEYS',
    'HOME_RAIL_CONTROL_IDS',
    'HOME_RAIL_KEYS',
    'HOME_RAIL_SPECS',
    'HOME_RAIL_TITLES',
    'HOME_RAILS',
    'HOME_SPACE_KEYS',
    'HOME_SPACE_SPECS',
    'HOME_SPACE_TITLES',
    'HOME_SPACES',
    'rail_title',
    'space_title',
))
_LEGACY_HOME_PREF_EXPORTS = frozenset((
    'apply_home_rail_prefs',
    'apply_home_space_prefs',
    'manage_home_rails',
    'manage_home_spaces',
    'normalize_rail_order',
    'normalize_space_order',
    'read_home_rail_prefs',
    'read_home_space_prefs',
    'reset_home_rails',
    'reset_home_spaces',
    'show_home_rails',
    'show_home_spaces',
))


def __getattr__(name):
    if name in _LEGACY_HOME_RAIL_EXPORTS:
        from . import home_rails_meta
        return getattr(home_rails_meta, name)
    if name in _LEGACY_HOME_PREF_EXPORTS:
        from . import home_preferences
        return getattr(home_preferences, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')

SETTING = 'BobbiLiquidGlassEnabled'
AUTO = 'BobbiLiquidGlassAuto'
DISABLED = 'BobbiLiquidGlassDisabled'
SKIN = 'skin.bobbi.cinema'
SNAPSHOT = Path('.local/share/bobbi-glass-optin') / GUARD_HASH / 'ce_glass_boot.py'
DROP = Path('.config/system.d/kodi.service.d/86-bobbi-opt-in-glass.conf')


def _owned_unit(path):
    """Read once, including when the installation predates several renderers."""
    from .profile_files import read_plain
    _ordinary(path)
    try:
        raw = read_plain(path)
    except ValueError:
        return None
    match = recognize(raw, None)
    if match:
        return match[0], raw


def _has(xbmc, key):
    return xbmc.getCondVisibility('Skin.HasSetting(' + key + ')')


def _requested(xbmc):
    return _has(xbmc, SETTING) or _has(xbmc, AUTO)


def _fresh_profile():
    """Snapshot before switching skins. Kodi can materialize false on first use.

    Kodi can persist Auto=false alongside Enabled=false before service startup.
    A legacy Enabled=false alone remains an opt-out. Never edit Kodi's XML.
    """
    try:
        binding = ProfileBinding()
        path = binding.root().parent / SKIN / 'settings.xml'
        _ordinary(path)
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return binding
        if not 0 < size <= 256 * 1024:
            return None
        root = ET.parse(path).getroot()
        if root.tag != 'settings':
            return None
        known = {key.casefold() for key in (SETTING, AUTO, DISABLED)}
        seen = set()
        for row in root.iter('setting'):
            key = row.get('id', '').casefold()
            if key not in known:
                continue
            if key in seen or row.text != 'false' or len(row):
                return None
            seen.add(key)
        if not seen or AUTO.casefold() in seen:
            return binding
    except (ImportError, AttributeError, RuntimeError, OSError, ET.ParseError, ValueError, LookupError):
        pass
    return None


_ordinary = glass_host.ordinary_path


def _matches(path, content):
    _ordinary(path)
    return path.exists() and path.stat().st_size == len(content) and path.read_bytes() == content


def _place(path, content):
    """Publish complete bytes exclusively; a foreign destination is never replaced."""
    _ordinary(path)
    if _matches(path, content):
        return
    if path.exists():
        raise ValueError('GLASS_FILE_CHANGED')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _ordinary(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.link(tmp, path)
    except FileExistsError:
        if not _matches(path, content):
            raise ValueError('GLASS_FILE_CHANGED') from None
    finally:
        tmp.unlink(missing_ok=True)


class HostOptics:
    storage = Path('/storage')
    exe = Path('/usr/lib/kodi/kodi.bin')
    running = Path('/proc/self/exe')
    proc_root = Path('/proc')
    lib_dirs = None
    systemctl_runner = None

    def __init__(self, master):
        self.master = master
        self.drop = self.storage / DROP
        self.snapshot = self.storage / SNAPSHOT
        self.journal = self.storage / '.kodi/userdata/addon_data/script.bobbi.start/installation.json'

    def mapped(self):
        _, is_mapped, _ = glass_host.renderer_process(
            self.proc_root, os.getpid(), boot.RUNTIME, self.storage)
        if is_mapped is not None:
            return is_mapped is True
        return bool(glass_host.is_renderer_mapped(self.proc_root / 'self/maps', boot.RUNTIME, self.storage))

    def running_packaged_renderer(self):
        digest = glass_host.mapped_renderer_digest(
            self.proc_root / 'self/maps', boot.RUNTIME, self.storage, verify_inode=True)
        return digest == boot.PACKAGED_RENDERER

    def inspect_dropins(self):
        return glass_host.inspect_dropins(self.storage, UNIT, OLD_UNITS)

    def qualify(self):
        addons = self.storage / '.kodi/addons'
        return glass_host.qualify_host_cached(
            self.exe, addons / boot.PACKAGED_FILE, addons=addons,
            lib_dirs=self.lib_dirs, proc_root=self.proc_root,
        )

    def available(self):
        if not self.master or not coreelec() or not self.exe.is_file() or not self.running.samefile(self.exe):
            return False
        if not self.inspect_dropins()['available']:
            return False
        addons = self.storage / '.kodi/addons'
        state = self.storage / '.local/share/bobbi-private-updates/state.json'
        return boot.verified_module(
            state, addons, self.exe, installation=self.journal,
            lib_dirs=self.lib_dirs, proc_root=self.proc_root,
        ) == addons / boot.PACKAGED_FILE

    def mode(self):
        if not coreelec():
            return 'material'
        return 'stock' if self.available() else ('live' if self.mapped() else 'material')

    def enable(self, *, fault_hook=None, current=None):
        if not self.available():
            if current is not None:
                return
            raise ValueError('GLASS_HOST_CHANGED')
        source = Path(boot.__file__)
        _ordinary(source)
        return glass_host.execute_migration(
            storage=self.storage, snapshot_path=self.snapshot, guard_bytes=source.read_bytes(),
            guard_hash=GUARD_HASH, drop_86_path=self.drop, unit_bytes=UNIT,
            old_units=OLD_UNITS, place_fn=_place,
            systemctl_runner=self.systemctl_runner, fault_hook=fault_hook, current=current,
        )

    def refresh(self, current, tx):
        """Only replace a known old launcher or finish reloading our own publication."""
        from .ce_installer import read_installation
        from .updates import _Lock
        owned = _owned_unit(self.drop)
        if not owned:
            return
        digest, before = owned
        if digest == GUARD_HASH:
            receipt = glass_host._read_receipt(self.storage / glass_host.RECEIPT_REL)
            if (not receipt or receipt.get('guard_hash') != GUARD_HASH
                    or receipt.get('unit_sha256') != hashlib.sha256(UNIT).hexdigest()
                    or receipt.get('daemon_reloaded') is not False):
                return

        def permitted():
            return ((current is None or current()) and _is_master_profile() and _matches(self.drop, before)
                    and boot.opted_in(self.storage / '.kodi/userdata'))

        work = self.journal.parent
        if not permitted() or not work.is_dir():
            return
        with _Lock(work / 'installation.lock'):
            state = read_installation(work)
            if (not state or state['phase'] != 'complete' or state.get('host_pending')
                    or (tx is not None and tx != state['tx']) or not permitted()):
                return
            if current is not None and not any(
                    row['id'] == 'script.module.bobbi.platform' and row['had_old'] for row in state['items']):
                return
            receipt = self.enable(current=permitted)
            return bool(receipt and receipt.get('stage') == 'confirmed' and receipt.get('daemon_reloaded') is True)

    def disable(self):
        if not self.master or not coreelec():
            return
        owned = _owned_unit(self.drop)
        if not owned:
            return
        digest, unit = owned
        if _matches(self.drop, unit):
            self.drop.unlink()
            snapshot = self.snapshot.parent.parent / digest / self.snapshot.name
            _ordinary(snapshot)
            if snapshot.exists() and boot.sha(snapshot) == digest:
                snapshot.unlink()
            glass_host.daemon_reload(self.systemctl_runner)

    def runtime_status(self, *, opted_in=None, now=None, pid=None, cjk=None):
        automatic = False
        if opted_in is not None:
            user_on = bool(opted_in)
        else:
            try:
                import xbmc
                user_on = xbmc.getSkinDir() == SKIN and _requested(xbmc)
                automatic = user_on and not _has(xbmc, SETTING)
            except (ImportError, AttributeError):
                user_on = boot.opted_in(self.storage / '.kodi/userdata')
        if cjk is None:
            from .i18n import current_locale
            use_cjk = current_locale() != 'en_gb'
        else:
            use_cjk = bool(cjk)
        is_ce = coreelec()
        # Automatic appearance can use a mapped renderer. It never arms a
        # launcher or claims that an old drop-in is pending a restart.
        process = (glass_host.renderer_process(self.proc_root, os.getpid() if pid is None else pid,
                                               boot.RUNTIME, self.storage) if user_on and is_ce else None)
        # An already mapped process can prove rendering from the heartbeat.
        # Full installation qualification is only needed to offer a new launch.
        check_host = process is not None and process[1] is False and not automatic
        owned_86 = check_host and _owned_unit(self.drop) is not None
        return glass_host.inspect_runtime_status(
            opted_in=user_on, is_coreelec=is_ce, host_available=check_host and self.available(),
            owned_86_present=owned_86, storage=self.storage, runtime_dir=boot.RUNTIME,
            proc_root=self.proc_root, pid=pid, now=now, cjk=use_cjk, process=process,
        )


try:
    from bobbi_core.ui_properties import GlassProperties as _GlassProperties
except ImportError:
    class _GlassProperties:  # Standalone platform-only test harness fallback
        STATE = 'Bobbi.Glass.State'
        STATE_LABEL = 'Bobbi.Glass.StateLabel'
        DRAW_MODE = 'Bobbi.Glass.DrawMode'
        LIVE_SURFACE = 'Bobbi.Glass.LiveSurface'
        OBSERVER = 'Bobbi.Glass.Observer'
        REQUESTED = 'Bobbi.Glass.Requested'


PROP_STATE = _GlassProperties.STATE
PROP_LABEL = _GlassProperties.STATE_LABEL
PROP_DRAW_MODE = _GlassProperties.DRAW_MODE
PROP_LIVE_SURFACE = _GlassProperties.LIVE_SURFACE
PROP_OBSERVER = _GlassProperties.OBSERVER
PROP_REQUESTED = _GlassProperties.REQUESTED


class _GlassWindowState:
    """Single Kodi Window(10000) adapter owning all Bobbi.Glass.* properties."""
    __slots__ = ('window',)

    def __init__(self, window):
        self.window = window

    def get(self, key):
        return self.window.getProperty(key) or ''

    def set_if_changed(self, key, value):
        if self.window.getProperty(key) != value:
            self.window.setProperty(key, value)

    def publish_status(self, status):
        self.set_if_changed(PROP_STATE, status['state'])
        self.set_if_changed(PROP_LABEL, status['label'])

    def publish_classic(self):
        # Revoke the live claim in its own language. During profile shutdown
        # Kodi can hold the skin lock while it waits for this service to exit.
        if self.get(PROP_STATE) == 'live_active':
            english = self.get(PROP_LABEL) == glass_host.RUNTIME_LABELS['live_active'][1]
        else:
            from .i18n import current_locale
            english = current_locale() == 'en_gb'
        zh, en = glass_host.RUNTIME_LABELS['classic']
        self.publish_status({'state': 'classic', 'label': en if english else zh})

    def publish_draw_mode(self, mode, surface=None, *, hold_face=False):
        live_surface = str(surface) if mode == 'live' else ''
        if self.get(PROP_LIVE_SURFACE) != live_surface:
            self.window.setProperty(PROP_LIVE_SURFACE, live_surface)
        self.set_if_changed(PROP_DRAW_MODE, 'live' if hold_face and mode == 'probe' else mode)
        if mode == 'classic' and self.window.getProperty(PROP_STATE) == 'live_active':
            self.publish_classic()

    def set_observer(self, active):
        owner = 'service' if active else ''
        if self.get(PROP_OBSERVER) != owner:
            self.window.setProperty(PROP_OBSERVER, owner)

    def is_service_owned(self):
        return self.window.getProperty(PROP_OBSERVER) == 'service'

    def has_live_surface_claim(self):
        return bool(self.window.getProperty(PROP_LIVE_SURFACE))

    def is_live_for(self, surface):
        return (self.is_service_owned()
                and self.window.getProperty(PROP_DRAW_MODE) == 'live'
                and self.window.getProperty(PROP_STATE) == 'live_active'
                and self.window.getProperty(PROP_LIVE_SURFACE) == str(surface))

    def is_locked_classic_fallback(self):
        return (self.window.getProperty(PROP_DRAW_MODE) == 'classic'
                and self.window.getProperty(PROP_STATE) == 'fallback_unavailable')

    def is_live_draw_mode(self):
        return self.window.getProperty(PROP_DRAW_MODE) == 'live'

    def close(self):
        self.window.setProperty(PROP_OBSERVER, '')
        self.window.setProperty(PROP_REQUESTED, '')
        self.publish_draw_mode('classic')


def _is_master_profile():
    from .paths import profile_root
    try:
        return profile_root() == Path('/storage/.kodi/userdata/addon_data/script.module.bobbi.platform')
    except Exception:
        return False


def _draw_mode(status):
    if status['state'] == 'live_active':
        return 'live'
    # Arm capture while drawing the normal Kodi face. Requiring a glass quad
    # before allowing this first pass would deadlock a working renderer.
    return 'probe' if status.get('detail') in ('AWAITING_GLASS_DRAW', 'AWAITING_NEXT_FRAME') else 'classic'


# These classic file selectors have no glass layer. The separate dialog
# for adding a library source has a manifest entry and its own slot 3.
_CLASSIC_SELECTORS = frozenset(
    'plugin.video.bobbi/resources/skins/Default/1080i/' + name
    for name in ('source_select.xml', 'source_select_direct.xml', 'source_pack_select.xml'))


# Python's WindowXML reuses 13000-series IDs. Recognize only full paths.
@lru_cache(maxsize=1)
def _modal_paths():
    path = Path(__file__).resolve().parents[3] / boot.GLASS_ASSETS_FILE
    data = json.loads(path.read_bytes())
    return frozenset(data['modal_dialogs'])


def _dialog_path(window_id):
    if type(window_id) is not int or not 13000 <= window_id < 13100:
        return None
    try:
        # A cancelled Python dialog may have disappeared since the last
        # frame. Kodi logs an exception even for a caught Window(id) lookup.
        import xbmc
        xml = xbmc.getInfoLabel(f'Window({window_id}).Property(xmlfile)') or ''
        for prefix in ('special://home/addons/', '/storage/.kodi/addons/'):
            if xml.startswith(prefix):
                path = xml[len(prefix):]
                if path in _CLASSIC_SELECTORS or path in _modal_paths():
                    return path
    except (OSError, RuntimeError, AttributeError, ValueError, TypeError, KeyError):
        pass
    return None


def is_source_selector(window_id):
    return _dialog_path(window_id) in _CLASSIC_SELECTORS


def _modal_window(surface):
    if (surface and len(surface) == 3 and isinstance(surface[2], str)
            and surface[2] != 'navigation' and surface[2] not in _CLASSIC_SELECTORS):
        return surface[0] if surface[1] in (-1, 0, 9999) else surface[1]
    return None


def _modal_drawn(status):
    # Four layer bits, with the modal layer in bit 3.
    slots = status.get('glass_slots_last_frame')
    return type(slots) is int and 8 <= slots <= 15


_GLASS_WINDOWS = frozenset((
    10000,  # Home (Hero glass pills + SideNav / TopNav)
    10001,  # MyPrograms
    10002,  # MyPics
    10025,  # MyVideoNav (DirectoryChrome + Toolbar + SideNav / TopNav)
    10040,  # AddonBrowser
    10060,  # MyFavourites
    10100,  # DialogConfirm (yes/no)
    10103,  # DialogKeyboard
    10111,  # DialogButtonMenu (Control Center)
    10116,  # DialogPlayerProcessInfo
    10123,  # OSDVideoSettings (DialogSettings)
    10124,  # OSDAudioSettings (DialogSettings)
    10125,  # VideoOSDBookmarks
    10126,  # FileBrowser
    10140,  # DialogAddonSettings
    10145,  # DialogSlider
    10147,  # DialogTextViewer
    10159,  # OSDSubtitleSettings (DialogSettings)
    10502,  # MyMusicNav
    10821,  # MyGames
    11114,  # custom_OptionsDialog
    11115,  # custom_PlaySpeed
    11116,  # custom_1116_VS10
    11142,  # Custom_1142_OSD_Cast
    11144,  # Custom_1144_OSD_subtitles
    11145,  # Custom_1145_OSD_audio
    11196,  # Custom_1196_BobbiSearch
    11197,  # Custom_1197_BobbiPersonal
    11198,  # Custom_1198_BobbiAnime
    11199,  # Custom_1199_HomeSection
    12000,  # DialogSelect
    12002,  # DialogConfirm (OK)
    12003,  # DialogVideoInfo
    12901,  # VideoOSD
))


_SETTINGS_WINDOWS = (10004, 10035)
_SETTINGS_NAV = 'Control.IsEnabled(9731) | ControlGroup(9700).HasFocus()'


def _qualified(surface):
    if not surface or len(surface) not in (2, 3) or any(type(value) is not int for value in surface[:2]):
        return False
    base, dialog = surface[:2]
    if len(surface) == 3:
        modal = _modal_window(surface)
        if modal is not None:
            return (base > 0 and base != 9999 and 13000 <= modal < 13100
                    and isinstance(surface[2], str) and surface[2] in _modal_paths())
        return (base in _SETTINGS_WINDOWS and dialog in (-1, 0, 9999)
                and surface[2] == 'navigation')
    if base <= 0 or base == 9999:
        return False
    return (base if dialog in (-1, 0, 9999) else dialog) in _GLASS_WINDOWS


def _classic_surface(status):
    zh, en = '此窗口使用经典外观', 'This window uses the classic appearance'
    return dict(status, state='fallback_unavailable', detail='CLASSIC_WINDOW',
                label=zh if status['label'] == status['label_zh'] else en, label_zh=zh, label_en=en)


_LIVE_POLL_INTERVAL = 1.0
_LIVE_POLL_MIN_ELAPSED = 0.05


def _runtime_files_sig(runtime_dir):
    def _sig(path):
        try:
            st = os.lstat(path)
            return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode)
        except OSError:
            return None
    return (_sig(runtime_dir / 'mode'), _sig(runtime_dir / 'stats.json'))


def _runtime_cjk(xbmc):
    # getLanguage reads the active language directly, without resolving a
    # GUI info label on every renderer sample (including during playback).
    try:
        return glass_host.is_cjk_locale(xbmc.getLanguage(xbmc.ISO_639_1))
    except (AttributeError, RuntimeError, TypeError):
        from .i18n import current_locale
        return current_locale() != 'en_gb'


class RendererWatch:
    """Service-owned observer: no signing/asset scans on the playback tick."""
    def __init__(self):
        self.fresh = _fresh_profile()
        self.modal = None
        self.video = False
        self.process = None
        self.ce = coreelec()
        self._clear_frame()
        self.disabled = False
        self.resume_until = 0.0
        self.probe_window = None
        self.probe_blocked = False
        self._covered_base_elapsed = None
        self._last_live_read = 0.0
        self._last_live_sig = None
        self._last_live_sample = None

    @staticmethod
    def _surface(gui):
        try:
            base, dialog = gui.getCurrentWindowId(), gui.getCurrentWindowDialogId()
            # Settings hides the corner pill. Only its visible shared TopBar
            # draws glass. Give it a distinct identity to discard old frames
            # on collapse, and never qualify a dialog from the page behind it.
            if base in _SETTINGS_WINDOWS and dialog in (-1, 0, 9999):
                import xbmc
                if xbmc.getCondVisibility(_SETTINGS_NAV) is True:
                    return base, dialog, 'navigation'
            path = _dialog_path(base if dialog in (-1, 0, 9999) else dialog)
            return (base, dialog, path) if path else (base, dialog)
        except (AttributeError, RuntimeError):
            return None

    def _transient(self, surface):
        if not surface or any(type(i) is not int for i in surface[:2]):
            return False
        base, dialog = surface[:2]
        if dialog in (10101, 10138, 10151, 10160):
            return True  # Progress and busy windows have no independent layer.
        if dialog in (-1, 0, 9999):
            return base == 12005
        if len(surface) == 3:
            return surface[2] in _CLASSIC_SELECTORS
        return base != 12005 and self.video

    def _enable_default(self, xbmc, state):
        binding, self.fresh = self.fresh, None
        if _requested(xbmc) or _has(xbmc, DISABLED):
            return

        def same_profile():
            return binding.is_current() and xbmc.getSkinDir() == SKIN

        if same_profile():
            xbmc.executebuiltin('Skin.SetBool(' + AUTO + ')', True)
            if _has(xbmc, AUTO) and same_profile():
                state.publish_classic()

    def _clear_frame(self, *, keep_probe=False):
        self.last_swaps, self.advancing, self.frame = None, False, None
        if not keep_probe:
            self.probe_since = None
        self._last_live_sig = None
        self._last_live_sample = None

    def _mapped(self):
        # LD_PRELOAD mappings are fixed for the lifetime of this PID. Resolve
        # /proc/<pid>/maps and the renderer .so SHA-256 once per process instead
        # of polling kernel mmap_lock every 4 seconds; retry only on /proc error.
        if self.process is None:
            self.process = glass_host.renderer_process(
                HostOptics.proc_root, os.getpid(), boot.RUNTIME, HostOptics.storage)
        if self.process[0] is None or self.process[1] is None or (self.process[1] and self.process[2] is None):
            self.process = None  # Retry a transient /proc failure on the next poll.
            return False
        return self.process[1] is True

    def _frame_status(self, status, surface, now):
        """Only advancing renderer samples on the same surface can prove live glass."""
        mode = _draw_mode(status)
        swaps = status.get('total_swaps')
        stamp = status.get('sample')
        detail = status['detail']
        elapsed, self._covered_base_elapsed = self._covered_base_elapsed, None
        if surface != self.probe_window or detail == 'MODE_DISABLED':
            self.probe_window, self.probe_since, self.probe_blocked = surface, None, False
        elif elapsed is not None and not self.probe_blocked:
            # Resume only the unused portion. No counter or sample from the
            # previous surface survives the cover, including expired stats.
            self.probe_since = now - elapsed
        if detail == 'MODE_DISABLED':
            self.disabled, self.resume_until = True, 0.0
        elif self.disabled and status.get('control_on'):
            # Switching the private mode back on is permission to
            # paint one safe Kodi face, never proof of a live draw.
            self.disabled, self.resume_until = False, now + 4.0
            # Only a later frame can prove that playback has resumed.
            self.last_swaps, self.advancing = swaps, False
            mode, status = 'probe', _awaiting_next_frame(status)
            self.frame = ((surface, stamp, mode, status)
                          if stamp and surface is not None else None)
        if (detail == 'STATS_EXPIRED' and stamp and surface is not None
                and self.frame and self.frame[:2] == (surface, stamp)):
            # No eglSwapBuffers while the Kodi GUI is stationary.
            # Retain exactly the sample observed fresh on this
            # surface; neither the clock nor a query grants live.
            mode, status = self.frame[2:]
        elif (detail == 'STATS_EXPIRED' and status.get('rendering_enabled')
              and stamp and not self.disabled
              and (self.probe_since is not None or (self.frame and self.frame[0] != surface))):
            # After a surface change smart redraw can stop before the observer
            # runs. Request a bounded probe without inheriting either the old
            # quad or its swap counter. Two fresh samples still have to agree.
            self.last_swaps, self.advancing, self.frame = None, False, None
            mode, status = 'probe', _awaiting_next_frame(status)
        elif (status.get('control_on') and now < self.resume_until
              and detail in ('STATS_EXPIRED','RENDERER_RUNTIME_DISABLED')):
            mode = 'probe'
            status = _awaiting_next_frame(status)
        elif mode in ('probe', 'live'):
            self.disabled, self.resume_until = False, 0.0
            # Only an unchanged, already observed frame may retain
            # progress without an increment on this same surface.
            if not self.frame or self.frame[:2] != (surface, stamp):
                self.advancing = (self.last_swaps is not None and swaps > self.last_swaps
                                  and (not self.frame or self.frame[0] == surface))
            self.last_swaps = swaps
            if mode == 'live' and not self.advancing:
                mode = 'probe'
                status = _awaiting_next_frame(status)
            self.frame = (surface, stamp, mode, status) if stamp and surface is not None else None
        elif detail != 'MODE_DISABLED':
            self.disabled, self.resume_until = False, 0.0
        return mode, status

    def _surface_status(self, status, surface):
        now = time.monotonic()
        if (_modal_window(surface) is not None and status['state'] == 'live_active'
                and not _modal_drawn(status)):
            status = _awaiting_next_frame(status)
        # A late sample cannot skip the fallback. The first new frame after
        # a cooldown starts a separate bounded probe from its own counter.
        swaps = status.get('total_swaps')
        fresh = status['detail'] in ('LIVE_RENDERING_CONFIRMED', 'AWAITING_GLASS_DRAW')
        mode, status = self._frame_status(status, surface, now)
        if self.probe_since is not None and now - self.probe_since >= 4:
            self.probe_blocked = True
            self.retry_after, self.retry_swaps = now + 1, swaps or 0
        elif (self.probe_blocked and fresh and now >= self.retry_after
              and swaps is not None and swaps > self.retry_swaps):
            self.probe_blocked = False
            self.advancing = False
            self.last_swaps = swaps
            mode, status = 'probe', _awaiting_next_frame(status)
        if not _qualified(surface) or self.probe_blocked:
            return 'classic', _classic_surface(status)
        if mode == 'probe' and self.probe_since is None:
            self.probe_since = now
        elif mode == 'live':
            self.probe_since = None
        return mode, status

    def _publish_modal(self, gui, surface, mode):
        # Window-local mode starts empty (classic). Never retain a Window
        # handle past its lifetime, or clear a different dialog reusing the ID.
        if self.modal and self.modal != surface:
            previous = _modal_window(self.modal)
            if _dialog_path(previous) == self.modal[2]:
                try:
                    gui.Window(previous).setProperty(PROP_DRAW_MODE, '')
                except RuntimeError:
                    pass
            self.modal = None
        current = _modal_window(surface)
        if current is None:
            return True
        if _dialog_path(current) == surface[2]:
            try:
                window = gui.Window(current)
                prior = window.getProperty(PROP_DRAW_MODE)
                if mode == 'live' and prior not in ('probe', 'live'):
                    self.modal = None
                    return False  # Replaced after the sample was read.
                if prior != mode:
                    window.setProperty(PROP_DRAW_MODE, mode)
                self.modal = surface
                return True
            except RuntimeError:
                pass
        self.modal = None
        return False

    def _has_live_background(self, state):
        # A closed or covered dialog can be recycled between observer ticks.
        return (self.frame is not None and self.frame[2] == 'live' and self.modal is None
                and self.frame[0] == self.probe_window and self.frame[0][1] in (-1, 0, 9999)
                and state.is_live_for(self.frame[0]))

    def tick(self):
        import xbmc
        import xbmcgui
        state = _GlassWindowState(xbmcgui.Window(10000))
        covered = hold_face = False
        mode, surface, status, observing = 'classic', None, None, False
        try:
            if (not self.ce and self.fresh is None) or xbmc.getSkinDir() != SKIN:
                return
            if self.fresh is not None:
                self._enable_default(xbmc, state)
            # The skin posts changes on the GUI thread. A background
            # Skin.HasSetting query can deadlock with Kodi's profile lock.
            if not self.ce or state.get(PROP_REQUESTED) != 'true' or not self._mapped():
                return
            observing = True
            # A settings query can revoke a surface between service polls.
            if self.frame and self.frame[2] == 'live' and not state.has_live_surface_claim():
                self._clear_frame()
            now = time.monotonic()
            pre_surface = self._surface(xbmcgui)
            if self._covered_base_elapsed is not None and (
                    not pre_surface or pre_surface[0] != self.probe_window[0]):
                self._covered_base_elapsed = None
            if (self._transient(pre_surface) and not self.frame
                    and self.probe_since is None and not self.probe_blocked):
                return  # Full-screen playback and classic overlays need no polling.
            sig = None
            reuse_live = False
            if (self.frame and self.frame[2] == 'live'
                    and self.frame[0] == pre_surface
                    and self._last_live_sample is not None
                    and _LIVE_POLL_MIN_ELAPSED <= (now - self._last_live_read) < _LIVE_POLL_INTERVAL):
                sig = _runtime_files_sig(boot.RUNTIME)
                reuse_live = (sig == self._last_live_sig)
            if reuse_live:
                sample = self._last_live_sample
            else:
                sig = _runtime_files_sig(boot.RUNTIME)
                sample = glass_host.inspect_runtime_status(
                    opted_in=True, is_coreelec=True, host_available=False,
                    owned_86_present=False, runtime_dir=boot.RUNTIME,
                    process=self.process, max_stats_age_sec=4, cjk=_runtime_cjk(xbmc))
                # Re-check in case a settings query ran while sampling.
                if self.frame and self.frame[2] == 'live' and not state.has_live_surface_claim():
                    self._clear_frame()
            # Reading stats can span a dialog change. Only qualify the current window.
            surface = self._surface(xbmcgui)
            if self._transient(surface) and sample['detail'] != 'MODE_DISABLED':
                # Modal probes keep their original wall-clock deadline. A
                # brief glimpse of Home between a prompt and the selector
                # must not spend its entire probe budget hidden from view.
                covered = bool(self.probe_window and self.probe_window[0] == surface[0])
                live_base = covered and self._has_live_background(state)
                if live_base and sample.get('sample') == self.frame[1]:
                    self.last_swaps = None
                    mode, surface = 'live', self.frame[0]
                else:
                    if (live_base and sample['detail'] == 'AWAITING_GLASS_DRAW'
                            and sample['sample'][:2] == self.frame[1][:2]
                            and sample['total_swaps'] > self.frame[3]['total_swaps']):
                        # The overlay displaced a verified base. If its empty
                        # sample expires, permit one bounded probe on reveal.
                        self._covered_base_elapsed = 0.0
                    elif (covered and self.probe_since is not None and not self.probe_blocked
                            and self.probe_window[1] in (-1, 0, 9999)
                            and _modal_window(self.probe_window) is None and _qualified(self.probe_window)):
                        elapsed = time.monotonic() - self.probe_since
                        if elapsed < 4:
                            self._covered_base_elapsed = elapsed
                            self.probe_since = None
                    status = _classic_surface(sample)
                return
            if pre_surface != surface:
                self._clear_frame(keep_probe=True)
            if self.modal is not None and self.modal == surface:
                # Even the very same XML and number can name a new instance
                # between polls. Its window-local property starts empty.
                try:
                    local_mode = xbmcgui.Window(_modal_window(surface)).getProperty(PROP_DRAW_MODE)
                except RuntimeError:
                    self.modal = surface = None
                    return
                expected = self.frame[2] if self.frame else 'classic'
                if local_mode != expected:
                    self._clear_frame()
                    self.probe_window = None
            # A partial redraw can omit all glass. Avoid changing the skin's
            # material for one poll, but revoke the live claim immediately.
            # _surface_status still records a probe and starts its deadline,
            # so another empty sample cannot renew the hold.
            hold_face = (sample.get('empty_redraw') and self.last_swaps is not None
                         and self.probe_window == surface
                         and self._has_live_background(state)
                         and sample['sample'][:2] == self.frame[1][:2]
                         and sample['total_swaps'] > self.last_swaps)
            mode, status = self._surface_status(sample, surface)
            if mode == 'live':
                if not reuse_live:
                    self._last_live_read = now
                    self._last_live_sig = sig
                    self._last_live_sample = sample
            else:
                self._last_live_sig = None
                self._last_live_sample = None
        finally:
            if not self._publish_modal(xbmcgui, surface, mode):
                mode, status = 'classic', None
            if mode == 'classic':
                self._clear_frame(keep_probe=covered)
            if not observing:
                self.disabled, self.resume_until = False, 0.0
                self.probe_window = None
                self.probe_blocked = False
                self._covered_base_elapsed = None
            if status is not None:
                state.publish_status(status)
            state.set_observer(observing)
            state.publish_draw_mode(mode, surface, hold_face=hold_face)

    def close(self):
        import xbmcgui
        self._publish_modal(xbmcgui, None, 'classic')
        _GlassWindowState(xbmcgui.Window(10000)).close()


def _awaiting_next_frame(status):
    zh, en = glass_host.RUNTIME_LABELS['loaded_unverified']
    return dict(status, state='loaded_unverified', detail='AWAITING_NEXT_FRAME',
                label=zh if status['label'] == status['label_zh'] else en, label_zh=zh, label_en=en)


def _observed_status(status, gui, window):
    """A single heartbeat cannot confirm progress on the current surface."""
    if status['state'] not in ('live_active', 'loaded_unverified', 'status_unconfirmed'):
        return status
    surface = RendererWatch._surface(gui)
    if not _qualified(surface):
        return _classic_surface(status)
    state = _GlassWindowState(window)
    if status['state'] == 'live_active':
        if not state.is_live_for(surface):
            return _awaiting_next_frame(status)
        modal = _modal_window(surface)
        if modal is not None:
            try:
                if not _modal_drawn(status) or gui.Window(modal).getProperty(PROP_DRAW_MODE) != 'live':
                    return _awaiting_next_frame(status)
            except RuntimeError:
                return _classic_surface(status)
    return status


def _runtime_status(host, locale, opted_in=None):
    host = host if host is not None else HostOptics(_is_master_profile())
    options = {'cjk': locale != 'en_gb'}
    if opted_in is not None:
        options['opted_in'] = opted_in
    try:
        return host.runtime_status(**options)
    except TypeError:
        return host.runtime_status()  # Legacy hosts take no arguments.


def sync_runtime_property(host=None, *, opted_in=None):
    """Evaluate 7-state Liquid Glass status and publish Window(Home) properties."""
    from .i18n import current_locale
    st = _runtime_status(host, current_locale(), opted_in)
    try:
        import xbmcgui
        window = xbmcgui.Window(10000)
        state = _GlassWindowState(window)
        st = _observed_status(st, xbmcgui, window)
        if (state.is_service_owned()
                and st['detail'] in ('STATS_EXPIRED', 'AWAITING_GLASS_DRAW',
                                     'LIVE_RENDERING_CONFIRMED', 'RENDERER_RUNTIME_DISABLED',
                                     'AWAITING_NEXT_FRAME')):
            # The owner can compare observations on this surface; this
            # one-off query cannot. Explicit mode=0 and user-off still win.
            if state.is_locked_classic_fallback() and st['detail'] != 'RENDERER_RUNTIME_DISABLED':
                return _classic_surface(st)
            if st['detail'] != 'AWAITING_NEXT_FRAME' or not state.is_live_draw_mode():
                return st
        state.publish_status(st)
        state.publish_draw_mode(_draw_mode(st))
    except (ImportError, AttributeError, RuntimeError):
        if st['state'] == 'live_active':
            return _awaiting_next_frame(st)
    return st


def runtime_summary_line(host=None):
    """Return localized single-line Liquid Glass status summary for diagnostics."""
    from .i18n import current_locale
    loc = current_locale()
    st = _runtime_status(host, loc)
    if st['state'] in ('live_active', 'loaded_unverified', 'status_unconfirmed'):
        try:
            import xbmcgui
            st = _observed_status(st, xbmcgui, xbmcgui.Window(10000))
        except (ImportError, AttributeError, RuntimeError):
            st = _classic_surface(st)
    prefix = 'Liquid Glass · ' if loc == 'en_gb' else '液态玻璃 · '
    return prefix + str(st['label'])


def refresh_owned(*, current=None, tx=None):
    """Carry forward existing explicit consent after a signed upgrade, never enroll a new user."""
    if not coreelec() or not _is_master_profile():
        return
    host = HostOptics(True)
    result = host.refresh(current, tx)
    if current is None:
        try:
            sync_runtime_property(host)
        except Exception:
            pass
    return result


def toggle(dialog, host, enabled, apply, current, *, apply_automatic=None):
    if not current():
        return
    if enabled():
        apply(False)
        host.disable()
        return
    mode = host.mode()
    if mode != 'stock' and apply_automatic is not None:
        apply = apply_automatic
    return _enable(host, mode, apply, lambda: current() and not enabled())


def _enable(host, mode, apply, current):
    if not current() or host.mode() != mode or not current():
        return
    receipt = host.enable() if mode == 'stock' else None
    if current():
        apply(True)
        return receipt
    if mode == 'stock':
        host.disable()


def _automatic_action(dialog, host, current):
    """Keep the CE opt-in reachable without first turning off the appearance."""
    from .i18n import current_locale
    try:
        offer = host.master and coreelec() and not host.mapped() and host.available()
    except (OSError, ValueError, RuntimeError):
        offer = False
    if not current():
        return None
    if not offer:
        return 'off'
    title, options = (
        ('Liquid Glass', ['Enable Liquid Glass', 'Turn off Liquid Glass'])
        if current_locale() == 'en_gb' else
        ('液态玻璃', ['开启液态玻璃', '关闭液态玻璃']))
    return {0: 'stock', 1: 'off'}.get(dialog.select(title, options))


def apply_appearance(xbmc, current, on, *, automatic=False):
    """Share the same skin switches across the first-use and Settings actions."""
    for key, value in ((DISABLED, not on), (SETTING, on and not automatic), (AUTO, automatic)):
        if current() and bool(_has(xbmc, key)) != value and current():
            xbmc.executebuiltin(('Skin.SetBool(' if value else 'Skin.Reset(') + key + ')', True)


def show(dialog):
    import xbmc
    binding = ProfileBinding()
    host = HostOptics(_is_master_profile())

    def current():
        return (binding.is_current() and xbmc.getSkinDir() == SKIN
                and xbmc.getCondVisibility('Window.IsActive(skinsettings) | Window.IsActive(settings)'))

    def apply(on, *, automatic=False):
        apply_appearance(xbmc, current, on, automatic=automatic)

    def still_auto():
        return current() and _has(xbmc, AUTO) and not _has(xbmc, SETTING)

    if not current():
        return
    receipt = None
    if still_auto():
        action = _automatic_action(dialog, host, still_auto)
        if action == 'stock' and still_auto():
            receipt = _enable(host, 'stock', apply, still_auto)
        elif action == 'off' and still_auto():
            apply(False)
    else:
        receipt = toggle(dialog, host, lambda: _requested(xbmc), apply, current,
                         apply_automatic=lambda on: apply(on, automatic=True))
    if not current():
        return
    if receipt and receipt.get('stage') == 'confirmed' and _has(xbmc, SETTING):
        reloaded = receipt.get('daemon_reloaded') is True
        if reloaded and not host.running_packaged_renderer():
            from .i18n import is_english
            question = (('Liquid Glass', 'Restart Kodi to apply?', 'Later', 'Restart Kodi')
                        if is_english() else ('液态玻璃', '重启 Kodi 后生效。', '稍后', '立即重启'))
            if dialog.yesno(*question) and current():
                try:
                    if _restart_if_ready(host, xbmc, current):
                        return
                except (OSError, RuntimeError, ValueError):
                    pass
                if current():
                    dialog.notification(*glass_host.activation_notice(True))
        elif not reloaded:
            dialog.notification(*glass_host.activation_notice(False))
    try:
        sync_runtime_property(host)
    except Exception:
        pass


def _restart_if_ready(host, xbmc, current):
    """Restart only Kodi and only while own launcher and preferences still match."""
    from .ce_installer import read_installation, installed_sequence
    from .updates import _Lock
    monitor = xbmc.Monitor()
    for _ in range(24):
        if (monitor.abortRequested() or not current() or not _has(xbmc, SETTING)
                or xbmc.Player().isPlaying() or xbmc.getCondVisibility('System.HasVisibleModalDialog')):
            return
        if boot.opted_in(host.storage / '.kodi/userdata'):
            with _Lock(host.journal.parent / 'installation.lock'):
                if (installed_sequence(read_installation(host.journal.parent)) and _matches(host.drop, UNIT)
                        and host.available() and current() and _has(xbmc, SETTING)
                        and not xbmc.Player().isPlaying() and not monitor.abortRequested()):
                    xbmc.executebuiltin('RestartApp')
                    return True
            return
        if monitor.waitForAbort(.1):
            return
