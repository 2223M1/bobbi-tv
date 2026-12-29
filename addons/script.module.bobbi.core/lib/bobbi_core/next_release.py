"""Prove one following release from actual metadata, never search labels alone.

This pure adapter neither fetches nor submits. The service supplies the frozen
verified current source and freshly fetched candidate metadata/catalog. Exactly
one anchored window target is returned to the existing durable preparation
queue; no recursion, quality-first substitution or cloud-ready flag is manufactured.
"""
import hashlib
from pathlib import PurePosixPath

from bobbi_core.catalog_identity import prove_work, release_context
from bobbi_core.episode_sequence import catalog_following, following, release_number, sequence_digest
from bobbi_core.release_names import specifications
from bobbi_core.source_intent import checked_body, checked_target_offset, verified_intents, mapped_family, select_episode


def episode_id(media):
    return 'tmdb:tv:{}:s{}:e{}'.format(media['tmdb_id'], media['season'], media['episode'])


def window_target(media, selection, offset, *, catalog=None):
    """A position in the admitted window, never a new anchor or a skipped gap."""
    offset = checked_target_offset(offset)
    work = selection['work_identity']
    if (work.get('provider') != 'tmdb' or work.get('kind') != 'tv'
            or type(work.get('id')) is not int or work['id'] != media['tmdb_id']):
        raise ValueError('Discovery anchor belongs to a different work')
    season, episode = media['season'], media['episode']
    window = following(season, episode, work)
    if offset > len(window):
        return None
    if catalog is not None and ('episode_sequence' in catalog or 'following' in work):
        # A legacy job may still name the same regular episode. It may never
        # override newer evidence of a gap, season boundary or an actual end.
        fresh = catalog_following(catalog, season, episode)
        if not fresh or fresh[:offset] != window[:offset]:
            return None
        if 'sequence_sha256' in work or 'release_number' in work:
            if (work.get('sequence_sha256') != sequence_digest(catalog)
                    or work.get('release_number') != release_number(catalog, season, episode)):
                return None
    season, episode = window[offset - 1]
    return dict(media, season=season, episode=episode)


def same_release(anchor, target, version, candidate_version, candidate_path):
    if specifications(anchor['selected']['torrent_path']) != specifications(candidate_path):
        return False
    if candidate_version == version:
        return True
    media = anchor['media']
    if (not media['season'] or target['season'] != media['season']
            or target['episode'] != media['episode'] + 1):
        return False
    from bobbi_core.episode_revision import compatible_pair
    return compatible_pair(PurePosixPath(anchor['selected']['torrent_path']).name,
                           PurePosixPath(candidate_path).name, media['season'], media['episode'],
                           version, candidate_version)


def verified_anchor(anchor, selection, catalog):
    media, selected, _ = checked_body(anchor)
    if media['kind'] != 'tv' or anchor['purpose'] != 'current':
        raise ValueError('Next discovery must be anchored to an actual current episode')
    expected = dict(id=selected['torrent_file_id'], path=selected['torrent_path'], length=selected['torrent_file_bytes'])
    if selection.get('file') != expected or selection.get('request_id') != anchor['request_id']:
        raise ValueError('Frozen current-source selection does not match anchor')
    proof = prove_work(media, expected['path'], catalog)
    old_work = selection.get('work_identity', {})
    if any(old_work.get(key) != proof[key] for key in ('provider', 'id', 'kind', 'matched_title', 'catalog_year')):
        raise ValueError('Current work identity changed')
    original_family = mapped_family(media, expected['path'], catalog)
    return media, original_family, proof


def verified_next(anchor, selection, metadata, account, destination, selector, catalog, target_offset=1):
    media, original_family, _ = verified_anchor(anchor, selection, catalog)
    next_media = window_target(media, selection, target_offset, catalog=catalog)
    if next_media is None:
        raise ValueError('No verified following episode at this position')
    source = metadata.get('hash', '')
    if (not isinstance(source, str) or len(source) != 40 or set(source) - set('0123456789abcdef')
            or source == anchor['selected']['source_info_hash']):
        raise ValueError('Fresh exact candidate hash required')
    pair = release_context(next_media, catalog) if next_media['season'] else None
    current_pair = release_context(media, catalog) if media['season'] else None
    if current_pair and 'following' not in selection['work_identity'] and (not pair or pair['season'] != current_pair['season']):
        raise ValueError('Next catalog episode crosses release season')
    # A different torrent must prove its own pack context. Neither the old
    # pack label nor the indexer's untrusted search title may supply it.
    next_media['release_title'] = metadata.get('title') or metadata.get('name') or media['title']
    chosen = select_episode(next_media, metadata, selector, catalog)
    request_body = dict(request_id=anchor['request_id'], purpose='next', media=next_media,
        selected=dict(source_info_hash=source, torrent_file_id=chosen['id'],
                      torrent_path=chosen['path'], torrent_file_bytes=chosen['length']))
    targets = verified_intents(request_body, metadata, account, destination, selector, catalog, include_next=False)
    original_key = hashlib.sha256(original_family.encode()).hexdigest()
    if (len(targets) != 1 or targets[0][0]['media_id'] != episode_id(next_media)
            or not same_release(anchor, next_media, original_key, targets[0][0]['version_key'], chosen['path'])):
        raise ValueError('Candidate is not the selected release family')
    return targets[0]
