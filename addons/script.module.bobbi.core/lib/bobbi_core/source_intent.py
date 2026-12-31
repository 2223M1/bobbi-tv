"""Bind a normal exact-playback intent to freshly read torrent metadata.

The UI supplies a selection, never a verification flag. The service repeats
the same exact-selector contract over actual metadata before requesting any
cloud work. A trusted episode mapping is derived here, not copied from IPC.
"""
from collections import namedtuple
import hashlib
from itertools import chain
import json
from pathlib import PurePosixPath
import re

from bobbi_core.release_names import family, specifications
from bobbi_core.release_identity import bound_family
from bobbi_core.episode_identity import bind_selected_episode

VIDEO_SUFFIXES = {'.mkv', '.mp4', '.m4v', '.avi', '.ts', '.m2ts', '.mov', '.webm'}
NEXT_OFFSETS = (1, 2)
_Proof = namedtuple('_Proof', 'file family work')


class SourceIntentError(ValueError):
    """Local failure category. Never copy a file, release or upstream error."""
    def __init__(self, reason):
        super().__init__('SOURCE_INTENT_INVALID')
        self.reason = reason


def checked_target_offset(value):
    """A service-derived window position, never recursive next discovery."""
    if type(value) is not int or value not in NEXT_OFFSETS:
        raise ValueError('Following target must be within the current two-episode window')
    return value


def mapped_family(media, path, catalog):
    """Fingerprint a file only after exact selection; retain release variants."""
    from bobbi_core.catalog_identity import release_context
    name = PurePosixPath(path).name
    if media['season'] == 0:
        from .episode_sequence import catalog_episode, release_number
        if (media['tmdb_id'] != catalog.get('id') or media['kind'] != 'tv'
                or not catalog_episode(catalog, 0, media['episode'])):
            raise ValueError('Missing catalogue special')
        return bound_family(name, 0, media['episode'], release_number(catalog, 0, media['episode']))
    pair = release_context(media, catalog)
    season, episode = (pair['season'], pair['episode']) if pair else (media['season'], media['episode'])
    if pair and pair['absolute_episode'] and pair['absolute_episode'] != episode:
        from .episode_order import ambiguous_number
        from .filename_semantics import parse_filename
        parsed = parse_filename(name)
        if (not parsed.strong and parsed.markers
                and ambiguous_number(catalog['episode_order'], season, int(parsed.markers[0]['episode']))):
            raise ValueError('This release number names two catalogue episodes')
    try:
        return bound_family(name, season, episode)
    except ValueError:
        if not pair or not pair['absolute_episode']:
            raise
        return bound_family(name, season, episode, pair['absolute_episode'])


def checked_body(body):
    if not isinstance(body, dict) or set(body) != {'request_id', 'media', 'selected', 'purpose'}:
        raise ValueError('Unknown source-intent fields')
    if not isinstance(body['request_id'], str) or not re.fullmatch('[0-9a-f]{32}', body['request_id']):
        raise ValueError('Exact playback request identity required')
    if body['purpose'] not in ('current', 'next', 'manual', 'recommendation'):
        raise ValueError('Unknown preparation purpose')
    media, selected = body['media'], body['selected']
    _check_media(media)
    source_hash = _check_file(selected)
    return media, selected, source_hash


def _check_media(media):
    if not isinstance(media, dict) or set(media) != {'tmdb_id', 'kind', 'season', 'episode', 'anime', 'title', 'release_title'}:
        raise ValueError('Exact source catalog context required')
    if (type(media['tmdb_id']) is not int or media['tmdb_id'] <= 0 or media['kind'] not in {'movie', 'tv'}
            or type(media['anime']) is not bool):
        raise ValueError('Stable catalog identity required')
    for key in ('title', 'release_title'):
        if not isinstance(media[key], str) or not 1 <= len(media[key]) <= 1024 or '\x00' in media[key]:
            raise ValueError('Bounded title context required')
    if any(type(media[k]) is not int for k in ('season', 'episode')):
        raise ValueError('Integer episode identity required')
    if media['kind'] == 'tv' and (not 0 <= media['season'] <= 100000 or not 1 <= media['episode'] <= 100000):
        raise ValueError('Exact episode required')
    if media['kind'] == 'movie' and (media['season'] != 0 or media['episode'] != 0):
        raise ValueError('Movie cannot carry an episode')


def _check_file(selected):
    required = {'source_info_hash', 'torrent_file_id', 'torrent_path', 'torrent_file_bytes'}
    if not isinstance(selected, dict) or set(selected) != required:
        raise ValueError('Exact handoff file tuple required')
    source_hash = selected['source_info_hash']
    if not isinstance(source_hash, str) or not re.fullmatch('[0-9a-f]{40}', source_hash):
        raise ValueError('Normalized torrent hash required')
    if (type(selected['torrent_file_id']) is not int or selected['torrent_file_id'] < 0
            or type(selected['torrent_file_bytes']) is not int or selected['torrent_file_bytes'] <= 0
            or not isinstance(selected['torrent_path'], str) or not 1 <= len(selected['torrent_path']) <= 4096):
        raise ValueError('Exact positive file tuple required')
    return source_hash


def _file_table(metadata, source_hash):
    if (not isinstance(metadata, dict) or not isinstance(metadata.get('hash'), str)
            or metadata['hash'].lower() != source_hash):
        raise SourceIntentError('source_hash_mismatch')
    files = metadata.get('file_stats')
    if not isinstance(files, list) or not 1 <= len(files) <= 4096:
        raise SourceIntentError('file_table_invalid')
    seen_ids, seen_paths = set(), set()
    total, videos = 0, []
    for item in files:
        if not isinstance(item, dict):
            raise SourceIntentError('file_table_invalid')
        file_id, path, length = item.get('id'), item.get('path'), item.get('length')
        if type(file_id) is not int or file_id < 0 or type(length) is not int or length < 0:
            raise SourceIntentError('file_table_invalid')
        if (not isinstance(path, str) or not 1 <= len(path) <= 4096 or '\\' in path or '\x00' in path
                or PurePosixPath(path).is_absolute() or any(p in ('', '.', '..') for p in path.split('/'))
                or file_id in seen_ids or path in seen_paths):
            raise SourceIntentError('file_table_invalid')
        seen_ids.add(file_id)
        seen_paths.add(path)
        total += length
        if length and PurePosixPath(path).suffix.lower() in VIDEO_SUFFIXES:
            videos.append(dict(id=file_id, path=path, length=length))
    if total <= 0:
        raise SourceIntentError('file_table_invalid')
    return videos, total


def _version(release_family):
    return hashlib.sha256(release_family.encode('utf-8')).hexdigest()


def _media_id(media):
    if media['kind'] == 'movie':
        return 'tmdb:movie:{}'.format(media['tmdb_id'])
    return 'tmdb:tv:{}:s{}:e{}'.format(media['tmdb_id'], media['season'], media['episode'])


class _Source:
    """One service read of a release, with independent proof for each file."""

    def __init__(self, media, metadata, source_hash, selector, catalog):
        self.videos, self.total = _file_table(metadata, source_hash)
        self.source_hash, self.selector, self.catalog = source_hash, selector, catalog
        self.files = {item['id']: item for item in self.videos}
        self.title = ' '.join(str(text or '') for text in
                              (metadata.get('title'), metadata.get('name'), media['release_title']))
        self.tv = media['kind'] == 'tv'
        self.anchor = None
        self.anchor_checked = False
        if self.tv:
            from .pack_selection import PackFiles
            self.pack = PackFiles(self.videos, metadata, media['release_title'])

    def _choose(self, media, manual_file=None):
        from .catalog_identity import release_context, release_binding
        from .episode_sequence import catalog_episode, release_number
        from .torrent_selection import ExactSelectionError
        season, episode = media['season'], media['episode']
        known = catalog_episode(self.catalog, season, episode)
        if known is False or (season == 0 and not known):
            raise ExactSelectionError('target_unresolved')
        if season == 0:
            number = release_number(self.catalog, season, episode)
            strong, released = self.pack.special(episode, number)
            if released:
                # No new IPC binding or synthetic S01Exx. A bare number needs
                # the verified release and its regular anchor below.
                return released[0], number
            binding, weak = None, []
        else:
            try:
                pair = release_context(media, self.catalog)
            except ValueError:
                raise SourceIntentError('episode_order_unresolved') from None
            if pair:
                season, episode = pair['season'], pair['episode']
                binding = release_binding(media, self.catalog, self.source_hash)
            else:
                binding = bind_selected_episode({'tmdb_id': media['tmdb_id']},
                                                {'season': season, 'episode': episode}, self.source_hash)
            strong, weak = self.pack.candidates(season, episode, binding)
        if manual_file is not None:
            strong = [row for row in strong if row == manual_file]
            weak = [row for row in weak if row == manual_file]
        rows = strong + weak
        if not rows:
            raise ExactSelectionError('no_candidate' if self.pack.empty else 'target_unresolved')
        raw = json.dumps(binding) if binding else ''

        def exact(candidates):
            return self.selector(candidates, season, episode, self.title, self.source_hash, raw)

        chosen = exact(rows)
        # The interactive selector can rank explicit markers over weak ones.
        # Do not silently harvest a second edition of the same episode.
        if weak and chosen in strong:
            for other in weak:
                try:
                    alternative = exact([other])
                except ValueError:
                    continue
                if alternative == other:
                    raise ExactSelectionError('target_unresolved')
        return chosen, None

    def _check_numbered_special(self, media, item, number, release_family):
        from .episode_sequence import release_anchor, release_number
        from .pack_selection import same_release_directory
        season, episode = release_anchor(self.catalog)
        self.pack.check_release(item['path'], self.catalog, season, number, number, unscoped=True)
        if self.anchor is None:
            self.prove(dict(media, season=season, episode=episode))
        anchor = self.anchor.file
        if not self.anchor_checked:
            self.pack.check_release(anchor['path'], self.catalog, season, episode,
                                    release_number(self.catalog, season, episode), unscoped=True)
            self.anchor_checked = True
        if (anchor['id'] == item['id'] or release_family != self.anchor.family
                or not same_release_directory(anchor['path'], item['path'])
                or specifications(anchor['path']) != specifications(item['path'])):
            raise ValueError('Unverified release of a numbered special')

    def prove(self, media, expected=None, *, manual=False):
        from .catalog_identity import prove_work
        if self.tv:
            from .episode_sequence import release_anchor
            position = media['season'], media['episode']
            if expected is None and self.anchor and position == release_anchor(self.catalog):
                return self.anchor
            # A manually selected edition still needs the current pack's
            # episode markers, release scope and exact catalog checks.
            item, number = self._choose(media, expected if manual else None)
        elif manual and expected:
            from .torrent_selection import movie_candidates
            if expected not in movie_candidates(self.videos):
                raise SourceIntentError('selected_file_mismatch')
            item = expected
        else:
            item = self.selector(self.videos, '', '', self.title, self.source_hash, '')
        if (not isinstance(item, dict) or self.files.get(item.get('id')) != item
                or (expected is not None and item != expected)):
            raise SourceIntentError('selected_file_mismatch')
        try:
            work = prove_work(media, item['path'], self.catalog)
        except ValueError:
            # A generic file name can borrow the selected release title only
            # for one manually requested feature. Never derive an episode, an
            # automatic preparation or a sibling from an opaque file name.
            stem = PurePosixPath(item['path']).stem
            if (not manual or self.tv or len(self.videos) != 1 or
                    not re.fullmatch(r'(?i)(?:movie|video|film|main|[0-9]{1,6})', stem)):
                raise SourceIntentError('work_identity_unresolved') from None
            try:
                work = prove_work(media, media['release_title'] + '.mkv', self.catalog)
            except ValueError:
                raise SourceIntentError('work_identity_unresolved') from None
        try:
            release_family = (mapped_family(media, item['path'], self.catalog)
                              if self.tv else family(PurePosixPath(item['path']).name))
        except ValueError:
            raise SourceIntentError('release_family_unresolved') from None
        if not release_family:
            raise SourceIntentError('release_family_unresolved')
        proof = _Proof(item, release_family, work)
        if self.tv:
            if number is not None:
                self._check_numbered_special(media, item, number, release_family)
            elif not media['season'] or 'release_number' in work:
                self.pack.check_release(item['path'], self.catalog, *position, work.get('release_number'))
            elif self.catalog.get('episode_sequence') is not None:
                from .catalog_identity import release_context
                pair = release_context(media, self.catalog) or media
                self.pack.check_release(item['path'], self.catalog, pair['season'], pair['episode'])
            if position == release_anchor(self.catalog):
                self.anchor = proof
        return proof


def select_episode(media, metadata, selector, catalog):
    """Recheck a discovery candidate with the same rules as the selected file."""
    if not isinstance(media, dict) or media.get('kind') != 'tv':
        raise SourceIntentError('intent_invalid')
    return select_release_file(media, metadata, selector, catalog)


def select_release_file(media, metadata, selector, catalog, *, manual=False):
    """Select one proved movie or episode without granting publication rights."""
    _check_media(media)
    source = metadata.get('hash') if isinstance(metadata, dict) else None
    if not isinstance(source, str) or not re.fullmatch('[0-9a-f]{40}', source):
        raise SourceIntentError('intent_invalid')
    return _Source(media, metadata, source, selector, catalog).prove(media, manual=manual).file


def next_pack_file(media, metadata, selector, catalog, *, reverse=False):
    """Prove the adjacent member of a cloud-only pack without skipping gaps."""
    from .episode_sequence import catalog_previous, following
    from .pack_selection import same_release_directory
    source = _Source(media, metadata, metadata['hash'], selector, catalog)
    current = source.prove(media)
    position = media['season'], media['episode']
    if reverse:
        target = catalog_previous(catalog, *position)
        if not target:
            raise SourceIntentError('first_episode' if position == (1, 1) else 'order_unknown')
        season, episode = target
    else:
        order = following(*position, current.work)
        if not order:
            raise SourceIntentError('confirmed_end' if 'following' in current.work else 'order_unknown')
        season, episode = order[0]
    candidate = dict(media, season=season, episode=episode)
    successor = source.prove(candidate)
    first, second = current.file, successor.file
    if (first['id'] == second['id'] or not same_release_directory(first['path'], second['path'])
            or current.family != successor.family or specifications(first['path']) != specifications(second['path'])):
        return None
    return candidate, second


def _compatible(media, current, candidate, following, catalog, adjacent):
    first, original, _ = current
    item, release, _ = following
    a, b = PurePosixPath(first['path']), PurePosixPath(item['path'])
    if (a.suffix.casefold() != b.suffix.casefold()
            or specifications(first['path']) != specifications(item['path'])):
        return False
    if original == release:
        return True
    if media['season'] != candidate['season']:
        return False
    if adjacent:
        from .episode_revision import compatible_pair
        if compatible_pair(a.name, b.name, media['season'], media['episode'], _version(original), _version(release)):
            return True
    if a.parent == b.parent:
        from .episode_scope import same_web_edition
        if same_web_edition(a, b, media['season'], media['episode'], candidate['episode']):
            return True
        # Preparing an additional-track candidate is not autoplay permission.
        from .release_identity import audio_capsule_candidate
        return (mapped_family(media, audio_capsule_candidate(a.name), catalog)
                == mapped_family(candidate, audio_capsule_candidate(b.name), catalog))
    return False


def _targets(body, metadata, account, destination, selector, catalog, include_next, *, harvest=False,
             skip_media_ids=(), include_current=True):
    try:
        media, selected, source_hash = checked_body(body)
    except ValueError:
        raise SourceIntentError('intent_invalid') from None
    media = dict(media)
    purpose, request_id = body['purpose'], body['request_id']
    if not isinstance(catalog, dict):
        raise SourceIntentError('work_identity_unresolved')
    if harvest and catalog.get('episode_order') is not None:
        from .episode_order import IndexedOrder
        catalog = dict(catalog, episode_order=IndexedOrder(catalog['episode_order']))
    source = _Source(media, metadata, source_hash, selector, catalog)
    expected = dict(id=selected['torrent_file_id'], path=selected['torrent_path'], length=selected['torrent_file_bytes'])
    current = source.prove(media, expected, manual=purpose == 'manual' and not harvest)
    from .metadata_cache import file_table_digest
    table_digest = file_table_digest(metadata['file_stats'])

    def target(identity, proof, purpose):
        item, release, work = proof
        request = dict(provider='115', account=account, destination=destination, source_info_hash=source_hash,
                       media_id=identity, version_key=_version(release), bytes_required=source.total, purpose=purpose)
        identity_proof = dict(work)
        if 'following' in work:
            identity_proof['following'] = [pair[:] for pair in work['following']]
        selection = dict(file=dict(item), title=media['title'], release_title=PurePosixPath(item['path']).name,
                         anime=media['anime'], request_id=request_id, work_identity=identity_proof,
                         metadata_sha256=table_digest)
        return request, selection

    if include_current:
        yield target(_media_id(media), current, purpose)
    if not source.tv or not include_next or purpose not in ('current', 'manual'):
        return

    from .episode_sequence import catalog_coordinates, catalog_episode, following
    from .catalog_identity import release_context
    window = following(media['season'], media['episode'], current.work)
    positions = window
    if harvest:
        if not catalog_episode(catalog, media['season'], media['episode']):
            return
        positions = chain(window, catalog_coordinates(catalog))
    seen = set(skip_media_ids)
    seen.add(_media_id(media))
    used = {current.file['id']}
    legacy = not harvest and media['season'] and 'following' not in current.work
    original = release_context(media, catalog) if legacy else None
    for offset, (season, episode) in enumerate(positions, 1):
        candidate = dict(media, season=season, episode=episode)
        identity = _media_id(candidate)
        if identity in seen or (harvest and not catalog_episode(catalog, season, episode)):
            continue
        seen.add(identity)
        try:
            if original:
                pair = release_context(candidate, catalog)
                if not pair or original['season'] != pair['season']:
                    continue
            proof = source.prove(candidate)
            if proof.file['id'] in used or not _compatible(media, current, candidate, proof, catalog, offset == 1):
                continue
        except ValueError:
            # Never let a gap invalidate another independently verified row.
            continue
        used.add(proof.file['id'])
        yield target(identity, proof, 'next')


def verified_intents(body, metadata, account, destination, selector, catalog, include_next=True):
    """Preserve the handoff bound of the current row and at most two neighbours."""
    return list(_targets(body, metadata, account, destination, selector, catalog, include_next))


def iter_pack_intents(body, metadata, account, destination, selector, catalog, *, skip_media_ids=(),
                      include_current=False):
    """Reprove the original intent, then lazily yield neighbours and other aired files."""
    return _targets(body, metadata, account, destination, selector, catalog, True, harvest=True,
                    skip_media_ids=skip_media_ids, include_current=include_current)
