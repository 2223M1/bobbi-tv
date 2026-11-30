import re

# Preserve the original delimiters: the end of a year followed by 1080p
# ("2025.1080p") is not a channel layout. Counts do not establish speaker positions.
_AUDIO_CHANNELS = re.compile(
    r"(?<![a-z0-9])(?:(?:dd\+|ddp?|truehd|aac|e-?ac-?3|ac-?3|flac|dts(?:[- .]?hd(?:[- .]?ma)?)?)[ ._-]*)?"
    r"(?:(?P<layout>(?:1\.0|2\.[01]|5\.[01]|7\.[01]|9\.1)(?:\.[246])?)(?:ch)?|(?P<count>[1-9]|1[0-6])ch)"
    r"(?![a-z0-9])", re.IGNORECASE)

VIDEO_EXTENSIONS = (
    "avi",
    "m2ts",
    "m4v",
    "mkv",
    "mov",
    "mp4",
    "mpeg",
    "mpg",
    "ts",
    "webm",
    "wmv",
)
TECHNICAL_RELEASE_GROUP = re.compile(
    r"^(?:"
    r"(?:2160|1080|720|480)p|4k|8k|[0-9]+bit|"
    r"x26[45]|h\.?26[45]|hevc|av1|avc|"
    r"hdr(?:10\+?)?|dv|dolby-vision|"
    r"web(?:-dl)?|webrip|bluray|bdrip|brrip|remux|"
    r"proper|repack|real|complete|internal|"
    r"multi|dual|latino|castellano|english|spanish|german|french|italian|"
    r"japanese|korean|russian|"
    r"dts(?:-hd|-x)?|truehd|atmos|aac|ac3|e-?ac3|ddp?[0-9]*|flac|opus|mp3|"
    r"[0-9]+ch|dl|[0-9]{3,4}x[0-9]{3,4}|s[0-9]+e[0-9]+"
    r")$",
    re.IGNORECASE,
)


def get_color_tag(label, text, color):
    # Standardized format [B]LABEL: VALUE[/B]
    clean_color = color.replace("FF", "CC")
    return f"[B][COLOR CCFFFFFF]{label}[/COLOR] [COLOR {clean_color}]{text}[/COLOR][/B]"


def clean_display_title(title):
    if not title:
        return ""

    # Redundant tags to remove (expanded list)
    tags_to_remove = [
        r"\b2160P\b",
        r"\b1080P\b",
        r"\b720P\b",
        r"\b480P\b",
        r"\b4K\b",
        r"\bHEVC\b",
        r"\bH265\b",
        r"\bH\.265\b",
        r"\bX265\b",
        r"\bH264\b",
        r"\bH\.264\b",
        r"\bX264\b",
        r"\bAVC\b",
        r"\bAV1\b",
        r"\bDV\b",
        r"\bDOLBY VISION\b",
        r"\bDOLBYVISION\b",
        r"\bHDR10\+\b",
        r"\bHDR10\b",
        r"\bHDR\b",
        r"\bHYBRID\b",
        r"\bREMUX\b",
        r"\bWEB-DL\b",
        r"\bWEBDL\b",
        r"\bWEB\b",
        r"\bBRRIP\b",
        r"\bBDRIP\b",
        r"\bBLURAY\b",
        r"\b10BIT\b",
        r"\b8BIT\b",
        r"\b12BIT\b",
        r"\.MKV\b",
        r"\.MP4\b",
        r"\.AVI\b",
        r"\.TS\b",
        r"\.M2TS\b",
        r"\bIMAX\b",
        r"\bEXTENDED\b",
        r"\bREMASTERED\b",
        r"\bUNRATED\b",
        r"\bDIRECTORS CUT\b",
        r"\bPROPER\b",
        r"\bREPACK\b",
        r"\bREAL\b",
        r"\b7\.1\b",
        r"\b5\.1\b",
        r"\b2\.0\b",
        r"\b8CH\b",
        r"\b6CH\b",
        r"\bLATINO\b",
        r"\bCASTELLANO\b",
        r"\bSPANISH\b",
        r"\bDUAL\b",
        r"\bMULTI\b",
    ]

    clean_title = title
    for tag in tags_to_remove:
        clean_title = re.sub(tag, "", clean_title, flags=re.IGNORECASE)

    # Clean up extra dots, underscores, and spaces
    clean_title = (
        clean_title.replace(".", " ")
        .replace("_", " ")
        .replace("[", " ")
        .replace("]", " ")
        .replace("(", " ")
        .replace(")", " ")
    )
    clean_title = re.sub(r"\s+", " ", clean_title).strip()

    if clean_title:
        clean_title = clean_title.capitalize()

    return clean_title


def extract_codec_hdr(title):
    if not title:
        return "", ""

    title_upper = (
        title.upper()
        .replace(".", " ")
        .replace("_", " ")
        .replace("-", " ")
        .replace("[", " ")
        .replace("]", " ")
    )

    codec = ""
    if any(x in title_upper for x in ["HEVC", "H265", "X265"]):
        codec = "HEVC"
    elif any(x in title_upper for x in ["H264", "X264", "AVC"]):
        codec = "H.264"
    elif "AV1" in title_upper:
        codec = "AV1"

    hdr = ""
    if any(x in title_upper for x in [" DV ", "DOLBY VISION"]):
        hdr = "DV"
    elif "HDR10+" in title_upper:
        hdr = "HDR10+"
    elif "HDR10" in title_upper:
        hdr = "HDR10"
    elif "HDR" in title_upper:
        hdr = "HDR"

    return codec, hdr


_RELEASE_GROUP_BRACKET = re.compile(r"^\s*[\[【]([^\]】]{1,80})[\]】]\s*")
_RELEASE_GROUP_HINT = re.compile(
    r"(?:字幕组|字幕社|压制组|壓制組|压制|壓制|工作室|汉化组|漢化組|"
    r"studio|raws?|fansub|subbers?|encode(?:rs?)?|rip(?:pers?)?|team|group|"
    r"house|works?|project|kissaten|loli)",
    re.IGNORECASE,
)
_TECHNICAL_GROUP_PART = re.compile(
    r"^(?:chs|cht|sc|tc|gb|gbk|big5|zh(?:-cn|-tw|-hk)?|cn|"
    r"简中|簡中|繁中|简体|簡體|繁体|繁體|简繁|簡繁|繁简|繁簡|中字|中文字幕|"
    r"sub|subs|subtitle|subtitles|内封|內封|内嵌|內嵌|外挂|外掛)$",
    re.IGNORECASE,
)

_CHINESE_SUBTITLE_NEGATIVE = re.compile(
    r"(?:无|無|没有|沒有|不含|未含|no|without)\s*[. _-]*"
    r"(?:chinese|中文|中字|chs|cht|sc|tc)\s*[. _-]*"
    r"(?:sub(?:title)?s?|字幕)?",
    re.IGNORECASE,
)
_CHINESE_SUBTITLE_BOTH = re.compile(
    r"(?:简繁|簡繁|繁简|繁簡|简体[ /&+_-]*繁体|簡體[ /&+_-]*繁體|"
    r"chs[ /&+_-]*cht|cht[ /&+_-]*chs|sc[ /&+_-]*tc|tc[ /&+_-]*sc|"
    r"gb(?:k)?[ /&+_-]*big5|big5[ /&+_-]*gb(?:k)?)",
    re.IGNORECASE,
)
_CHINESE_SUBTITLE_SIMPLIFIED = re.compile(
    r"(?:简中|簡中|简体|簡體|(?<![a-z0-9])chs(?![a-z0-9])|"
    r"(?<![a-z0-9])sc(?![a-z0-9])|(?<![a-z0-9])gbk?(?![a-z0-9])|"
    r"zh[._-]?cn)",
    re.IGNORECASE,
)
_CHINESE_SUBTITLE_TRADITIONAL = re.compile(
    r"(?:繁中|繁体|繁體|(?<![a-z0-9])cht(?![a-z0-9])|"
    r"(?<![a-z0-9])tc(?![a-z0-9])|(?<![a-z0-9])big5(?![a-z0-9])|"
    r"zh[._-]?(?:tw|hk))",
    re.IGNORECASE,
)
_CHINESE_SUBTITLE_GENERIC = re.compile(
    r"(?:中文字幕|中字|官中|中文(?:内封|內封|内嵌|內嵌|字幕)|"
    r"(?:chinese|mandarin|cantonese)\s*(?:sub(?:title)?s?)|"
    r"(?:sub(?:title)?s?)\s*(?:chinese|zh|zho|chi)|"
    r"(?<![a-z0-9])(?:zh|zho|chi)(?![a-z0-9]))",
    re.IGNORECASE,
)


def _normalise_release_group(candidate):
    candidate = re.sub(r"\[(?:/?B|/?I|/?COLOR[^\]]*)\]", "", str(candidate or ""), flags=re.I)
    candidate = candidate.replace("_", " ").strip(" ._-—–")
    return re.sub(r"\s+", " ", candidate)


def _is_technical_release_group(candidate):
    candidate = _normalise_release_group(candidate)
    if not candidate:
        return True
    compact = re.sub(r"[ ._]+", "-", candidate)
    if TECHNICAL_RELEASE_GROUP.fullmatch(compact):
        return True
    parts = [part for part in re.split(r"[ /&+._-]+", candidate) if part]
    return bool(parts) and all(
        TECHNICAL_RELEASE_GROUP.fullmatch(part) or _TECHNICAL_GROUP_PART.fullmatch(part)
        for part in parts
    )


def _looks_like_release_group(candidate, bracketed=False):
    candidate = _normalise_release_group(candidate)
    if not candidate or len(candidate) > 80 or _is_technical_release_group(candidate):
        return False
    if not re.search(r"[A-Za-z\u3400-\u9fff]", candidate):
        return False
    if re.fullmatch(r"(?:19|20)\d{2}|S?\d{1,3}E\d{1,4}|EP?\d{1,4}", candidate, re.I):
        return False
    if bracketed:
        return True
    return bool(_RELEASE_GROUP_HINT.search(candidate)) or bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9&+.'_-]{1,31}", candidate)
    )


def _extract_release_group(title):
    if not title:
        return ""
    title_without_extension = re.sub(
        r"\.({})$".format("|".join(VIDEO_EXTENSIONS)),
        "",
        str(title).strip(),
        flags=re.IGNORECASE,
    )
    leading = []
    remaining_title = title_without_extension
    while True:
        match = _RELEASE_GROUP_BRACKET.match(remaining_title)
        if not match:
            break
        candidate = _normalise_release_group(match.group(1))
        if _looks_like_release_group(candidate, bracketed=True):
            leading.append(candidate)
        remaining_title = remaining_title[match.end() :]

    if leading:
        unique = []
        seen = set()
        for candidate in leading:
            key = candidate.casefold()
            if key not in seen:
                seen.add(key)
                unique.append(candidate)
        return " / ".join(unique[:3])

    # Some Chinese releases put the group after the title in brackets.
    bracket_candidates = []
    for candidate in re.findall(r"[\[【]([^\]】]{1,80})[\]】]", title_without_extension):
        candidate = _normalise_release_group(candidate)
        if _looks_like_release_group(candidate) and _RELEASE_GROUP_HINT.search(candidate):
            bracket_candidates.append(candidate)
    if bracket_candidates:
        return bracket_candidates[0]

    # Keep hyphens inside names such as Erai-Raws or VCB-Studio by anchoring
    # the separator to a technical token immediately before the group.
    boundary = re.search(
        r"^.*(?:2160p|1080p|720p|480p|4k|8k|x26[45]|h\.?26[45]|hevc|av1|avc|"
        r"web(?:-dl)?|webrip|bluray|bdrip|brrip|remux|10bit|8bit|12bit|"
        r"atmos|truehd|dts(?:-hd|-x)?|ddp?|e-?ac3|aac|flac|opus|"
        r"7[._ ]?1|5[._ ]?1|2[._ ]?0|s\d{1,3}e\d{1,4}|ep?\d{1,4})"
        r"[ ._\]】]*-\s*(.{1,80})$",
        title_without_extension,
        re.IGNORECASE,
    )
    if boundary:
        candidate = _normalise_release_group(boundary.group(1))
        if _looks_like_release_group(candidate):
            return candidate

    spaced_suffix = re.search(r"\s[-–—]\s*([^\[\]【】]{1,80})$", title_without_extension)
    if spaced_suffix:
        candidate = _normalise_release_group(spaced_suffix.group(1))
        if _looks_like_release_group(candidate):
            return candidate
    return ""


def _flatten_subtitle_metadata(value):
    if value is None:
        return []
    if isinstance(value, dict):
        flattened = []
        for key, item in value.items():
            flattened.append(str(key))
            flattened.extend(_flatten_subtitle_metadata(item))
        return flattened
    if isinstance(value, (list, tuple, set)):
        flattened = []
        for item in value:
            flattened.extend(_flatten_subtitle_metadata(item))
        return flattened
    return [str(value)]


def detect_chinese_subtitle_kind(
    title="", languages=None, full_languages=None, stream_subtitles=None, metadata=None
):
    """Return 简中/繁中/简繁/中文 for explicit bundled Chinese subtitle evidence.

    Release-name markers and explicit stream subtitle tracks are accepted.  A
    generic audio-language list alone is deliberately insufficient, avoiding
    the common false positive where Mandarin audio is present without Chinese
    subtitles.
    """
    title_text = str(title or "")
    if _CHINESE_SUBTITLE_NEGATIVE.search(title_text):
        return ""

    subtitle_parts = _flatten_subtitle_metadata(stream_subtitles)
    metadata_parts = _flatten_subtitle_metadata(metadata)
    explicit_subtitle_text = " ".join(subtitle_parts + metadata_parts)
    evidence = " ".join(part for part in (title_text, explicit_subtitle_text) if part)

    simple = bool(_CHINESE_SUBTITLE_SIMPLIFIED.search(evidence))
    traditional = bool(_CHINESE_SUBTITLE_TRADITIONAL.search(evidence))
    if _CHINESE_SUBTITLE_BOTH.search(evidence) or (simple and traditional):
        return "简繁"
    if simple:
        return "简中"
    if traditional:
        return "繁中"

    has_explicit_track = bool(subtitle_parts)
    generic = bool(_CHINESE_SUBTITLE_GENERIC.search(evidence))
    if generic and (has_explicit_track or re.search(r"字幕|中字|sub(?:title)?s?", evidence, re.I)):
        return "中文"

    # Provider subtitle metadata sometimes uses only ISO language codes.
    if has_explicit_track and re.search(r"(?<![a-z0-9])(?:zh|zho|chi)(?![a-z0-9])", explicit_subtitle_text, re.I):
        return "中文"
    return ""


def source_has_chinese_subtitles(source):
    from bobbi_core.subtitle_projection import source_label
    if source_label(source):
        return True
    return bool(
        detect_chinese_subtitle_kind(
            getattr(source, "title", ""),
            languages=getattr(source, "languages", None),
            full_languages=getattr(source, "fullLanguages", None),
            stream_subtitles=getattr(source, "streamSubtitles", None),
            metadata=getattr(source, "stremioMetadata", None),
        )
    )


def parse_title_info(title):
    if not title:
        return {
            "codec": "",
            "audio": "",
            "hdr": "",
            "source": "",
            "format": "",
            "edition": "",
            "note": "",
            "lang_detail": "",
            "clean_title": "",
            "badges": "",
            "release_group": "",
            "chinese_subtitles": "",
            "has_chinese_subtitles": False,
        }

    info = {
        "codec": "",
        "audio": "",
        "hdr": "",
        "source": "",
        "format": "",
        "edition": "",
        "note": "",
        "lang_detail": "",
        "release_group": "",
        "chinese_subtitles": "",
        "has_chinese_subtitles": False,
        "clean_title": clean_display_title(title),
        "badges": "",
    }

    title_upper = (
        title.upper()
        .replace(".", " ")
        .replace("_", " ")
        .replace("-", " ")
        .replace("[", " ")
        .replace("]", " ")
    )

    # 1. Video & Bit Depth
    bit_depth = "10bit" if "10BIT" in title_upper else "12bit" if "12BIT" in title_upper else ""
    if any(x in title_upper for x in ["HEVC", "H265", "X265"]):
        val = f"HEVC {bit_depth}".strip()
        info["codec"] = get_color_tag("VIDEO:", val, "FF00FF00")
    elif any(x in title_upper for x in ["H264", "X264", "AVC"]):
        val = f"H.264 {bit_depth}".strip()
        info["codec"] = get_color_tag("VIDEO:", val, "FF9ACD32")
    elif "AV1" in title_upper:
        val = f"AV1 {bit_depth}".strip()
        info["codec"] = get_color_tag("VIDEO:", val, "FF9ACD32")

    # 2. Audio & Channels
    match = _AUDIO_CHANNELS.search(title)
    channels = (match.group("layout") or match.group("count") + "ch") if match else ""

    audio_format = ""
    if "ATMOS" in title_upper:
        audio_format = "ATMOS"
    elif "DTS HD" in title_upper or "DTSHD" in title_upper:
        audio_format = "DTS-HD"
    elif "DTS X" in title_upper or "DTSX" in title_upper or "DTS:X" in title_upper:
        audio_format = "DTS:X"
    elif "TRUEHD" in title_upper:
        audio_format = "TRUEHD"
    elif re.search(r"(?<![A-Z0-9])(?:DD\+|DDP|E[ ._-]?AC[ ._-]?3)(?=$|[^A-Z]|[0-9])", title, re.I):
        audio_format = "DD+"
    elif re.search(r"(?<![A-Z0-9])(?:AC[ ._-]?3|DD)(?=$|[^A-Z]|[0-9])", title, re.I):
        audio_format = "AC3"

    if audio_format or channels:
        val = f"{audio_format} {channels}".strip()
        info["audio"] = get_color_tag("AUDIO:", val, "FF00BFFF")

    # 3. HDR & Hybrid
    hdr_val = ""
    is_hybrid = "HYBRID" in title_upper
    if any(x in title_upper for x in [" DV ", "DOLBY VISION"]):
        hdr_val = "DV"
    elif "HDR10+" in title_upper:
        hdr_val = "HDR10+"
    elif "HDR10" in title_upper:
        hdr_val = "HDR10"
    elif "HDR" in title_upper:
        hdr_val = "HDR"

    if hdr_val:
        val = f"{hdr_val} HYBRID" if is_hybrid else hdr_val
        info["hdr"] = get_color_tag("HDR:", val, "FFFFA500")

    # 4. Editions
    editions = []
    if "IMAX" in title_upper:
        editions.append("IMAX")
    if "EXTENDED" in title_upper:
        editions.append("EXTENDED")
    if "DIRECTOR" in title_upper and "CUT" in title_upper:
        editions.append("DIRECTOR'S CUT")
    if "UNRATED" in title_upper:
        editions.append("UNRATED")
    if "REMASTERED" in title_upper:
        editions.append("REMASTERED")
    if editions:
        info["edition"] = get_color_tag("EDITION:", " ".join(editions), "FFDA70D6")

    # 5. Integrity Notes
    notes = []
    if "PROPER" in title_upper:
        notes.append("PROPER")
    if "REPACK" in title_upper:
        notes.append("REPACK")
    if "REAL" in title_upper:
        notes.append("REAL")
    if notes:
        info["note"] = get_color_tag("NOTE:", " ".join(notes), "FFFF4500")

    # 6. Language Details
    lang = ""
    if "LATINO" in title_upper or " LAT " in title_upper:
        lang = "LATINO"
    elif "CASTELLANO" in title_upper or " SPA " in title_upper:
        lang = "CASTELLANO"
    elif "DUAL" in title_upper:
        lang = "DUAL"
    elif "MULTI" in title_upper:
        lang = "MULTI"
    if lang:
        info["lang_detail"] = get_color_tag("LANG:", lang, "FFFFD700")

    # 7. Format & Source
    if "MKV" in title_upper:
        info["format"] = get_color_tag("FORMAT:", "MKV", "FF87CEEB")
    if "REMUX" in title_upper:
        info["source"] = get_color_tag("SOURCE:", "REMUX", "FFDA70D6")

    # Build Badge Line
    badges_list = []
    for key in [
        "codec",
        "audio",
        "hdr",
        "edition",
        "lang_detail",
        "format",
        "source",
        "note",
    ]:
        if info[key]:
            badges_list.append(info[key])

    bullet = "[COLOR 80FFFFFF] • [/COLOR]"
    info["badges"] = f"  {bullet}  ".join(badges_list)

    info["release_group"] = _extract_release_group(title)
    info["chinese_subtitles"] = detect_chinese_subtitle_kind(title)
    info["has_chinese_subtitles"] = bool(info["chinese_subtitles"])

    return info


# ── Title matching ──────────────────────────
# Normalizes titles and compares release titles against a search query so
# full-text indexers (Easynews) can drop unrelated posts.

_ACCENT_MAP = {
    "ä": "ae",
    "ö": "oe",
    "ü": "ue",
    "ß": "ss",
    "Ä": "Ae",
    "Ö": "Oe",
    "Ü": "Ue",
    "æ": "ae",
    "ø": "oe",
    "å": "aa",
    "Æ": "Ae",
    "Ø": "Oe",
    "Å": "Aa",
}


def sanitize_title(title: str) -> str:
    """Normalize a title for case-insensitive comparison.

    Converts accented characters to their digraph spelling, replaces common
    separators with a single space, drops brackets/parentheses, removes
    non-alphanumeric characters, and lowercases the result.
    """
    if not title:
        return ""
    result = title
    for char, replacement in _ACCENT_MAP.items():
        result = result.replace(char, replacement)
    result = result.replace("&", " and ")
    result = re.sub(r"[.\-_:\s]+", " ", result)
    result = re.sub(r"[\[\]\(\){}]", " ", result)
    result = re.sub(r"[^\w\sÀ-ÿ]", "", result)
    result = re.sub(r"\s+", " ", result)
    return result.lower().strip()


def is_anchored_query(query: str) -> bool:
    """Whether a query carries an episode code (SxxExx) or a 19xx/20xx year.

    Unanchored queries (bare title) are low-precision for full-text indexers;
    callers force strict matching when this returns False.
    """
    return bool(re.search(r"s\d{1,3}e\d{1,3}", query, re.IGNORECASE)) or bool(
        re.search(r"\b(?:19|20)\d{2}\b", query)
    )


def _word_in_text(word: str, text: str) -> bool:
    escaped = re.escape(word)
    return re.search(rf"\b{escaped}\b", text) is not None


def matches_title(title: str, query: str, strict: bool) -> bool:
    """Whether a release title matches a search query.

    Mirrors easynews-plus-plus matchesTitle():
    - strict: exact title match, or exact title + year / episode code.
    - non-strict: episode code present plus >=70% of the show-name words
      (whole-word), or >=70% of significant query words.
    """
    if not title or not query:
        return False

    sanitized_query = sanitize_title(query)
    sanitized_title = sanitize_title(title)

    # Main title part of the query, excluding episode info.
    main_query_part = sanitized_query.split(r"s\d+e\d+")[0].strip()
    season_episode_pattern = re.compile(r"s\d+e\d+", re.IGNORECASE)
    has_season_episode = season_episode_pattern.search(sanitized_query)

    if strict:
        if has_season_episode:
            se_match = has_season_episode
            title_before_se = sanitized_title.split(se_match.group(0))[0].strip()
            title_without_year = re.sub(r"\b(?:19|20)\d{2}\b", "", title_before_se).strip()

            if sanitized_title == main_query_part:
                return True
            if title_before_se == main_query_part or title_without_year == main_query_part:
                return True

            # Series title must start with the exact query words followed by
            # episode info (possibly with a year in between).
            main_query_words = main_query_part.split()
            title_words = title_without_year.split()
            if len(title_words) > len(main_query_words):
                return False
            return title_words == main_query_words

        # Movie path: exact title, or title + year.
        year_match = re.search(r"\b(?:19|20)\d{2}\b", sanitized_query)
        query_year = year_match.group(0) if year_match else None
        query_without_year = re.sub(r"\b(?:19|20)\d{2}\b", "", sanitized_query).strip()
        title_without_year = re.sub(r"\b(?:19|20)\d{2}\b", "", sanitized_title).strip()

        if sanitized_title == sanitized_query:
            return True
        if query_year and title_without_year == query_without_year:
            return True
        return title_without_year == sanitized_query

    # Non-strict path.
    if has_season_episode:
        pattern = has_season_episode.group(0).lower()
        if pattern not in sanitized_title:
            return False
        name_words = [
            w
            for w in re.sub(season_episode_pattern, " ", sanitized_query).split()
            if len(w) > 2
        ]
        if not name_words:
            return True
        matching = sum(1 for w in name_words if _word_in_text(w, sanitized_title))
        return matching / len(name_words) >= 0.7

    query_words = sanitized_query.split()
    significant_words = [w for w in query_words if len(w) > 2]
    if not significant_words:
        return True
    matching = sum(1 for w in significant_words if _word_in_text(w, sanitized_title))
    return matching / len(significant_words) >= 0.7
