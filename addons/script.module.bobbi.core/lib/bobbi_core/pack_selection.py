"""Shortlist real video rows from one checked file table.

The index is only a lexical filter. The exact selector, catalogue and release
checks still decide every returned file, including the already selected one.
"""
from collections import defaultdict
from pathlib import PurePosixPath
import unicodedata

from .filename_semantics import STRONG, WEAK
from .torrent_episode_matching import _season_contexts
from .torrent_selection import ExactSelectionError, _regular_episode_extra, is_sample_or_trailer


def _first(patterns, name):
    for pattern in patterns:
        # Like parse_filename, do not interpret a leading [01] group as an episode.
        marker = pattern.search(name, 1 if pattern is WEAK[1] else 0)
        if marker:
            return marker


class PackFiles:
    """One bounded pass, retaining all competing versions under each marker."""
    def __init__(self, videos, metadata, release_title):
        self.titles = tuple(text for text in (metadata.get('title'), metadata.get('name'))
                            if isinstance(text, str) and text)
        self.releases = tuple(dict.fromkeys(self.titles + (release_title,)))
        self.explicit, self.weak = defaultdict(list), defaultdict(list)
        self.empty = not videos
        for item in videos:
            name = item['path'].rsplit('/', 1)[-1]
            # Every marker must later agree. One is enough to index the row.
            marker = _first(STRONG, name)
            if marker:
                key = int(marker['season']), int(marker['episode'])
                self.explicit[key].append(item)
            else:
                marker = _first(WEAK, name)
                if marker:
                    # A single season label can narrow the bucket. Covering
                    # ranges and conflicts still need the exact selector.
                    contexts = _season_contexts(item['path'])
                    season = next(iter(contexts)) if len(contexts) == 1 else None
                    self.weak[season, int(marker['episode'])].append(item)

    def candidates(self, season, episode, binding):
        strong = self.explicit.get((season, episode), [])
        numbers = {episode}
        if binding:
            numbers.add(binding['absolute_episode'])
        weak = [row for n in numbers for scope in (season, None)
                for row in self.weak.get((scope, n), ())]
        return strong, weak

    def special(self, episode, number):
        """Keep explicit S00Exx and independently numbered extras distinct.

        Bare local episode numbers are never consulted here. The regular
        selector deliberately allows explicitly identified special features
        in interactive playback. A menu cannot enter background preparation.
        """
        explicit = self.explicit.get((0, episode), ())
        released = self.weak.get((None, number), ()) if number else ()
        def playable(row):
            return not is_sample_or_trailer(row['path']) and not _regular_episode_extra(row['path'])
        strong = [row for row in explicit if playable(row)]
        weak = [row for row in released if playable(row)]
        if len(strong) + len(weak) != 1:
            raise ExactSelectionError('no_candidate' if self.empty else 'target_unresolved')
        return strong, weak

    def check_release(self, path, catalog, season, episode, number=None, *, unscoped=False):
        """Use the release number only for packaging, never for catalogue IDs."""
        from .anime_range_candidates import covers_number, check_file_tail, _season_label
        from .episode_scope import check_episode_scope, named_pack_range
        aliases, year = catalog['aliases'], catalog['year']
        parts = path.split('/')
        labels = self.releases + tuple(parts[:-1])
        if unscoped and any(_season_label(unicodedata.normalize('NFKC', text))
                            for text in labels + (parts[-1],)):
            raise ValueError('A scoped file cannot stand in for a continuous release number')
        packs = {text for text in set(labels) if number and covers_number(text, aliases, year, number)}
        # The client title may veto a conflict. It cannot be the only source
        # of a release range for an otherwise unnumbered catalogue special.
        if unscoped and not any(text in packs or named_pack_range(text, aliases, season, year, number)
                                for text in self.titles + tuple(parts[:-1])):
            raise ValueError('No matching release range in the actual file table')
        releases = [text for text in self.releases if text not in packs]
        branch = '/'.join([text for text in parts[:-1] if text not in packs] + parts[-1:])
        season_year = (catalog.get('season_years') or {}).get(season)
        years = (year, season_year) if season_year else year
        # Standard releases can retain episode prose or a group suffix:
        # prove_work already required the exact basename alias. Always reject
        # contradictory season, bonus, year or single-episode declarations.
        check_episode_scope(branch, releases, aliases, season, years, episode=episode,
                            require_work=not season or bool(number), range_episode=number)
        if unscoped:
            check_file_tail(path, year)


def same_release_directory(first, other):
    """A bare numbered extra needs the selected release in the same folder."""
    a, b = PurePosixPath(first), PurePosixPath(other)
    return a.parent == b.parent and a.suffix.casefold() == b.suffix.casefold()
