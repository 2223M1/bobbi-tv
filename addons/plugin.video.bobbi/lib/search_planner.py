"""Deep search-plan, provider-selection snapshot, and single-read identity module.

Owns:
- Immutable `SearchIdentityState` (eliminates concurrent dict mutation races
  between coordinator setup and local worker / UI snapshot ranking).
- `SearchConfigCacheProxy` and `SearchSelectionSnapshot` (validates strict
  configuration once and cuts 18+ `source_manager_selection` SQLite/pickle
  reads down to 1 per search).
- Single-read TMDB detail loading and derivation (`movie_identity_from_details`,
  `tv_completed_from_details`, title fallback queries, catalog aliases, anime
  queries/range context) cutting 3-4+ redundant TMDB unpickles down to 1.
- Pure Stremio candidate preparation/resolution, managed task submission, and
  session progress/result projection.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import re
from time import time
from typing import Any, List, Mapping, Optional

import xbmc

from lib.clients.nuvio.constants import NUVIO_ADDONS_KEY
from lib.clients.nuvio.helpers import (
    get_selected_stream_addon_records,
    get_selected_stream_addons as get_selected_nuvio_stream_addons,
)
from lib.clients.stremio.constants import STREMIO_ADDON_ALIASES_KEY, STREMIO_ADDONS_KEY
from lib.clients.stremio.helpers import (
    _get_aliases as _get_stremio_aliases,
    get_addon_by_base_url,
    get_addon_display_name,
    get_selected_stream_addons,
)
from lib.clients.stremio.playback import current_stremio_playback_capabilities
from lib.db.cached import cache
from lib.domain.stremio import (
    candidate_from_payload,
    classify,
    normalize_stream,
    payload_from_torrent,
    resolve,
)
from lib.domain.torrent import TorrentStream
from lib.utils.general.utils import (
    Indexer,
    IndexerType,
    SearchVariant,
    info_hash_to_magnet,
    safe_json_loads,
)
from lib.utils.kodi.settings import get_setting
from lib.utils.kodi.utils import kodilog, notification
from lib.utils.player.utils import resolve_playback_url
from lib.utils.source_manager import parse_source_selection

TITLE_LANGUAGE_LOCALIZED_FIRST = "localized_first"
TITLE_LANGUAGE_ENGLISH_FIRST = "english_first"
TITLE_LANGUAGE_ENGLISH_ONLY = "english_only"
MAX_SEARCH_WORKERS = 8
MAX_STREMIO_ADDONS_PER_SEARCH = 8

BUILTIN_INDEXER_SETTINGS = {
    Indexer.JACKETT: "jackett_enabled",
    Indexer.PROWLARR: "prowlarr_enabled",
    Indexer.BURST: "jacktookburst_enabled",
    Indexer.JACKGRAM: "jackgram_enabled",
    Indexer.EASYNEWS: "easynews_enabled",
    Indexer.STREMIO: "stremio_enabled",
    Indexer.EXTERNAL_SCRAPER: "external_scraper_enabled",
}

_CONFIG_CACHE_KEYS = frozenset((
    "source_manager_selection",
    "source_manager_known_keys",
    STREMIO_ADDONS_KEY,
    NUVIO_ADDONS_KEY,
    STREMIO_ADDON_ALIASES_KEY,
))

_TV_WINDOW_FIELDS = (
    "id", "name", "original_name", "first_air_date", "last_air_date", "status",
    "in_production", "next_episode_to_air", "number_of_seasons", "seasons",
    "translations", "alternative_titles", "error", "errors", "success",
)

_REMOVED_SETTING_MAP = {
    "jackett_enabled": "jackett",
    "prowlarr_enabled": "prowlarr",
    "stremio_enabled": "stremio",
    "nuvio_enabled": "nuvio",
}


@dataclass(frozen=True)
class SearchIdentityState:
    """Immutable per-search media identity snapshot read by ranking and transforms.

    Never mutate `context` after constructing a SearchIdentityState; build a
    fresh dict and swap the state reference atomically under `session.lock`.
    """

    context: Mapping[str, Any]
    movie_catalog: Optional[dict]
    tv_completed: Any
    movie_years: Any = None


class SearchConfigCacheProxy:
    """Per-search read-through cache for configuration keys over one HybridCache.

    Reads `source_manager_selection`, `source_manager_known_keys`, and addon
    selection/alias keys from SQLite/pickle at most once per search, while
    forwarding writes and uncached keys directly to the profile-bound backend.
    """

    def __init__(self, backend):
        self._backend = backend
        self._values = {}

    def get(self, key, *args, **kwargs):
        if key in _CONFIG_CACHE_KEYS and not args and not kwargs:
            if key in self._values:
                return self._values[key]
            value = self._backend.get(key)
            self._values[key] = value
            return value
        return self._backend.get(key, *args, **kwargs)

    def set(self, key, value, *args, **kwargs):
        result = self._backend.set(key, value, *args, **kwargs)
        if key in _CONFIG_CACHE_KEYS:
            self._values[key] = value
        return result

    def __getattr__(self, name):
        return getattr(self._backend, name)


@dataclass(frozen=True)
class SearchSelectionSnapshot:
    """Validated per-search provider enablement and addon metadata snapshot."""

    selected_sources: Optional[frozenset]
    stremio_addons: Optional[tuple] = None
    nuvio_addons: Optional[tuple] = None
    stremio_aliases: Optional[Mapping[str, Any]] = None

    def is_enabled(
        self,
        indexer_key,
        stremio_addon_key=None,
        addon_origin="Stremio",
        settings_getter=None,
    ) -> bool:
        return is_source_enabled_for_selection(
            self.selected_sources,
            indexer_key,
            stremio_addon_key=stremio_addon_key,
            addon_origin=addon_origin,
            settings_getter=settings_getter,
        )

    def addon_display_name(self, addon, cache_backend=...) -> str:
        if self.stremio_aliases is not None:
            alias = self.stremio_aliases.get(addon.key())
            if isinstance(alias, str) and alias.strip():
                return alias.strip()
            manifest = getattr(addon, "manifest", None)
            return getattr(manifest, "name", None) or getattr(manifest, "id", "") or ""
        return (
            get_addon_display_name(addon)
            if cache_backend is ...
            else get_addon_display_name(addon, cache_backend)
        )


def apply_removed_default_settings(setting, removed_defaults):
    if not (removed_defaults & set(_REMOVED_SETTING_MAP.values())):
        return setting

    def filtered(key, default=None):
        if _REMOVED_SETTING_MAP.get(key) in removed_defaults:
            return False
        return setting(key, default)

    return filtered


def build_search_cache_scope(
    scoped_addon_url: str = "",
    cache_backend=...,
    settings_getter=None,
    *,
    profile_root=None,
) -> str:
    setting = settings_getter or get_setting
    flags = {
        "torrent": bool(setting("torrent_enable")),
        "jackett": bool(setting("jackett_enabled")),
        "prowlarr": bool(setting("prowlarr_enabled")),
        "burst": bool(setting("jacktookburst_enabled")),
        "jackgram": bool(setting("jackgram_enabled")),
        "external_scraper": bool(setting("external_scraper_enabled")),
        "stremio": bool(setting("stremio_enabled")),
        "nuvio": bool(setting("nuvio_enabled")),
        "rd": bool(setting("real_debrid_enabled")),
        "ad": bool(setting("alldebrid_enabled")),
        "tb": bool(setting("torbox_enabled")),
        "oc": bool(setting("offcloud_enabled")),
        "pm": bool(setting("premiumize_enabled")),
        "db": bool(setting("debrider_enabled")),
        "ed": bool(setting("easydebrid_enabled")),
    }
    backend = cache if cache_backend is ... else cache_backend
    read = backend.get if backend is not None else (lambda key: None)
    selected_stream_addons = str(read(STREMIO_ADDONS_KEY) or "")
    selected_nuvio_addons = str(read(NUVIO_ADDONS_KEY) or "")
    stremio_addon_aliases = json.dumps(read(STREMIO_ADDON_ALIASES_KEY) or {}, sort_keys=True)
    source_manager_selection = str(read("source_manager_selection") or "")
    external_scraper_module = str(setting("external_scraper_module") or "")
    raw_scope = "{}|{}|{}|{}|{}|{}|{}".format(
        "|".join([f"{key}:{int(value)}" for key, value in sorted(flags.items())]),
        selected_stream_addons,
        selected_nuvio_addons,
        stremio_addon_aliases,
        source_manager_selection,
        external_scraper_module,
        str(scoped_addon_url or ""),
    )
    if xbmc.getSkinDir() == "skin.bobbi.cinema":
        raw_scope += "|cinema-independent-indexers-v4-catalog-candidates"
    from lib.utils.user_sources import cache_scope_suffix

    instance = "\0".join(
        str(setting(key, "") or "") for key in ("jackett_host", "jackett_port", "jackett_apikey")
    )
    raw_scope += "|jackett-instance:" + hashlib.sha256(instance.encode()).hexdigest()
    raw_scope += cache_scope_suffix(profile_root, cache_backend=backend)
    return hashlib.sha256(raw_scope.encode("utf-8")).hexdigest()


def filter_isolated_jackgram_cache_results(
    query: str, results: List[TorrentStream]
) -> List[TorrentStream]:
    terms = str(query or "").casefold().split()
    if not terms:
        return results
    return [
        r
        for r in results
        if all(term in str(getattr(r, "title", "") or "").casefold() for term in terms)
    ]


def search_worker_count(settings_getter=None) -> int:
    try:
        configured = int((settings_getter or get_setting)("thread_number", 6))
    except (TypeError, ValueError):
        configured = 6
    return min(MAX_SEARCH_WORKERS, max(1, configured))


def get_source_manager_selection(cache_backend=...) -> Optional[set]:
    backend = cache if cache_backend is ... else cache_backend
    parsed = parse_source_selection(
        backend.get("source_manager_selection") if backend is not None else None,
        strict=cache_backend is not ...,
    )
    return set(parsed) if parsed is not None else None


def is_source_enabled_for_selection(
    selected,
    indexer_key,
    stremio_addon_key=None,
    addon_origin="Stremio",
    settings_getter=None,
) -> bool:
    if selected is None:
        return True
    if stremio_addon_key:
        return f"{addon_origin}:{stremio_addon_key}" in selected
    if indexer_key == Indexer.EXTERNAL_SCRAPER:
        setting = settings_getter or get_setting
        if not setting("external_scraper_enabled"):
            return False
        module_name = setting("external_scraper_module_name") or "External Scraper"
        return module_name in selected or "External Scraper" in selected
    return str(indexer_key) in selected


def is_source_enabled(
    indexer_key,
    stremio_addon_key=None,
    addon_origin="Stremio",
    cache_backend=...,
    settings_getter=None,
    *,
    selected_sources=...,
) -> bool:
    if selected_sources is not ...:
        selected = selected_sources
    else:
        selected = (
            get_source_manager_selection()
            if cache_backend is ...
            else get_source_manager_selection(cache_backend)
        )
    return is_source_enabled_for_selection(
        selected,
        indexer_key,
        stremio_addon_key=stremio_addon_key,
        addon_origin=addon_origin,
        settings_getter=settings_getter,
    )


def get_selected_nuvio_stream_addons_safe(cache_backend=...):
    try:
        return (
            get_selected_nuvio_stream_addons()
            if cache_backend is ...
            else get_selected_nuvio_stream_addons(cache_backend)
        )
    except Exception as error:
        if cache_backend is not ...:
            raise RuntimeError("SEARCH_CONFIGURATION_UNAVAILABLE") from error
        kodilog(f"Unable to load selected Nuvio addons ({type(error).__name__})")
        return []


def load_validated_search_config(backend, setting, *, reconcile_fn):
    """Validate and reconcile search configuration, returning (proxy, snapshot)."""
    proxy = SearchConfigCacheProxy(backend)
    # Validate every configuration family before reconciliation writes.
    # Stremio/Nuvio user addon lists are read from backend directly during
    # preflight and reconcile so transient post-preflight storage failures
    # prevent writes; config keys go through proxy (1 read per search).
    stremio_addons = get_selected_stream_addons(proxy)
    get_selected_stream_addon_records(proxy)
    stremio_aliases = _get_stremio_aliases(STREMIO_ADDON_ALIASES_KEY, proxy)
    for key in ("source_manager_selection", "source_manager_known_keys"):
        parse_source_selection(proxy.get(key), strict=True)

    reconciled_stremio = [stremio_addons]

    def _reconcile_stremio():
        addons = get_selected_stream_addons(proxy)
        reconciled_stremio[0] = addons
        return addons

    reconciled = reconcile_fn(
        cache_backend=proxy,
        settings_getter=setting,
        strict=True,
        stremio_addons_getter=_reconcile_stremio,
        nuvio_addons_getter=lambda: get_selected_stream_addon_records(proxy),
    )
    if reconciled is not None:
        selected = frozenset(reconciled)
    else:
        parsed = parse_source_selection(proxy.get("source_manager_selection"), strict=True)
        selected = frozenset(parsed) if parsed is not None else None

    nuvio_addons = (
        tuple(get_selected_nuvio_stream_addons_safe(proxy)[:MAX_STREMIO_ADDONS_PER_SEARCH])
        if setting("nuvio_enabled")
        else ()
    )
    snapshot = SearchSelectionSnapshot(
        selected_sources=selected,
        stremio_addons=tuple((reconciled_stremio[0] or ())[:MAX_STREMIO_ADDONS_PER_SEARCH]),
        nuvio_addons=nuvio_addons,
        stremio_aliases=stremio_aliases if isinstance(stremio_aliases, Mapping) else {},
    )
    return proxy, snapshot


# ---------------------------------------------------------------------------
# Pure title normalization & single-read TMDB identity derivation
# ---------------------------------------------------------------------------


def clean_title_candidate(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def unique_title_candidates(candidates: List[str]) -> List[str]:
    unique = []
    seen = set()
    for candidate in candidates:
        cleaned = clean_title_candidate(candidate)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    return unique


def normalize_search_variant(variant) -> str:
    allowed = {
        SearchVariant.DEFAULT,
        SearchVariant.TITLE_YEAR,
        SearchVariant.ORIGINAL_TITLE,
        SearchVariant.ORIGINAL_TITLE_YEAR,
    }
    return variant if variant in allowed else SearchVariant.DEFAULT


def normalize_title_language_mode(mode) -> str:
    allowed = {
        TITLE_LANGUAGE_LOCALIZED_FIRST,
        TITLE_LANGUAGE_ENGLISH_FIRST,
        TITLE_LANGUAGE_ENGLISH_ONLY,
    }
    return mode if mode in allowed else TITLE_LANGUAGE_LOCALIZED_FIRST


def extract_english_tmdb_title(details, mode: str) -> str:
    translations = getattr(details, "translations", None)
    if translations is None and isinstance(details, Mapping):
        translations = details.get("translations")
    entries = getattr(translations, "translations", translations)
    if isinstance(entries, Mapping):
        entries = entries.get("translations")
    if not entries:
        return ""
    title_key = "title" if mode == "movies" else "name"
    for entry in entries:
        iso = entry.get("iso_639_1", "") if isinstance(entry, Mapping) else getattr(entry, "iso_639_1", "")
        if iso != "en":
            continue
        data = entry.get("data") if isinstance(entry, Mapping) else getattr(entry, "data", None)
        if not data:
            continue
        value = data.get(title_key, "") if isinstance(data, Mapping) else getattr(data, title_key, "")
        return clean_title_candidate(value)
    return ""


def _detail_field(details, key, default=None):
    if isinstance(details, Mapping):
        return details.get(key, default)
    return getattr(details, key, default)


def infer_tmdb_year(ids: dict, mode: str, details=None) -> Optional[int]:
    if not ids or mode not in ("movies", "tv"):
        return None
    tmdb_id = ids.get("tmdb_id")
    if not tmdb_id:
        return None
    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(tmdb_id, mode)
        date_value = (
            _detail_field(details, "release_date")
            if mode == "movies"
            else _detail_field(details, "first_air_date")
        )
        return int(str(date_value)[:4]) if date_value else None
    except Exception as e:
        kodilog(f"Failed to infer TMDB year: {e}")
        return None


def build_title_fallback_queries(
    query: str,
    ids: dict,
    mode: str,
    variant: str = SearchVariant.DEFAULT,
    year: Optional[int] = None,
    title_language_mode: Optional[str] = None,
    details=None,
) -> List[str]:
    variant = normalize_search_variant(variant)
    title_language_mode = normalize_title_language_mode(
        title_language_mode
        if title_language_mode is not None
        else get_setting("search_title_language_mode", TITLE_LANGUAGE_LOCALIZED_FIRST)
    )
    candidates = []
    cleaned_query = clean_title_candidate(query)
    cleaned_year = clean_title_candidate(year)

    localized_candidate = ""
    if cleaned_query and variant == SearchVariant.DEFAULT:
        localized_candidate = cleaned_query
    elif cleaned_query and cleaned_year and variant == SearchVariant.TITLE_YEAR:
        localized_candidate = f"{cleaned_query} {cleaned_year}"

    if localized_candidate:
        candidates.append(localized_candidate)

    if not ids:
        return unique_title_candidates(candidates)

    tmdb_id = ids.get("tmdb_id")
    if not tmdb_id or mode not in ("movies", "tv"):
        return unique_title_candidates(candidates)

    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(tmdb_id, mode)
    except Exception as e:
        kodilog(f"Failed to load TMDB titles for fallback: {e}")
        details = None

    if not details:
        return unique_title_candidates(candidates)

    english_title = extract_english_tmdb_title(details, mode)
    original_title = _detail_field(details, "original_title", "") or _detail_field(details, "original_name", "")

    english_candidate = ""
    original_candidate = ""
    if variant == SearchVariant.DEFAULT:
        english_candidate = english_title
        original_candidate = original_title
    elif variant == SearchVariant.TITLE_YEAR and cleaned_year:
        if english_title:
            english_candidate = f"{english_title} {cleaned_year}"
        if original_title:
            original_candidate = f"{original_title} {cleaned_year}"

    if variant == SearchVariant.DEFAULT or variant == SearchVariant.TITLE_YEAR:
        if title_language_mode == TITLE_LANGUAGE_ENGLISH_ONLY:
            candidates = [english_candidate, original_candidate]
            if not any(candidates) and localized_candidate:
                candidates.append(localized_candidate)
        elif title_language_mode == TITLE_LANGUAGE_ENGLISH_FIRST:
            candidates = [english_candidate, original_candidate, localized_candidate]
        else:
            candidates = [localized_candidate, english_candidate, original_candidate]
    elif variant == SearchVariant.ORIGINAL_TITLE:
        if original_title:
            candidates.append(original_title)
        elif cleaned_query:
            candidates.append(cleaned_query)
    elif variant == SearchVariant.ORIGINAL_TITLE_YEAR:
        if original_title and cleaned_year:
            candidates.append(f"{original_title} {cleaned_year}")
        elif original_title:
            candidates.append(original_title)
        elif cleaned_query and cleaned_year:
            candidates.append(f"{cleaned_query} {cleaned_year}")
        elif cleaned_query:
            candidates.append(cleaned_query)

    return unique_title_candidates(candidates)


def anime_absolute_query(ids, mode, season, details=None):
    if xbmc.getSkinDir() != "skin.bobbi.cinema" or mode != "tv" or str(season) != "1" or not (ids or {}).get("tmdb_id"):
        return ""
    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(ids["tmdb_id"], mode)
        genres = [
            g.get("id") if isinstance(g, Mapping) else getattr(g, "id", None)
            for g in (_detail_field(details, "genres") or [])
        ]
        if 16 not in genres:
            return ""
        title = extract_english_tmdb_title(details, mode) or _detail_field(details, "original_name", "")
        return str(title).strip() if title else ""
    except (ValueError, TypeError, AttributeError, OSError):
        return ""


def anime_release_query(ids, mode, details=None):
    if xbmc.getSkinDir() != "skin.bobbi.cinema" or mode not in ("tv", "movies") or not (ids or {}).get("tmdb_id"):
        return ""
    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(ids["tmdb_id"], mode)
        genres = [
            g.get("id") if isinstance(g, Mapping) else getattr(g, "id", None)
            for g in (_detail_field(details, "genres") or [])
        ]
        if 16 not in genres:
            return ""
        language = _detail_field(details, "original_language", "")
        if isinstance(language, str) and language and language != "ja":
            return ""
        original = _detail_field(details, "original_name" if mode == "tv" else "original_title", "")
        return str(original or extract_english_tmdb_title(details, mode) or "").strip()
    except (ValueError, TypeError, AttributeError, OSError):
        return ""


def _to_detail_dict(details):
    from lib.api.tmdbv3api.as_obj import AsObj

    if isinstance(details, AsObj):
        return details.to_dict()
    return details


def cinema_catalog_aliases(ids, mode, details=None):
    if mode not in ("tv", "movies") or not (ids or {}).get("tmdb_id"):
        return []
    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(ids["tmdb_id"], mode)
        details = _to_detail_dict(details)
        if not isinstance(details, dict) or str(details.get("id")) != str(ids["tmdb_id"]):
            return []
        keys = ("name", "original_name") if mode == "tv" else ("title", "original_title")
        aliases = [details.get(key) for key in keys]
        for item in details.get("translations", {}).get("translations", [])[:128]:
            if isinstance(item, dict) and isinstance(item.get("data"), dict):
                aliases.append(item["data"].get(keys[0]))
        alternate = details.get("alternative_titles") or {}
        for item in alternate.get("results", alternate.get("titles", []))[:128]:
            if isinstance(item, dict):
                aliases.append(item.get("title"))
        return list(dict.fromkeys(a.strip() for a in aliases if isinstance(a, str) and 2 <= len(a.strip()) <= 512))
    except (ValueError, TypeError, AttributeError, OSError):
        return []


def cinema_anime_queries(ids, mode, details=None):
    if mode != "tv" or not (ids or {}).get("tmdb_id"):
        return []
    from lib.utils.general.anime_identity import catalog_anime_queries

    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(ids["tmdb_id"], mode)
        details = _to_detail_dict(details)
        return catalog_anime_queries(details, ids["tmdb_id"])
    except (ValueError, TypeError, AttributeError, OSError):
        return []


def cinema_anime_range_context(ids, mode, catalog_season, release_season, episode, details=None):
    if mode != "tv" or not (ids or {}).get("tmdb_id"):
        return None
    from bobbi_core.anime_range_candidates import context

    try:
        if details is None:
            from lib.clients.tmdb.utils.utils import get_tmdb_media_details

            details = get_tmdb_media_details(ids["tmdb_id"], mode)
        details = _to_detail_dict(details)
        return context(details, ids["tmdb_id"], catalog_season, release_season, episode)
    except (ValueError, TypeError, AttributeError, OSError):
        return None


def cinema_release_season(value):
    if type(value) is not int and not isinstance(value, str):
        raise ValueError("Invalid release season")
    number = int(value)
    if not 0 <= number <= 99 or (number == 0 and value not in (0, "0")):
        raise ValueError("Invalid release season")
    return number


def movie_identity_from_details(details, tmdb_id):
    """Derive canonical movie aliases/years from already-loaded TMDB details (0 cache reads)."""
    if isinstance(tmdb_id, bool) or not str(tmdb_id).isdigit() or int(tmdb_id) <= 0:
        return None
    try:
        from bobbi_core.movie_years import from_details

        detail = _to_detail_dict(details)
        evidence = from_details(detail, int(tmdb_id))
        if evidence is None:
            return None
        aliases = [detail.get("title"), detail.get("original_title")]
        translations = detail.get("translations")
        translations = translations.get("translations") if isinstance(translations, dict) else []
        for item in translations[:128] if isinstance(translations, list) else []:
            if isinstance(item, dict) and isinstance(item.get("data"), dict):
                aliases.append(item["data"].get("title"))
        alternate = detail.get("alternative_titles")
        alternate = alternate.get("titles", alternate.get("results")) if isinstance(alternate, dict) else []
        for item in alternate[:128] if isinstance(alternate, list) else []:
            if isinstance(item, dict):
                aliases.append(item.get("title"))
        aliases = list(dict.fromkeys(
            value.strip()
            for value in aliases
            if isinstance(value, str) and 1 <= len(value.strip()) <= 512
        ))
        imdb_id = detail.get("imdb_id")
        if not isinstance(imdb_id, str) or not re.fullmatch(r"tt[0-9]{7,12}", imdb_id):
            imdb_id = None
        return dict(tmdb_id=int(tmdb_id), evidence=evidence, aliases=aliases, imdb_id=imdb_id)
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return None


def tv_completed_from_details(details, ids, tv_data, release_order=None):
    """Derive TV ended-window evidence from already-loaded TMDB details (0 detail unpickles)."""
    if not isinstance(ids, dict) or not isinstance(tv_data, dict):
        return None
    try:
        identifier = ids.get("tmdb_id")
        if type(identifier) not in (int, str) or int(identifier) <= 0:
            return None
        identifier = int(identifier)
        from bobbi_core.tv_ended_window import from_details
        from lib.api.tmdbv3api.as_obj import AsObj

        if not isinstance(details, (dict, AsObj)):
            return None
        projected = {key: details.get(key) for key in _TV_WINDOW_FIELDS if key in details.keys()}
        for key, value in tuple(projected.items()):
            if isinstance(value, AsObj):
                projected[key] = value.to_dict()
        saved_order = cache.get("bobbi_episode_order_v1:" + str(identifier))
        if saved_order is not None and type(saved_order) is not dict:
            return None
        order = saved_order.get("order") if isinstance(saved_order, dict) else None
        return from_details(
            projected,
            identifier,
            tv_data.get("season", 1),
            tv_data.get("episode", 1),
            order=order,
            release_order=release_order,
        )
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        return None


def read_cached_tmdb_details(ids, mode):
    """Cache-only single unpickle for hot movie/TV details (zero network calls)."""
    tmdb_id = (ids or {}).get("tmdb_id")
    if not tmdb_id or mode not in ("movie", "movies", "tv"):
        return None, False
    try:
        from lib.api.tmdbv3api.tmdb import TMDb

        lang = TMDb().language
        if mode in ("movie", "movies"):
            if isinstance(tmdb_id, bool) or not str(tmdb_id).isdigit() or int(tmdb_id) <= 0:
                return None, False
            legacy = "movie_details|{}|{}".format(tmdb_id, lang)
            detail = cache.get(key="movie-years303|" + legacy)
            if detail is not None:
                detail_dict = _to_detail_dict(detail)
                complete = isinstance(detail_dict, dict) and "alternative_titles" in detail_dict
                return detail, complete
            legacy_detail = cache.get(key=legacy)
            return legacy_detail, False
        if type(tmdb_id) not in (int, str) or int(tmdb_id) <= 0:
            return None, False
        identifier = int(tmdb_id)
        records = []
        now = time()
        for key_id in (identifier, str(identifier)):
            key = "am6b_details283|" + json.dumps(["tv_details", {"id": key_id}, lang], sort_keys=True)
            record = cache.get(key)
            if (
                type(record) is dict
                and type(record.get("fetched")) in (int, float)
                and 0 <= now - record["fetched"] < 24 * 3600
            ):
                records.append(record)
        if not records:
            return None, False
        records.sort(key=lambda row: row["fetched"], reverse=True)
        return records[0].get("data"), True
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return None, False


def movie_catalog_context(ids, mode, details=None):
    if mode not in ("movie", "movies"):
        return None
    if details is not None:
        return movie_identity_from_details(details, (ids or {}).get("tmdb_id"))
    from lib.clients.tmdb.movie_years import cached_movie_identity

    return cached_movie_identity((ids or {}).get("tmdb_id"))


def tv_completed_context(ids, mode, tv_data, release_order=None, details=None):
    if mode != "tv":
        return None
    if details is not None:
        return tv_completed_from_details(details, ids, tv_data, release_order)
    from lib.clients.tmdb.tv_ended_window import cached_window

    return cached_window(ids, tv_data, release_order)


def filter_tv_completed_candidates(results, evidence, ids, tv_data):
    if evidence is None:
        return results
    try:
        identifier = int(ids.get("tmdb_id"))
    except (AttributeError, TypeError, ValueError):
        return results
    from bobbi_core.tv_ended_window import status

    return [
        row
        for row in results
        if (
            str(getattr(row, "type", "")).casefold() != "torrent"
            or bool(getattr(row, "preparedResourceId", ""))
            or status(
                getattr(row, "title", ""),
                evidence,
                identifier,
                tv_data.get("season", 1),
                tv_data.get("episode", 1),
            )["status"]
            != "conflict"
        )
    ]


def filter_movie_year_candidates(results, catalog):
    """Reject explicit BT movie-year contradictions; unknown is not proof."""
    if not catalog or not catalog["aliases"]:
        return results
    from bobbi_core.movie_identity import evidence_status

    kept = []
    for source in results or []:
        torrent = (
            str(getattr(source, "type", "")) == str(IndexerType.TORRENT)
            or bool(getattr(source, "infoHash", ""))
        )
        if (
            torrent
            and not getattr(source, "preparedResourceId", "")
            and str(getattr(source, "type", ""))
            not in (
                str(IndexerType.DIRECT),
                str(IndexerType.DEBRID),
                str(IndexerType.STREMIO_DEBRID),
            )
            and evidence_status(
                [getattr(source, "title", "")],
                catalog["aliases"],
                catalog["evidence"],
                catalog["tmdb_id"],
            )["status"]
            == "conflict"
        ):
            continue
        kept.append(source)
    return kept


# ---------------------------------------------------------------------------
# Pure Stremio result classification & resolution
# ---------------------------------------------------------------------------


def source_values(source: Any) -> Mapping[str, Any]:
    if isinstance(source, Mapping):
        return source
    try:
        return vars(source)
    except TypeError:
        return {}


def is_stremio_source(source: Any) -> bool:
    values = source_values(source)
    return bool(
        values.get("stremioMetadata")
        or values.get("stremio_metadata")
        or values.get("addonKey")
        or values.get("addon_key")
    )


def preferred_stremio_results(raw_streams: Any) -> List[TorrentStream]:
    if not isinstance(raw_streams, (list, tuple)):
        return []
    results = []
    for stream in raw_streams:
        try:
            candidate = normalize_stream(stream, origin="video")
            decision = classify(candidate, current_stremio_playback_capabilities())
            if not decision.supported:
                continue
        except (TypeError, ValueError):
            continue
        is_torrent = decision.source_class == "torrent_hash"
        results.append(
            TorrentStream(
                title=candidate.title or candidate.name or candidate.filename or "",
                type=IndexerType.TORRENT if is_torrent else "direct",
                addonKey="stremio_video",
                indexer=Indexer.STREMIO,
                url=info_hash_to_magnet(candidate.infoHash) if is_torrent else candidate.url or "",
                infoHash=candidate.infoHash or "",
                size=candidate.size or 0,
                streamSubtitles=list(candidate.subtitles),
                stremioMetadata=dict(stream) if isinstance(stream, Mapping) else {},
            )
        )
    return results


def stremio_metadata_diagnostics(candidate: Any) -> str:
    fields = []
    for field in ("title", "name", "filename"):
        value = getattr(candidate, field, None)
        if not isinstance(value, str):
            continue
        code_points = sorted(
            {
                f"U+{ord(character):04X}"
                for character in value
                if (ord(character) < 0x20 and ord(character) not in {0x09, 0x0A, 0x0D})
                or ord(character) == 0x7F
            }
        )
        if code_points:
            fields.append(f"{field}={','.join(code_points)}")
    return " ".join(fields)


def prepare_stremio_results(
    results: List[TorrentStream],
    notify_rejections: bool = True,
    rejection_reasons: Optional[List[str]] = None,
) -> List[TorrentStream]:
    prepared = []
    for source_index, result in enumerate(results):
        if not is_stremio_source(result):
            prepared.append(result)
            continue
        payload = payload_from_torrent(result)
        candidate = candidate_from_payload(payload)
        decision = classify(candidate, current_stremio_playback_capabilities())
        if decision.supported:
            prepared.append(result)
        else:
            diagnostics = f"stremio_result index={source_index} decision={decision.code}"
            if decision.code == "unsafe_metadata":
                metadata_diagnostics = stremio_metadata_diagnostics(candidate)
                if metadata_diagnostics:
                    diagnostics += f" {metadata_diagnostics}"
            kodilog(diagnostics, xbmc.LOGWARNING)
            if rejection_reasons is not None:
                rejection_reasons.append(decision.reason)
            if notify_rejections:
                notification(decision.reason)
    return prepared


def resolve_stremio_source(source: Any, context: Optional[Mapping[str, Any]] = None, *, playback_client=None):
    payload = payload_from_torrent(source)
    candidate = candidate_from_payload(payload)
    playback_context = dict(context or {})
    playback_context.update(current_stremio_playback_capabilities())
    decision = classify(candidate, playback_context)
    playback_context["is_torrent"] = decision.source_class == "torrent_hash"

    def legacy_resolver(resolved_payload, _context=None):
        resolved_payload.update(dict(context or {}))
        resolved_payload["is_torrent"] = playback_context["is_torrent"]
        for key in ("type", "debrid_type", "indexer", "is_pack"):
            if key in payload:
                resolved_payload.setdefault(key, payload[key])
        return resolve_playback_url(resolved_payload, playback_client=playback_client)

    resolved = resolve(candidate, playback_context, legacy_resolver=legacy_resolver)
    resolved.update(dict(context or {}))
    for key in ("type", "debrid_type", "indexer", "is_pack"):
        if key in payload:
            resolved.setdefault(key, payload[key])
    return resolved


def resolve_cached_source(source: Any, params: Mapping[str, Any], *, playback_client=None):
    if is_stremio_source(source):
        return resolve_stremio_source(
            source,
            {
                "mode": params.get("mode", ""),
                "ids": safe_json_loads(params.get("ids")),
                "tv_data": safe_json_loads(params.get("tv_data") or "{}"),
                "is_torrent": False,
            },
            playback_client=playback_client,
        )
    legacy_source = source if isinstance(source, Mapping) else payload_from_torrent(source)
    resolved = resolve_playback_url(legacy_source, playback_client=playback_client)
    if resolved is None:
        from lib.utils.player.utils import resolve_failure_reason

        kodilog(f"resolve_cached_source_failed reason={resolve_failure_reason(legacy_source)}")
    return resolved


# ---------------------------------------------------------------------------
# Managed search task submission & session result projection
# ---------------------------------------------------------------------------


def submit_managed_tasks(
    manager,
    dialog,
    query,
    mode,
    media_type,
    season,
    episode,
    ids,
    scoped_addon_url,
    tmdb_id,
    imdb_id,
    variant: str = SearchVariant.DEFAULT,
    title_language_mode: str = TITLE_LANGUAGE_LOCALIZED_FIRST,
    year: Optional[int] = None,
    title_aliases: Optional[List[str]] = None,
    jackgram_only: bool = False,
    slot_factory=None,
    cache_backend=...,
    settings_getter=None,
    *,
    selection_snapshot: Optional[SearchSelectionSnapshot] = None,
    enabled_fn=None,
    perform_search,
    perform_search_with_fallback,
    add_managed_fn,
    details=None,
    movie_identity=None,
    stremio_addons_getter=None,
    nuvio_addons_getter=None,
    default_setting=None,
):
    setting = settings_getter or default_setting or get_setting

    if selection_snapshot is not None and enabled_fn is None:
        def enabled(indexer_key, stremio_addon_key=None, addon_origin="Stremio"):
            return selection_snapshot.is_enabled(
                indexer_key,
                stremio_addon_key=stremio_addon_key,
                addon_origin=addon_origin,
                settings_getter=setting,
            )
    else:
        checker = enabled_fn or is_source_enabled
        # When called directly without a SearchSelectionSnapshot, parse
        # source_manager_selection ONCE for this submission pass.
        if checker is is_source_enabled:
            parsed_selection = (
                get_source_manager_selection()
                if cache_backend is ...
                else get_source_manager_selection(cache_backend)
            )

            def enabled(indexer_key, stremio_addon_key=None, addon_origin="Stremio"):
                return is_source_enabled_for_selection(
                    parsed_selection,
                    indexer_key,
                    stremio_addon_key=stremio_addon_key,
                    addon_origin=addon_origin,
                    settings_getter=setting,
                )
        else:
            def enabled(*args, **kwargs):
                if cache_backend is not ...:
                    kwargs["cache_backend"] = cache_backend
                if settings_getter is not None:
                    kwargs["settings_getter"] = settings_getter
                return checker(*args, **kwargs)

    def submit_task(*args, **kwargs):
        if settings_getter is not None:
            kwargs["settings_getter"] = settings_getter
        if cache_backend is not ...:
            kwargs["cache_backend"] = cache_backend
        return manager.submit_task(*args, **kwargs)

    def add_managed(*args, **kwargs):
        if settings_getter is not None:
            kwargs["settings_getter"] = settings_getter
        if cache_backend is not ...:
            kwargs["cache_backend"] = cache_backend
        return add_managed_fn(*args, **kwargs)

    def submit_performer_managed(name, indexer_key, *args, **kwargs):
        if indexer_key == Indexer.STREMIO and hasattr(manager, 'scope_cancelled'):
            kwargs.update(deadline=manager.deadline, cancelled=manager.scope_cancelled)
        kwargs["show_dialog"] = False
        if "scoped_addon_url" not in kwargs:
            kwargs["scoped_addon_url"] = scoped_addon_url
        if "variant" not in kwargs:
            kwargs["variant"] = variant
        if "title_language_mode" not in kwargs:
            kwargs["title_language_mode"] = title_language_mode
        if "year" not in kwargs:
            kwargs["year"] = year
        return submit_task(
            name,
            indexer_key,
            perform_search,
            indexer_key,
            *args,
            **kwargs,
        )

    fallback_extras = {}
    if details is not None:
        fallback_extras["_details"] = details
    if movie_identity is not None:
        fallback_extras["_movie_identity"] = movie_identity

    if jackgram_only:
        if enabled(Indexer.JACKGRAM):
            add_managed(
                manager,
                "jackgram_enabled",
                Indexer.JACKGRAM,
                perform_search,
                dialog,
                tmdb_id,
                query,
                mode,
                media_type,
                season,
                episode,
                show_dialog=False,
                scoped_addon_url=scoped_addon_url,
            )
        return

    if scoped_addon_url:
        addon = (
            get_addon_by_base_url(scoped_addon_url)
            if cache_backend is ...
            else get_addon_by_base_url(scoped_addon_url, cache_backend)
        )
        if (
            addon
            and (ids.get("imdb_id") or ids.get("original_id") or ids.get("tmdb_id"))
            and enabled(Indexer.STREMIO, addon.key())
        ):
            display_name = (
                selection_snapshot.addon_display_name(addon, cache_backend)
                if selection_snapshot is not None
                else (
                    get_addon_display_name(addon)
                    if cache_backend is ...
                    else get_addon_display_name(addon, cache_backend)
                )
            )
            submit_performer_managed(
                display_name,
                Indexer.STREMIO,
                dialog,
                ids,
                mode,
                media_type,
                season,
                episode,
                scoped_addon_url=scoped_addon_url,
                addon_override=addon,
            )
        return

    if enabled(Indexer.EASYNEWS):
        add_managed(
            manager,
            "easynews_enabled",
            Indexer.EASYNEWS,
            perform_search_with_fallback,
            dialog,
            query,
            ids,
            mode,
            media_type,
            season,
            episode,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
            variant=variant,
            title_language_mode=title_language_mode,
            year=year,
            **fallback_extras,
        )
    if enabled(Indexer.BURST):
        add_managed(
            manager,
            "jacktookburst_enabled",
            Indexer.BURST,
            perform_search,
            dialog,
            imdb_id or "",
            query,
            mode,
            media_type,
            season,
            episode,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
        )
    if setting("prowlarr_enabled") and enabled(Indexer.PROWLARR):
        indexers_ids = setting("prowlarr_indexer_ids")
        submit_task(
            "Prowlarr",
            Indexer.PROWLARR,
            perform_search_with_fallback,
            Indexer.PROWLARR,
            dialog,
            query,
            ids,
            mode,
            season,
            episode,
            indexers_ids,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
            variant=variant,
            title_language_mode=title_language_mode,
            year=year,
            cancelled=getattr(
                manager,
                "scope_cancelled",
                getattr(getattr(manager, "cancelled", None), "is_set", None),
            ),
            deadline=getattr(manager, "deadline", None),
            **fallback_extras,
        )
    if enabled(Indexer.JACKETT):
        add_managed(
            manager,
            "jackett_enabled",
            Indexer.JACKETT,
            perform_search_with_fallback,
            dialog,
            query,
            ids,
            mode,
            season,
            episode,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
            variant=variant,
            title_language_mode=title_language_mode,
            year=year,
            cancelled=getattr(
                manager,
                "scope_cancelled",
                getattr(getattr(manager, "cancelled", None), "is_set", None),
            ),
            deadline=getattr(manager, "deadline", None),
            query_cache=getattr(manager, "query_result_cache", None),
            **({"slot_factory": slot_factory} if slot_factory is not None else {}),
            **({"_progressive": True, "_cache_seed_only": True} if hasattr(manager, "session") else {}),
            **fallback_extras,
        )
    if enabled(Indexer.JACKGRAM):
        add_managed(
            manager,
            "jackgram_enabled",
            Indexer.JACKGRAM,
            perform_search,
            dialog,
            tmdb_id,
            query,
            mode,
            media_type,
            season,
            episode,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
        )
    if setting("external_scraper_enabled") and enabled(Indexer.EXTERNAL_SCRAPER):
        module_display_name = setting("external_scraper_module_name") or "External Scraper"
        submit_task(
            module_display_name,
            Indexer.EXTERNAL_SCRAPER,
            perform_search,
            Indexer.EXTERNAL_SCRAPER,
            dialog,
            tmdb_id,
            query,
            mode,
            media_type,
            season,
            episode,
            show_dialog=False,
            scoped_addon_url=scoped_addon_url,
            imdb_id=imdb_id or "",
            tvdb_id=(ids or {}).get("tvdb_id", ""),
            year=str(year) if year else "",
            aliases=title_aliases,
        )
    if setting("stremio_enabled") and (
        ids.get("imdb_id") or ids.get("original_id") or ids.get("tmdb_id")
    ):
        if selection_snapshot is not None and selection_snapshot.stremio_addons is not None:
            stremio_addons = selection_snapshot.stremio_addons
        else:
            getter = stremio_addons_getter or get_selected_stream_addons
            stremio_addons = (
                getter()
                if cache_backend is ...
                else getter(cache_backend)
            )[:MAX_STREMIO_ADDONS_PER_SEARCH]
        for addon in stremio_addons:
            if enabled(Indexer.STREMIO, addon.key()):
                display_name = (
                    selection_snapshot.addon_display_name(addon, cache_backend)
                    if selection_snapshot is not None
                    else (
                        get_addon_display_name(addon)
                        if cache_backend is ...
                        else get_addon_display_name(addon, cache_backend)
                    )
                )
                submit_performer_managed(
                    display_name,
                    Indexer.STREMIO,
                    dialog,
                    ids,
                    mode,
                    media_type,
                    season,
                    episode,
                    scoped_addon_url=addon.url(),
                    addon_override=addon,
                )
    if setting("nuvio_enabled") and (
        ids.get("imdb_id") or ids.get("original_id") or ids.get("tmdb_id")
    ):
        if selection_snapshot is not None and selection_snapshot.nuvio_addons is not None:
            nuvio_addons = selection_snapshot.nuvio_addons
        else:
            nuvio_getter = nuvio_addons_getter or get_selected_nuvio_stream_addons_safe
            nuvio_addons = nuvio_getter(cache_backend)[:MAX_STREMIO_ADDONS_PER_SEARCH]
        for addon in nuvio_addons:
            if enabled(Indexer.STREMIO, addon.key(), addon_origin="Nuvio"):
                submit_performer_managed(
                    f"Nuvio: {addon.manifest.name or addon.manifest.id}",
                    Indexer.STREMIO,
                    dialog,
                    ids,
                    mode,
                    media_type,
                    season,
                    episode,
                    scoped_addon_url=addon.url(),
                    addon_override=addon,
                )


class SearchProgress:
    """Presentation adapter; the same coordinator owns all query state."""

    def __init__(self, session, pump):
        self.session, self.pump = session, pump

    @property
    def is_cancelled(self):
        return self.session.cancelled

    @property
    def is_complete(self):
        return not self.pump.thread.is_alive()

    def cancel_pending(self):
        self.session.cancel()
        self.pump.cancel()

    def snapshot_tasks(self):
        from lib.gui.search_status_window import SearchTask

        states = {
            "PENDING": "Pending",
            "RUNNING": "In Progress",
            "COMPLETE": "Completed",
            "PARTIAL": "Completed",
            "FAILED": "Failed",
            "TIMEOUT": "Failed",
            "CANCELLED": "Cancelled",
        }
        return [
            SearchTask(
                name=key.split(":")[0],
                indexer_key=key,
                status=states[row["state"]],
                result_count=row["count"],
            )
            for key, row in self.session.status()["providers"].items()
        ]


def session_results(session):
    from bobbi_core.search_completion import SearchCompletion, SearchResults

    snapshot = session.snapshot(full=True)
    completion = SearchCompletion()
    for key, record in snapshot["providers"].items():
        receipt = record.get("completion")
        if receipt is not None:
            part = SearchCompletion(**receipt)
        elif record["state"] == "COMPLETE":
            part = SearchCompletion() if key == "setup" else SearchCompletion(1, succeeded=1)
        else:
            outcome = (
                "timed_out"
                if record["state"] == "TIMEOUT"
                else "skipped"
                if record["state"] in ("CANCELLED", "PENDING", "RUNNING")
                else "failed"
            )
            part = SearchCompletion(1, **{outcome: 1})
        if record["state"] in ("TIMEOUT", "FAILED", "CANCELLED") and part.complete:
            outcome = {"TIMEOUT": "timed_out", "FAILED": "failed", "CANCELLED": "skipped"}[record["state"]]
            part = part.combine(SearchCompletion(1, **{outcome: 1}))
        completion = completion.combine(part)
    return SearchResults([row for _, row in snapshot["entries"]], completion)
