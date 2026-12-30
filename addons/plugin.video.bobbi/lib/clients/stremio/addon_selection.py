import json
import webbrowser
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import requests
import xbmcgui

from lib.api.stremio.addon_manager import (
    build_addon_instance_key,
    build_legacy_addon_instance_key,
)
from lib.clients.stremio.constants import (
    STREMIO_ADDON_ALIASES_KEY,
    STREMIO_ADDONS_CATALOGS_KEY,
    STREMIO_ADDONS_KEY,
    STREMIO_CATALOG_ALIASES_KEY,
    STREMIO_TV_ADDONS_KEY,
    STREMIO_USER_ADDONS,
    decode_selected_ids,
    encode_selected_ids,
    excluded_addons,
)
from lib.clients.stremio.helpers import (
    clear_addon_alias,
    clear_catalog_alias,
    get_addon_alias,
    get_addon_display_name,
    get_addon_merge_key,
    get_addons,
    get_catalog_alias,
    get_catalog_display_name,
    ping_addons,
    set_addon_alias,
    set_catalog_alias,
)
import time

from bobbi_core.http_policy import (
    canonical_https_manifest_url,
    is_safe_https_url,
    resolved_http_addresses,
    read_bounded_http_body,
    request_with_safe_redirects,
)
from lib.db.cached import cache
from lib.utils.general.utils import USER_AGENT_HEADER
from lib.utils.kodi.settings import get_int_setting
from lib.utils.kodi.utils import (
    ADDON,
    get_setting,
    get_setting_fresh,
    kodilog,
    set_setting,
    translation,
)

MAX_MANIFEST_BYTES = 512 * 1024


def _redact_url(url):
    """Keep configured paths and query parameters out of diagnostics."""
    parts = urlsplit(str(url or ""))
    if parts.scheme and parts.hostname:
        return f"{parts.scheme}://{parts.hostname}/<redacted>"
    return "<redacted URL>"


def _safe_manifest_url(url):
    """Return a safe configured manifest endpoint, or an empty string."""
    return canonical_https_manifest_url(url)


def _configuration_url(addon):
    """Derive only the documented Stremio SDK configuration endpoint."""
    manifest_url = _safe_manifest_url(addon.transport_url)
    if not manifest_url:
        return ""

    parts = urlsplit(manifest_url)
    if parts.query:
        return ""
    base_path = parts.path.rstrip("/")[: -len("/manifest.json")]
    return urlunsplit(("https", parts.netloc, base_path + "/configure", "", ""))


def _allowed_manifest(original, candidate):
    """Permit explicit home servers only at the approved origin, never a downgrade."""
    import ipaddress
    from bobbi_core.source_endpoint import endpoint
    try:
        parts = urlsplit(endpoint(candidate))
        if not parts.path.rstrip('/').endswith('/manifest.json'):
            return False
        if is_safe_https_url(candidate):
            return True
        origin = urlsplit(original)
        if (parts.scheme, parts.netloc) != (origin.scheme, origin.netloc):
            return False
        ips = [ipaddress.ip_address(address) for address in resolved_http_addresses(candidate)]
        return bool(ips) and all(ip.is_private and not (ip.is_loopback or ip.is_link_local
                                    or ip.is_unspecified or ip.is_reserved or ip.is_multicast) for ip in ips)
    except (OSError, ValueError):
        return False


def _fetch_manifest(url, binding):
    """Fetch a small JSON manifest without exposing a configured URL."""
    from bobbi_core.source_endpoint import endpoint
    manifest_url = endpoint(url)
    if not urlsplit(manifest_url).path.rstrip('/').endswith('/manifest.json'):
        raise ValueError('INVALID_MANIFEST')
    timeout_s = max(1, int(get_int_setting("stremio_timeout") or 10))
    deadline = time.monotonic() + timeout_s
    headers = dict(USER_AGENT_HEADER)
    headers.setdefault("Accept-Encoding", "identity")
    session = requests.Session()
    session.trust_env = False
    response = None
    try:
        response = request_with_safe_redirects(
            session.get,
            manifest_url,
            validator=lambda candidate: _allowed_manifest(manifest_url, candidate),
            cancelled=lambda: not binding.is_current(),
            headers=headers,
            timeout=timeout_s,
            deadline=deadline,
            stream=True,
        )
        response.raise_for_status()
        final_url = endpoint(response.url)
        raw = read_bounded_http_body(response, max_bytes=MAX_MANIFEST_BYTES, deadline=deadline)
    finally:
        if response is not None and hasattr(response, "close"):
            response.close()
        session.close()

    manifest = json.loads(raw.decode("utf-8"))
    if not isinstance(manifest, dict) or not (manifest.get("id") or manifest.get("name")):
        raise ValueError("invalid manifest")
    if not isinstance(manifest.get("resources", []), (list, dict, str)):
        raise ValueError("invalid manifest resources")
    return manifest, final_url


def _ping_addons_with_progress(addons):
    """Ping addons and show progress dialog."""
    total_addons = len(addons)

    progress_dialog = xbmcgui.DialogProgress()
    progress_dialog.create(translation(90153), translation(90607))

    def update_progress(completed, total):
        percent = int((completed / total) * 100)
        progress_dialog.update(percent, translation(90608) % (completed, total))

    reachable_addons = ping_addons(addons, progress_callback=update_progress)
    progress_dialog.close()

    # Show summary
    reachable_count = len(reachable_addons)
    unreachable_count = total_addons - reachable_count

    dialog = xbmcgui.Dialog()
    dialog.ok(
        translation(90609),
        translation(90610) % (reachable_count, unreachable_count),
    )

    return reachable_addons


def _build_addon_options(addons):
    """Build list items for addon multiselect with deduplication."""
    name_counts = Counter(get_addon_display_name(addon) for addon in addons)
    options = []

    for addon in addons:
        name = get_addon_display_name(addon)
        if name_counts[name] > 1:
            label = addon.label().replace(addon.manifest.name, name, 1)
        else:
            label = name

        option = xbmcgui.ListItem(label=label, label2=f"{addon.manifest.description}", offscreen=True)

        logo = addon.manifest.logo
        if not logo or logo.endswith(".svg"):
            logo = "DefaultAddon.png"

        option.setArt({"icon": logo})
        options.append(option)

    return options


def _select_addon(title, addons):
    if not addons:
        _show_no_addons_dialog()
        return None

    options = _build_addon_options(addons)
    selected = xbmcgui.Dialog().select(title, options, useDetails=True)
    if selected < 0:
        return None
    return addons[selected]


def _get_aliasable_addons():
    addon_manager = get_addons()
    return _deduplicate_addons(
        [addon for addon in addon_manager.addons if addon.manifest.id != "org.stremio.local"]
    )


def _clear_aliases_for_addon_keys(addon_keys):
    addon_aliases = cache.get(STREMIO_ADDON_ALIASES_KEY) or {}
    if isinstance(addon_aliases, dict):
        addon_aliases = {k: v for k, v in addon_aliases.items() if k not in addon_keys}
        cache.set(STREMIO_ADDON_ALIASES_KEY, addon_aliases, timedelta(days=365 * 20))

    catalog_aliases = cache.get(STREMIO_CATALOG_ALIASES_KEY) or {}
    if isinstance(catalog_aliases, dict):
        catalog_aliases = {
            k: v
            for k, v in catalog_aliases.items()
            if not any(k == addon_key or k.startswith(f"{addon_key}|") for addon_key in addon_keys)
        }
        cache.set(STREMIO_CATALOG_ALIASES_KEY, catalog_aliases, timedelta(days=365 * 20))


def _should_clear_existing_alias():
    return xbmcgui.Dialog().yesno(
        translation(90821),
        translation(90831),
        nolabel=translation(90829),
        yeslabel=translation(90830),
    )


def _show_addon_multiselect(title, addons, selected_ids):
    """Show multiselect dialog and return selected addon keys."""
    options = _build_addon_options(addons)

    dialog = xbmcgui.Dialog()
    selected_ids_list = decode_selected_ids(selected_ids)
    addon_ids = Counter(addon.manifest.id for addon in addons)
    selected_addon_ids = [
        addons.index(addon)
        for addon in addons
        if addon.key() in selected_ids_list
        or (addon.manifest.id in selected_ids_list and addon_ids[addon.manifest.id] == 1)
    ]

    selected_indexes = dialog.multiselect(
        title, options, preselect=selected_addon_ids, useDetails=True
    )

    if selected_indexes is None:
        return None

    return [addons[index].key() for index in selected_indexes]


def _show_no_addons_dialog():
    xbmcgui.Dialog().ok(
        translation(90331),
        translation(90332),
    )


def _deduplicate_addons(addons):
    """Remove duplicate addons by key."""
    seen_keys = set()
    unique_addons = []
    for addon in addons:
        if addon.key() not in seen_keys:
            seen_keys.add(addon.key())
            unique_addons.append(addon)
    return unique_addons


def _filter_excluded_addons(addons):
    """Filter only explicitly excluded addons, including configurable ones."""
    return [addon for addon in addons if addon.manifest.id not in excluded_addons]


def _filter_stream_addons_by_id_prefix(addons, allowed_prefixes):
    normalized_allowed = {
        str(prefix).rstrip(":") for prefix in allowed_prefixes if prefix is not None
    }
    filtered = []

    for addon in addons:
        for resource in addon.manifest.resources:
            if isinstance(resource, str):
                continue
            if resource.name != "stream":
                continue

            resource_prefixes = {
                str(p).rstrip(":") for p in (resource.id_prefixes or []) if p is not None
            }
            supports_video_type = set(resource.types or []).intersection(
                {"movie", "series", "anime"}
            )
            if supports_video_type and (
                not resource_prefixes or resource_prefixes.intersection(normalized_allowed)
            ):
                filtered.append(addon)
                break

    return filtered


def stremio_filtered_selection(params):
    dialog = xbmcgui.Dialog()
    options = [translation(90333), translation(90334), translation(90335)]
    selection = dialog.select(translation(90611), options)

    if selection == 0:
        stremio_toggle_addons(params, check_availability=True)
    elif selection == 1:
        stremio_toggle_catalogs(params, check_availability=True)
    elif selection == 2:
        stremio_toggle_tv_addons(params, check_availability=True)


def stremio_toggle_addons(params, check_availability=False):
    selected_ids = cache.get(STREMIO_ADDONS_KEY) or ""
    addon_manager = get_addons()
    addons = addon_manager.get_addons_with_resource("stream")
    addons = _filter_stream_addons_by_id_prefix(addons, ["tt", "tmdb"])

    addons = _deduplicate_addons(addons)
    addons = _filter_excluded_addons(addons)

    if check_availability:
        addons = _ping_addons_with_progress(addons)

    addons = list(reversed(addons))

    if not addons:
        _show_no_addons_dialog()
        return

    settings = ADDON.getSettings()
    stremio_email = settings.getString("stremio_email")
    title = stremio_email or translation(90333)

    selected_addon_keys = _show_addon_multiselect(title, addons, selected_ids)

    if selected_addon_keys is None:
        return

    cache.set(
        STREMIO_ADDONS_KEY,
        encode_selected_ids(selected_addon_keys),
        timedelta(days=365 * 20),
    )


def stremio_toggle_catalogs(params, check_availability=False):
    selected_ids = cache.get(STREMIO_ADDONS_CATALOGS_KEY) or ""
    addon_manager = get_addons()
    addons = addon_manager.get_addons_with_resource("catalog")

    # Filter out Live TV addons
    filtered_addons = []
    for addon in addons:
        is_tv = False
        for res in addon.manifest.resources:
            if isinstance(res, str):
                if res == "stream" and (
                    "tv" in addon.manifest.types or "channel" in addon.manifest.types
                ):
                    is_tv = True
                    break
            elif res.name == "stream" and ("tv" in res.types or "channel" in res.types):
                is_tv = True
                break
        if not is_tv:
            filtered_addons.append(addon)
    addons = filtered_addons

    if check_availability:
        addons = _ping_addons_with_progress(addons)

    if not addons:
        _show_no_addons_dialog()
        return

    settings = ADDON.getSettings()
    stremio_email = settings.getString("stremio_email")
    title = stremio_email or translation(90334)

    selected_addon_keys = _show_addon_multiselect(title, addons, selected_ids)

    if selected_addon_keys is None:
        return

    cache.set(
        STREMIO_ADDONS_CATALOGS_KEY,
        encode_selected_ids(selected_addon_keys),
        timedelta(days=365 * 20),
    )


def stremio_toggle_tv_addons(params, check_availability=False):
    selected_ids = cache.get(STREMIO_TV_ADDONS_KEY) or ""
    addon_manager = get_addons()

    addons = []
    for addon in addon_manager.addons:
        if addon.manifest.id == "org.stremio.local":
            continue
        for resource in addon.manifest.resources:
            # Resource can be str or object
            if isinstance(resource, str):
                if resource == "stream" and (
                    "tv" in addon.manifest.types or "channel" in addon.manifest.types
                ):
                    addons.append(addon)
                    break
            elif resource.name == "stream" and (
                "tv" in resource.types or "channel" in resource.types
            ):
                addons.append(addon)
                break

    addons = _deduplicate_addons(addons)
    addons = _filter_excluded_addons(addons)

    if check_availability:
        addons = _ping_addons_with_progress(addons)

    addons = list(reversed(addons))

    if not addons:
        _show_no_addons_dialog()
        return

    settings = ADDON.getSettings()
    stremio_email = settings.getString("stremio_email")
    title = stremio_email or translation(90335)

    selected_addon_keys = _show_addon_multiselect(title, addons, selected_ids)

    if selected_addon_keys is None:
        return

    cache.set(
        STREMIO_TV_ADDONS_KEY,
        encode_selected_ids(selected_addon_keys),
        timedelta(days=365 * 20),
    )


def _selections(manifest):
    resources = manifest.get("resources", [])
    if isinstance(resources, (dict, str)):
        resources = [resources]
    enabled = set()
    for resource in resources:
        item = {"name": resource} if isinstance(resource, str) else resource
        if not isinstance(item, dict):
            raise ValueError("INVALID_MANIFEST")
        if item.get("name") == "catalog":
            enabled.add(STREMIO_ADDONS_CATALOGS_KEY)
        if item.get("name") != "stream":
            continue
        types = set(item.get("types", manifest.get("types")) or ())
        prefixes = {str(p).rstrip(":") for p in item.get("idPrefixes", manifest.get("idPrefixes")) or ()}
        if types & {"movie", "series", "anime"} and (not prefixes or prefixes & {"tt", "tmdb"}):
            enabled.add(STREMIO_ADDONS_KEY)
        if types & {"tv", "channel"}:
            enabled.add(STREMIO_TV_ADDONS_KEY)
    return enabled


def install_manifest(dialog, address, binding):
    """Accept only the approved keyboard address, never a router parameter."""
    from lib.db.cached import cache_profile
    try:
        binding.require_current()
        manifest, url = _fetch_manifest(address, binding)
        enabled = _selections(manifest)
        item = {"manifest": manifest, "transportUrl": url, "transportName": "custom"}
        key = get_addon_merge_key(item)
        if not key:
            raise ValueError("INVALID_MANIFEST")
        # Prevent logo paths relative to a configured token from entering Kodi artwork URLs.
        logo = manifest.get("logo")
        if logo:
            if not isinstance(logo, str) or urlsplit(logo).scheme not in ("", "http", "https"):
                raise ValueError("INVALID_MANIFEST_LOGO")
            if not is_safe_https_url(logo, resolve_dns=False) or urlsplit(logo).query:
                manifest.pop("logo", None)
        binding.require_current()
    except Exception:
        dialog.ok(translation(90522), translation(90838))
        return False

    try:
        expiry = timedelta(days=365 * 20)
        with cache_profile(binding):
            saved = list(cache.get(STREMIO_USER_ADDONS) or [])
            if any(get_addon_merge_key(a) == key for a in saved):
                dialog.ok(translation(90522), translation(90529))
                return False
            updates = {}
            for category in sorted(enabled):
                selected = list(decode_selected_ids(cache.get(category)))
                if key not in selected:
                    updates[category] = encode_selected_ids(selected + [key])
            binding.require_current()
            cache.set(STREMIO_USER_ADDONS, saved + [item], expiry)
            for category, value in updates.items():
                binding.require_current()
                cache.set(category, value, expiry)
    except Exception:
        dialog.ok(translation(90522), translation(90839))
        return False
    dialog.ok(translation(90522), translation(90527 if enabled else 90528))
    return True


def configure_stremio_addon(params=None):
    """Open a standard SDK configurator without handling its form data."""
    addons = [
        addon
        for addon in _deduplicate_addons(get_addons().addons)
        if (addon.manifest.isConfigurationRequired() or addon.manifest.isConfigurable())
    ]
    addon = _select_addon(translation(90836), addons)
    if not addon:
        return

    configure_url = _configuration_url(addon)
    if not configure_url:
        xbmcgui.Dialog().ok(translation(90836), translation(90837))
        return

    try:
        if not webbrowser.open(configure_url, new=2):
            raise RuntimeError("browser did not open")
    except Exception:
        kodilog(f"Could not open Stremio addon configurator for {_redact_url(addon.transport_url)}")
        xbmcgui.Dialog().ok(translation(90836), translation(90840))


def remove_custom_stremio_addon(params=None):
    user_addons = cache.get(STREMIO_USER_ADDONS) or []
    removable_addons = [a for a in user_addons if a.get("transportName") == "custom"]
    if not removable_addons:
        xbmcgui.Dialog().ok(translation(90531), translation(90532))
        return

    options = []
    for addon in removable_addons:
        manifest = addon.get("manifest", {})
        name = manifest.get("name") or manifest.get("id") or _redact_url(addon.get("transportUrl"))
        desc = manifest.get("description", "")
        item = xbmcgui.ListItem(label=name, label2=desc, offscreen=True)

        logo = manifest.get("logo")
        transport_url = addon.get("transportUrl")
        if logo and transport_url and not logo.startswith(("http://", "https://")):
            from urllib.parse import urljoin

            logo = urljoin(transport_url, logo)

        if not logo or logo.endswith(".svg"):
            logo = "DefaultAddon.png"
        item.setArt({"icon": logo})
        options.append(item)

    dialog = xbmcgui.Dialog()
    selected = dialog.multiselect(translation(90533), options, useDetails=True)
    if not selected:
        return

    # Remove selected addons
    to_remove_keys = set()
    for idx in selected:
        addon = removable_addons[idx]
        addon_key = build_addon_instance_key(addon)
        if addon_key:
            to_remove_keys.add(addon_key)
        legacy_key = build_legacy_addon_instance_key(addon)
        if legacy_key:
            to_remove_keys.add(legacy_key)

    # Remove from user_addons
    new_user_addons = [a for a in user_addons if build_addon_instance_key(a) not in to_remove_keys]
    cache.set(STREMIO_USER_ADDONS, new_user_addons, timedelta(days=365 * 20))
    _clear_aliases_for_addon_keys(to_remove_keys)

    # Remove from selected stream/catalogs/tv if present
    for cache_key in [
        STREMIO_ADDONS_KEY,
        STREMIO_ADDONS_CATALOGS_KEY,
        STREMIO_TV_ADDONS_KEY,
    ]:
        selected_keys = decode_selected_ids(cache.get(cache_key))
        if selected_keys:
            selected_keys = [k for k in selected_keys if k not in to_remove_keys]
            cache.set(cache_key, encode_selected_ids(selected_keys), timedelta(days=365 * 20))

    xbmcgui.Dialog().ok(translation(90531), translation(90534))


def rename_stremio_addon(params=None):
    addons = _get_aliasable_addons()
    addon = _select_addon(translation(90819), addons)
    if not addon:
        return

    current_alias = get_addon_alias(addon)
    if current_alias and _should_clear_existing_alias():
        clear_addon_alias(addon)
        xbmcgui.Dialog().ok(translation(90821), translation(90823))
        return

    new_alias = xbmcgui.Dialog().input(
        translation(90820), defaultt=current_alias, type=xbmcgui.INPUT_ALPHANUM
    )
    if (new_alias or "").strip():
        set_addon_alias(addon, new_alias)
        xbmcgui.Dialog().ok(translation(90821), translation(90822))


def rename_stremio_catalog(params=None):
    addons = [addon for addon in _get_aliasable_addons() if addon.manifest.catalogs]
    addon = _select_addon(translation(90824), addons)
    if not addon:
        return

    catalog_options = []
    for catalog in addon.manifest.catalogs:
        item = xbmcgui.ListItem(
            label=get_catalog_display_name(addon, catalog),
            label2=f"{get_addon_display_name(addon)} - {catalog.type}/{catalog.id}",
            offscreen=True,
        )
        item.setArt({"icon": addon.manifest.logo or "DefaultAddon.png"})
        catalog_options.append(item)

    selected = xbmcgui.Dialog().select(translation(90825), catalog_options, useDetails=True)
    if selected < 0:
        return

    catalog = addon.manifest.catalogs[selected]
    current_alias = get_catalog_alias(addon, catalog)
    if current_alias and _should_clear_existing_alias():
        clear_catalog_alias(addon, catalog)
        xbmcgui.Dialog().ok(translation(90821), translation(90823))
        return

    new_alias = xbmcgui.Dialog().input(
        translation(90826), defaultt=current_alias, type=xbmcgui.INPUT_ALPHANUM
    )
    if (new_alias or "").strip():
        set_catalog_alias(addon, catalog, new_alias)
        xbmcgui.Dialog().ok(translation(90821), translation(90822))


def stremio_bypass_addons_select(params=None):
    addon_manager = get_addons()
    addons = addon_manager.get_addons_with_resource("stream")
    addons = _filter_stream_addons_by_id_prefix(addons, ["tt", "tmdb"])
    addons = _deduplicate_addons(addons)
    addons = _filter_excluded_addons(addons)
    addons = list(reversed(addons))

    selected_list_str = str(get_setting("stremio_bypass_addon_list", "") or "").strip()
    selected_values = [value.strip() for value in selected_list_str.split(",") if value.strip()]

    selected_ids = []
    for addon in addons:
        if addon.key() in selected_values or addon.manifest.name.lower() in selected_values:
            selected_ids.append(addon.key())

    title = translation(90213)
    selected_addon_keys = _show_addon_multiselect(title, addons, selected_ids)

    if selected_addon_keys is None:
        return

    set_setting("stremio_bypass_addon_list", ",".join(selected_addon_keys))


def stremio_subtitle_addons_select(params=None):
    """Let the user pick which Stremio addons are queried for subtitles.

    Mirrors :func:`stremio_bypass_addons_select` but targets the
    ``subtitles`` resource (no id-prefix filter) and stores the result in the
    ``stremio_subtitle_addons`` hidden setting as a CSV of addon instance
    keys (one key per addon, e.g. ``"<manifest_id>|<transport_url>"``).
    """
    addon_manager = get_addons()
    addons = addon_manager.get_addons_with_resource("subtitles")
    addons = _deduplicate_addons(addons)
    addons = _filter_excluded_addons(addons)
    addons = list(reversed(addons))

    if not addons:
        xbmcgui.Dialog().ok(
            translation(30953),
            translation(30955),
        )
        return

    selected_list_str = str(get_setting_fresh("stremio_subtitle_addons", "") or "").strip()
    selected_values = [value.strip() for value in selected_list_str.split(",") if value.strip()]

    selected_ids = [
        addon.key()
        for addon in addons
        if addon.key() in selected_values or addon.manifest.name.lower() in selected_values
    ]

    title = translation(30953)
    selected_addon_keys = _show_addon_multiselect(title, addons, selected_ids)

    if selected_addon_keys is None:
        return

    set_setting("stremio_subtitle_addons", ",".join(selected_addon_keys))
