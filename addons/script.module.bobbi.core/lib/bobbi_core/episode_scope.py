"""Shared catalogue work/season/type boundary for TV cards and actual files.

Catalogue aliases are supplied by the ID-checked producer. Release text only
constrains that identity; it never supplies a new alias or a season mapping.
Unknown semantic words survive the closed metadata grammar.
"""
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from .catalog_identity import normalized, tv_title_keys
from .filename_semantics import PACK_RANGE_SEPARATOR, STRONG, WEB_PROVIDER, parse_filename
from .pack_parser import detect_pack_scope, release_season_markers
from .torrent_episode_matching import _release_season_contexts


_BONUS = re.compile(r'(?i)(?<![a-z0-9])(?:ova|oav|oad|ona|sp|specials?|extras?|bonus|'
    r'movie|film|ncop|nced|pv|cm)(?![a-z0-9])|剧场版|劇場版|特别篇|特別篇|番外|特典')
_RANGE = re.compile(r'(?i)(?<![a-z0-9])s0*([1-9]\d?)[ ._]*[-~–～][ ._]*s0*([1-9]\d?)(?![a-z0-9])')
_EP_RANGE = re.compile(r'(?i)(?<![a-z0-9])(?:全\s*)?(\d{1,3})' + PACK_RANGE_SEPARATOR +
                       r'(\d{1,3})(?:\s*[话話集])?(?!\d)')
_PACK = re.compile(r'(?i)\b(?:complete(?:\s+(?:tv\s+)?series|\s+collection)?|batch|collection|'
    r'full\s+series|all\s+seasons)\b|合集|全集|全')
_VIDEO_EXTENSION = re.compile(r'(?i)\.(?:3g2|3gp|asf|avc|avi|bivx|divx|dv|dvr-ms|evo|f4v|'
    r'fli|flv|h264|m2t|m2ts|m2v|m4v|mk3d|mkv|mov|mp4|mpeg|mpg|mts|nuv|ogm|ogv|pva|qt|'
    r'rcv|rec|rmvb|svq3|tp|trp|ts|ty|vc1|vdr|viv|vob|vp3|webm|wmv|xvid)$')
# DV/HDR can sit on either side of the provider. Keep the provider in its
# pre-WEB slot and leave all post-WEB words to the closed technical lexer.
_WEB_HDR = r'(?:(?:dv|dovi)[ .]+(?:hdr(?:10\+?)?[ .]+)?|hdr(?:10\+?)?[ .]+)'
_WEB_SPEC = (r"(?:2160|1080|720|576|480)[pi][ .]+(?:(?:8|10|12)-?bits?[ .]+)?"
             rf"(?:{WEB_PROVIDER}[ .]+{_WEB_HDR}?|{_WEB_HDR}(?:{WEB_PROVIDER}[ .]+)?)?"
             r"(?P<tech>web(?:[ .-]?dl|rip)?(?:[ .][a-z0-9. +-]{1,256})?)")
_WEB_SEASON = re.compile(_WEB_SPEC, re.I)
# A clock title needs both a real twelve-hour time and AM/PM. Bare numbers
# cannot disappear between an episode and its resolution.
_CLOCK_TITLE = r"(?:0?[1-9]|1[0-2])[: .][0-5][0-9][ .]+[ap][ .]?m[ .]+"
_WEB_EPISODE = re.compile(
    r"(?i)(?:[ .]*[-–—][ .]*|[ .]+)(?P<name>"
    r"(?:[a-z][a-z'’]{0,31}(?:[ .]*[-–—][ .]*|[ .]+)){0,16}|" + _CLOCK_TITLE + r")"
    r"(?P<spec>" + _WEB_SPEC + r")(?:\[(?P<group>[a-z]{1,16}(?: [a-z]{1,16}){0,3})\])?")
# Language and accessibility tags can precede quality and a WEB group.
# Keep these tokens out of episode prose and edition comparison.
_MULTI_WEB = re.compile(
    r'(?i)[ .]+(?:ad[ .]+)?multi[ .]+(?:vff[ .]+)?' + _WEB_SPEC)
_WEB_PREFIX = re.compile(r'(?i)^www\.[a-z][a-z0-9-]{0,61}\.[a-z]{2,12} +- +')
_SUFFIX_GROUP = re.compile(r'(?i)((?:2160|1080|720|576|480)[pi]|[xh][ .]?26[45]|hevc|avc|av1|'
                           r'flac|aac|e?ac3|dts|truehd|[1-8][ .][01])-([a-z0-9][a-z0-9_.-]{1,63})$')
# Only a complete WEB specification may end in these short group forms.
# WEB-DL itself never identifies a group or a common edition.
_WEB_GROUP = re.compile(r'(?i)(?<![a-z0-9])(web(?!-dl$)|hdr10\+)-([a-z]{2,16})$')
_SITE_TAG = re.compile(r'(?i)\[(tgx|btm|1337x\.to|[a-z]{2,32}\.[a-z]{2,4})\]$')
_WEB_QUALIFIER = re.compile(r'(?i)\b(?:season|saison|series|part|arc|cour|volume|edition|'
                            r'collection|complete|batch|samples?|trailers?|teasers?|menu|extended|uncut|dubbed|'
                            r'alternate|theatrical|version|deleted|outtakes?|bloopers?|'
                            r'remake|remastered|repack|proper|cut|preview|featurettes?|interviews?|'
                            r'behind[ .]+the[ .]+scenes|making[ .]+of|multi|vff)\b')
_EPISODE_TITLE = re.compile(r"(?i) - [a-z][a-z'’]{0,31}(?: [a-z][a-z'’]{0,31}){0,15}")


def _alias_patterns(aliases):
    # Work names are consumed before interpreting words such as Movie/Special.
    # Remaining text must still be metadata: a matching bilingual segment does
    # not erase another segment's sequel/arc name.
    # Work-level alternative titles sometimes also name a particular season
    # or special. When a complete base alias is present, do not erase that
    # additional scope merely because the longer string is also in TMDb.
    # A canonical name containing "Special" with no shorter base is unchanged.
    names = {normalized(a) for a in aliases if isinstance(a, str)} - {''}
    patterns = []
    for alias in sorted(names, key=len, reverse=True):
        qualified = False
        for base in names:
            if len(base) >= len(alias) or not alias.startswith(base):
                continue
            suffix = alias[len(base):]
            if not (suffix.startswith(' ') or (not base[-1].isascii() and not suffix[0].isascii())):
                continue
            if (_BONUS.search(suffix) or release_season_markers(suffix)
                    or re.search(r'(?i)\bseason\b|[季期]', suffix)):
                qualified = True
                break
        if qualified:
            continue
        pattern = r'(?<![a-z0-9])' + r'[\W_]*'.join(re.escape(t) for t in alias.split()) + r'(?![a-z0-9])'
        patterns.append(re.compile(pattern, re.I))
    return tuple(patterns)


_cached_alias_patterns = lru_cache(maxsize=128)(_alias_patterns)


def _consume_aliases(text, aliases):
    names = tuple(a for a in aliases if isinstance(a, str))
    # Reuse the immutable grammar, not an identity verdict. Changed aliases
    # get a new key; oversized/custom inputs keep the uncached behavior.
    bounded = len(names) <= 128 and all(type(a) is str and len(a) <= 512 for a in names)
    patterns = (_cached_alias_patterns if bounded else _alias_patterns)(names)
    found = False
    for pattern in patterns:
        text, count = pattern.subn(' ', text)
        found = found or bool(count)
    return text, found


def _web_match(pattern, text, start=0):
    group = _WEB_GROUP.search(text)
    if group and _WEB_QUALIFIER.search(group[2]):
        return None
    return pattern.fullmatch(text, start, group.end(1) if group else len(text))


def _web_technical(match):
    """Some listings replace all dots, including those in DDP5.1 and H.265."""
    from .anime_range_candidates import _technical
    if not match:
        return False
    tech = match['tech']
    return _technical('.'.join(tech.split()) if ' ' in tech else tech, None, web=True)


def _web_tail(text, marker):
    """Only recognize episode prose between SxxEyy and a complete WEB specification."""
    tail = _web_match(_WEB_EPISODE, text, marker.end())
    if not tail or _WEB_QUALIFIER.search(tail['name']):
        return None
    # A group directly attached to HDR10+ is distinct from an arbitrary
    # bracketed title, season, episode or bonus block elsewhere in the name.
    if tail['group'] and (not tail['tech'].lower().endswith('hdr10+')
                          or _WEB_QUALIFIER.search(tail['group'])):
        return None
    return tail if _web_technical(tail) else None


def _titled_episode(text, marker, original, aliases):
    if not marker[0].lower().startswith('s') or text[:marker.start()].strip(' ._-'):
        return False
    prefix, _, tail = original.partition(marker[0])
    if _web_tail(text, marker):
        return _consume_aliases(prefix, aliases)[1]
    # A bare episode title needs both separators and a whole work prefix.
    # Use the original tail so alias and year removal cannot hide a conflict.
    titled = (prefix.endswith(' - ') and tail == text[marker.end():]
              and _EPISODE_TITLE.fullmatch(tail) and not _WEB_QUALIFIER.search(tail))
    if not titled and not _web_technical(_web_match(_MULTI_WEB, text, marker.end())):
        return False
    # Match the entire prefix independently. A year was already checked above.
    prefix = normalized(prefix)
    names = tv_title_keys(aliases)
    work, _, year = prefix.rpartition(' ')
    return prefix in names or (work in names and bool(re.fullmatch(r'(?:19|20)\d{2}', year)))


def _web_container(text, basename):
    """Remove a packaging label only when the selected file corroborates it."""
    stem = basename.rsplit('.', 1)[0]
    prefix = _WEB_PREFIX.match(text)
    if prefix and text[prefix.end():] == stem and 'web' in stem.lower():
        return stem
    if text.endswith(')'):
        # A technical directory can repeat the file's explicit -Group as the
        # last word in parentheses. Do not discard an unrelated trailing word.
        head, _, tag = text[:-1].rpartition(' ')
        group = _SUFFIX_GROUP.search(stem) or _WEB_GROUP.search(stem)
        if (group and tag == group[2] and not _WEB_QUALIFIER.search(tag)
                and _WEB_SEASON.fullmatch(head.rpartition('(')[2])):
            return head + ')'


def _web_edition(path, season, episode):
    """Compare already proved pack files without changing either release key."""
    stem = path.stem
    group = _SUFFIX_GROUP.search(stem) or _WEB_GROUP.search(stem)
    if not group or _WEB_QUALIFIER.search(group[2]):
        return None
    marker = STRONG[0].search(stem)
    if not marker or not marker.start() or (int(marker['season']), int(marker['episode'])) != (season, episode):
        return None
    tail = _web_tail(stem[:group.end(1)], marker)
    if not tail or not tail['name'] or _BONUS.search(stem, marker.end()):
        return None
    return stem[:marker.start()].casefold(), path.name[tail.start('spec'):].casefold()


def same_web_edition(first, following, season, episode, target):
    """Only within one verified torrent and directory, with matching technical suffix and group."""
    if not season or first.parent != following.parent or 'web' not in first.name.lower():
        return False
    original = _web_edition(first, season, episode)
    return original is not None and original == _web_edition(following, season, target)


def _release_scope(title, aliases, season, year=None, allow_pack=True, filename=False):
    """Return matched/conflict/unknown without inventing a release identity."""
    from .anime_range_candidates import _season_label, _technical, _tokens
    if (not isinstance(title, str) or not 0 < len(title) <= 4096
            or type(season) is not int or not 0 <= season <= 100000
            or not aliases):
        return 'unknown'
    years = year if isinstance(year, tuple) else (() if year is None else (year,))
    if len(years) > 2 or any(type(y) is not int or not 1000 <= y <= 2999 for y in years):
        return 'unknown'
    text = unicodedata.normalize('NFKC', title).strip()
    if filename:
        # The caller has already restricted this to a real video-file row.
        text = text.rsplit('.', 1)[0] if '.' in text else text
    else:
        text = _VIDEO_EXTENSION.sub('', text)
    # Only a known site tag after a release group is packaging.
    site = _SITE_TAG.search(text)
    if site and not _BONUS.search(site[1]) and not _WEB_QUALIFIER.search(site[1]):
        stem = text[:site.start()].rstrip(' ')
        group = _SUFFIX_GROUP.search(stem) or _WEB_GROUP.search(stem)
        if group and '.' not in group[2] and not _WEB_QUALIFIER.search(group[2]):
            text = stem
    # A single conventional leading release group is not work evidence. Do not
    # discard a block containing a catalogue name plus an unknown qualifier.
    group = re.match(r'^\[([^\[\]]{1,100})\][ ._-]*', text)
    if group:
        _, named = _consume_aliases(group[1], aliases)
        if not named and not _BONUS.search(group[1]) and not _season_label(group[1]):
            text = text[group.end():]
    text = re.sub(r'^[★☆*\s]*(?:[1-9]|1[0-2]|[一二三四五六七八九十]{1,3})\s*月新番[★☆*\s]*', '', text, count=1)
    original = text
    text, named = _consume_aliases(text, aliases)
    # The width of a complete 1920×1080 token is not an asserted year.
    text = re.sub(r'(?i)(?<![a-z0-9])(\d{3,4})×(\d{3,4})(?![a-z0-9])', r'\1x\2', text)
    dated = re.compile(r'(?i)(?<![a-z0-9])((?:19|20)\d{2})(?![a-z0-9])')
    if years and any(int(match[1]) not in years for match in dated.finditer(text)):
        return 'conflict'
    text = dated.sub(' ', text)
    scope = detect_pack_scope(text, season)
    is_pack = bool(allow_pack and scope['is_pack'] and season in scope['pack_seasons'])
    # A covering pack can include separate bonus branches. The selected branch
    # is assessed independently below; a plain "S1 OVA" is still a conflict.
    if is_pack and '+' in text:
        branches = text.split('+')
        if all(_BONUS.search(branch) for branch in branches[1:]):
            text = branches[0]
    if season == 0:
        text = _BONUS.sub(' ', text)
        # Regular season markers start at one. Keep explicit S00E01 intact,
        # but accept the matching "Season 0" / S00 branch of a special.
        text = re.sub(r'(?i)(?<![a-z0-9])(?:season|s)[ ._-]*0{1,3}(?![a-z0-9]|[ ._-]*e\d)', ' ', text)
    if _BONUS.search(text):
        return 'conflict'
    if _release_season_contexts(text, season) - {season}:
        return 'conflict'
    def covering(match):
        first, last = int(match[1]), int(match[2])
        return ' ' if allow_pack and first <= season <= last and first < last else match[0]
    text = _RANGE.sub(covering, text)
    # Conventional suffix groups follow an explicit technical token. This is
    # packaging syntax only, never an alias or a season source. Unknown words
    # before the episode/technical boundary still remain unresolved.
    group = _SUFFIX_GROUP.search(text)
    if group:
        if parse_filename(group[2]).markers or re.search(r'(?i)\b(?:sample|trailer)\b', group[2]):
            return 'unknown'
        text = text[:group.end(1)]
    # A localized label (e.g. Saison 2) can survive the generic season check.
    # Preserve covering ranges above, but never downgrade a mismatch to unknown.
    season_spans = release_season_markers(text)
    if any(number != season for _, _, number in season_spans):
        return 'conflict'
    if allow_pack:
        # "Season 2 - 01" is a season followed by an episode, not an
        # episode range that may consume the season's numeric evidence.
        text = _EP_RANGE.sub(lambda match: match[0] if any(
            match.start() < end and match.end() > start
            for start, end, _ in season_spans) else ' ', text)
    # Reuse the existing exact episode grammar; it alone owns episode numbers.
    parsed = parse_filename(text)
    if any(int(marker['season']) != season for marker in parsed.strong):
        return 'conflict'
    if (season and named and len(parsed.strong) == 1 and not parsed.range_after(parsed.strong[0])
            and _titled_episode(text, parsed.strong[0], original, aliases)):
        return 'matched'
    spans = [(m.start(), m.end()) for m in parsed.markers]
    spans += [(start, end) for start, end, number in release_season_markers(text) if number == season]
    for start, end in sorted(set(spans), reverse=True):
        # The anime number matcher consumes "[01" but not "]". Strip the
        # matching closer too, otherwise the following technical blocks look
        # malformed even though the episode and work both match.
        if text[start:start+1] == '[' and text[end:end+1] == ']':
            end += 1
        text = text[:start] + ' ' * (end - start) + text[end:]
    if allow_pack:
        text = _PACK.sub(' ', text)
    text = re.sub(r'[\[【]\s*第\s*\d{1,3}\s*[話话集]\s*[\]】]', ' ', text)
    if re.search(r'(?i)\bseason\b|[季期]', text):
        return 'unknown'  # A symbolic season is not an independently mapped number.
    tokens = _tokens(text)
    if tokens is None:
        return 'unknown'
    for _, token, _ in tokens:
        # Retain the balanced closer in e.g. [FLAC(Jap,Eng) Sub(Jap,Eng)].
        token = re.sub(r'^[\W_]+|(?:[^\w)]|_)+$', '', token)
        if not token:
            continue
        if re.fullmatch(r'(?:19|20)\d{2}', token):
            if years and int(token) not in years:
                return 'conflict'
            continue
        token = re.sub(r'(?i)\b(dual|multi)[ ._-]+audio\b', r'\1-audio', token)
        token = re.sub(r'(?i)(?<![a-z0-9])(?:repack|proper|rerip)(?![a-z0-9])', ' ', token).strip(' ._-')
        if not token:
            continue
        if (allow_pack and named and season_spans and not parsed.markers
                and _web_technical(_web_match(_WEB_SEASON, token))):
            continue
        if not _technical(token, years[0] if years else None):
            return 'unknown'
    return 'matched' if named else 'context'


_cached_release_scope = lru_cache(maxsize=512)(_release_scope)
_active_screen_scope = ContextVar('catalog_release_scope', default=None)


class CatalogScreenScope:
    """Retain pure title classification across batches of one catalog search."""

    def __init__(self):
        self._memo = lru_cache(maxsize=2048)(_release_scope)

    @contextmanager
    def activate(self):
        # Publication can be called on an existing worker. Activate this
        # request's memo around each call, never in app-global settings.
        token = _active_screen_scope.set(self._memo)
        try:
            yield
        finally:
            _active_screen_scope.reset(token)


def release_scope(title, aliases, season, year=None, allow_pack=True, filename=False):
    """Reuse only the pure lexical projection, keyed by every input.

    Provider objects, account state, selected files and playback permission are
    never retained. A new title/alias/season/year/policy re-runs the same grammar.
    Keep custom or oversized input on the original uncached path.
    """
    # Snapshot a caller-owned list once; validate exactly the immutable values
    # used in the key, even if another worker later mutates the original list.
    names = tuple(aliases) if type(aliases) in (list, tuple) else aliases
    years = year if type(year) is tuple else (() if year is None else (year,))
    if (type(title) is str and 0 < len(title) <= 4096
            and type(names) is tuple and 0 < len(names) <= 128
            and all(type(alias) is str and len(alias) <= 512 for alias in names)
            and sum(map(len, names)) <= 8192
            and type(season) is int and 0 <= season <= 100000
            and len(years) <= 2 and all(type(y) is int and 1000 <= y <= 2999 for y in years)
            and type(allow_pack) is bool and type(filename) is bool):
        memo = _active_screen_scope.get() or _cached_release_scope
        return memo(title, names, season, years, allow_pack, filename)
    return _release_scope(title, names, season, year, allow_pack, filename)


def _single_episode_conflict(text, episode):
    """A single explicit SxEy/NxM label constrains the requested local episode.

    Bare numbers can follow a verified absolute order. A range or multiple
    labels belong to the pack and do not identify a single file on their own.
    """
    parsed = parse_filename(text)
    if len(parsed.strong) != 1:
        return False
    marker = parsed.strong[0]
    return (int(marker['episode']) != episode and not parsed.range_after(marker)
            and not _EP_RANGE.search(text) and not _RANGE.search(text))


def named_pack_range(text, aliases, season, year, number):
    """Check a plain named directory such as 'Series 01-16 Fin'."""
    residual, named = _consume_aliases(unicodedata.normalize('NFKC', text), aliases)
    ranges = list(_EP_RANGE.finditer(residual))
    return (named and len(ranges) == 1 and 1 <= int(ranges[0][1]) <= number <= int(ranges[0][2])
            and release_scope(text, aliases, season, year) == 'matched')


def check_episode_scope(path, releases, aliases, season, year=None, require_work=True, range_episode=None,
                        episode=None):
    """Check the selected file and every semantically relevant ancestor.

    Pure episode basenames may inherit a complete work alias from their
    selected release/branch. Only work, season or type-bearing parents constrain
    that identity; an unrelated Downloads/container name supplies no evidence.
    """
    if not isinstance(path, str) or not path or len(path) > 8192:
        raise ValueError('Actual selected episode path required')
    from .anime_range_candidates import _season_label
    parts = re.split(r'[/\\]', path)
    status = release_scope(parts[-1], aliases, season, year, allow_pack=False, filename=True)
    if status == 'conflict' or (require_work and status == 'unknown'):
        raise ValueError('Actual episode catalogue identity unresolved')
    if require_work and episode is not None:
        selected = parse_filename(parts[-1])
        if selected.strong and selected.contradicts_episode(episode):
            raise ValueError('Selected file names another episode or a combined release')
    if status == 'unknown' and not require_work:
        from .catalog_identity import release_title
        try:
            actual, _ = release_title(parts[-1], 'tv')
        except ValueError:
            actual = ''
        if (actual and actual not in {'video', 'episode', 'main', '正片'}
                and actual not in {normalized(alias) for alias in aliases}):
            raise ValueError('Named manual candidate differs from the catalogue work')
    work_matched = status == 'matched'
    inside_work_branch = False
    for index, text in enumerate(list(releases) + parts[:-1]):
        if not isinstance(text, str) or not text:
            continue
        context = release_scope(text, aliases, season, year)
        if context == 'unknown' and status == 'matched':
            label = _web_container(text, parts[-1])
            if label:
                context = release_scope(label, aliases, season, year)
        normalized_text = unicodedata.normalize('NFKC', text)
        residual, named = _consume_aliases(normalized_text, aliases)
        # A directory like "Series 01-16 Fin" declares a pack, even without
        # bracketed range tags. It must cover this episode and cannot name
        # another work, including on the sole-file fallback route.
        if range_episode is not None and any(
                context not in ('matched', 'context') or not 1 <= int(m[1]) <= range_episode <= int(m[2])
                for m in _EP_RANGE.finditer(residual)):
            raise ValueError('Pack does not cover the selected catalogue episode')
        scoped = bool(named or _season_label(normalized_text) or _BONUS.search(normalized_text)
                      or re.search(r'(?i)\bseason\b|[季期]', normalized_text))
        related = index < len(releases) or inside_work_branch or scoped
        if index >= len(releases) and scoped:
            inside_work_branch = True
        if related and episode is not None and _single_episode_conflict(residual, episode):
            raise ValueError('Selected release or directory names another episode')
        if related and (context == 'conflict' or (require_work and context == 'unknown')):
            raise ValueError('Selected release or directory contradicts the episode identity')
        work_matched = work_matched or context == 'matched'
    if require_work and not work_matched:
        raise ValueError('No complete catalogue work identity in the selected file branch')
