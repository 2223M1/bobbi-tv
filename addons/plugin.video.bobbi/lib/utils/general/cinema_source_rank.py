"""Local title and bound prepared-resolution preferences; never playback proof.

No network, media probing, source substitution, cache writes or autoplay here.
Scores compare candidates for the SAME title/episode already selected upstream.
Size is deliberately not a quality score (packs and multi-audio inflate it).
"""
import re

from bobbi_core.source_candidates import is_raw_bt, raw_bt_hash
from lib.domain.torrent import catalog_identity_matches
from lib.utils.general.source_resolution import source_resolution
from lib.utils.general.release_quality import anime_context, cinema_quality_order, release_filename, release_quality, split_release_name
from lib.utils.kodi.kodi_formats import video_extensions
from lib.utils.parsers.title_parser import detect_chinese_subtitle_kind


# Personal default, not a universal league table. Per-title comparisons may
# justify another group; retain all alternatives and the original release name.
ANIME_GROUPS = (("VCB-Studio", 2), ("LoliHouse", 1))


def chinese_subtitle_preference(source):
    """Explicit format/language evidence; no audio or Multi-Subs inference.

    Describe the declared track or release tag, never promise playback.
    """
    from bobbi_core.subtitle_projection import source_label
    prepared = source_label(source)
    if prepared:
        return 2, prepared
    for track in getattr(source, 'streamSubtitles', None) or []:
        if not isinstance(track, dict):
            continue
        evidence = {k: track.get(k, '') for k in ('lang', 'language', 'title', 'name')}
        if (track.get('url') or track.get('path')) and detect_chinese_subtitle_kind(stream_subtitles=[evidence]):
            return 2, '外挂中文'
    title = str(getattr(source, 'title', '') or '')
    if re.search(r'无中文字幕|无中字|no\s+chinese\s+sub', title, re.I):
        return 0, ''
    kinds = []
    # Keep explicit language/format in the same segment, e.g. do not read
    # "English external / Chinese embedded" as external Chinese.
    for segment in re.split(r'[\[\]【】/|;；]', title):
        if not detect_chinese_subtitle_kind(segment):
            continue
        if re.search(r'外挂|外置|external|sidecar', segment, re.I):
            kinds.append(2)
        elif re.search(r'内嵌|内封|embedded|muxed|hard\s?subs?|soft\s?subs?', segment, re.I):
            kinds.append(1)
    preference = max(kinds, default=0)
    language = '' if preference else detect_chinese_subtitle_kind(title)
    if (language
            and re.search(r'中文字幕|中英字幕|中英双语字幕|简中|繁中|简体字幕|繁体字幕|中字|(?<![a-z])ch[st](?![a-z])', title, re.I)):
        return 1, language
    if not preference and re.search(r'(?:-|\[|【)(?:漫迪字幕组|咩瓦译制)(?:\]|】|\.|\s|$)', title):
        return 1, '字幕组译制'
    # A language declaration such as 简繁字幕 is useful on a catalogue card,
    # but does not specify a track format or confer a ranking bonus.
    if not preference:
        return 0, language if '字幕' in title else ''
    return preference, '外挂中文' if preference == 2 else '内嵌中文'


def uses_anime_groups(context, source):
    return bool(anime_context(context) and getattr(source, "type", "") == "Torrent"
                and not getattr(source, "addedToDebrid", False)
                and not getattr(source, "debridType", ""))


def _number(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


_MOVIE_TAG = re.compile(r'(?:19\d\d|20\d\d|2160p?|1080[pi]|720p|480p|[48]k|uhd|fhd|full hd|'
                        r'(?:480|640|720|1080|1280|1920|2048|2160) (?:stereo|surround|\d+kb)|'
                        r'blu ray|bluray|bd|bdrip|web|remux|hevc)(?: |$)')
_VIDEO_SUFFIXES = frozenset(ext for ext in video_extensions if not ext[1:].isdigit())
_COMPACT_WORD_BOUNDARY = re.compile(r'(?<=[a-z])(?=[A-Z])')


def _title_evidence(title, context):
    """Positive filename clues only, not TMDb/IMDb identity verification.

    Do not credit an interior substring: Call Me by Your Name is not Your Name.
    Keep unmatched/localized results visible, below matching alternatives.
    """
    if context.get('catalog_aliases'):
        from bobbi_core.candidate_titles import matches
        target = context.get('release_order') or context.get('tv_data') or {}
        season = _number(target.get('season')) if context.get('mode') == 'tv' else 0
        if matches(title, context['catalog_aliases'], context.get('mode'), release_season=season or None):
            return 2, False
    def normalized(value):
        return re.sub(r"[\W_]+", " ", str(value or "").casefold()).strip()
    aliases = {normalized(context.get(key)) for key in ("title", "original_title", "query")}
    aliases.discard("")
    movie = context.get('mode') in ('movie', 'movies')
    if not aliases and not (movie and context.get('catalog_aliases')):
        return 1, False
    if movie:
        # A numbered sequel/episode or a title quoted in parentheses is not a
        # positive clue for the base film. Only a leading full name counts.
        prefix, tail = split_release_name(title, context)
        if prefix:
            if not tail.strip() or tail.strip().lower() in _VIDEO_SUFFIXES:
                return 2, False
            if _MOVIE_TAG.match(normalized(tail)):
                return 2, False
        # Bracketed groups and multilingual titles use the catalogue parser's
        # whole-prefix rules. Do not discard an interior [2] to manufacture a match.
        if not context.get('catalog_aliases') and any(c in title for c in '[【(/|'):
            from bobbi_core.candidate_titles import matches
            if matches(title, aliases, context['mode']):
                return 2, False
        # Some catalogues publish bare filenames such as BigBuckBunny.ogv.
        # Require visible word boundaries and consume the whole stem. Do not
        # infer a split in lowercase names or accept any added release tail.
        stem, dot, ext = title.rpartition('.')
        if dot + ext.lower() in _VIDEO_SUFFIXES and re.fullmatch(r'[A-Za-z]+', stem):
            words = _COMPACT_WORD_BOUNDARY.split(stem)
            if len(words) > 1:
                catalog = context.get('catalog_aliases')
                if isinstance(catalog, (list, tuple)):
                    aliases.update(normalized(alias) for alias in catalog if isinstance(alias, str))
                if ' '.join(words).casefold() in aliases:
                    return 2, False
        return 1, True
    stripped = re.sub(r"\[[^\]]*\]", " ", title)
    segments = [normalized(segment) for segment in re.split(r"[/|()]", stripped)]
    suffix = r"(?:19\d\d|20\d\d|2160p?|1080[pi]|720p|480p|4k|uhd|blu|bluray|bd|bdrip|web|remux|hevc|s\d+(?:e\d+)?|\d+)(?:\b|\s)"
    for alias in aliases:
        for segment in segments:
            if segment == alias or (segment.startswith(alias + " ") and re.match(suffix, segment[len(alias)+1:])):
                return 2, False
    return 1, True


_MOVIE_SUPPLEMENT = re.compile(
    r'(?<![a-z0-9])(?:behind[ ._-]*the[ ._-]*scenes?|making[ ._-]*of|featurettes?|'
    r'(?:deleted|extended)[ ._-]+scenes?|special[ ._-]+features?|interviews?|extras?|'
    r'bonus|trailers?|teasers?|outtakes?|bloopers?|(?:season[ ._-]*|s)0+)(?![a-z0-9])'
    r'|花絮|特典|幕后制作|幕後製作|删减片段|刪減片段|第\s*[0-9一二三四五六七八九十百]+\s*[集话話]',
    re.I)


def automatic_filename_matches(source, context, movie_years):
    """Check the actual name independently of the requested catalogue target.

    A confirmed mapping may still name the wrong file. Contradictions and
    ambiguous episodes block only the shortcut, never a manual selection.
    """
    from bobbi_core.candidate_titles import matches
    from bobbi_core.filename_semantics import parse_filename
    title = source.title
    if not isinstance(title, str) or not 0 < len(title) <= 4096:
        return False
    try:
        parsed = parse_filename(title)
        pairs = parsed.episode_pairs()
    except ValueError:
        return False
    aliases = context.get('catalog_aliases') or [
        context[k] for k in ('title', 'original_title', 'query') if context.get(k)]
    if context.get('mode') == 'movies':
        from bobbi_core.movie_identity import declared_years
        from bobbi_core.movie_years import accepted_years
        from bobbi_core.pack_parser import detect_pack_scope, release_season_markers
        from bobbi_core.resolution import dimension_tags
        # Protect a literal film name such as "Episode 50". Explicit
        # season/episode pairs still veto the complete filename below.
        prefix, release = split_release_name(title, dict(catalog_aliases=aliases))
        if (any(marker.end() > len(prefix) for marker in parsed.explicit)
                or release_season_markers(release) or detect_pack_scope(release)['is_pack']
                or _MOVIE_SUPPLEMENT.search(release)):
            return False
        identifier = str(context['ids']['tmdb_id'])
        stem, dot, extension = title.rpartition('.')
        name = stem if dot + extension.lower() in _VIDEO_SUFFIXES else title
        for dimension in reversed(list(dimension_tags(name))):
            name = name[:dimension.start()] + ' ' + name[dimension.end():]
        if (pairs or not re.fullmatch('[1-9][0-9]{0,11}', identifier)
                or not matches(name, aliases, 'movies')):
            return False
        declared = declared_years(title, aliases)
        return not declared or (len(declared) == 1 and declared.issubset(
            accepted_years(movie_years, int(identifier), None)))

    catalog = context.get('tv_data') or {}
    order = context.get('release_order')
    if order and any(order.get('catalog_' + field) != catalog.get(field)
                     for field in ('season', 'episode')):
        return False
    target = order or catalog
    season, episode = target.get('season'), target.get('episode')
    if pairs != {(season, episode)}:
        return False
    if any(int(marker['episode']) != episode for marker in parsed.explicit):
        return False
    # Prepared releases may be identified by a qualified manifest alone.
    if not aliases:
        return bool(source.preparedResourceId)
    return matches(title, aliases, 'tv', release_season=season)


def _remake_year_conflict(title, release, context, evidence):
    # A leading four-digit field after the known film title can identify a
    # namesake. Later restoration years, absent tags and dimensions cannot.
    if not evidence or title == release:
        return False
    year = re.match(r'^[\W_]*((?:18|19|20)[0-9]{2})(?![^\W_])', release)
    if not year:
        return False
    from bobbi_core.movie_identity import declared_years
    from bobbi_core.movie_years import accepted_years
    tmdb = (context.get('ids') or {}).get('tmdb_id')
    if not re.fullmatch(r'[1-9][0-9]{0,11}', str(tmdb)):
        return False
    years = accepted_years(evidence, int(tmdb), None)
    marked = int(year[1])
    return bool(years and marked not in years and declared_years(release, ()) == {marked})


def source_preference(source, context=None, *, movie_years=None, raw_hash=None):
    """Keep ranking and auto-pick eligibility separate from visible conflicts."""
    context = context or {}
    title = str(getattr(source, "title", "") or "")
    film = cinema_quality_order(context)
    release = release_filename(title, context)
    video = release_quality(release) if film else None
    text = re.sub(r"[._\[\]()\-]+", " ", release).casefold()

    def has(pattern):
        return bool(re.search(r"(?<!\w)(?:" + pattern + r")(?!\w)", text))

    resolution_facts = source_resolution(source, release=release)
    resolution = resolution_facts.resolution
    hevc = has(r"hevc|[hx]\s?265|ma10p")
    avc = has(r"avc|[hx]\s?264|hi10p")
    tenbit = has(r"10\s?bits?|hi10p|ma10p|main\s?10")
    low = (has(r"trailer|teaser|sample|preview|cam|camrip|hdcam|telesync|screener")
           or "预告" in text or (video and video.low))
    processed = has(r"ai\s?upscale(?:d)?|upscale(?:d)?|interpolat(?:ed|ion)|svp|60fps|120fps") or "补帧" in text
    # G12B F9 has not passed these decode gates; do not prefer TV-native AV1
    # capability over the capabilities of the external playback device.
    decode_risk = resolution == 4320 or has(r"av1|av01|vvc|h\s?266|4320p|8k") or (avc and tenbit and not hevc)
    size = _number(getattr(source, "size", 0))
    small = (context.get("mode") in {"movies", "movie"} and 0 < size < 200 * 1024 * 1024
             and not getattr(source, "isPack", False))
    bt = (getattr(source, "type", "") == "Torrent" and not getattr(source, "debridType", "")
          and not getattr(source, "addedToDebrid", False) and not getattr(source, "isCached", False))
    seeders = _number(getattr(source, "seeders", 0))
    # No seed count is not proof of failure, but cannot outrank a plausible
    # live alternative solely on filename quality. Keep it visible below.
    availability = int(not bt or seeders > 0)
    group_score = 0
    known_cloud_anime = (getattr(source, 'bobbiAnimeRelease', False) is True
                         and getattr(source, 'type', '') == 'Direct'
                         and str(getattr(source, 'guid', '')).startswith('bobi:')
                         and (16 in (context.get('genre_ids') or []) or context.get('mode') == 'anime'))
    if uses_anime_groups(context, source) or known_cloud_anime:
        for name, priority in ANIME_GROUPS:
            # Only release group brackets or end-of-name tags, not film titles.
            escaped = re.escape(name)
            if re.search(r"\[[^\]]*(?<![\w-])" + escaped + r"(?![\w-])[^\]]*\]|-" + escaped + r"(?:\.(?:mkv|mp4))?$", title, re.I):
                group_score = priority
                break
    chinese = int(has(r"chs|cht|sc|tc|chinese|简繁|简体|繁体") or "中字" in text)
    # Codec efficiency is not picture quality: an 8-bit HEVC re-encode must not
    # outrank an equally labelled AVC WEB-DL solely because it says HEVC.
    identity, title_unknown = _title_evidence(title, context)
    year_conflict = False
    conflict = resolution_facts.caution
    if catalog_identity_matches(source, context):
        # A validated localized filename is as eligible as a matching BT name,
        # not better just because it came from one particular catalogue.
        identity, title_unknown = 2, False
    elif getattr(source, 'catalogIdentity', None):
        conflict = '目录身份/季集不匹配'
    elif (film and context.get('mode') in ('movie', 'movies')
          and not getattr(source, 'preparedResourceId', '')
          and _remake_year_conflict(title, release, context, movie_years)):
        year_conflict = True
        conflict = '片源年份与所选影片不符'
    bad_locator = (is_raw_bt(source) and bool(getattr(source, 'infoHash', ''))
                   and not (raw_bt_hash(source) if raw_hash is None else raw_hash))
    if bad_locator:
        conflict = '磁力链接与资源标识不符'
    risk = bool(conflict or low or processed or decode_risk or small)
    subtitle_score = chinese_subtitle_preference(source)[0]
    prefix = (int(not risk), 0 if year_conflict else min(identity, 2), availability, group_score, resolution)
    if video is not None:
        # Ordinary films/episodes: release and HDR evidence before language.
        # A bare codec, container or inflated filesize is not better video.
        key = prefix + (video.origin, video.dynamic, subtitle_score, chinese, min(seeders, 1000))
    else:
        remux = has(r"remux|bdremux")
        bluray = has(r"blu\s?ray|bdrip|bdremux|bd")
        origin = 4 if remux else 3 if bluray else 2 if has(r"web\s?dl|webmux") else 1 if has(r"webrip|web") else 0
        dv = has(r"dv|dovi|dolby\s?vision")
        hdr = has(r"hdr(?:10\+?)?|pq")
        dynamic_range = 2 if dv and not has("hybrid") else 1 if hdr or dv else 0
        key = prefix + (subtitle_score, origin, dynamic_range, int(tenbit), chinese, min(seeders, 1000))
    failed = getattr(source, 'shareFailure', '') in ('share_revoked', 'identity_changed')
    if failed or bad_locator:
        key = (-1,) + key[1:]  # Failed shares and conflicting magnets always rank last.
    return {"key": key, "reason": conflict, "caution": failed or risk or not availability or title_unknown}


def rank_sources(sources, context=None, *, movie_years=None):
    """Prefer exact 115 copies, then stable-sort the remaining release objects."""
    from lib.utils.general.cinema_source_dedupe import project_releases
    sources = list(sources)
    evidence = {id(row): raw_bt_hash(row) for row in sources}
    # Choose the best matching whole row before coalescing a swarm. Never
    # splice the preferred title onto another provider's locator or file.
    def preference(row):
        return source_preference(row, context, movie_years=movie_years,
                                 raw_hash=evidence[id(row)] or '')['key']
    return project_releases(sorted(sources, key=preference, reverse=True), context, evidence=evidence)
