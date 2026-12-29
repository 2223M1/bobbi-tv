"""Pure-Python source card formatting, quality/tag badges, filtering, and ordering.

Strictly free of Kodi GUI (`xbmc`/`xbmcgui`), database, and runtime service
imports so every card projection, filter rule, and ordering edge case is
independently unit-testable in an isolated Python interpreter.
"""
from __future__ import annotations
from collections import Counter
import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from bobbi_core.library_labels import release_note, visible_name
from bobbi_core.subtitle_projection import source_card_label
from lib.cinema import source_facets, source_filters
from lib.cinema.source_facets import (
    addon_key as source_addon_key,
    filter_label as source_filter_label,
    has_chinese_candidate,
    plain_label as plain_source_label,
    quality_key,
    show_release_group,
    source_quality,
)
from lib.cinema.source_presentation import source_site_label, source_status
from lib.domain.source_types import IndexerType
from lib.domain.torrent import OwnedFile, TorrentStream, catalog_identity_matches
from lib.utils.general.cinema_source_rank import (
    automatic_filename_matches,
    chinese_subtitle_preference,
    source_preference,
)
from lib.utils.general.release_quality import release_filename, release_quality
from lib.utils.general.source_platform import (
    DELIVERY,
    delivery_key,
    source_libraries,
    source_platform_label,
)
from lib.utils.general.source_resolution import source_resolution, source_resolution_label
from lib.utils.parsers.title_parser import (
    clean_display_title,
    detect_chinese_subtitle_kind,
    extract_release_group,
    parse_release_badges,
)


THEMES = {
    "0": {"card_bg": "FF362e33", "card_focus": "992A3E5C", "card_accent": "FF00559D"},
    "1": {"card_bg": "FF000000", "card_focus": "FF1A1A1A", "card_accent": "FF333333"},
    "2": {"card_bg": "FF1A0B2E", "card_focus": "994D004D", "card_accent": "FF00F3FF"},
    "3": {"card_bg": "FF1B261B", "card_focus": "992D402D", "card_accent": "FF7CFC00"},
    "4": {"card_bg": "FF141414", "card_focus": "992B2510", "card_accent": "FFD4AF37"},
}

CINEMA_THEME = {
    "card_bg": "FF18181C",
    "card_focus": "FF34343C",
    "card_accent": "FFF4F4F5",
}

CINEMA_CARD_FIELDS = frozenset((
    "type_plain", "title", "chinese_subtitles", "badges_plain",
    "release_group", "size", "seeders", "languages_plain", "source_site",
    "recommendation_status", "quality_plain", "source_key", "peers",
    "status_plain", "recommendation_reason", "version_hint",
))


def _default_tr(_string_id: int, fallback: str) -> str:
    return fallback


def resolve_theme(theme_index, skin_dir: str) -> Dict[str, str]:
    if skin_dir == "skin.bobbi.cinema":
        return dict(CINEMA_THEME)
    return dict(THEMES.get(str(theme_index), THEMES["0"]))


def source_card_fields(template: str, skin: str):
    if skin == "skin.bobbi.cinema" and template in ("source_select.xml", "source_select_direct.xml"):
        # Bundled XML, its quality variable, selection identity and diagnostics.
        # Other skins/templates retain the complete legacy property contract.
        return CINEMA_CARD_FIELDS
    return None


def quality_labels(translate: Callable[[int, str], str] = _default_tr) -> Dict[str, str]:
    # The persisted keys name a resolution family, not a verified scan mode.
    return {"4k": "4K", "1080p": "1080", "720p": "720", "n/a": translate(91990, "其他")}


def quality_tabs(
    sources: Sequence[TorrentStream],
    active: Optional[str] = None,
    context: Optional[Dict] = None,
    *,
    translate: Callable[[int, str], str] = _default_tr,
    cache=None,
) -> List[Tuple[str, str, int]]:
    def classify(source):
        # A prepared measurement is bound to the exact file, including its
        # locator, size and identity. Always revalidate it on that row.
        if cache is None or getattr(source, "preparedMediaProfile", None) is not None:
            return quality_key(source_quality(source, context))
        fields = (source.title, str(getattr(source, "quality", "") or ""))
        if fields not in cache:
            cache[fields] = quality_key(source_quality(source, context))
        return cache[fields]

    counts = Counter(map(classify, sources))
    return [(translate(91989, "全部"), "__all__", len(sources))] + [
        (label, key, counts[key])
        for key, label in quality_labels(translate).items()
        if counts[key] or key == active
    ]


def plain_source_badges(value: str) -> str:
    text = plain_source_label(value)
    text = re.sub(
        r"(?i)(?:\b(?:VIDEO|AUDIO|FORMAT|SOURCE|HDR|LANG|NOTE|EDITION)|视频|音频|封装|版本)\s*[:：]\s*",
        "",
        text,
    )
    text = re.sub(r"\b(?:DV|DOLBY VISION)\b", "杜比视界", text, flags=re.I)
    text = re.sub(r"\bATMOS\b", "Atmos", text, flags=re.I)
    return " · ".join(dict.fromkeys(part.strip() for part in re.split(r"[·•|]+", text) if part.strip()))


def manual_source_limit(sources: Sequence[TorrentStream], limit: int) -> List[TorrentStream]:
    """Apply one display budget after the complete, provider-neutral ranking."""
    return list(sources[:limit])


def alternate_share(revoked, rows, context, scope):
    """Suggest another link only for the same catalogue work, episode, filename and byte count."""
    from bobbi_catalog.identity import media_key
    from bobbi_core.share_failure import matches_card
    if not isinstance(scope, dict) or not catalog_identity_matches(revoked, context):
        return None
    tv = context.get('tv_data') or {}
    try:
        media = media_key(context['ids']['tmdb_id'], context.get('mode'), tv.get('season'), tv.get('episode'))
    except (KeyError, TypeError, ValueError):
        return None

    def eligible(row, code):
        return (row.type == 'Direct' and not row.isPack and isinstance(row.guid, str) and isinstance(row.url, str)
                and type(row.size) is int and row.size > 0 and row.title
                and ((row.guid.startswith('sharelib:') and row.url.startswith('am6bsharelib://'))
                     or (row.guid.startswith('qqdocs:') and row.url.startswith('am6bqqdocs://')))
                and catalog_identity_matches(row, context) and matches_card(row, media, scope, code))

    if not eligible(revoked, 'share_revoked'):
        return None
    fallback = None
    for row in rows:
        if (row.guid == revoked.guid or row.url == revoked.url or row.title != revoked.title
                or row.size != revoked.size or not eligible(row, '')):
            continue
        if getattr(row, 'verifiedShareFile', False) is True:
            return row
        if fallback is None:
            fallback = row
    return fallback


def apply_display_budget(
    candidates: Sequence[TorrentStream],
    limit: int,
    *,
    selected_key: Optional[str] = None,
    key_for: Optional[Callable[[TorrentStream], str]] = None,
    preserve_selected: bool = False,
) -> List[TorrentStream]:
    """Limit visible rows while reserving the last row for a focused survivor."""
    limited = manual_source_limit(candidates, limit)
    if (
        preserve_selected
        and selected_key
        and key_for is not None
        and limited
        and len(candidates) > len(limited)
        and not any(key_for(row) == selected_key for row in limited)
    ):
        keep = next((row for row in candidates[len(limited):] if key_for(row) == selected_key), None)
        if keep is not None:
            limited[-1] = keep
    return limited


def provider_display_name(value: str) -> str:
    """Translate presentation only, never rewrite the provider or resolver type."""
    plain = plain_source_label(value)
    translated = {"Torrent": "BT种子", "Direct": "直连资源", "Debrid": "离线服务"}.get(plain, plain)
    return source_site_label(translated, "Direct")


def get_source_indexer_label(source: TorrentStream, aliases: Optional[Dict], *, hide_unnamed: bool = False) -> str:
    platform = source_platform_label(source)
    if platform != source.indexer:
        return platform
    current_alias = aliases.get(source.addonKey) if isinstance(aliases, dict) else ""
    if current_alias:
        if source.addonInstanceLabel and source.addonName:
            return source.addonInstanceLabel.replace(source.addonName, current_alias, 1)
        return current_alias
    if source.addonInstanceLabel:
        return source.addonInstanceLabel
    if source.indexer in ("", IndexerType.STREMIO_DEBRID):
        # Legacy or partial rows can carry a manifest name without an instance label.
        return visible_name(source.addonName) or ("" if hide_unnamed else source.indexer)
    return source.indexer


def plain_addon_card(source: TorrentStream, *, unchanged_torrent=False) -> bool:
    # An HTTP stream from an add-on is tagged "Stremio"; its indexer is the
    # manifest's short name. Never infer that type from a particular site name.
    if (
        source.debridType
        or source.addedToDebrid
        or source.sourceLibraries
        or source.shareState
        or source.shareFailure
        or source.preparedResourceId
    ):
        return False
    if source.type == IndexerType.TORRENT and source.indexer == 'Jackett':
        return (unchanged_torrent and type(source) is TorrentStream and not source.isCached
                and source.preparedMediaProfile is None and not source.catalogIdentity
                and not source.stremioMetadata)
    if source.infoHash:
        return False
    if source.type == IndexerType.STREMIO_DEBRID:
        return bool(source.addonKey and source.url and source.isCached)
    return (
        source.type == IndexerType.DIRECT
        and source.indexer == "Stremio"
        and not str(source.guid or "").startswith(("sharelib:", "qqdocs:"))
    )


def addon_filter_options(
    sources: Sequence[TorrentStream],
    aliases: Optional[Dict] = None,
    *,
    default_name: str = "来源插件",
) -> List[Tuple[str, str, str]]:
    """Keep a configured plugin instance separate from its abbreviated indexer."""
    names: Dict[str, str] = {}
    for source in sources:
        key = source_addon_key(source)
        if key:
            names[key] = (
                visible_name(get_source_indexer_label(source, aliases))
                or visible_name(getattr(source, "addonName", ""))
                or default_name
            )
    counts = Counter(name.casefold() for name in names.values())
    return [
        (
            "addon",
            key,
            name[:111].rstrip() + " · " + key[:6] if counts[name.casefold()] > 1 else name,
        )
        for key, name in sorted(names.items(), key=lambda pair: (pair[1].casefold(), pair[0]))
    ]


def format_bytes(size: int, unit: str = "B") -> str:
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    index = units.index(unit)
    value = float(size)
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    return f"{value:.3g} {units[index]}"


def extract_publish_date_text(date) -> str:
    if not date:
        return ""
    match = re.search(r"\d{4}-\d{2}-\d{2}", str(date))
    return match.group() if match else ""


def filter_sources(
    rows: Sequence[TorrentStream],
    rules: Dict,
    context: Optional[Dict] = None,
    *,
    aliases: Optional[Dict] = None,
) -> Tuple[List[TorrentStream], Optional[str]]:
    """Filter rows and refresh active library/addon display names in-place."""
    updated_summary = None
    active = rules.get("source")
    if active and active[0] in ("library", "addon"):
        name = (
            next((n for row in rows if (n := source_libraries(row).get(active[1]))), None)
            if active[0] == "library"
            else next((n for _, key, n in addon_filter_options(rows, aliases) if key == active[1]), None)
        )
        if name and name != active[2]:
            rules["source"] = (active[0], active[1], name)
            updated_summary = source_filters.summary(rules)
    return source_facets.filtered(rows, rules, context or {}), updated_summary


def mutate_filter_rules(
    current_rules: Dict,
    kind: str,
    value=None,
    label: Optional[str] = None,
    *,
    translate: Callable[[int, str], str] = _default_tr,
) -> Optional[Tuple[Dict, Optional[str], bool]]:
    """Return (new_rules, last_filter_menu, align_active) or None if choice invalid."""
    rules = dict(current_rules or {})
    if kind == "reset":
        rules.clear()
    elif kind == "clear_axis" and value in source_filters.AXIS.values():
        rules.pop(value, None)
    elif kind in ("clear_source", "clear_type"):
        rules.pop("source" if kind == "clear_source" else "type", None)
    elif kind == "quality_tab" and value == "__all__":
        rules.pop("quality", None)
    else:
        if kind == "quality_tab":
            label = quality_labels(translate).get(value, label)
        rule = source_filters.choice(kind, value, label)
        if not rule:
            return None
        rules[source_filters.AXIS[kind]] = rule
    last_menu = source_filters.menu_kind(kind) if kind in source_filters.AXIS else None
    align_active = kind in ("reset", "quality", "quality_tab") or (kind == "clear_axis" and value == "quality")
    return rules, last_menu, align_active


def build_library_filter_options(
    sources: Sequence[TorrentStream],
    *,
    active_source: Optional[Tuple] = None,
    known_libraries: Optional[Dict[str, str]] = None,
    aliases: Optional[Dict] = None,
) -> List[Tuple[str, str, str]]:
    known = dict(known_libraries or {})
    current: Dict[str, str] = {}
    for source in sources:
        current.update(source_libraries(source))
    if active_source and active_source[0] == "library":
        known.setdefault(active_source[1], active_source[2])

    def _lib_options(libraries: Dict[str, str]) -> List[Tuple[str, str, str]]:
        return [
            ("library", key, name)
            for key, name in sorted(libraries.items(), key=lambda pair: (pair[1].casefold(), pair[0]))
        ]

    sites = sorted({
        source_filter_label(s)
        for s in sources
        if not source_addon_key(s) and source_filter_label(s)
    })
    stations = {
        key: label
        for row in sources
        for key, label in (getattr(row, "sourceStations", {}) or {}).items()
    }
    result = (
        _lib_options(current)
        + [("station", key, label) for key, label in sorted(stations.items(), key=lambda pair: (pair[1].casefold(), pair[0]))]
        + addon_filter_options(sources, aliases)
        + [("indexer", site, site) for site in sites]
        + _lib_options({k: v for k, v in known.items() if k not in current})
    )
    if active_source and not any(rule[:2] == active_source[:2] for rule in result):
        result.append(active_source)
    return result


def unique_source_values(sources: Sequence[TorrentStream], attr: str, context: Optional[Dict] = None) -> List[str]:
    if attr == "quality":
        return sorted(set(source_quality(s, context or {}) for s in sources))
    return sorted(set(getattr(s, attr) for s in sources if getattr(s, attr)))


def extract_release_groups(sources: Iterable[TorrentStream]) -> List[str]:
    groups: Dict[str, set] = {}
    for source in sources:
        release_group = extract_release_group(source.title)
        if release_group:
            groups.setdefault(release_group.casefold(), set()).add(release_group)
    return [
        sorted(groups[key], key=lambda group: (group.isupper(), group.islower(), group))[0]
        for key in sorted(groups)
    ]


def collect_all_languages(sources: Iterable[TorrentStream]) -> List[str]:
    all_languages: Dict[str, str] = {}
    for source in sources:
        for name in source_filters.language_labels(source):
            all_languages.setdefault(name.casefold(), name)
    return sorted(all_languages.values(), key=str.casefold)


def plan_incremental_list_order(
    previous_keys: Sequence[str],
    list_sources: Sequence[TorrentStream],
    *,
    key_for: Callable[[TorrentStream], str],
    incremental: bool,
    hold_order: bool,
    pinned_key: Optional[str] = None,
    filter_change: bool,
    recommended_key: Optional[str],
    filter_applied: bool,
    filtered_sources: Optional[Sequence[TorrentStream]],
) -> Tuple[List[str], Dict[str, TorrentStream], List[int], bool, Optional[str]]:
    """Follow the full ranking until navigation. A filter always requests a fresh order."""
    effective_recommended = recommended_key
    if filter_applied:
        eligible = filtered_sources or []
        if not any(key_for(s) == effective_recommended for s in eligible):
            effective_recommended = next(
                (key_for(s) for s in eligible if not getattr(s, "shareFailure", "")),
                None,
            )
    desired = {key_for(source): source for source in list_sources}
    keys = list(previous_keys) if incremental else []
    surviving = [key for key in keys if key in desired]
    final_keys = list(desired)
    if hold_order and not filter_change:
        existing = set(surviving)
        incoming = (key for key in desired if key not in existing)
        # At the display cap, fill vacated slots instead of shifting every
        # surviving card around the one the viewer is navigating to.
        if (pinned_key in existing and len(desired) >= len(keys)
                and keys.index(pinned_key) != surviving.index(pinned_key)):
            surviving_slots = [key if key in existing else next(incoming) for key in keys]
            final_keys = surviving_slots + list(incoming)
        else:
            final_keys = surviving + list(incoming)
    removed_positions = [pos for pos in range(len(keys) - 1, -1, -1) if keys[pos] not in desired]
    # removeItem queues a whole-list bind for each removal on stock Kodi.
    reorder = final_keys[:len(surviving)] != surviving or len(removed_positions) > 1
    return final_keys, desired, removed_positions, reorder, effective_recommended


def resolve_cursor_after_rebind(
    keys: Sequence[str],
    selected_key: Optional[str],
    selected_position: int,
    *,
    filter_change: bool,
) -> Tuple[int, Optional[Tuple[str, int]]]:
    fallback = 0 if filter_change else min(selected_position, len(keys) - 1)
    if selected_key in keys:
        position = keys.index(selected_key)
        return position, (selected_key, position)
    return fallback, None


def _resolve_provider_and_indexer(source: TorrentStream, aliases: Optional[Dict]) -> Tuple[str, str, str, str]:
    """Resolve (provider_name, type_plain, display_indexer, indexer_label)."""
    plugin_route = delivery_key(source) if source.type == IndexerType.STREMIO_DEBRID else ""
    if source.type == IndexerType.TORRENT:
        if source.addedToDebrid and source.debridType:
            provider_name = source.debridType
        else:
            provider_name = source.type or source.subindexer
    elif source.type == IndexerType.DEBRID:
        provider_name = source.debridType or source.type
    elif source.type == IndexerType.STREMIO_DEBRID:
        if source.debridType:
            provider_name = source.debridType
        elif plugin_route in ("direct", "bt"):
            provider_name = IndexerType.DIRECT if plugin_route == "direct" else IndexerType.TORRENT
        elif source.isCached and not source.infoHash:
            provider_name = source.type
        else:
            provider_name = source.subindexer or source.type
    elif source.type == IndexerType.DIRECT:
        provider_name = source_platform_label(source) or source.type
    else:
        provider_name = source.debridType or source.type

    indexer_label = get_source_indexer_label(source, aliases)
    display_indexer = source_site_label(indexer_label, source.type)
    stations = getattr(source, "sourceStations", {}) or {}
    if source.type == "Torrent" and (stations or source.indexer == "Jackett"):
        display_indexer = "、".join(sorted(set(stations.values())))
    library_names = source_libraries(source)
    if library_names:
        display_indexer = source_platform_label(source)
        names = library_names.values()
        if display_indexer in ("Emby", "Jellyfin"):
            # Filter choices include the server to disambiguate libraries.
            # The source row already displays it once after the library names.
            suffix = " · " + display_indexer
            names = [name[:-len(suffix)] if name.endswith(suffix) else name for name in names]
        provider_name = "、".join(names)
    type_plain = provider_name if library_names else provider_display_name(provider_name)
    if not library_names and type_plain == display_indexer == IndexerType.STREMIO_DEBRID:
        display_indexer = get_source_indexer_label(source, aliases, hide_unnamed=True)
    if type_plain == display_indexer:
        if not library_names and source.type == IndexerType.DIRECT and delivery_key(source) == "direct":
            type_plain = provider_display_name(IndexerType.DIRECT)
        if type_plain == display_indexer:
            display_indexer = ""
    return provider_name, type_plain, display_indexer, indexer_label


def format_source_card(
    source: TorrentStream,
    *,
    context: Optional[Dict] = None,
    film_quality: bool = False,
    recommended: bool = False,
    alternate: bool = False,
    aliases: Optional[Dict] = None,
    fields=None,
    source_key: Optional[str] = None,
    movie_years=None,
    is_catalog_provider: bool = False,
    translate: Callable[[int, str], str] = _default_tr,
    provider_color: Callable[[str], str] = lambda v: v,
    random_color: Callable[[str], str] = lambda v: v,
    colored_languages: Callable[[List[str]], str] = lambda langs: " ".join(langs),
    size_formatter: Callable[[int], str] = format_bytes,
    source_status_fn: Callable[[TorrentStream], str] = lambda _s: "",
    publish_date_fn: Callable[[object], str] = extract_publish_date_text,
    parse_badges_fn: Callable = parse_release_badges,
) -> Dict[str, str]:
    """Project one TorrentStream into its pure string card property dictionary."""
    ctx = context or {}
    values: Dict[str, str] = {}

    def put(prop: str, val: str) -> None:
        if fields is None or prop in fields:
            values[prop] = val

    release = release_filename(source.title, ctx)
    video = release_quality(release) if film_quality else None
    info = parse_badges_fn(release, video_tags=(video.codec, video.hdr) if video else None)

    if source_key is not None:
        put("source_key", source_key)
    put("title", source.title)
    if fields is None or "display_title" in fields:
        put("display_title", source.title if release != source.title else clean_display_title(release))
    put("codec", info["codec"])
    put("audio", info["audio"])
    put("hdr_info", info["badges"])

    # The template already prints resolution, size and subtitles.
    # Keep filename HDR claims distinct from measured file properties.
    dynamic = video.dynamic_label if video else plain_source_badges(info["hdr"])
    badges = (
        video.origin_label if video else info["source"],
        translate(91987, "文件名标注：{}").format(dynamic) if dynamic else "",
        *(info[k] for k in ("edition", "codec", "audio", "lang_detail", "format", "note")),
    )
    put("badges_plain", plain_source_badges(" • ".join(filter(None, badges))))

    release_group = info["release_group"] or ""
    subtitle_evidence = chinese_subtitle_preference(source)[1]
    library_names = source_libraries(source)
    if is_catalog_provider:
        put("source_provenance", "、".join(library_names.values()) or source.subindexer)
    elif not subtitle_evidence:
        subtitle_evidence = detect_chinese_subtitle_kind(
            source.title,
            stream_subtitles=getattr(source, "streamSubtitles", None),
            metadata=getattr(source, "stremioMetadata", None),
        )
    chinese_subtitles = source_card_label(source) or subtitle_evidence
    put("chinese_subtitle_detail", subtitle_evidence)
    show_group = show_release_group(ctx, source)
    put("release_group", release_group if show_group else "")
    put("show_release_group", "true" if show_group else "false")
    put("provider_raw", release_group)
    put("chinese_subtitles", chinese_subtitles)
    put("has_chinese_subtitles", "true" if chinese_subtitles else "false")

    provider_name, type_plain, display_indexer, indexer_label = _resolve_provider_and_indexer(source, aliases)
    if fields is None or "type" in fields:
        put("type", provider_color(provider_name))
    if fields is None or "indexer" in fields:
        put("indexer", random_color(display_indexer or indexer_label))
    put("source_site", display_indexer)
    put("guid", source.guid)
    put("infoHash", source.infoHash)
    size = int(source.size)
    put("size", size_formatter(size) if size > 0 else "")
    put("seeders", str(source.seeders) if source.seeders and not source.isCached else "")
    put("peers", str(source.peers) if source.peers and not source.isCached else "")
    languages = source_filters.language_labels(source, display=True)
    if fields is None:
        put("fullLanguages", colored_languages(languages))
    # The primary provider field is intentionally the release/encode group, not
    # the indexer website. The source site remains a low-priority label.
    if fields is None or "provider" in fields:
        put("provider", random_color(release_group) if release_group else "")
    if fields is None or "publishDate" in fields:
        put("publishDate", publish_date_fn(source.publishDate))

    if film_quality:
        facts = source_resolution(source, release=release)
        quality = source_resolution_label(source, facts, release=release)
    else:
        facts = None
        quality = source_resolution_label(source, release=release)
    put("quality", quality if film_quality else source.quality)
    put("quality_plain", quality)
    put("type_plain", type_plain)
    put("languages_plain", " ".join(languages))
    if fields is None:
        plugin_url = source.type == IndexerType.STREMIO_DEBRID and not source.debridType
        put("status", "" if plugin_url else source_status_fn(source))
    status = source_status(source)
    put("status_plain", status)
    preference = source_preference(source, ctx, movie_years=movie_years) if recommended else None
    recommendation = "推荐" if preference and not preference["caution"] and not status else ""
    put("recommendation", recommendation)
    put("recommendation_reason", preference["reason"] if preference else "")

    hint = []
    if film_quality and facts is not None and facts.dimensions:
        hint.append(translate(91988, "文件探测：{}").format(facts.dimensions))
    if getattr(source, "sourceReleaseNote", "") and library_names:
        note = (
            visible_name(source.sourceReleaseNote)
            if isinstance(source, OwnedFile)
            else release_note(source.sourceReleaseNote)
        )
        if note:
            hint.append(translate(91878, "来源备注：") + note)
    put("version_hint", " · ".join(hint))
    put("recommendation_status", status or ("同版备选" if alternate else recommendation))
    put("isPack", str(source.isPack))
    return values


def count_chinese_candidates(sources: Iterable[TorrentStream]) -> int:
    return sum(1 for source in sources if has_chinese_candidate(source))


def chinese_candidate_keys(rows, unchanged, previous):
    """Reuse only display copies checked field-for-field by the session."""
    marked = previous.intersection(unchanged)
    marked.update(key for key, row in rows.items() if key not in unchanged and has_chinese_candidate(row))
    return marked


def is_eligible_for_auto_play(
    source: TorrentStream,
    context: Dict,
    *,
    auto_quality: Optional[str],
    movie_years=None,
    indexed_transport=None,
    auto_prepared=None,
    owned_target_fn: Optional[Callable[[Dict, str, Dict], object]] = None,
) -> bool:
    """Only independently bound personal files can skip manual selection."""
    if source.type != "Direct" or source.isPack or source.shareFailure:
        return False
    preference = source_preference(source, context, movie_years=movie_years)
    if not preference["catalog_match"] or preference["caution"]:
        return False
    if not preference["resolution"] or preference["resolution"] != auto_quality:
        return False
    if not automatic_filename_matches(source, context, movie_years):
        return False
    if isinstance(source, OwnedFile):
        # The catalogue clips filenames at 160 characters.
        if not source.reviewed or len(source.title) >= 160 or not indexed_transport or owned_target_fn is None:
            return False
        target = owned_target_fn(context["ids"], context["mode"], context.get("tv_data", {}))
        return source.match.get("target") == target
    return bool(preference["measured"] and auto_prepared)


def context_menu_actions(source: TorrentStream) -> List[Tuple[int, str]]:
    """Return ordered (translation_id, action_key) pairs for non-OwnedFile rows."""
    if source.type == IndexerType.TORRENT:
        return [
            (90365, "download_to_debrid"),
            (90359, "add_to_torrserver"),
            (90082, "subtitle_download"),
            (90744, "upload_subtitle"),
        ]
    if source.type in (IndexerType.DIRECT, IndexerType.STREMIO_DEBRID):
        return [
            (90083, "download_file"),
            (90082, "subtitle_download"),
            (90744, "upload_subtitle"),
        ]
    return [
        (90084, "pack_select"),
        (90083, "download_file"),
        (90082, "subtitle_download"),
        (90744, "upload_subtitle"),
    ]
