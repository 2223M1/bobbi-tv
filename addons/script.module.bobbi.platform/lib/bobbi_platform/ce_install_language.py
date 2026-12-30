"""Select and verify a stock language pack and preserve the profile's font choice."""
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import shutil
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

from . import kodi
from .bootstrap_i18n import (ZH_CN_ADDON_ID, ZH_CN_FILENAME, ZH_CN_RELATIVE_DIR, is_cjk_locale,
                             normalize_locale, tr, verify_zh_cn_archive)
from .offline_updates import SignedBundle
from .updates import UpdateError, _atomic, _json, _safe_path, archive_rows
from .upstream_addons import kodi_version

LANGUAGE_MARKER = 'language-init.json'


def _read_language_marker(work):
    path = _safe_path(Path(work) / LANGUAGE_MARKER)
    if not path.exists():
        return None
    try:
        if not path.is_file() or path.stat().st_size > 16384:
            return None
        data = _json(path.read_bytes())
        if isinstance(data, dict) and data.get('schema') == 1 and data.get('initialized') is True:
            return data
    except (OSError, ValueError, UpdateError):
        pass
    return None


def _write_language_marker(work, decision, locale):
    path = _safe_path(Path(work) / LANGUAGE_MARKER)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic(path, dict(schema=1, initialized=True, decision=decision, locale=locale))


def _guisettings_locale_state(userdata_root):
    """Inspect userdata/guisettings.xml read-only to distinguish default vs explicit en_gb."""
    if userdata_root is None:
        return 'absent'
    try:
        gui = _safe_path(Path(userdata_root) / 'guisettings.xml')
    except UpdateError:
        return 'ambiguous'
    if not gui.exists():
        return 'absent'
    try:
        if not gui.is_file() or gui.stat().st_size > 2 * 1024 * 1024:
            return 'ambiguous'
        raw = gui.read_bytes()
        if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
            return 'ambiguous'
        root = ET.fromstring(raw)
        matches = [n for n in root.findall('./setting') if n.get('id') == 'locale.language']
        if not matches:
            return 'ambiguous'
        node = matches[0]
        if node.get('default') == 'true':
            return 'default'
        return 'explicit'
    except (OSError, ET.ParseError):
        return 'ambiguous'


def _has_historical_kodi_footprint(addons_root, userdata_root):
    """Return True if existing third-party addons or user sources indicate a non-fresh Kodi."""
    from .upstream_addons import OWNED_COMPONENTS
    if userdata_root is not None:
        u = Path(userdata_root)
        if (u / 'sources.xml').is_file() or (u / 'mediasources.xml').is_file():
            return True
    if addons_root is not None and Path(addons_root).is_dir():
        allowed = OWNED_COMPONENTS | {'packages', 'temp', 'script.module.pycryptodome'}
        for child in Path(addons_root).iterdir():
            if child.name.startswith('.'):
                continue
            if child.name not in allowed:
                return True
    return False


def classify_language_profile(current_locale, *, work, addons_root=None, userdata_root=None, bobbi_installed=False):
    """Classify host language initialization state without modifying any setting."""
    marker = _read_language_marker(work)
    if marker is not None:
        return 'already_initialized'
    loc = (current_locale or '').strip()
    if loc and loc.lower() not in ('resource.language.en_gb', 'default'):
        return 'explicit_existing'
    if bobbi_installed:
        return 'explicit_existing'
    gui_state = _guisettings_locale_state(userdata_root)
    if gui_state == 'explicit':
        return 'explicit_existing'
    fresh_receipt = _safe_path(Path(work) / 'fresh-profile.json')
    if fresh_receipt.is_file():
        return 'fresh_managed'
    if gui_state in ('absent', 'default') and not _has_historical_kodi_footprint(addons_root, userdata_root):
        return 'fresh_managed'
    return 'ambiguous_historical'


def load_verified_zh_cn_pack(*, addons_root=None, payload=None, trust=None, host_resource_version='1.0.0'):
    """Locate and cryptographically verify official resource.language.zh_cn-11.0.105.zip."""
    candidates = []
    if addons_root is not None:
        pack_dir = Path(addons_root) / 'script.module.bobbi.platform' / ZH_CN_RELATIVE_DIR
        candidates.append(pack_dir)
    here = Path(__file__).resolve().parents[2] / ZH_CN_RELATIVE_DIR
    candidates.append(here)

    for folder in candidates:
        try:
            zip_path = _safe_path(folder / ZH_CN_FILENAME)
            prov_path = _safe_path(folder / 'provenance.json')
            if zip_path.is_file() and prov_path.is_file():
                raw = zip_path.read_bytes()
                prov = _json(prov_path.read_bytes())
                verify_zh_cn_archive(raw, prov, host_resource_version=host_resource_version)
                return raw
        except (OSError, ValueError, UpdateError):
            continue

    if payload is not None and Path(payload).is_file():
        from .offline_updates import load_trust
        active_trust = trust or load_trust()
        with SignedBundle(payload, active_trust, 'coreelec') as signed:
            manifest = signed.check_all()
            plat_row = next((r for r in manifest['components'] if r['id'] == 'script.module.bobbi.platform'), None)
            if plat_row is not None:
                plat_bytes = signed.read(plat_row['file'], plat_row['size'])
                with zipfile.ZipFile(BytesIO(plat_bytes)) as plat_zf:
                    archive_rows(plat_zf, plat_row)
                    z_member = 'script.module.bobbi.platform/' + (ZH_CN_RELATIVE_DIR / ZH_CN_FILENAME).as_posix()
                    p_member = 'script.module.bobbi.platform/' + (ZH_CN_RELATIVE_DIR / 'provenance.json').as_posix()
                    if z_member in plat_zf.namelist() and p_member in plat_zf.namelist():
                        raw = plat_zf.read(z_member)
                        prov = _json(plat_zf.read(p_member))
                        verify_zh_cn_archive(raw, prov, host_resource_version=host_resource_version)
                        return raw
    return None


def ensure_zh_cn_ready_and_selected(host, addons_root, dialog, *, payload=None, trust=None, rpc_fn=None):
    """Ensure resource.language.zh_cn is installed/enabled and locale.language readback matches."""
    call_rpc = rpc_fn or kodi.rpc
    addons_path = _safe_path(addons_root)

    # Check host kodi.resource version if reported by Kodi
    host_res_ver = '1.0.0'
    try:
        kr = host.details('kodi.resource')
        if isinstance(kr, dict) and isinstance(kr.get('version'), str):
            kodi_version(kr['version'])
            host_res_ver = kr['version']
    except UpdateError as err:
        if str(err).startswith('ADDON_STATE_UNKNOWN:'):
            return dict(ok=False, reason='addon_state_unknown')
        return dict(ok=False, reason='host_resource_invalid')

    try:
        installed = host.details(ZH_CN_ADDON_ID)
    except UpdateError:
        return dict(ok=False, reason='addon_state_unknown')

    if installed is not None:
        # Compatible existing pack (including newer versions): reuse without downgrading!
        try:
            kodi_version(installed['version'])
            live_xml = addons_path / ZH_CN_ADDON_ID / 'addon.xml'
            if live_xml.exists():
                _safe_path(live_xml)
                root = ET.fromstring(live_xml.read_bytes())
                if root.get('id') != ZH_CN_ADDON_ID or root.find('./extension[@point="kodi.resource.language"]') is None:
                    return dict(ok=False, reason='installed_pack_invalid')
        except (OSError, ET.ParseError, UpdateError):
            return dict(ok=False, reason='installed_pack_invalid')
    else:
        target = _safe_path(addons_path / ZH_CN_ADDON_ID)
        if target.exists() or target.is_symlink():
            # Unregistered residual directory: try one bounded refresh, never overwrite/delete!
            host.refresh()
            installed = host.details(ZH_CN_ADDON_ID)
            if installed is None:
                return dict(ok=False, reason='directory_conflict')
        else:
            raw_pack = None
            try:
                raw_pack = load_verified_zh_cn_pack(
                    addons_root=addons_path,
                    payload=payload,
                    trust=trust,
                    host_resource_version=host_res_ver,
                )
            except UpdateError as err:
                return dict(ok=False, reason=str(err))

            if raw_pack is not None:
                temp_dir = _safe_path(addons_path / ('.bobbi-lang-' + uuid.uuid4().hex))
                try:
                    with zipfile.ZipFile(BytesIO(raw_pack)) as zf:
                        rows = archive_rows(zf, {'id': ZH_CN_ADDON_ID})
                        for row in rows:
                            rel_parts = PurePosixPath(row.filename).parts[1:]
                            if not rel_parts:
                                continue
                            dest = temp_dir.joinpath(*rel_parts)
                            if row.is_dir():
                                dest.mkdir(parents=True, exist_ok=True)
                            else:
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                dest.write_bytes(zf.read(row))
                    os.rename(temp_dir, target)
                except BaseException:
                    if temp_dir.exists():
                        shutil.rmtree(temp_dir, ignore_errors=True)
                    raise
                host.refresh()
                installed = host.details(ZH_CN_ADDON_ID)
            elif hasattr(host, 'xbmc') and hasattr(host.xbmc, 'executebuiltin'):
                host.xbmc.executebuiltin('InstallAddon(%s)' % ZH_CN_ADDON_ID, False)
                deadline = time.monotonic() + 15
                while True:
                    installed = host.details(ZH_CN_ADDON_ID)
                    if installed is not None:
                        break
                    if host.monitor.waitForAbort(.1) or time.monotonic() >= deadline:
                        return dict(ok=False, reason='pack_unavailable')

    if not installed:
        return dict(ok=False, reason='pack_not_registered')

    if not installed.get('enabled'):
        try:
            call_rpc('Addons.SetAddonEnabled', {'addonid': ZH_CN_ADDON_ID, 'enabled': True})
        except RuntimeError:
            return dict(ok=False, reason='pack_enable_failed')
        installed = host.details(ZH_CN_ADDON_ID)
        if not installed or not installed.get('enabled'):
            return dict(ok=False, reason='pack_enable_unconfirmed')

    # Verify CJK font readability BEFORE switching UI to Chinese
    if not readable_text(host, dialog, locale=ZH_CN_ADDON_ID, cjk_needed=True, rpc_fn=call_rpc):
        return dict(ok=False, reason='cjk_font_declined_or_unconfirmed')

    check = getattr(host, 'check_idle', None)
    if callable(check):
        check()

    changed = call_rpc('Settings.SetSettingValue', {'setting': 'locale.language', 'value': ZH_CN_ADDON_ID})
    actual_locale = (call_rpc('Settings.GetSettingValue', {'setting': 'locale.language'}) or {}).get('value')
    actual_addon = host.details(ZH_CN_ADDON_ID)
    if changed is not True or actual_locale != ZH_CN_ADDON_ID or not actual_addon or not actual_addon.get('enabled'):
        return dict(ok=False, reason='locale_readback_failed')

    remember = getattr(host, 'remember_stock_font', None)
    if remember:
        remember()  # The previous font check ran while Estuary was still in English.
    return dict(ok=True, locale=actual_locale, version=actual_addon['version'])


def ensure_host_language(host, installer, dialog, *, payload=None, rpc_fn=None, before_install=False):
    """Apply first-use / upgrade host language policy without unsolicited resets."""
    if (
        not callable(getattr(host, 'locale', None))
        or not callable(getattr(host, 'details', None))
        or not hasattr(installer, 'addons')
        or not hasattr(installer, 'work')
        or not callable(getattr(installer, '_read', None))
    ):
        return dict(action='skipped_unmanaged_host')

    call_rpc = rpc_fn or kodi.rpc
    if getattr(host, 'install_locale', None):
        host.install_locale = None
    try:
        current_locale = host.locale()
    except Exception:
        return dict(action='skipped_locale_unreadable')

    state = installer._read()
    try:
        bobbi_installed = state is not None or host.details('plugin.video.bobbi') is not None
    except UpdateError:
        return dict(action='skipped_addon_state_unknown')

    preferences = getattr(installer, 'preferences', installer.work)
    category = classify_language_profile(
        current_locale,
        work=preferences,
        addons_root=installer.addons,
        userdata_root=getattr(installer, 'userdata', None),
        bobbi_installed=bobbi_installed,
    )
    # A small online launcher can have no language pack until the download
    # completes. Carry consent only within this run, for this locale and profile.
    pending = getattr(installer, '_pending_language', None)
    if (payload and pending and pending[:2] == (preferences, current_locale)
            and category != 'already_initialized'):
        category = pending[2]
    installer._pending_language = None
    if category in ('already_initialized', 'explicit_existing'):
        if normalize_locale(current_locale) == 'zh_cn':
            try:
                zh_installed = host.details(ZH_CN_ADDON_ID)
            except UpdateError:
                return dict(action='skipped_addon_state_unknown')
            if not zh_installed or not zh_installed.get('enabled'):
                result = ensure_zh_cn_ready_and_selected(
                    host,
                    installer.addons,
                    dialog,
                    payload=payload,
                    trust=getattr(installer, 'trust', None),
                    rpc_fn=call_rpc,
                )
                if result['ok']:
                    _write_language_marker(preferences, 'repaired_existing_zh_cn', ZH_CN_ADDON_ID)
                    return dict(action=category, locale=ZH_CN_ADDON_ID, version=result['version'], repaired=True)
                return dict(action='pack_unavailable', locale=current_locale, reason=result['reason'])
        if category == 'already_initialized':
            return dict(action='already_initialized', locale=current_locale)
        _write_language_marker(preferences, 'preserved_existing', current_locale or 'resource.language.en_gb')
        return dict(action='preserved_existing', locale=current_locale)

    automatic = category == 'fresh_managed'
    choice = 0
    if not automatic and category != 'selected_zh_cn':
        choice = dialog.select(
            tr('lang_prompt_title', locale='en_gb'),
            [tr('lang_opt_zh', locale='en_gb'), tr('lang_opt_keep_en', locale='en_gb')],
            preselect=0,
        )
    if choice < 0:
        # Cancelled: keep current language and NEVER write a fake completion marker!
        return dict(action='cancelled', locale=current_locale)
    if choice == 1:
        _write_language_marker(preferences, 'kept_current', current_locale or 'resource.language.en_gb')
        return dict(action='kept_current', locale=current_locale)

    requested = 'fresh_managed' if automatic else 'selected_zh_cn'
    if before_install and not bobbi_installed and payload:
        # Kodi loads add-on strings on a language change, not on a local
        # add-on scan. Keep the consent local until the bundle is registered.
        if not readable_text(host, dialog, cjk_needed=True, rpc_fn=call_rpc):
            return dict(action='cancelled', locale=current_locale)
        installer._pending_language = (preferences, current_locale, requested)
        host.install_locale = 'zh_cn'
        return dict(action='pending_registration', locale=current_locale)

    result = ensure_zh_cn_ready_and_selected(
        host, installer.addons, dialog, payload=payload, trust=installer.trust, rpc_fn=call_rpc
    )
    if result['ok']:
        decision = 'default_zh_cn' if automatic else 'selected_zh_cn'
        _write_language_marker(preferences, decision, ZH_CN_ADDON_ID)
        return dict(action=decision, locale=ZH_CN_ADDON_ID, version=result['version'])
    installer._pending_language = (preferences, current_locale, requested)
    if hasattr(dialog, 'ok'):
        dialog.ok(
            tr('lang_pack_unavailable_title', locale=current_locale),
            tr('lang_pack_unavailable_body', locale=current_locale),
        )
    return dict(action='pack_unavailable', locale=current_locale, reason=result['reason'])


def readable_text(host, dialog, *, locale=None, cjk_needed=None, rpc_fn=None):
    """Offer Kodi's built-in Unicode Arial font only when CJK text is actually needed on Estuary Default."""
    if host.skin() != 'skin.estuary':
        return True
    if cjk_needed is False:
        return True
    resolved_locale = locale
    if resolved_locale is None and cjk_needed is None and callable(getattr(host, 'locale', None)):
        try:
            resolved_locale = host.locale()
        except Exception:
            resolved_locale = None
    if cjk_needed is None and resolved_locale is not None and not is_cjk_locale(resolved_locale):
        # English / non-CJK UI renders English bootstrap strings cleanly on Estuary Default font.
        return True
    call_rpc = rpc_fn or kodi.rpc
    font = call_rpc('Settings.GetSettingValue', {'setting': 'lookandfeel.font'}).get('value')
    remember = getattr(host, 'remember_stock_font', None)
    if font != 'Default':
        if font == 'Arial' and remember:
            remember()
        return True
    host.check_idle()
    if not dialog.yesno('Display Chinese text',
            'Bobbi TV uses Chinese menus. Enable the built-in Arial font so they are readable? '
            'This changes only the interface font. Video subtitles stay the same.', 'Cancel', 'Use Arial'):
        return False
    host.check_idle()
    changed = call_rpc('Settings.SetSettingValue', {'setting': 'lookandfeel.font', 'value': 'Arial'})
    actual = call_rpc('Settings.GetSettingValue', {'setting': 'lookandfeel.font'}).get('value')
    if changed is not True or actual != 'Arial':
        dialog.ok('Font not changed', 'Open Settings > Interface > Skin > Fonts, select Arial, then open Bobbi TV again.')
        return False
    if remember:
        remember()
    return True
