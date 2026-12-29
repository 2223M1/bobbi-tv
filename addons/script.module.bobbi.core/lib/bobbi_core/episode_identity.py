"""Conservative cached episode identity; never contact a provider while resolving."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re


def _number(value):
    if isinstance(value, bool) or not str(value).isdigit():
        return None
    result = int(value)
    return result if 1 <= result <= 999999999999 else None


def _range(value):
    match = re.fullmatch(r'([1-9][0-9]*)(?:-([1-9][0-9]*)?)?', value)
    if not match:
        return None
    start = int(match[1])
    # The provider defines a lone x as open-ended, not a singleton.
    end = int(match[2]) if match[2] else None
    return (start, end) if end is None or end >= start else None


def mapped_episode(mapping, tmdb_id, season, episode):
    """Accept only an unambiguous 1:1 regular AniDB mapping.

    Split/combined episodes, specials and competing identities fail closed.
    Unsupported ranges are not silently replaced with S1 assumptions.
    """
    tmdb_id, season, episode = map(_number, (tmdb_id, season, episode))
    if None in (tmdb_id, season, episode) or season > 100000 or episode > 100000 or not isinstance(mapping, dict):
        return None
    targets = mapping.get('tmdb_show:{}:s{}'.format(tmdb_id, season))
    if not isinstance(targets, dict):
        return None
    matches = set()
    for target, ranges in targets.items():
        if not re.fullmatch(r'anidb:[1-9][0-9]*:R', target) or not isinstance(ranges, dict):
            continue
        for source_range, target_range in ranges.items():
            source = _range(source_range) if isinstance(source_range, str) else None
            if not source or episode < source[0] or (source[1] is not None and episode > source[1]):
                continue
            destination = _range(target_range) if isinstance(target_range, str) else None
            if not destination:
                return None
            if (source[1] is None) != (destination[1] is None):
                return None
            if source[1] is not None and source[1] - source[0] != destination[1] - destination[0]:
                return None
            matches.add((target, destination[0] + episode - source[0]))
    return next(iter(matches))[1] if len(matches) == 1 else None


@lru_cache(maxsize=1)
def load_mappings():
    path = Path(__file__).resolve().parents[2] / 'resources/cinema/episode-mappings.json'
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return {}
        document = json.loads(path.read_text(encoding='utf-8'))
        if document.get('schema') != 1 or document.get('source_schema') != 'anibridge-v3':
            return {}
        return document.get('mappings', {})
    except (OSError, ValueError, AttributeError):
        return {}


def _mapped_identity(ids, tv_data, mappings=None):
    if not isinstance(ids, dict) or not isinstance(tv_data, dict):
        return None
    tmdb_id, season, episode = map(_number, (ids.get('tmdb_id'), tv_data.get('season'), tv_data.get('episode')))
    if None in (tmdb_id, season, episode):
        return None
    mapping = load_mappings() if mappings is None else mappings
    targets = mapping.get('tmdb_show:{}:s{}'.format(tmdb_id, season), {})
    absolute = mapped_episode(mapping, tmdb_id, season, episode)
    # A database mapping alone does not prove that an arbitrary release hash
    # belongs to a later cour. Keep offsets and multi-cour sources closed until
    # the preparation ledger also verifies the release's specific anime ID.
    if absolute is None or absolute != episode or season != 1 or len(targets) != 1:
        return None
    return {'media_id': 'tmdb:' + str(tmdb_id), 'season': season, 'episode': episode,
            'absolute_episode': absolute, 'provenance': 'anibridge-v3-anidb-regular'}


def bind_selected_episode(ids, tv_data, info_hash, mappings=None):
    if not isinstance(info_hash, str) or not re.fullmatch(r'[0-9a-fA-F]{40}', info_hash):
        return None
    proof = _mapped_identity(ids, tv_data, mappings)
    return dict(proof, source_info_hash=info_hash.lower()) if proof else None


def bind_catalog_episode(ids, tv_data, request_id, selection_identity, info_hash,
                         catalog, numbering=None):
    """Bind checked catalogue context to this selection, retaining its mapper.

    The optional numbering is an existing hash-bound AniDB/production-order
    proof. Without it the unchanged selector requires explicit season evidence.
    This envelope does not infer a later-season offset from a work alias.
    """
    from .torrent_selection import load_episode_binding
    if not isinstance(ids, dict) or not isinstance(tv_data, dict):
        return None
    identifier = _number(ids.get('tmdb_id'))
    season, episode = tv_data.get('season'), tv_data.get('episode')
    if (isinstance(season, bool) or not str(season).isdigit()
            or not 0 <= int(season) <= 100000 or _number(episode) is None
            or int(episode) > 100000):
        return None
    if (not isinstance(catalog, dict) or catalog.get('tmdb_id') != identifier
            or not identifier or not isinstance(catalog.get('aliases'), list)
            or not 1 <= len(catalog['aliases']) <= 16
            or any(not isinstance(a, str) or not 2 <= len(a) <= 128 or a.strip() != a
                   for a in catalog['aliases'])
            or len(set(catalog['aliases'])) != len(catalog['aliases'])
            or (catalog.get('year') is not None and (type(catalog['year']) is not int
                or not 1000 <= catalog['year'] <= 2999))):
        return None
    if (not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{32}', request_id)
            or not isinstance(selection_identity, str)
            or not re.fullmatch('(?:bt:[0-9a-f]{40}|transport:[0-9a-f]{64})', selection_identity)):
        raise ValueError('Current request and selected transport required')
    if selection_identity.startswith('bt:') and selection_identity != 'bt:' + str(info_hash).lower():
        raise ValueError('Catalogue handoff differs from the selected torrent hash')
    if numbering is not None:
        raw = json.dumps(numbering, ensure_ascii=False, separators=(',', ':'))
        numbering = load_episode_binding(raw, info_hash, season, episode)
        if numbering['media_id'] != 'tmdb:' + str(identifier):
            raise ValueError('Numbering belongs to another catalogue work')
    season_years = catalog.get('season_years') or {}
    if (not isinstance(season_years, dict) or len(season_years) > 100
            or any(type(s) is not int or not 1 <= s <= 100000 or type(y) is not int
                   or not 1000 <= y <= 2999 for s, y in season_years.items())):
        raise ValueError('Invalid cached season year context')
    value = dict(version=2, request_id=request_id, selection_identity=selection_identity,
        media_id='tmdb:' + str(identifier), season=int(season), episode=int(episode),
        catalog_aliases=list(catalog['aliases']), catalog_year=catalog.get('year'), numbering=numbering,
        catalog_season_year=season_years.get(int(season), catalog.get('year') if int(season) == 1 else None))
    while value['catalog_aliases'] and len(json.dumps(value, ensure_ascii=False).encode('utf-8')) > 2048:
        value['catalog_aliases'].pop()
    return value if value['catalog_aliases'] else None


def catalog_names(details):
    names = [details.get('name'), details.get('original_name')]
    translations = details.get('translations') or {}
    translations = translations.get('translations') if isinstance(translations, dict) else []
    translated = []
    for row in translations[:128] if isinstance(translations, list) else []:
        if isinstance(row, dict) and isinstance(row.get('data'), dict):
            translated.append(row['data'].get('name'))
    alternate = details.get('alternative_titles') or {}
    alternate = alternate.get('results') if isinstance(alternate, dict) else []
    alternatives = []
    for row in alternate[:128] if isinstance(alternate, list) else []:
        if isinstance(row, dict):
            kind = row.get('type')
            # Release basenames often use a catalogue's romanization instead
            # of any localized translation. Preserve that independent ID-bound
            # evidence before the 16-alias / downstream 2048-byte handoff caps.
            if isinstance(kind, str) and kind.casefold() in (
                    'romaji', 'romanized', 'romanised', 'romanization', 'romanisation', 'transliteration'):
                names.append(row.get('title'))
            else:
                alternatives.append(row.get('title'))
    # Neither a long translation list nor a long alternative-title list owns
    # every remaining slot. No provider/release title is admitted as evidence.
    for index in range(max(len(alternatives), len(translated))):
        if index < len(alternatives):
            names.append(alternatives[index])
        if index < len(translated):
            names.append(translated[index])
    return names


def catalog_identity(details, tmdb_id, *, season=None):
    """Extract title evidence only from an independently ID-checked TV detail."""
    if (not isinstance(details, dict) or _number(details.get('id')) != _number(tmdb_id)
            or _number(tmdb_id) is None):
        return None
    names = catalog_names(details)
    aliases = list(dict.fromkeys(name.strip() for name in names
        if isinstance(name, str) and 2 <= len(name.strip()) <= 128))
    if not aliases:
        return None
    # Keep an independently listed title for the selected season ahead of
    # unrelated translations. A season heading alone never adds a work alias.
    seasons = details.get('seasons')
    selected = _number(season)
    if selected and isinstance(seasons, list):
        for row in seasons:
            if (not isinstance(row, dict) or type(row.get('season_number')) is not int
                    or row['season_number'] != selected):
                continue
            title = row['name'].strip() if isinstance(row.get('name'), str) else None
            if title in aliases[2:]:
                aliases.remove(title)
                aliases.insert(2, title)
            break
    date = details.get('first_air_date')
    year = int(date[:4]) if isinstance(date, str) and re.fullmatch(r'[12][0-9]{3}-[0-9]{2}-[0-9]{2}', date) else None
    identity = dict(tmdb_id=_number(tmdb_id), aliases=aliases[:16], year=year)
    # An ended, single regular season can admit a candidate without asserting
    # an AniDB/absolute numbering map. The real file must still name SxxExx.
    regular = [row for row in seasons if isinstance(row, dict) and row.get('season_number') != 0] if isinstance(seasons, list) else []
    total = details.get('number_of_episodes')
    if (details.get('status') == 'Ended' and type(details.get('number_of_seasons')) is int
            and details['number_of_seasons'] == 1 and type(total) is int and 1 <= total <= 999
            and len(regular) == 1 and type(regular[0].get('season_number')) is int
            and regular[0]['season_number'] == 1 and type(regular[0].get('episode_count')) is int
            and regular[0]['episode_count'] == total and isinstance(details.get('genres'), list)
            and any(isinstance(g, dict) and g.get('id') == 16 for g in details['genres'])):
        identity['ended_anime_s1_count'] = total
    from .catalog_identity import tv_season_years
    years = tv_season_years(details, _number(tmdb_id))
    if years:
        identity['season_years'] = years
    return identity


def _transport_proof(ids, tv_data, request_id, selection_identity, mappings, catalog, candidate_scope=None):
    proof = _mapped_identity(ids, tv_data, mappings)
    if proof is None:
        return None
    if (not isinstance(catalog, dict) or catalog.get('tmdb_id') != _number(ids.get('tmdb_id'))
            or type(catalog.get('aliases')) is not list or not 1 <= len(catalog['aliases']) <= 16
            or any(not isinstance(name, str) or not 2 <= len(name) <= 128 or name.strip() != name
                   for name in catalog['aliases'])
            or len(set(catalog['aliases'])) != len(catalog['aliases'])
            or (catalog.get('year') is not None
                and (type(catalog['year']) is not int or not 1000 <= catalog['year'] <= 2999))):
        return None
    if candidate_scope not in (None, 'unscoped-range-v1'):
        raise ValueError('Unknown episode candidate scope')
    if candidate_scope and type(catalog.get('year')) is not int:
        return None
    identity_pattern = ('(?:transport:[0-9a-f]{64}|bt:[0-9a-f]{40})'
                        if candidate_scope else 'transport:[0-9a-f]{64}')
    if (not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{32}', request_id)
            or not isinstance(selection_identity, str)
            or not re.fullmatch(identity_pattern, selection_identity)):
        raise ValueError('Current request and selected transport required')
    key = 'tmdb_show:{}:s{}'.format(proof['media_id'].split(':')[1], proof['season'])
    evidence = json.dumps([key, mappings[key]], sort_keys=True, separators=(',', ':'))
    value = dict(proof, version=1, request_id=request_id, selection_identity=selection_identity,
                 mapping_sha256=hashlib.sha256(evidence.encode('utf-8')).hexdigest(),
                 catalog_aliases=list(catalog['aliases']), catalog_year=catalog.get('year'))
    if candidate_scope:
        value['candidate_scope'] = candidate_scope
    while len(json.dumps(value, ensure_ascii=False).encode('utf-8')) > 2048:
        value['catalog_aliases'].pop()
    return value if value['catalog_aliases'] else None


def bind_transport_episode(ids, tv_data, request_id, selection_identity, locator, mappings=None, catalog=None):
    """Carry a cached same-ID mapping until this selected URL yields its hash.

    This is not a hash-bound selector proof and cannot select a file on its own.
    The consumer must first verify torrent bytes and current playback ownership.
    """
    mapping = load_mappings() if mappings is None else mappings
    proof = _transport_proof(ids, tv_data, request_id, selection_identity, mapping, catalog)
    if proof is not None and (not isinstance(locator, str) or not locator
            or selection_identity != 'transport:' + hashlib.sha256(locator.encode('utf-8')).hexdigest()):
        raise ValueError('Episode handoff does not belong to the selected transport')
    return proof


def bind_catalog_range_episode(ids, tv_data, request_id, selection_identity, locator, info_hash,
                               mappings=None, catalog=None):
    """Restricted trusted-producer handoff, not a signed catalogue authority.

    Native ownership and verified content are independently checked by the
    consumer. Catalogue aliases/year come from the producer's checked cache.
    Missing evidence never produces a legacy or empty fallback for this route.
    """
    mapping = load_mappings() if mappings is None else mappings
    proof = _transport_proof(ids, tv_data, request_id, selection_identity, mapping, catalog,
                             candidate_scope='unscoped-range-v1')
    if proof is None:
        # No offset is invented. A positively identified, ended single-season
        # series may pass through the existing catalogue selector, which must
        # verify an explicit season AND episode in the actual filename.
        count = catalog.get('ended_anime_s1_count') if isinstance(catalog, dict) else None
        if (type(count) is not int or not 1 <= count <= 999 or not isinstance(tv_data, dict)
                or not isinstance(ids, dict) or _number(tv_data.get('season')) != 1
                or not 1 <= (_number(tv_data.get('episode')) or 0) <= count
                or 'tmdb_show:{}:s1'.format(catalog.get('tmdb_id')) in mapping
                or type(catalog.get('year')) is not int):
            raise ValueError('Catalogue, year and regular episode evidence required for this range')
        proof = bind_catalog_episode(ids, tv_data, request_id, selection_identity, info_hash, catalog)
        if not proof:
            raise ValueError('Catalogue range identity unavailable')
        proof.update(candidate_scope='catalog-s1-explicit-v1', regular_episode_count=count)

    if selection_identity.startswith('bt:'):
        if (not isinstance(info_hash, str) or not re.fullmatch('[0-9a-fA-F]{40}', info_hash)
                or selection_identity != 'bt:' + info_hash.lower()):
            raise ValueError('Range handoff must belong to the selected torrent hash')
    elif (not isinstance(locator, str) or not locator
            or selection_identity != 'transport:' + hashlib.sha256(locator.encode('utf-8')).hexdigest()):
        raise ValueError('Range handoff must belong to the selected transport')
    return proof


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate episode handoff field')
        value[key] = item
    return value


def resolve_episode_binding(raw, request_id, selection_identity, info_hash, season, episode, mappings=None):
    """Convert only a verified transport handoff to the existing hash proof.

    Callers must obtain selection_identity from validate_torrent_resolution,
    never from URL parameters. Legacy hash proofs remain checked by the selector.
    """
    if raw in ('', None):
        return raw
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 2048:
        raise ValueError('Bounded episode handoff required')
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError('Malformed episode handoff') from None
    if not isinstance(value, dict) or 'version' not in value:
        return raw
    if type(value.get('version')) is int and value['version'] == 2:
        media_id = value.get('media_id')
        if (not isinstance(media_id, str) or not re.fullmatch('tmdb:[1-9][0-9]{0,11}', media_id)
                or any(type(value.get(key)) is not int for key in ('season', 'episode'))):
            raise ValueError('Invalid catalogue episode handoff')
        catalog = dict(tmdb_id=int(media_id.split(':')[1]), aliases=value.get('catalog_aliases'),
                       year=value.get('catalog_year'))
        season_year = value.get('catalog_season_year')
        if season_year is not None:
            catalog['season_years'] = {value['season']: season_year}
        expected = bind_catalog_episode({'tmdb_id': catalog['tmdb_id']},
            dict(season=season, episode=episode), request_id, selection_identity, info_hash,
            catalog, value.get('numbering'))
        if expected is not None and value.get('candidate_scope') == 'catalog-s1-explicit-v1':
            count = value.get('regular_episode_count')
            if (type(count) is not int or not 1 <= value['episode'] <= count <= 999 or value['season'] != 1
                    or value.get('numbering') is not None or type(value.get('catalog_year')) is not int):
                raise ValueError('Invalid explicit-season range handoff')
            expected.update(candidate_scope='catalog-s1-explicit-v1', regular_episode_count=count)
        if expected is None or value != expected:
            raise ValueError('Catalogue episode handoff changed or belongs to another request')
        return json.dumps(value['numbering'], separators=(',', ':')) if value['numbering'] else ''
    if (type(value.get('version')) is not int or value['version'] != 1
            or not isinstance(value.get('media_id'), str)
            or not re.fullmatch('tmdb:[1-9][0-9]{0,11}', value['media_id'])
            or any(type(value.get(key)) is not int for key in ('season', 'episode', 'absolute_episode'))
            or value['season'] != _number(season) or value['episode'] != _number(episode)):
        raise ValueError('Invalid episode transport handoff')
    ids = {'tmdb_id': value['media_id'].split(':')[1]}
    tv_data = {'season': season, 'episode': episode}
    mapping = load_mappings() if mappings is None else mappings
    catalog = dict(tmdb_id=_number(ids['tmdb_id']), aliases=value.get('catalog_aliases'), year=value.get('catalog_year'))
    candidate_scope = value.get('candidate_scope')
    if candidate_scope not in (None, 'unscoped-range-v1'):
        raise ValueError('Unknown episode candidate scope')
    if candidate_scope and not isinstance(selection_identity, str):
        raise ValueError('Current selected transport required for this range')
    if candidate_scope and selection_identity.startswith('bt:') and (
            not isinstance(info_hash, str) or not re.fullmatch('[0-9a-fA-F]{40}', info_hash)
            or selection_identity != 'bt:' + info_hash.lower()):
        raise ValueError('Range handoff differs from the verified torrent hash')
    expected = _transport_proof(ids, tv_data, request_id, selection_identity, mapping, catalog,
                                 candidate_scope=candidate_scope)
    if expected is None or value != expected:
        raise ValueError('Episode handoff changed or belongs to another request')
    proof = bind_selected_episode(ids, tv_data, info_hash, mapping)
    if proof is None:
        raise ValueError('Verified torrent content hash required')
    return json.dumps(proof, ensure_ascii=False, separators=(',', ':'))


def check_transport_episode_file(raw, path, releases=(), require_work=True):
    """Check release, selected branch and basename after envelope validation.

    A legacy numbering proof is insufficient for automatic work verification.
    Its caller may offer the existing explicit, unverified manual-file route.
    """
    if raw in ('', None):
        raise ValueError('Catalogue episode identity is required for automatic selection')
    value = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(value, dict) or 'version' not in value:
        raise ValueError('Legacy numbering does not prove the selected catalogue work')
    from .episode_scope import check_episode_scope
    year = value['catalog_year']
    if value['version'] == 2:
        season_year = value.get('catalog_season_year')
        # Releases may use either the whole show's year or this season's year.
        # Preserve the existing unasserted-year path if this season is absent
        # from the checked cache; do not manufacture dates from release text.
        year = tuple(y for y in (year, season_year) if y is not None) if season_year is not None else None
    if value.get('candidate_scope') in ('unscoped-range-v1', 'catalog-s1-explicit-v1'):
        from .anime_range_candidates import eligible
        if value['candidate_scope'] == 'catalog-s1-explicit-v1' and require_work:
            name = re.split(r'[/\\]', path)[-1]
            markers = re.findall(r'(?i)(?<![a-z0-9])(?:s(\d+)[ ._-]*e(\d+)|(\d+)[ ._-]*x[ ._-]*(\d+))(?![a-z0-9])', name)
            if not markers or any((int(a or c), int(b or d)) != (1, value['episode']) for a,b,c,d in markers):
                raise ValueError('Unmapped range requires an explicit season and episode in the selected filename')
        series = dict(tmdb_id=int(value['media_id'].split(':')[1]), aliases=value['catalog_aliases'], year=value['catalog_year'])
        scope = dict(catalog=series, catalog_season=1, release_season=1, episode=value['episode'], genre_id=16)
        def regular_pack(title):
            return eligible(title, scope, value['season'], value['episode'])
        # Some groups repeat their exact pack-prefix tag just before the
        # filename CRC. It is packaging only for this already recognized pack.
        # A different/bonus suffix remains subject to the normal file check.
        from .episode_scope import _BONUS
        groups = {m[1] for title in releases if regular_pack(title)
                  for m in [re.match(r'^\[([A-Za-z]{1,12}-[A-Za-z]{1,12})\]', title)] if m and not _BONUS.search(m[1])}
        parts = re.split(r'[/\\]', path)
        for group in groups:
            parts[-1] = re.sub(r'\['+re.escape(group)+r'\](?=\[[0-9a-fA-F]{8}\]\.(?:mkv|mp4)$)', '', parts[-1])
        releases = [title for title in releases if not regular_pack(title)]
        path = '/'.join([part for part in parts[:-1] if not regular_pack(part)] + parts[-1:])
    check_episode_scope(path, releases, value['catalog_aliases'], value['season'],
                        year, require_work=require_work, episode=value['episode'],
                        range_episode=value['episode'] if 'candidate_scope' in value else None)
    if 'candidate_scope' in value:
        if value['candidate_scope'] not in ('unscoped-range-v1', 'catalog-s1-explicit-v1'):
            raise ValueError('Unknown episode candidate scope')
        from .anime_range_candidates import check_file_tail
        check_file_tail(path, value['catalog_year'])
