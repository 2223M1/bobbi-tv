"""Filename evidence for live-action movie/TV lists; no provider or playback IO."""
import re
from functools import lru_cache
from bobbi_core.release_quality import release_quality as parse_release


# Search ranks the same public releases several times. Personal-directory
# filename parsing in bobbi_core deliberately retains no private names.
release_quality = lru_cache(maxsize=512)(parse_release)


def anime_context(context):
    return (context.get('mode') == 'anime' or context.get('media_kind') in
            ('anime_movie', 'anime_series') or 16 in (context.get('genre_ids') or []))


def cinema_quality_order(context):
    """Select the film release parser. Only navigation can freeze list order."""
    return context.get('mode') in ('movie', 'movies', 'tv') and not anime_context(context)


# Preserve explicit combined source claims (4K60fps) without interpreting
# digits embedded in unrelated names or claiming an actual output frame rate.
_JOINED_RATE = re.compile(r'(?<![a-z0-9])([48]k|(?:2160|1080|720)[pi])(?=(?:24|25|30|48|50|60|100|120)fps(?![a-z0-9]))', re.I)
_SPLIT = re.compile(r'[\W_]+')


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
