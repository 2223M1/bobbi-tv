"""Picker matching and counts. No window, stored preferences or playback side effects."""
from collections import Counter
import re

from lib.cinema import source_filters
from lib.cinema.source_presentation import source_site_label
from lib.utils.general.release_quality import cinema_quality_order, release_filename
from lib.utils.general.source_platform import DELIVERY, delivery_key, source_libraries, source_platform_label
from lib.utils.general.source_resolution import source_resolution_label
from lib.utils.parsers.title_parser import extract_release_group, source_has_chinese_subtitles


def plain_label(value):
    """Strip Kodi styling tags, not release-group or edition brackets."""
    return re.sub(r"\[/?(?:COLOR(?:\s+[^\]]+)?|B|I|UPPERCASE|LOWERCASE)\]", "", str(value or ""), flags=re.IGNORECASE)


def quality_key(value):
    value = plain_label(value).strip().casefold()
    # Retain stable filter keys while grouping by size, not display scan mode.
    if value in {'4k', '2160', '2160p', '2160i'}:
        return '4k'
    if value in {'1080', '1080p', '1080i'}:
        return '1080p'
    if value in {'720', '720p', '720i'}:
        return '720p'
    return 'n/a'


def source_quality(source, context=None):
    value = plain_label(getattr(source, 'quality', '')).strip()
    # A class-derived upstream badge can say "1080p" for a 1080i filename or
    # dimensions alone. Keep the filter label consistent with the source card.
    if (not cinema_quality_order(context or {}) and value.casefold() not in ('', 'n/a', 'unknown', '未知')
            and not re.fullmatch(r'(?:[48]k|(?:4320|2160|1080|720|576|480)[pi]?)', value, re.I)):
        return value
    return source_resolution_label(source, release=release_filename(source.title, context))


def has_chinese_candidate(source):
    from lib.utils.general.cinema_source_rank import chinese_subtitle_preference
    return source_has_chinese_subtitles(source) or bool(chinese_subtitle_preference(source)[0])


def filter_label(source):
    return source_site_label(source_platform_label(source), source.type, filter_option=True)


def addon_key(source):
    from bobbi_core.library_labels import ref
    key = getattr(source, 'addonKey', '')
    return ref('stremio-addon', key) if key else ''


def show_release_group(item_information, source):
    """User policy: encode groups belong only to BT anime/anime movies.

    Animation is established from existing TMDb genre IDs or explicit anime
    route context, never inferred from a release filename or indexer name.
    Cloud/debrid copies are not BT candidates even when their origin is a torrent.
    """
    from lib.utils.general.cinema_source_rank import uses_anime_groups
    return uses_anime_groups(item_information, source)


def select(sources, kind, value, context):
    if kind == 'delivery' or kind in source_filters.ROUTES:
        route = source_filters.ROUTES.get(kind, value)
        return [s for s in sources if delivery_key(s) == route]
    if kind == 'library':
        return [s for s in sources if value in source_libraries(s)]
    if kind == 'station':
        return [s for s in sources if value in (getattr(s, 'sourceStations', {}) or {})]
    if kind == 'addon':
        return [s for s in sources if addon_key(s) == value]
    if kind == 'indexer':
        return [s for s in sources if filter_label(s) == value or (value == '漫迪 MDsub' and s.indexer == value)]
    if kind == 'quality':
        return [s for s in sources if source_quality(s, context) == value]
    if kind == 'type':
        return [s for s in sources if getattr(s, kind) == value]
    if kind == 'quality_tab':
        return [s for s in sources if quality_key(source_quality(s, context)) == value]
    if kind in ('provider', 'release_group'):
        return [s for s in sources if show_release_group(context, s)
                and extract_release_group(s.title).casefold() == value.casefold()]
    if kind == 'language':
        target = value.casefold()
        return [s for s in sources if any(name.casefold() == target
                                           for name in source_filters.language_labels(s))]
    if kind == 'chinese_subtitles':
        return [s for s in sources if has_chinese_candidate(s)]
    raise ValueError('Unknown source filter')


def filtered(rows, rules, context, *, exclude=None):
    """Exclude only the facet being edited, so counts predict the resulting list."""
    for axis, (kind, value, _) in rules.items():
        if axis != exclude:
            rows = select(rows, kind, value, context)
    return rows


def counts(sources, rules, axis, context):
    rows = filtered(sources, rules, context, exclude=axis)
    counts = Counter()
    for row in rows:
        if axis == 'type':
            counts['delivery', delivery_key(row)] += 1
        else:
            counts.update(('library', k) for k in source_libraries(row))
            counts.update(('station', k) for k in (getattr(row, 'sourceStations', {}) or {}))
            addon = addon_key(row)
            counts['indexer', filter_label(row)] += 1
            if addon:
                counts['addon', addon] += 1
    return len(rows), counts


def delivery_options(sources, counts, total, selected):
    # Preserve zero-hit choices without reclassifying an unconstrained list.
    if total == len(sources):
        present = {key for kind, key in counts if kind == 'delivery'}
    else:
        present = {delivery_key(row) for row in sources}
    return [key for key in DELIVERY if key in present or key == selected]
