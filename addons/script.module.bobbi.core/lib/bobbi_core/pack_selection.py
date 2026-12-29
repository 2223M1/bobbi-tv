"""Shortlist real video rows from one checked file table.

The index is only a lexical filter. The exact selector, catalogue and release
checks still decide every returned file, including the already selected one.
"""
from collections import defaultdict
from pathlib import PurePosixPath
import unicodedata

from .filename_semantics import STRONG, WEAK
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
        self.releases = tuple(dict.fromkeys(text for text in
            (metadata.get('title'), metadata.get('name'), release_title) if isinstance(text, str) and text))
        self.explicit, self.unscoped = defaultdict(list), defaultdict(list)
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
                    self.unscoped[int(marker['episode'])].append(item)

    def candidates(self, season, episode, binding):
        rows = list(self.explicit.get((season, episode), ()))
        if season:
            numbers = {episode}
            if binding:
                numbers.add(binding['absolute_episode'])
            for number in numbers:
                rows.extend(self.unscoped.get(number, ()))
        return rows

    def special(self, episode, number):
        """Keep explicit S00Exx and independently numbered extras distinct.

        Bare local episode numbers are never consulted here. The regular
        selector deliberately allows explicitly identified special features
        in interactive playback. A menu cannot enter background preparation.
        """
        explicit = self.explicit.get((0, episode), ())
        released = self.unscoped.get(number, ()) if number else ()
        def playable(row):
            return not is_sample_or_trailer(row['path']) and not _regular_episode_extra(row['path'])
        strong = [row for row in explicit if playable(row)]
        weak = [row for row in released if playable(row)]
        if len(strong) + len(weak) != 1:
            raise ExactSelectionError('no_candidate' if self.empty else 'target_unresolved')
        return strong, weak

    def check_release(self, path, catalog, release_season, number, *, unscoped=False):
        """Use the release number only for packaging, never for catalogue IDs."""
        from .anime_range_candidates import covers_number, check_file_tail, _season_label
        from .episode_scope import check_episode_scope
        aliases, year = catalog['aliases'], catalog['year']
        parts = path.split('/')
        labels = self.releases + tuple(parts[:-1])
        if unscoped and any(_season_label(unicodedata.normalize('NFKC', text))
                            for text in labels + (parts[-1],)):
            raise ValueError('A scoped file cannot stand in for a continuous release number')
        packs = {text for text in set(labels) if covers_number(text, aliases, year, number)}
        releases = [text for text in self.releases if text not in packs]
        branch = '/'.join([text for text in parts[:-1] if text not in packs] + parts[-1:])
        check_episode_scope(branch, releases, aliases, release_season, year, episode=number,
                            range_episode=number, require_range=not packs)
        check_file_tail(path, year)


def same_release_directory(first, other):
    """A bare numbered extra needs the selected release in the same folder."""
    a, b = PurePosixPath(first), PurePosixPath(other)
    return a.parent == b.parent and a.suffix.casefold() == b.suffix.casefold()
