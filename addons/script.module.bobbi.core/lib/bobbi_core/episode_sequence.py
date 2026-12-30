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


def _matches(value, expected):
    return type(value) is int and value == expected


def _coordinate(season, episode):
    return _integer(season, 0) and _integer(episode)


def continuation_direction(current):
    direction = current.get('_continuation_direction', 1)
    if type(direction) is not int or direction not in (-1, 1):
        raise ValueError('Invalid episode direction')
    return direction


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
        if (isinstance(value, _Sequence) and _matches(catalog.get('id'), value.tmdb_id)
                and catalog.get('kind', 'tv') == 'tv' and catalog.get('provider', 'tmdb') == 'tmdb'):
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


def catalog_previous(catalog, season, episode):
    """Invert an actual link, never infer a boundary from the sorted coordinates."""
    sequence = _sequence(catalog)
    if sequence and _coordinate(season, episode):
        return next((pair for pair, target in sequence.links.items() if target == (season, episode)), None)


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
            if _matches(document.get('schema'), 1) and isinstance(document.get('orders'), dict):
                return document['orders']
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def has_release_order(tmdb_id):
    return str(tmdb_id) in _orders()


def _matches_order(record, regular, specials):
    """Pin the actual regular finale and every numbered extra to its episode ID."""
    if (not isinstance(record, dict) or not _matches(record.get('version'), 1)
            or not isinstance(record.get('sources'), list) or not record['sources']
            or not all(isinstance(s, str) and s.startswith('https://') for s in record['sources'])
            or not _integer(record.get('regular'))):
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
    if (not isinstance(page, dict) or not _matches(page.get('season_number'), season)
            or not _matches(page.get('show_id', identifier), identifier)
            or not isinstance(page.get('episodes'), list)
            or not 1 <= len(page['episodes']) <= count):
        return None
    if 'id' in page and not _integer(page['id'], high=999999999):
        return None
    if 'id' in summary:
        if not _integer(summary['id'], high=999999999):
            return None
        if 'id' in page:
            if page['id'] != summary['id']:
                return None
        elif page.get('_embedded') is not True or len(page['episodes']) != count:
            # Embedded TMDb pages may carry only the unrelated string _id.
            # Require the full set of show-bound rows from the same response.
            return None
    episodes, numbers = {}, set()
    for row in page['episodes']:
        if not isinstance(row, dict):
            return None
        episode, eid = row.get('episode_number'), row.get('id')
        if (not _matches(row.get('show_id'), identifier) or not _matches(row.get('season_number'), season)
                or not _integer(episode, high=count) or episode in numbers
                or not _integer(eid, high=999999999) or eid in seen):
            return None
        numbers.add(episode)
        seen.add(eid)
        if _aired(row.get('air_date'), today):
            episodes[episode] = eid
    return episodes


def _summaries(details):
    if not isinstance(details, dict) or not _integer(details.get('id'), high=999999999):
        return {}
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
    count = sum(s > 0 for s in summaries)
    if not count or not _matches(details.get('number_of_seasons', count), count):
        return {}
    return summaries


def absolute_group(details, listing):
    """Only a unique, show-listed absolute group can prove unscoped numbering.

    Disc, production, TV and story groups have different numbering contracts.
    """
    summaries = _summaries(details)
    if (set(summaries) != {0, 1} or not isinstance(listing, dict)
            or not _matches(listing.get('id'), details['id'])
            or not isinstance(listing.get('results'), list) or len(listing['results']) > 100):
        return None
    count = sum(row['episode_count'] for row in summaries.values())
    candidates = [row for row in listing['results'] if isinstance(row, dict)
                  and row.get('type') == 2 and row.get('episode_count') == count]
    if len(candidates) == 1:
        row = candidates[0]
        if (type(row['type']) is int and type(row['episode_count']) is int and _matches(row.get('group_count'), 1)
                and isinstance(row.get('id'), str) and re.fullmatch('[0-9a-f]{24}', row['id'])
                and sum(isinstance(r, dict) and r.get('id') == row['id'] for r in listing['results']) == 1):
            return row['id']


def absolute_rows(identifier, group_id, document):
    """Compact an already listed single-group order, preserving all real IDs."""
    if (not isinstance(document, dict) or document.get('id') != group_id
            or not _matches(document.get('type'), 2) or not _matches(document.get('group_count', 1), 1)
            or not isinstance(document.get('groups'), list)
            or len(document['groups']) != 1 or not isinstance(document['groups'][0], dict)):
        return ()
    episodes = document['groups'][0].get('episodes')
    if (not isinstance(episodes, list) or not 1 < len(episodes) <= 6000
            or not _matches(document.get('episode_count', len(episodes)), len(episodes))):
        return ()
    result = [None] * len(episodes)
    for row in episodes:
        if (not isinstance(row, dict) or not _matches(row.get('show_id'), identifier)
                or not _integer(row.get('order'), 0, len(episodes) - 1) or result[row['order']] is not None
                or not _coordinate(row.get('season_number'), row.get('episode_number'))
                or not _integer(row.get('id'), high=999999999)):
            return ()
        result[row['order']] = (row['season_number'], row['episode_number'], row['id'])
    return tuple(result)


def required_seasons(details, media, absolute=None):
    """Read the current page and only boundaries inside the original window."""
    season, episode = media.get('season'), media.get('episode')
    summaries = _summaries(details)
    if (not _coordinate(season, episode) or season not in summaries
            or details.get('id') != media.get('tmdb_id')):
        return ()
    if season in (0, 1) and (has_release_order(details['id']) or absolute):
        return tuple(n for n in (1, 0) if n in summaries)
    result = [season]
    for _ in range(2):
        if season == 0 or episode > summaries[season]['episode_count']:
            break
        if episode == summaries[season]['episode_count']:
            if season + 1 not in summaries:
                break
            season, episode = season + 1, 1
            result.append(season)
        else:
            episode += 1
    return tuple(result)


def build_sequence(details, pages, *, today=None, absolute=None):
    """Build only from unfiltered TV details and show-bound raw season pages.

    A truncated page may prove two individual neighbours, never a finale.
    A missing next page is distinct from a complete final season.
    """
    summaries = _summaries(details)
    if not summaries or not isinstance(pages, dict):
        return None
    identifier, today = details['id'], today or date.today()
    record = _orders().get(str(identifier))
    seasons, complete, seen = {}, set(), set()
    for season, summary in summaries.items():
        if season not in pages:
            continue
        page_ids = set()
        rows = _season_rows(identifier, summary, pages[season], today, page_ids)
        if rows is None:
            continue
        if not page_ids.isdisjoint(seen):
            return None
        seen.update(page_ids)
        if season == 1 and isinstance(record, dict) and _integer(record.get('regular')):
            # A contradictory listing cannot silently turn a verified special
            # into the next regular episode of this same edition.
            rows = {n: eid for n, eid in rows.items() if n <= record['regular']}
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
            elif (season == max(summaries) and details.get('in_production', False) is False
                  and details.get('status', 'Ended') in ('Ended', 'Canceled', 'Cancelled')
                  and details.get('next_episode_to_air') is None):
                links[season, episode] = None
    release, digest = (), None
    if record is not None or absolute is not None:
        # Missing or contradictory special evidence must not turn the regular
        # finale into a known end, nor turn it into a fictitious regular E+1.
        if 1 in complete:
            links.pop((1, len(seasons[1])), None)
        ids = tuple((s, e, seasons[s][e]) for s, e in coordinates)
        if (set(summaries) == complete == {0, 1}
                and (record is None or _matches_order(record, seasons[1], seasons[0]))
                and (absolute is None or absolute == ids)):
            release = coordinates
            links.update(zip(release, release[1:] + (None,)))
            digest = hashlib.sha256(json.dumps([identifier, ids], separators=(',', ':')).encode()).hexdigest()
    positions = {pair: i for i, pair in enumerate(release, 1)}
    return _Sequence(identifier, coordinates, seasons, links, release, positions, digest)
