"""Aired TMDb coordinates and independently evidenced release numbering.

Only the preparation service builds a sequence. Consumers see a window of
at most two coordinates, never a file locator or authority to start playback.
"""
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re


def _integer(value, low=1, high=100000):
    return type(value) is int and low <= value <= high


def _coordinate(season, episode):
    return _integer(season, 0) and _integer(episode)


def following(season, episode, evidence=None):
    """Read a projected window. Only legacy regular rows may use arithmetic."""
    if not _coordinate(season, episode) or (evidence is not None and not isinstance(evidence, dict)):
        raise ValueError('Invalid episode anchor')
    if evidence is None or 'following' not in evidence:
        return [[season, n] for n in (episode + 1, episode + 2) if season and _integer(n)]
    rows = evidence['following']
    if not isinstance(rows, list) or len(rows) > 2:
        raise ValueError('Invalid episode window')
    result = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2 or not _coordinate(*row):
            raise ValueError('Invalid episode coordinate')
        target, number = row
        if target == season:
            adjacent = number == episode + 1
        else:
            adjacent = season > 0 and target in (0, season + 1) and number == 1
        if not adjacent:
            raise ValueError('Nonadjacent episode')
        result.append([target, number])
        season, episode = target, number
    return result


@dataclass(frozen=True)
class _Sequence:
    tmdb_id: int
    coordinates: tuple
    seasons: dict
    links: dict
    release: tuple
    positions: dict
    digest: str


def _sequence(catalog):
    if isinstance(catalog, dict):
        value = catalog.get('episode_sequence')
        if (isinstance(value, _Sequence) and type(catalog.get('id')) is int
                and value.tmdb_id == catalog['id'] and catalog.get('kind', 'tv') == 'tv'):
            return value


def catalog_coordinates(catalog):
    """All independently verified aired episodes, including explicit specials."""
    sequence = _sequence(catalog)
    return sequence.coordinates if sequence else ()


def catalog_episode(catalog, season, episode):
    """None means no page evidence for this season, False an unavailable row."""
    sequence = _sequence(catalog)
    if sequence and _coordinate(season, episode) and season in sequence.seasons:
        return episode in sequence.seasons[season]


def catalog_following(catalog, season, episode):
    """None is unknown. A confirmed last episode alone returns an empty list."""
    sequence = _sequence(catalog)
    current = (season, episode)
    if not sequence or not _coordinate(*current) or current not in sequence.links:
        return None
    result = []
    for _ in range(2):
        current = sequence.links.get(current)
        if current is None:
            break
        result.append(list(current))
    return result


def release_number(catalog, season, episode):
    sequence = _sequence(catalog)
    if sequence and _coordinate(season, episode):
        return sequence.positions.get((season, episode))


def release_coordinate(catalog, number):
    sequence = _sequence(catalog)
    if sequence and _integer(number, high=len(sequence.release)):
        return sequence.release[number - 1]


def release_anchor(catalog):
    sequence = _sequence(catalog)
    if sequence and sequence.release:
        return 1, len(sequence.seasons[1])


def sequence_digest(catalog):
    sequence = _sequence(catalog)
    if sequence:
        return sequence.digest


@lru_cache(maxsize=1)
def _orders():
    path = Path(__file__).resolve().parents[2] / 'resources/cinema/release-orders.json'
    try:
        if path.stat().st_size <= 256 * 1024:
            document = json.loads(path.read_text(encoding='utf-8'))
            if (type(document.get('schema')) is int and document['schema'] == 1
                    and isinstance(document.get('orders'), dict)):
                return document['orders']
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def has_release_order(tmdb_id):
    return str(tmdb_id) in _orders()


def _matches_order(record, regular, specials):
    """Pin the actual regular finale and every numbered extra to its episode ID."""
    if not isinstance(record, dict) or not record.get('sources') or not _integer(record.get('regular')):
        return False
    count = record['regular']
    if count != len(regular) or not specials:
        return False
    anchor = record.get('anchor')
    rows = record.get('specials')
    if (anchor != [1, count, regular[count]] or not all(type(n) is int for n in anchor)
            or not isinstance(rows, list) or len(rows) != len(specials)):
        return False
    return all(row == [count + i, 0, i, specials[i]] and all(type(n) is int for n in row)
               for i, row in enumerate(rows, 1))


def _aired(value, today):
    try:
        return (isinstance(value, str) and re.fullmatch(r'[12][0-9]{3}-[0-9]{2}-[0-9]{2}', value)
                and date.fromisoformat(value) <= today)
    except ValueError:
        return False


def _season_rows(identifier, summary, page, today, seen):
    season, count = summary['season_number'], summary['episode_count']
    if (not isinstance(page, dict) or type(page.get('season_number')) is not int
            or page['season_number'] != season or not isinstance(page.get('episodes'), list)
            or not 1 <= len(page['episodes']) <= count):
        return None
    if 'id' in summary and (not _integer(summary['id'], high=999999999)
                            or type(page.get('id')) is not int or page['id'] != summary['id']):
        return None
    episodes, numbers = {}, set()
    for row in page['episodes']:
        if not isinstance(row, dict):
            return None
        episode, eid = row.get('episode_number'), row.get('id')
        if (type(row.get('show_id')) is not int or row['show_id'] != identifier
                or type(row.get('season_number')) is not int or row['season_number'] != season
                or not _integer(episode, high=count) or episode in numbers
                or not _integer(eid, high=999999999) or eid in seen):
            return None
        numbers.add(episode)
        seen.add(eid)
        if _aired(row.get('air_date'), today):
            episodes[episode] = eid
    return episodes


def _summaries(details):
    rows = details.get('seasons')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        return {}
    summaries = {}
    for row in rows:
        if not isinstance(row, dict) or not _integer(row.get('season_number'), 0):
            return {}
        season = row['season_number']
        if season in summaries or not _integer(row.get('episode_count'), 0, 3000):
            return {}
        summaries[season] = row
    count = len(summaries) - (0 in summaries)
    declared = details.get('number_of_seasons', count)
    if not _integer(declared) or declared != count:
        return {}
    return summaries


def build_sequence(details, pages, *, today=None):
    """Build only from unfiltered TV details and show-bound raw season pages.

    A truncated page may prove two individual neighbours, never a finale.
    A missing next page is distinct from a complete final season.
    """
    if (not isinstance(details, dict) or not _integer(details.get('id'), high=999999999)
            or not isinstance(pages, dict)):
        return None
    identifier, today = details['id'], today or date.today()
    summaries = _summaries(details)
    if not summaries:
        return None
    seasons, complete, seen = {}, set(), set()
    for season, summary in summaries.items():
        if season not in pages:
            continue
        rows = _season_rows(identifier, summary, pages[season], today, seen)
        if rows is None:
            return None
        seasons[season] = rows
        if len(rows) == summary['episode_count']:
            complete.add(season)
    coordinates = tuple((season, episode) for season in sorted(seasons, key=lambda n: (n == 0, n))
                        for episode in sorted(seasons[season]))
    links = {}
    for season, episode in coordinates:
        if season == 0:
            continue
        if episode + 1 in seasons[season]:
            links[season, episode] = (season, episode + 1)
        elif season in complete:
            if 1 in seasons.get(season + 1, {}):
                links[season, episode] = (season + 1, 1)
            elif season == max(summaries) and not details.get('in_production'):
                links[season, episode] = None
    release, digest = (), None
    if has_release_order(identifier):
        # Missing or contradictory special evidence must not turn the regular
        # finale into a known end, nor turn it into a fictitious regular E+1.
        if 1 in complete:
            links.pop((1, len(seasons[1])), None)
        if (set(summaries) == complete == {0, 1}
                and _matches_order(_orders()[str(identifier)], seasons[1], seasons[0])):
            release = coordinates
            links.update(zip(release, release[1:] + (None,)))
            ids = [(s, e, seasons[s][e]) for s, e in release]
            digest = hashlib.sha256(json.dumps([identifier, ids], separators=(',', ':')).encode()).hexdigest()
    positions = {pair: i for i, pair in enumerate(release, 1)}
    return _Sequence(identifier, coordinates, seasons, links, release, positions, digest)
