"""Conservative work identity from service-fetched catalog data, not UI labels."""
import hashlib
import json
from datetime import date as calendar_date
from pathlib import PurePosixPath
import re
import time
import unicodedata

from .filename_semantics import AUDIO_WITH_CHANNELS, WEB_PROVIDER, parse_filename

_RELEASE_YEAR = re.compile(r'(?:^|[ ._(\[])((?:19|20)\d{2})(?=$|[ ._)\]])')
_MOVIE_LABEL = re.compile(
    rf'(?i)(?<![^\W_])(?:{AUDIO_WITH_CHANNELS}|{WEB_PROVIDER}[ ._-]+web(?:-?dl|rip))(?![^\W_])')
# Release groups also sign encodes as -[GROUP.TLD]. Never strip a free
# bracketed phrase, a title token, or a contradiction with the catalogue.
_MOVIE_GROUP = re.compile(r'-(?:[A-Za-z0-9][A-Za-z0-9_-]{1,64}|\[[A-Za-z][A-Za-z0-9_-]{1,30}\.[A-Za-z]{2,3}\])$')
_POSSESSIVE = re.compile(r"(?<=[a-zA-Z])['’](?=[sS](?![^\W_]))")


def normalized(title):
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', title).casefold()))


def tv_title_keys(aliases):
    """Map complete spellings to normalized TV aliases. Exact spellings win."""
    names = {}
    for alias in aliases:
        if not isinstance(alias, str):
            continue
        key = normalized(alias)
        if not key:
            continue
        names[key] = key
        if "'" in alias or '’' in alias:
            joined, count = _POSSESSIVE.subn('', alias)
            if count:
                names.setdefault(normalized(joined), key)
    return names


def _same_name_shows(details, aliases, search, anime):
    """An announced live-action adaptation needn't invalidate an aired anime."""
    rows = search.get('results', [])
    if (search.get('total_pages', 1) > 1 or not isinstance(rows, list)
            or not all(isinstance(r, dict) for r in rows)):
        return True
    identifier = details['id']
    animated = (anime is True and details['first_air_date'] <= calendar_date.today().isoformat()
                and any(isinstance(g, dict) and g.get('id') == 16 for g in details.get('genres') or [])
                and any(r.get('id') == identifier and isinstance(r.get('genre_ids'), list)
                        and 16 in r['genre_ids'] for r in rows))
    names = tv_title_keys(aliases).keys()
    for row in rows:
        if row.get('id') == identifier or names.isdisjoint(tv_title_keys((row.get('name'),))):
            continue
        genres = row.get('genre_ids')
        if (animated and type(row.get('id')) is int and row['id'] > 0
                and row.get('first_air_date') == '' and isinstance(genres, list)
                and genres and all(type(i) is int and i > 0 for i in genres) and 16 not in genres):
            continue
        return True
    return False


def tv_season_years(details, tmdb_id):
    """Read unambiguous season dates from this exact work's existing details."""
    if (not isinstance(details, dict) or type(tmdb_id) is not int or tmdb_id <= 0
            or type(details.get('id')) is not int or details['id'] != tmdb_id
            or not isinstance(details.get('seasons'), list) or len(details['seasons']) > 100):
        return {}
    years, ambiguous = {}, set()
    for row in details['seasons']:
        if not isinstance(row, dict):
            continue
        season, dated = row.get('season_number'), row.get('air_date')
        if type(season) is not int or not 1 <= season <= 100000 or not isinstance(dated, str):
            continue
        try:
            if not re.fullmatch(r'[12][0-9]{3}-[0-9]{2}-[0-9]{2}', dated):
                continue
            year = calendar_date.fromisoformat(dated).year
        except ValueError:
            continue
        if season in years and years[season] != year:
            ambiguous.add(season)
        years[season] = year
    return {season: year for season, year in years.items() if season not in ambiguous}


def release_title(path, kind):
    name = PurePosixPath(path).stem
    # One leading release-group tag is conventional. Other title text, including
    # numbers and Movie/OVA/Part suffixes, is preserved for exact token matching.
    name = re.sub(r'^\[[^\[\]]{1,80}\][ ._-]*', '', name, count=1)
    if kind == 'tv':
        parsed = parse_filename(name)
        marker = min(parsed.markers, key=lambda match: match.start(), default=None)
        if not marker:
            raise ValueError('No exact episode marker separates work and release metadata')
        name = name[:marker.start()].strip(' ._-')
    # A movie year needs a title before it. Preserve leading digits in titles
    # such as 1917 and 2001: A Space Odyssey and still require a separate year.
    year_match = _RELEASE_YEAR.search(name, 1 if kind == 'movie' else 0)
    year = int(year_match[1]) if year_match else None
    if year_match:
        before, after = name[:year_match.start()], name[year_match.end():]
        if kind == 'tv':
            # Year is one token, not permission to discard an unknown Movie,
            # Part or another title between the year and episode marker.
            name = before + ' ' + after
        else:
            from .movie_identity import YEAR
            suffix = after.strip(' ._')
            # Check contradictions before a trailing -group can hide them.
            parsed = parse_filename(suffix)
            if YEAR.search(suffix) or parsed.strong or parsed.explicit:
                raise ValueError('Conflicting year or episode after movie title')
            # Keep DDP5.1/AAC5.1 and provider + WEB as complete technical
            # labels before normalization splits them into loose tokens.
            suffix = _MOVIE_LABEL.sub(' ', suffix)
            suffix = _MOVIE_GROUP.sub('', suffix)
            tokens = normalized(suffix).split()
            technical = re.compile(r'(?:\d{1,3}|(?:2160|1080|720|480)p|[48]k|uhd|bluray|blu|ray|bdrip|brrip|web|dl|webrip|'
                r'remux|hdr(?:10)?|dv|dovi|hevc|avc|[xh]26[45]|h|265|264|aac|dts|hd|ma|truehd|atmos|ddp?|flac|opus|'
                r'ac3|eac3|dual|audio|multi|proper|repack|extended|unrated|directors|cut|remastered|10bit|8bit|[0-9a-f]{8})')
            if any(not technical.fullmatch(token) for token in tokens):
                raise ValueError('Unknown title text after movie year')
            name = before
    elif kind == 'movie':
        raise ValueError('Movie release year is required to distinguish editions/remakes')
    title = normalized(name)
    if len(title.replace(' ', '')) < 2:
        raise ValueError('Short/empty release title remains unresolved')
    return title, year


def prove_work(media, path, catalog):
    if (not isinstance(catalog, dict) or catalog.get('provider') != 'tmdb'
            or catalog.get('id') != media['tmdb_id'] or catalog.get('kind') != media['kind']
            or not isinstance(catalog.get('aliases'), list) or not catalog['aliases']
            or not catalog.get('response_sha256') or type(catalog.get('year')) is not int):
        raise ValueError('Service-fetched catalog identity required')
    identity_path = path
    if media['kind'] == 'movie':
        # A library-manager IMDb annotation is packaging only when this same
        # service-fetched catalogue confirms it. Never erase arbitrary braces,
        # unknown IDs or title/edition text; the original file tuple is intact.
        name = PurePosixPath(path).name
        annotation = re.compile(r'(?i)(?<!\w)\{imdb-(tt[0-9]{7,10})\}(?!\w)')
        found = annotation.findall(name)
        if found:
            expected = catalog.get('imdb_id')
            if (not isinstance(expected, str) or not re.fullmatch(r'tt[0-9]{7,10}', expected)
                    or any(identifier.lower() != expected for identifier in found)):
                raise ValueError('Movie file external identity differs from the catalogue')
            identity_path = annotation.sub(' ', name)
    actual, year = release_title(identity_path, media['kind'])
    aliases = (tv_title_keys(catalog['aliases']) if media['kind'] == 'tv' else
               {normalized(name) for name in catalog['aliases'] if isinstance(name, str)})
    if actual not in aliases and media['kind'] == 'tv':
        pair = release_context(media, catalog)
        if not pair and media.get('season') in catalog.get('release_seasons', []):
            pair = {'season': media['season']}
        if pair:
            from bobbi_core.pack_parser import release_season_markers
            spans = release_season_markers(actual)
            # Remove only a trailing, independently proved season label; never
            # an arbitrary sequel/arc suffix or interior title substring.
            if len(spans) == 1:
                start, end, number = spans[0]
                if number == pair['season'] and not actual[end:].strip():
                    actual = actual[:start].strip()
    if actual not in aliases:
        raise ValueError('Actual torrent work title is not a complete trusted catalog alias')
    from bobbi_core.movie_years import accepted_years
    years = accepted_years(catalog.get('_movie_years'), media['tmdb_id'], catalog['year']) if media['kind'] == 'movie' else (catalog['year'],)
    if media['kind'] == 'tv':
        season_years = catalog.get('season_years')
        season_year = season_years.get(media.get('season')) if isinstance(season_years, dict) else None
        if type(season_year) is int and 1000 <= season_year <= 2999:
            years = tuple(set(years) | {season_year})
        canonical = aliases[actual]
        if actual != canonical:
            # Only the new possessive spelling needs this additional check.
            # Do not extend it to weak numbers or an unknown technical tail.
            from .episode_scope import release_scope
            from .torrent_episode_matching import _has_strong_match
            expected = release_context(media, catalog) or media
            filename = PurePosixPath(path).name
            if (not _has_strong_match(filename, expected['season'], expected['episode'])
                    or release_scope(filename, catalog['aliases'], expected['season'], years,
                                     allow_pack=False, filename=True) != 'matched'):
                raise ValueError('Unverified episode or work spelling')
            actual = canonical
    if year is not None and year not in years:
        raise ValueError('Release year identifies a different work')
    if catalog.get('ambiguous') and year is None:
        raise ValueError('Same-name works require a verified release year')
    proof = dict(provider='tmdb', id=catalog['id'], kind=catalog['kind'], matched_title=actual,
                 release_year=year, catalog_year=catalog['year'],
                 response_sha256=catalog['response_sha256'], expected_runtime=catalog.get('runtime_seconds', 0))
    if media['kind'] == 'tv' and 'episode_sequence' in catalog:
        from .episode_sequence import catalog_following, release_number, sequence_digest
        pair = media['season'], media['episode']
        window = catalog_following(catalog, *pair)
        if window is not None:
            proof['following'] = window
        number = release_number(catalog, *pair)
        if number is not None:
            proof.update(release_number=number, sequence_sha256=sequence_digest(catalog))
    return proof


def release_context(media, catalog):
    """Use only the service-fetched order; IPC cannot supply an order/binding."""
    from bobbi_core.episode_order import lookup, continuous_episode
    order = catalog.get('episode_order')
    if order is None:
        return None
    if (catalog.get('id') != media['tmdb_id'] or order.get('tmdb_id') != media['tmdb_id']
            or media['kind'] != 'tv'):
        raise ValueError('Foreign service episode order')
    if media['season'] == 0:
        from .episode_sequence import catalog_episode
        if catalog_episode(catalog, 0, media['episode']):
            return None  # Production season orders deliberately exclude specials.
    pair = lookup(order, media['season'], media['episode'])
    if pair is None:
        raise ValueError('Catalog episode absent from service episode order')
    pair['absolute_episode'] = continuous_episode(order, pair)
    return pair


def release_binding(media, catalog, source_hash):
    pair = release_context(media, catalog)
    if not pair:
        return None
    return dict(media_id='tmdb:' + str(media['tmdb_id']), season=pair['season'], episode=pair['episode'],
        absolute_episode=pair['absolute_episode'] or pair['episode'], source_info_hash=source_hash,
        provenance=('tmdb-continuous-order:' if pair['absolute_episode'] else 'tmdb-production-order:') + pair['provider_group'])


def _season_page(page, *, embedded):
    """Do not pin cast, images or translated text in the preparation cache."""
    if not isinstance(page, dict) or not isinstance(page.get('episodes'), list) or len(page['episodes']) > 3000:
        return None
    keys = ('show_id', 'season_number', 'episode_number', 'id', 'air_date')
    compact = {k: page[k] for k in ('id', 'season_number', 'show_id') if k in page}
    compact['_embedded'] = embedded  # Set by this request, never copied from the response body.
    compact['episodes'] = [{key: row.get(key) for key in keys} if isinstance(row, dict) else None
                           for row in page['episodes']]
    return compact


class Catalog:
    def __init__(self, session, api_key):
        if not isinstance(api_key, str) or not api_key:
            raise ValueError('Configured TMDb API key required')
        self.session, self.api_key = session, api_key
        self.cache = {}
        self._picker = None

    def _get(self, path, params):
        values = dict(params, api_key=self.api_key)
        url = 'https://api.themoviedb.org/3/' + path
        # Optional pages run on the existing preparation IO lane. A slow
        # neighbour must not consume the full work-identity request allowance.
        timeout, max_elapsed = ((1, 2), 3) if '/season/' in path else ((3.05, 8), 15)
        try:
            response = self.session.get(url, params=values, timeout=timeout, stream=True, allow_redirects=False)
        except OSError as error:
            # Some old boxes still point preparation at the retired local
            # relay. Only a connection failure there can use the same public
            # TMDB transport as the catalogue. Keep custom proxy policy intact.
            import requests
            if (not isinstance(error, requests.ConnectionError) or isinstance(error, requests.exceptions.SSLError)
                    or getattr(self.session, 'proxies', {}).get('https', '').rstrip('/') not in
                    ('http://127.0.0.1:17890', 'http://localhost:17890')):
                raise
            from urllib.parse import urlencode
            from .metadata_transport import MetadataError, fetch
            target = url + '?' + urlencode(values)
            end = time.monotonic() + timeout[1]
            try:
                reply = fetch(target, end)
            except MetadataError as failure:
                # The old relay is gone. Only retry an interrupted response
                # to this public GET, within its original time allowance.
                if failure.stage not in ('HEADERS', 'BODY', 'SHORT_READ') or end - time.monotonic() < 1:
                    raise
                reply = fetch(target, end)
            raw = reply['body']
            if reply['status'] != 200 or len(raw) > 1024 * 1024:
                raise ValueError('Catalog identity unavailable')
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        with response:
            if response.status_code != 200:
                raise ValueError('Catalog identity unavailable')
            raw = bytearray()
            started = time.monotonic()
            for block in response.iter_content(65536):
                if len(raw) + len(block) > 1024 * 1024 or time.monotonic() - started > max_elapsed:
                    raise ValueError('Catalog identity response budget exceeded')
                raw.extend(block)
        return json.loads(raw), hashlib.sha256(raw).hexdigest()

    def _with_sequence(self, media, result, context, appended=None):
        if context is None:
            return result
        from .episode_sequence import absolute_rows, build_sequence, has_release_order, required_seasons
        from .metadata_transport import MetadataError
        details, absolute = context['details'], context['absolute']
        group = context.get('group')
        if group:
            try:
                document, _ = self._get('tv/episode_group/' + group, {'language': 'en-US'})
                absolute = absolute_rows(details['id'], group, document)
                context.update(absolute=absolute, group=None)
            except (OSError, ValueError, MetadataError):
                if not has_release_order(details['id']):
                    absolute = ()  # A listed but unavailable order cannot prove the end.
        wanted = required_seasons(details, media, absolute)
        if wanted == context.get('scope'):
            return context['catalog']
        pages = {}
        for season in wanted:
            if season in context['pages']:
                pages[season] = context['pages'][season]
                continue
            key = 'season/{}'.format(season)
            embedded = appended is not None and key in appended
            if embedded:
                page = appended[key]
            else:
                try:
                    page, _ = self._get('tv/{}/{}'.format(details['id'], key), {'language': 'en-US'})
                except (OSError, ValueError, MetadataError):
                    break
            pages[season] = _season_page(page, embedded=embedded)
        sequence = build_sequence(details, pages, absolute=absolute)
        current = dict(result, episode_sequence=sequence, episode_sequence_pending=True)
        # Retain only the requested horizon. A timeout must not freeze missing
        # neighbours in the hour-long work cache or alter a prior projection.
        if sequence is not None:
            counts = {row['season_number']: row['episode_count'] for row in details['seasons']}
            context['pages'] = {s: pages[s] for s in sequence.seasons if len(pages[s]['episodes']) == counts[s]}
            if not context.get('group') and len(context['pages']) == len(wanted):
                current['episode_sequence_pending'] = False
                context.update(scope=wanted, catalog=current)
        return current

    def _tv_context(self, value, result, anime):
        from .episode_sequence import absolute_group
        identifier = result['id']
        summaries = value.get('seasons')
        if not isinstance(summaries, list) or len(summaries) > 100:
            summaries = []
        result['release_seasons'] = [row['season_number'] for row in summaries
            if isinstance(row, dict) and type(row.get('season_number')) is int and row['season_number'] > 0]
        result['season_years'] = tv_season_years(value, identifier)
        details = {k: value[k] for k in ('id', 'number_of_seasons', 'in_production', 'status') if k in value}
        if value.get('next_episode_to_air') is not None:
            details['next_episode_to_air'] = True
        details['seasons'] = [{k: row[k] for k in ('id', 'season_number', 'episode_count') if k in row}
                              if isinstance(row, dict) else None for row in summaries]
        listing = value.get('episode_groups')
        if isinstance(listing, dict) and isinstance(listing.get('results'), list):
            # An embedded subresource may omit its parent show ID. Never
            # overwrite a conflicting explicit one.
            listing = {'id': identifier, **listing}
            listing_digest = hashlib.sha256(json.dumps(listing, sort_keys=True).encode()).hexdigest()
        else:
            listing = None
        if anime and value.get('number_of_seasons') == 1:
            if not isinstance(listing, dict):
                listing, listing_digest = self._get('tv/{}/episode_groups'.format(identifier), {'language': 'en-US'})
            result['episode_order'] = self._production_order(identifier, listing)
            result['episode_order_listing_sha256'] = listing_digest
        return dict(details=details, pages={}, absolute=None, group=absolute_group(details, listing))

    def _production_order(self, identifier, listing):
        from .episode_order import validate_group
        if (not isinstance(listing, dict) or type(listing.get('id')) is not int
                or listing['id'] != identifier or not isinstance(listing.get('results'), list)):
            return None
        candidates = [row for row in listing['results'] if isinstance(row, dict) and row.get('type') in (6, 7)
            and type(row.get('group_count')) is int and 1 < row['group_count'] <= 100
            and type(row.get('episode_count')) is int and 1 < row['episode_count'] <= 3000]
        orders = {}
        if len(candidates) <= 2:
            for row in candidates:
                group_id = row.get('id', '')
                if not isinstance(group_id, str) or not re.fullmatch('[0-9a-f]{24}', group_id):
                    continue
                document, _ = self._get('tv/episode_group/' + group_id, {'language': 'en-US'})
                try:
                    order = validate_group(identifier, listing, document)
                except (ValueError, AttributeError, TypeError):
                    continue
                orders[order['digest']] = order
        return next(iter(orders.values())) if len(orders) == 1 else None

    @staticmethod
    def _target(media):
        return tuple(media.get(k) for k in ('kind', 'tmdb_id', 'season', 'episode', 'anime'))

    def prefetch(self, media):
        """Keep one picker proof on this account's IO lane, including partial season pages."""
        self._picker = None
        proof = self.lookup(media)
        self._picker = self._target(media), time.monotonic() + 30, proof

    def lookup(self, media):
        key = (media['kind'], media['tmdb_id'], bool(media.get('anime')), 1)
        if type(key[1]) is not int or key[1] <= 0:
            raise ValueError('Invalid catalog identity')
        if self._picker and self._picker[0] == self._target(media):
            _, expires, proof = self._picker
            self._picker = None
            if time.monotonic() < expires:
                # A missing adjacent season cannot delay this click a second
                # time. A later lookup can still retry the incomplete order.
                return proof
        found = self.cache.get(key)
        if found and time.monotonic() - found[0] < 3600:
            return self._with_sequence(media, found[1], found[2])
        kind, identifier = key[:2]
        append = 'alternative_titles,release_dates' if kind == 'movie' else 'alternative_titles,translations'
        season = media.get('season')
        if kind == 'tv' and type(season) is int and 0 <= season <= 100000:
            from .episode_sequence import has_release_order
            requested = (1, 0) if season in (0, 1) and has_release_order(identifier) else (season,)
            append += ',episode_groups' + ''.join(',season/{}'.format(s) for s in requested)
        try:
            value, digest = self._get('{}/{}'.format(kind, identifier), {'language': 'en-US', 'append_to_response': append})
        except (OSError, ValueError) as error:
            if kind != 'movie' and (',season/' not in append or isinstance(error, OSError)):
                raise
            # A large optional season or release history may exceed the same
            # byte budget. Preserve the original work-only proof in that case.
            fallback = 'alternative_titles' if kind == 'movie' else 'alternative_titles,translations'
            value, digest = self._get('{}/{}'.format(kind, identifier), {'language': 'en-US', 'append_to_response': fallback})
        if not isinstance(value, dict) or type(value.get('id')) is not int or value['id'] != identifier:
            raise ValueError('Catalog returned another identity')
        name_key, original_key, date_key = ('name', 'original_name', 'first_air_date') if kind == 'tv' else ('title', 'original_title', 'release_date')
        if kind == 'tv':
            from .episode_identity import catalog_names
            aliases = catalog_names(value)
        else:
            aliases = [value.get(name_key, ''), value.get(original_key, '')]
            alternatives = value.get('alternative_titles', {})
            aliases += [item.get('title', '') for item in alternatives.get('results', alternatives.get('titles', []))[:128]]
        aliases = list(dict.fromkeys(name for name in aliases if isinstance(name, str) and name.strip()))
        date = value.get(date_key, '')
        if not aliases or not re.match(r'\d{4}-\d{2}-\d{2}$', date):
            raise ValueError('Catalog lacks a canonical title/year')
        # Every movie already requires an explicit, verified year. A second
        # title search can only affect undated television filenames.
        ambiguous = True
        if kind == 'tv':
            matches, search_digest = self._get('search/tv', {'query': aliases[0], 'language': 'en-US', 'page': 1})
            ambiguous = _same_name_shows(value, aliases, matches, media.get('anime'))
            digest = hashlib.sha256((digest + search_digest).encode()).hexdigest()
        runtimes = value.get('episode_run_time', []) if kind == 'tv' else [value.get('runtime', 0)]
        runtime = min((number for number in runtimes if type(number) is int and number > 0), default=0) * 60
        result = dict(provider='tmdb', id=identifier, kind=kind, aliases=aliases, year=int(date[:4]),
                      ambiguous=ambiguous, response_sha256=digest, runtime_seconds=runtime)
        if kind == 'movie':
            from bobbi_core.movie_years import from_details
            result['_movie_years'] = from_details(value, identifier)
            imdb_id = value.get('imdb_id')
            if isinstance(imdb_id, str) and re.fullmatch(r'tt[0-9]{7,10}', imdb_id):
                result['imdb_id'] = imdb_id
        context = self._tv_context(value, result, media.get('anime')) if kind == 'tv' else None
        current = self._with_sequence(media, result, context, value)
        if kind == 'tv' and current['episode_sequence'] is None:
            return current  # Incomplete show details must be retried too.
        if len(self.cache) >= 128:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = time.monotonic(), result, context
        return current
