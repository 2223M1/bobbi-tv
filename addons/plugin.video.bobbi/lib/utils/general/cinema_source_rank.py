"""Local title and bound prepared-resolution preferences; never playback proof.

No network, media probing, source substitution, cache writes or autoplay here.
Scores compare candidates for the SAME title/episode already selected upstream.
Size is deliberately not a quality score (packs and multi-audio inflate it).
"""
import re

from bobbi_core.filename_semantics import PACK_RANGE_SEPARATOR, parse_filename
from bobbi_core.pack_parser import detect_pack_scope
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
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


_EPISODE_RANGE = re.compile(r'(?:[\[【(]|全|第|\s-)\s*(\d{1,3})' + PACK_RANGE_SEPARATOR
                            + r'(\d{1,3})(?=[\]】)\s.话話集]|$)')
_COLLECTION = re.compile(r'(?<![a-z0-9])(?:batch|complete[ ._-]+series)(?![a-z0-9])|合集|全集|全\s*\d{1,3}\s*[话話集]', re.I)


def _episode_collection(source, release):
    """A startup preference only. Neither size nor an episode-proof requirement implies a pack."""
    if getattr(source, 'isPack', False) or _COLLECTION.search(release):
        return True
    if any(int(m[1]) < int(m[2]) for m in _EPISODE_RANGE.finditer(release)):
        return True
    try:
        parsed = parse_filename(release)
    except ValueError:
        return False
    if parsed.markers:
        return any(parsed.range_after(marker) for marker in parsed.markers)
    return detect_pack_scope(release)['is_pack']


def _startup_preference(source, context, release, bt, seeders):
    # Within an availability tier, prefer individual episodes and then a
    # larger swarm before comparing minor encoding differences.
    if not bt:
        return (True, True)
    series = context.get('mode') in ('tv', 'anime') and context.get('media_kind') != 'anime_movie'
    collection = series and _episode_collection(source, release)
    return (not collection, seeders >= 10)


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
    """Check the filename separately from the catalogue mapping before automatic playback."""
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
        return not pairs and _movie_filename_matches(parsed, aliases, context, movie_years)
    return _episode_filename_matches(parsed, pairs, aliases, context, source)


def _movie_filename_matches(parsed, aliases, context, movie_years):
    from bobbi_core.candidate_titles import matches
    from bobbi_core.movie_identity import declared_years
    from bobbi_core.movie_years import accepted_years
    from bobbi_core.pack_parser import release_season_markers
    from bobbi_core.resolution import dimension_tags

    # Check suffixes separately so a film named "Episode 50" remains eligible.
    title = parsed.text
    prefix, release = split_release_name(title, dict(catalog_aliases=aliases))
    if any(marker.end() > len(prefix) for marker in parsed.explicit):
        return False
    if (release_season_markers(release) or detect_pack_scope(release)['is_pack']
            or _MOVIE_SUPPLEMENT.search(release)):
        return False

    stem, dot, extension = title.rpartition('.')
    name = stem if dot + extension.lower() in _VIDEO_SUFFIXES else title
    for dimension in reversed(list(dimension_tags(name))):
        name = name[:dimension.start()] + ' ' + name[dimension.end():]
    identifier = str(context['ids']['tmdb_id'])
    if not re.fullmatch('[1-9][0-9]{0,11}', identifier) or not matches(name, aliases, 'movies'):
        return False
    declared = declared_years(title, aliases)
    if not declared:
        return True
    return len(declared) == 1 and declared.issubset(accepted_years(movie_years, int(identifier), None))


def _episode_filename_matches(parsed, pairs, aliases, context, source):
    from bobbi_core.candidate_titles import matches
    catalog = context.get('tv_data') or {}
    order = context.get('release_order')
    if order and (order.get('catalog_season') != catalog.get('season')
                  or order.get('catalog_episode') != catalog.get('episode')):
        return False
    target = order or catalog
    season, episode = target.get('season'), target.get('episode')
    if pairs != {(season, episode)}:
        return False
    if any(int(marker['episode']) != episode for marker in parsed.explicit):
        return False
    if not aliases:
        return bool(source.preparedResourceId)
    return matches(parsed.text, aliases, 'tv', release_season=season)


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
           or any(marker in text for marker in ('预告', '預告', '样片', '樣片', '先导片', '先導片'))
           or (video and video.low))
    processed = has(r"ai\s?upscale(?:d)?|upscale(?:d)?|interpolat(?:ed|ion)|svp|60fps|120fps") or "补帧" in text
    # G12B F9 has not passed these decode gates; do not prefer TV-native AV1
    # capability over the capabilities of the external playback device.
    codec = re.sub(r"[._\s-]+", "", str(getattr(source, 'codec', '') or '')).casefold()
    decode_risk = (resolution == 4320 or has(r"av1|av01|vvc|[hx]\s?266|4320p|8k")
                   or codec in ('av1', 'av01', 'vvc', 'h266', 'x266', 'hi10p')
                   or (avc and tenbit and not hevc))
    size = _number(getattr(source, "size", 0))
    small = (context.get("mode") in {"movies", "movie"} and 0 < size < 200 * 1024 * 1024
             and not getattr(source, "isPack", False))
    raw = is_raw_bt(source)
    verified_hash = raw_bt_hash(source) if raw and raw_hash is None else raw_hash
    bt = raw and (source.type == 'Torrent' or bool(verified_hash))
    seeders = _number(getattr(source, "seeders", 0)) if bt else 0
    # Losing one or two peers can strand a small swarm. Compare this risk
    # before resolution, release group and origin. Missing counts remain
    # selectable; non-BT transports never depend on tracker statistics.
    availability = 2 if not bt or seeders >= 3 else int(seeders > 0)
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
    catalog_match = catalog_identity_matches(source, context)
    identity, title_unknown = (2, False) if catalog_match else _title_evidence(title, context)
    year_conflict = False
    conflict = resolution_facts.caution
    if not catalog_match and getattr(source, 'catalogIdentity', None):
        conflict = '目录身份/季集不匹配'
    elif (not catalog_match and film and context.get('mode') in ('movie', 'movies')
          and not getattr(source, 'preparedResourceId', '')
          and _remake_year_conflict(title, release, context, movie_years)):
        year_conflict = True
        conflict = '片源年份与所选影片不符'
    bad_locator = raw and getattr(source, 'infoHash', '') and not verified_hash
    if bad_locator:
        conflict = '磁力链接与资源标识不符'
    risk = bool(conflict or low or processed or decode_risk or small)
    subtitle_score = chinese_subtitle_preference(source)[0]
    startup = _startup_preference(source, context, release, bt, seeders)
    prefix = (int(not risk), 0 if year_conflict else min(identity, 2), availability, group_score, resolution)
    if video is not None:
        # Ordinary films/episodes: release and HDR evidence before language.
        # A bare codec, container or inflated filesize is not better video.
        key = prefix + (video.origin, video.dynamic, subtitle_score, chinese, startup, min(seeders, 1000))
    else:
        remux = has(r"remux|bdremux")
        bluray = has(r"blu\s?ray|bdrip|bdremux|bd")
        origin = 4 if remux else 3 if bluray else 2 if has(r"web\s?dl|webmux") else 1 if has(r"webrip|web") else 0
        dv = has(r"dv|dovi|dolby\s?vision")
        hdr = has(r"hdr(?:10\+?)?|pq")
        dynamic_range = 2 if dv and not has("hybrid") else 1 if hdr or dv else 0
        key = prefix + (subtitle_score, chinese, startup, origin, dynamic_range, int(tenbit), min(seeders, 1000))
    failed = getattr(source, 'shareFailure', '') in ('share_revoked', 'identity_changed')
    if failed or bad_locator:
        key = (-1,) + key[1:]  # Failed shares and conflicting magnets always rank last.
    return dict(key=key, reason=conflict, catalog_match=catalog_match,
                resolution=resolution, measured=resolution_facts.measured,
                caution=failed or risk or not availability or title_unknown)


def rank_sources(sources, context=None, *, movie_years=None, scores=None):
    """Rank whole rows before merging equivalent releases."""
    from lib.utils.general.cinema_source_dedupe import project_releases
    sources = list(sources)
    evidence = {id(row): raw_bt_hash(row) for row in sources}

    def preference(row):
        # Only SourceListSession supplies this memo. It owns these rows for
        # the whole search and invalidates scores under its publication lock.
        identity = id(row)
        if scores is not None and identity in scores:
            return scores[identity]
        key = source_preference(row, context, movie_years=movie_years,
                                raw_hash=evidence[identity] or '')['key']
        if scores is not None:
            scores[identity] = key
        return key

    ranked = sorted(sources, key=preference, reverse=True)
    return project_releases(ranked, context, evidence=evidence)
