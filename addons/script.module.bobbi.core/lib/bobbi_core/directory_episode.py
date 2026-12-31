"""Episode order for one admitted directory. No paths, URLs or credentials in the UI reference."""
from dataclasses import dataclass
import re
from unicodedata import normalize

from .filename_semantics import parse_filename
from .typed_ref import LibraryFile, digest, relative


_TITLE = re.compile(r'(?i)^(.*?)(?:[ ._-]+e(?:p)?[ ._-]*|[ ._-]*第)([0-9]{1,5})(?:话|話|集|回)?$')
_NUMBER = re.compile(r'(?i)^(.+?)[ ._-]+([0-9]{1,3})$')
_QUALITY = re.compile(r'(?i)(?:^|[ ._\[\]-])((?:2160|1080|720|480)p|[48]k|uhd|web[ ._-]?dl|blu[ ._-]?ray|'
                      r'remux|hdr(?:10)?|dovi|hevc|avc|[hx][ ._-]?26[45]|av1)(?=$|[ ._\[\]-])')
_CODEC = re.compile(r'(?i)(?:^|[ ._\[\]-])(hevc|avc|[xh][ ._-]?26[45]|av1)(?=$|[ ._\[\]-])')
_HEIGHT = re.compile(r'(?i)(?<!\w)(2160p|1080p|720p|480p|4k|8k|uhd)(?!\w)')
_MULTI = re.compile(r'(?i)E\d{1,5}\s*(?:[-~+&至]\s*(?:S\d+)?E?\d|E\d)|第\d+(?:集|话|話)?[-~+&至]\d')
_EXTRA = re.compile(r'(?i)(?:\b(?:sample|trailer|extras?|featurette|preview|commentary)\b|预告|花絮|样片)')


def _title(value):
    return ' '.join(re.findall(r'[^\W_]+', normalize('NFKC', value).casefold()))


@dataclass(frozen=True, slots=True)
class Episode:
    title: str
    season: int
    episode: int
    codec: str
    height: str

    @classmethod
    def read(cls, name):
        if not isinstance(name, str) or not 1 <= len(name) <= 1024 or re.search(r'[/\\|?:#]', name):
            return None
        stem = normalize('NFKC', name.rpartition('.')[0])
        if _MULTI.search(stem) or _EXTRA.search(stem):
            return None
        parsed = parse_filename(stem)
        if parsed.strong:
            pairs = parsed.episode_pairs()
            if len(pairs) != 1 or len(parsed.strong) != 1:
                return None
            season, episode = next(iter(pairs))
            if parsed.contradicts_episode(episode):
                return None
            marker = parsed.strong[0]
            title = stem[:marker.start()]
            # A second season/episode marker with another spelling is a pack.
            if _MULTI.search(stem) or parsed.explicit and any(
                    int(token['episode']) != episode for token in parsed.explicit):
                return None
        else:
            before = _QUALITY.split(stem, 1)[0].strip(' ._-[]')
            match = _TITLE.fullmatch(before) or _NUMBER.fullmatch(before)
            if not match:
                return None
            title, season, episode = match[1], 1, int(match[2])
        # Explicit work IDs in release names also fence remakes in one folder.
        tag = re.findall(r'(?i)[\[{]tmdb(?:id)?[- =:]+(?:(?:movie|tv)[- =:]+)?([1-9][0-9]{0,8})[}\]]', stem)
        if len(set(tag)) > 1:
            return None
        title = _title(title)
        if tag and title:
            title += ' tmdb ' + tag[0]
        if (not title or not any(c.isalpha() for c in title) or len(title) > 180
                or not 0 <= season <= 999 or not 1 <= episode <= 99999):
            return None
        codec = _CODEC.search(stem)
        codec = re.sub('[ ._-]', '', codec[1].lower()) if codec else ''
        codec = {'h265': 'hevc', 'x265': 'hevc', 'x264': 'avc', 'h264': 'avc'}.get(codec, codec)
        height = _HEIGHT.search(stem)
        height = height[1].lower() if height else ''
        return cls(title, season, episode, codec, {'4k':'2160p', 'uhd':'2160p', '8k':'4320p'}.get(height, height))


def bind(data):
    """Only a file-backed current scope may seed the bounded sibling search."""
    data.pop('_folder_series', None)
    account = data.get('_account') or {}
    if data.get('_pan_file'):
        from .file_ref import validate, SERVER_PROVIDERS
        try:
            ref = validate((data.get('_file_history') or {}).get('file_ref'))
        except (KeyError, ValueError, TypeError):
            return
        if ref['provider'] in SERVER_PROVIDERS or (ref['provider'], ref['account_id']) != (
                account.get('provider'), account.get('account_id')):
            return
        name, parent = ref['name'], ref['parent']
        domain = (ref['provider'], ref['account_id'], ref['namespace'], parent)
    elif LibraryFile.for_playback(data):
        try:
            path = relative(data.get('_directory_relative'))
        except ValueError:
            return
        parent, _, name = path.rpartition('/')
        domain = (account['source_id'], account['generation'], data['_owned_source']['provider'], parent)
    else:
        return
    episode = Episode.read(name)
    if episode:
        data.update(mode='tv', selection_policy='exact',
                    tv_data=dict(season=episode.season, episode=episode.episode),
                    _folder_series=digest(*domain, episode.title)[:16])
        return episode


def adjacent(anchor, rows, direction):
    """Choose nearest episode, then the same resolution and codec. Never guess an equal pair."""
    best = chosen = None
    coordinate = (anchor.season, anchor.episode)
    for name, ref in rows:
        other = Episode.read(name)
        if not other or other.title != anchor.title or (other.season == 0) != (anchor.season == 0):
            continue
        key = (other.season, other.episode)
        if (direction < 0 and key >= coordinate) or (direction > 0 and key <= coordinate):
            continue
        rank = (direction * other.season, direction * other.episode,
                other.height != anchor.height, other.codec != anchor.codec)
        if best is None or rank < best:
            best, chosen = rank, ref
        elif rank == best:
            chosen = None
    return chosen
