"""Join a playing file to one neighbour in the account's qualified snapshot.

The caller supplies an optional service receipt already bound to this request.
Only a verified row's own first link can identify its immediate successor.
"""
from dataclasses import dataclass
import re

from .episode_sequence import continuation_direction, following
from .file_evidence import PLAY_ONCE_EVIDENCE
from .source_candidates import _normalized_btih
from .video_context import checked_video, digest


def position(data):
    if not isinstance(data, dict) or data.get('mode') not in ('tv', 'anime', 'episode'):
        return None
    try:
        values = (data['ids']['tmdb_id'], data['tv_data']['season'], data['tv_data']['episode'])
        if not all(type(v) in (str, int) and re.fullmatch('0|[1-9][0-9]{0,8}', str(v)) for v in values):
            return None
        tmdb, season, episode = map(int, values)
        if tmdb and episode:
            return tmdb, season, episode
    except (KeyError, TypeError, ValueError):
        return None


def failed_step(handoff, reason, target=None):
    """Only a worker's private input carries an outcome back to its owner."""
    from .next_episode_summary import NextResolution
    current = handoff.media
    selection = None
    if reason in ('first_episode', 'confirmed_end'):
        outcome = 'confirmed_end'
    elif reason in ('cancelled', 'auth_required'):
        outcome = 'auth' if reason == 'auth_required' else 'cancelled'
    elif reason in ('offline', 'timeout', 'cloud_dependency_not_ready'):
        outcome = 'offline'
    elif target and reason in ('ambiguous', 'other_version'):
        outcome = 'needs_selection'
        selection = dict(mode=current['mode'], ids=dict(tmdb_id=current['ids']['tmdb_id']),
                         tv_data=dict(season=target[0], episode=target[1]))
    else:
        outcome = 'error'
    handoff.reply.reject(NextResolution(outcome, selection=selection, detail=reason))


def same_version(current, candidate):
    # Preserve the old mounted library's strict filename policy only there.
    from .release_names import family, specifications
    a, b = family(current), family(candidate)
    return bool(a and a == b and specifications(current) == specifications(candidate))


def _qualified(entry, media_id, account):
    if (entry.get('state') != 'qualified' or not entry.get('key')
            or entry.get('prepared_account', account) != account):
        return False
    digest(entry.get('prepared_source_info_hash'), 40)
    digest(entry.get('prepared_version_key'))
    if 'video_context' in entry:
        context = checked_video(entry['video_context'])
        if (not account or entry.get('prepared_account') != account
                or context['media_id'] != media_id or context['release_key'] != entry['prepared_version_key']
                or context['selected']['source_info_hash'] != entry['prepared_source_info_hash']
                or context['selected']['torrent_file_bytes'] != entry.get('bytes')):
            return False
    if 'prepared_qualification' in entry or 'following' in entry:
        digest(entry.get('prepared_qualification'))
    return 'following' not in entry or bool(entry.get('video_context'))


def _anchor(current, rows, index, media_id, source, proof):
    version = digest(current.get('prepared_version_key'))
    key = current.get('prepared_resource_id')
    matches = [entry for entry in rows if entry.get('prepared_source_info_hash') == source
               and entry.get('prepared_version_key') == version and (not key or entry.get('key') == key)]
    if len(matches) > 1 or (key and rows and not matches):
        raise ValueError('Ambiguous current prepared file')
    anchor = matches[0] if matches else None
    if anchor and not _qualified(anchor, media_id, index.get('account')):
        raise ValueError('Unqualified current file')
    context = checked_video(current['video_context']) if current.get('video_context') else None
    if proof:
        if context and context != proof['anchor']:
            raise ValueError('Current service file changed')
        context = checked_video(proof['anchor'])
    if context:
        selected = context['selected']
        if (context['media_id'] != media_id or context['release_key'] != version
                or selected['source_info_hash'] != source
                or anchor and anchor.get('video_context') != context):
            raise ValueError('Current prepared identity changed')
        if current.get('_torrent'):
            file = current['_torrent']['file']
            if (current['_torrent']['info_hash'] != source or file['id'] != selected['torrent_file_id']
                    or file['path'] != selected['torrent_path'] or file['length'] != selected['torrent_file_bytes']):
                raise ValueError('Current torrent file changed')
    local = (current.get('resolved_backend') == 'local_torrserver' and current.get('_torrent')
             and current.get('file_evidence') == 'AUTO_VERIFIED_FILE')
    if not proof and (context or index.get('prepared_schema') or rows) and not (anchor and (key or local) and context):
        raise ValueError('Missing current prepared binding')
    if anchor and key and current.get('url'):
        from .prepared_transport import checked_url
        url = current['url']
        if url != index['mount_root'] + anchor['path']:
            checked_url(url)  # An HTTP receipt need not expose a mounted path.
    return anchor


def different_file(first, second):
    """A pack cannot bind one file ID or path to two catalogue episodes."""
    return (first['source_info_hash'] != second['source_info_hash']
            or (first['torrent_file_id'] != second['torrent_file_id']
                and first['torrent_path'] != second['torrent_path']))


def _compatible(current, anchor, entry, reverse):
    version = current.get('prepared_version_key')
    if entry.get('state') == 'qualified' and entry.get('prepared_version_key') == version:
        return True
    if not anchor:
        return False
    from .episode_revision import qualified_next
    from .pack_media_equivalence import compatible_next
    if reverse:
        anchor, entry = entry, anchor
    return qualified_next(anchor, entry) or compatible_next(anchor, entry)


def _precedes(entry, season, episode, order):
    # A row two positions back can also mention this episode. Require its first
    # edge and check any overlap between the two independently verified windows.
    if not entry.get('following') or entry['following'][0] != [season, episode]:
        return False
    incoming = following(entry['season'], entry['episode'], entry)
    return len(incoming) == 1 or order is None or incoming[1:] == order[:1]


@dataclass(frozen=True)
class EpisodeStep:
    order: list | None  # Missing is legacy/unknown. Only an explicit [] is terminal.
    target: tuple | None
    cloud: dict | None = None
    ambiguous: bool = False
    choices: tuple = ()  # Qualified rows for one coordinate, local to this read.


def _legacy_step(current, index, rows, season, episode):
    """An old mounted library may only offer a sibling of its own current file."""
    from .preparation import scope_path
    from .prepared_index import MOUNT_ROOT
    if (index.get('mount_root') != MOUNT_ROOT or index.get('prepared_schema')
            or current.get('prepared_resource_id') or current.get('prepared_version_key')):
        return None
    window = following(season, episode)
    if not window:
        return None
    target = tuple(window[0])
    legacy = [row for row in rows if row.get('state') != 'qualified' and not row.get('video_context')]
    anchors = [row for row in legacy if (row.get('season'), row.get('episode')) == (season, episode)
               and current.get('url') == MOUNT_ROOT + scope_path(row['path'])
               and current.get('source_title') == row.get('title')]
    if len(anchors) != 1:
        return None
    first = anchors[0]
    candidates = [row for row in legacy if (row.get('season'), row.get('episode')) == target
                  and row['path'] != first['path']
                  and scope_path(row['path']).rpartition('/')[0] == first['path'].rpartition('/')[0]
                  and same_version(first['title'], row['title'])]
    return EpisodeStep(None, target, candidates[0]) if len(candidates) == 1 else None


def episode_step(current, index, *, proof=None, same_pack_only=False, direction=None):
    """Resolve once for both transports. Never skip an unavailable first target."""
    point = position(current)
    if (not point or current.get('file_evidence') in PLAY_ONCE_EVIDENCE
            or current.get('_mounted_path') or current.get('_pan_file')):
        return None
    tmdb, season, episode = point
    reverse = continuation_direction(direction) < 0
    rows = [entry for title in index.get('titles', []) if title.get('kind') == 'tv'
            and str(title.get('tmdb_id')) == str(tmdb) for entry in title.get('sources', [])]
    if current.get('selection_policy') != 'exact':
        return None if direction is not None else _legacy_step(current, index, rows, season, episode)
    source = _normalized_btih(current.get('prepared_source_info_hash') or current.get('info_hash'))
    if not source or index.get('account_scope', current.get('_account')) != current.get('_account'):
        return None
    if proof and index.get('account', proof['account']) != proof['account']:
        return None
    media_id = 'tmdb:tv:{}:s{}:e{}'.format(tmdb, season, episode)
    anchors = [row for row in rows if (row.get('season'), row.get('episode')) == (season, episode)]
    anchor = _anchor(current, anchors, index, media_id, source, proof)
    orders = [following(season, episode, record) for record in (anchor, proof) if record and 'following' in record]
    if len(orders) == 2 and orders[0] != orders[1]:
        raise ValueError('Conflicting episode order')
    order = orders[0] if orders else None
    target = None
    if not reverse:
        if order is None and direction is not None:
            return EpisodeStep(None, None)
        targets = order if order is not None else following(season, episode)
        if not targets:
            return EpisodeStep(order, None)
        target = tuple(targets[0])
    parent = (anchor['path'] if anchor else str(current.get('url', '')).removeprefix(index.get('mount_root', '')))
    parent = parent.rpartition('/')[0]
    selected = (proof['anchor'] if proof else (anchor or {}).get('video_context') or {}).get('selected')
    eligible, alternatives = [], []
    for entry in rows:
        pair = entry.get('season'), entry.get('episode')
        if not reverse and pair != target:
            continue
        same_pack = entry.get('prepared_source_info_hash') == source
        # An exceptionally crowded snapshot may contain only the selected
        # packs. It cannot establish uniqueness among unlisted alternatives.
        if (same_pack_only or index.get('same_pack_only')) and not same_pack:
            continue
        if reverse and not _precedes(entry, season, episode, order):
            continue
        if not _qualified(entry, 'tmdb:tv:{}:s{}:e{}'.format(tmdb, *pair), index.get('account')):
            continue
        if entry.get('video_context') and not selected:
            continue
        if selected and (not entry.get('video_context') or not entry.get('prepared_qualification')
                         or not entry.get('prepared_file_id')
                         or not different_file(selected, entry['video_context']['selected'])):
            continue
        if entry['key'] == current.get('prepared_resource_id') or (
                anchor and any(anchor.get(k) and anchor[k] == entry.get(k) for k in ('key', 'path', 'prepared_file_id'))):
            continue
        if _compatible(current, anchor, entry, reverse):
            rank = (not same_pack, entry.get('prepared_version_key') != current.get('prepared_version_key'),
                    entry['path'].rpartition('/')[0] != parent)
            eligible.append((rank, entry))
        else:
            alternatives.append(entry)
    if reverse:
        positions = {(row['season'], row['episode']) for _, row in eligible}
        previous = proof and proof.get('previous')
        if previous:
            if not _precedes(previous, season, episode, order):
                raise ValueError('Conflicting previous episode')
            positions.add((previous['season'], previous['episode']))
        order = None  # Never publish a backward lookup as an autoplay window.
        positions = positions or {(row['season'], row['episode']) for row in alternatives}
        if len(positions) > 1:
            return EpisodeStep(None, None, ambiguous=True)
        target = next(iter(positions), None)
    best = min((rank for rank, _ in eligible), default=None)
    candidates = [entry for rank, entry in eligible if rank == best]
    if len(candidates) == 1:
        return EpisodeStep(order, target, candidates[0])
    choices = tuple(candidates) + tuple(row for row in alternatives if (row['season'], row['episode']) == target)
    return EpisodeStep(order, target, ambiguous=bool(candidates), choices=choices)
