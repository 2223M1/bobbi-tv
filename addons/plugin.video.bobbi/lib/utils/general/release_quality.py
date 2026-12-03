"""Filename evidence for live-action movie/TV lists; no provider or playback IO."""
import re
from functools import lru_cache
from typing import NamedTuple


def anime_context(context):
    return (context.get('mode') == 'anime' or context.get('media_kind') in
            ('anime_movie', 'anime_series') or 16 in (context.get('genre_ids') or []))


def cinema_quality_order(context):
    return context.get('mode') in ('movie', 'movies', 'tv') and not anime_context(context)


# ASCII tag boundaries also recognize tags next to Chinese text; not substrings
# of longer codec names, groups or titles. "." is a separator, "+" meaningful.
def _tag(pattern):
    return re.compile(r'(?<![a-z0-9])(?:' + pattern + r')(?![a-z0-9])', re.I).search


_REMUX = _tag(r'(?:uhd\s*|bd\s*)?remux')
_DISC = _tag(r'blu\s*ray|bd(?:25|50|66|100)?|bdremux|bdmv|bdiso|uhdbd')
_STRUCTURE = _tag(r'bdmv|bdiso|bd(?:25|50|66|100)')
_COMPLETE = _tag(r'complete|full(?!\s*hd\b)(?:\s*disc)?|untouched')
_DISC_RIP = _tag(r'bd\s*rip|br\s*rip')
_WEBDL = _tag(r'web\s*(?:dl|download|mux)')
_WEBRIP = _tag(r'web\s*rip')
_WEB = _tag(r'web')
_WEB_RIP_ALIASES = _tag(r'web\s*dl\s*rip|hd\s*rip')
_UHD_RIP = _tag(r'uhd\s*rip')
_AMZN = _tag('amzn')
_HDTV = _tag(r'hdtv|pdtv|sat\s*rip|tv\s*rip|ppv\s*rip')
_DVD = _tag(r'dvd(?:[59]|rip|remux|r)?')
_DV = _tag(r'dv|dovi|dolby\s*vision|dvhe|dvh1|dv\s*p(?:5|7|8)(?:\s*1)?')
_HDR10 = _tag(r'hdr\s*10(?:\+|\s*plus)?')
_HDR = _tag(r'hdr|hlg|pq')
_HDR10_PLUS = _tag(r'hdr\s*10(?:\+|\s*plus)')
_HEVC = _tag(r'hevc|[hx]\s*265|ma10p')
_AVC = _tag(r'avc|[hx]\s*264|hi10p')
_AV1 = _tag(r'av1|av01')
_HLG = _tag('hlg')
_SDR = _tag(r'sdr')
# In dvhe.08.06, 06 is a LEVEL, not the HDR10 base-layer compatibility ID.
_P5 = _tag(r'(?:dvhe|dvh1)\s*0?5|(?:p(?:rofile)?\s*|dv\s*)0?5')
_P7 = _tag(r'(?:dvhe|dvh1)\s*0?7|(?:p(?:rofile)?\s*|dv\s*)0?7')
_P81 = _tag(r'(?:p(?:rofile)?\s*|dv\s*)0?8\s+1')
_LOW = _tag(r'cam(?:rip)?|hdcam|hdts|telesync|telecine|screener|scr|dvdscr|hdtsrip|tsrip')
_NO_HDR_BASE = _tag(r'(?:no|without|w/o)\s*hdr(?:\s*10)?(?:\s*fallback)?|dv\s*only')
_GENERATED = _tag(r'(?:fake|generated|converted)\s*(?:dv|dovi|hdr)|sdr\s*(?:to|2)\s*(?:dv|dovi|hdr)')
# Preserve explicit combined source claims (4K60fps) without interpreting
# digits embedded in unrelated names or claiming an actual output frame rate.
_JOINED_RATE = re.compile(r'(?<![a-z0-9])([48]k|(?:2160|1080|720)[pi])(?=(?:24|25|30|48|50|60|100|120)fps(?![a-z0-9]))', re.I)
_SPLIT = re.compile(r'[\W_]+')
_SEPARATORS = re.compile(r'[._\[\](){}\-/]+')
_ISO = re.compile(r'\.iso\s*$', re.I).search


class ReleaseQuality(NamedTuple):
    origin: int
    origin_label: str
    dynamic: int
    dynamic_label: str
    low: bool
    source_family: str
    codec: str
    hdr: str


def release_filename(title, context=None):
    """Pass movie release text or preserve anime title and release-group evidence."""
    if context and cinema_quality_order(context):
        return quality_text(title, context)
    if context and anime_context(context) and 'fps' in title.lower():
        return quality_text(title, context, keep_name=True)
    return title


def quality_text(title, context, *, keep_name=False):
    prefix, tail = split_release_name(title, context)
    return prefix + tail if keep_name or not prefix else tail.strip()


def split_release_name(title, context):
    # An exact leading catalogue name is not a release tag ("Cam", "Remux").
    # Split both the alias and filename using the same separators.
    aliases = [context.get(k) for k in ('original_title', 'title', 'query')]
    catalog = context.get('catalog_aliases')
    if isinstance(catalog, (tuple, list)):
        aliases.extend(catalog)
    for alias in sorted({s for s in aliases if isinstance(s, str) and s.strip()}, key=len, reverse=True):
        bits = tuple(filter(None, _SPLIT.split(alias)))
        if bits:
            match = _prefix(bits).match(title)
            if match:
                end = match.end()
                tail = _JOINED_RATE.sub(r'\1 ', title[end:])
                return title[:end], tail
            # Some public catalogs concatenate the known film name and the
            # release tag. Never guess the boundary inside an arbitrary word.
            compact = ''.join(bits)
            if len(compact) >= 3 and title[:len(compact)].casefold() == compact.casefold():
                tail = title[len(compact):]
                if _JOINED_RATE.match(tail):
                    return title[:len(compact)], ' ' + _JOINED_RATE.sub(r'\1 ', tail)
    return '', _JOINED_RATE.sub(r'\1 ', title)


@lru_cache(maxsize=64)
def _prefix(words):
    return re.compile(r'[\W_]*' + r'[\W_]+'.join(map(re.escape, words)) + r'(?=[\W_]|$)', re.I)


@lru_cache(maxsize=512)
def release_quality(title):
    text = _SEPARATORS.sub(' ', title).casefold()
    disc = bool(_DISC(text)) or '蓝光' in text or '藍光' in text
    remux = bool(_REMUX(text))
    # A WEB remux need not contain a Blu-ray video stream. ISO/MKV alone
    # doesn't establish a source; a Blu-ray-labelled disc image/structure does.
    if _WEBRIP(text):
        origin = (3, 'WEBRip', 'WEB_HD')
    elif _WEBDL(text):
        origin = (4, 'WEB-DL', 'WEB_HD')
    elif _DVD(text):
        origin = (1, 'DVD', 'DVD_TV_SAT')
    elif _STRUCTURE(text) or (disc and (_ISO(title) or _COMPLETE(text))) or '原盘' in text or '原盤' in text:
        origin = (7, '原盘', 'BLURAY_UHD') if disc or 'uhd' in text else (5, '原盘·来源未标', 'BLURAY_UHD')
    elif disc and remux:
        origin = (7, '蓝光 REMUX', 'BLURAY_UHD')
    elif _DISC_RIP(text):
        origin = (3, 'BDRip/BRRip', 'BLURAY_UHD')
    elif disc:
        origin = (6, '蓝光发行', 'BLURAY_UHD')
    elif _WEB(text):
        origin = (2, 'WEB·制式未标', 'WEB_HD')
    elif remux:
        origin = (5, 'REMUX·来源未标', 'BLURAY_UHD')
    elif _HDTV(text):
        origin = (2, '电视录制', 'DVD_TV_SAT')
    elif _WEB_RIP_ALIASES(text) or _AMZN(text):
        # Historical settings group; these labels alone cannot prove a WEB-DL.
        origin = (0, '', 'WEB_HD')
    elif _UHD_RIP(text):
        origin = (0, '', 'BLURAY_UHD')
    else:
        origin = (0, '', 'UNKNOWN')

    dv, hdr10 = bool(_DV(text)) or '杜比视界' in text or '杜比視界' in text, bool(_HDR10(text))
    hdr = ('DV' if dv else 'HDR10+' if _HDR10_PLUS(text) else 'HDR10' if hdr10
           else 'HDR' if _HDR(text) else '')
    codec = 'HEVC' if _HEVC(text) else 'H.264' if _AVC(text) else 'AV1' if _AV1(text) else ''
    if _GENERATED(text):
        dynamic = (0, '转换动态范围·待验')
    elif _SDR(text):
        dynamic = (0, 'SDR/混合标记' if dv or hdr10 or _HDR(text) else 'SDR')
    elif dv and (_P5(text) or _NO_HDR_BASE(text) or re.search(r'w/o\s*hdr', title, re.I)):
        dynamic = (2, '杜比视界 P5·无 HDR10 回退' if _P5(text) else '杜比视界·无 HDR10 回退标记')
    elif dv and (hdr10 or _P7(text) or _P81(text)):
        dynamic = (4, '杜比视界 + HDR10 底层标记')
    elif hdr10:
        dynamic = (3, hdr)
    elif dv:
        dynamic = (2, '杜比视界·HDR10 回退未标')
    elif _HDR(text):
        dynamic = (2, 'HLG' if _HLG(text) else 'HDR 标记')
    else:
        dynamic = (0, '')
    low = bool(_LOW(text)) or '枪版' in text or '槍版' in text
    return ReleaseQuality(*origin[:2], *dynamic, low, 'CAM_SCREENER' if low else origin[2], codec, hdr)
