"""Cloud-first continuation of the exact service-proved adjacent BT release."""
from copy import deepcopy
import re

from lib.cinema import _shared
from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeProof
from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
from bobbi_core.prepared_continuity import different_file, episode_step, failed_step, position
from bobbi_core.video_context import checked_video
from .direct_continuity import is_catalog_source


def applies(data):
    return (data.get('selection_policy') == 'exact' and not is_catalog_source(data)
            and bool(data.get('is_torrent') or data.get('prepared_source_info_hash')
                     or data.get('resolved_backend') == 'local_torrserver'))


def prepared_snapshot(*, session=None):
    from lib.clients.bobbi_library import load_prepared_index
    try:
        return load_prepared_index(session=session)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return {'titles': []}  # Missing cloud projection does not revoke BT proof.


def current_selection(data):
    if data.get('file_evidence') in PLAY_ONCE_EVIDENCE:
        return None
    if data.get('video_context') and data.get('resolved_backend') != 'local_torrserver':
        return checked_video(data['video_context'])['selected']
    if data.get('file_evidence') == 'AUTO_VERIFIED_FILE' and data.get('_torrent'):
        from bobbi_core.playback_request import torrent_file_identity
        from bobbi_core.torrent_subtitles import checked_context
        try:
            metadata = data['_torrent']
            file = metadata['file']
            identity = torrent_file_identity(metadata['info_hash'], file['id'], file['path'], file['length'])
            verified = checked_context(metadata, identity)
            if (data.get('info_hash') != verified['info_hash'] or data.get('file_id') != file['id']
                    or data.get('torrent_path') != file['path']
                    or data.get('torrent_file_bytes', file['length']) != file['length']):
                return None
            return dict(source_info_hash=verified['info_hash'], torrent_file_id=file['id'],
                        torrent_path=file['path'], torrent_file_bytes=file['length'])
        except (KeyError, TypeError, ValueError):
            return None
    if data.get('is_torrent') and not data.get('_torrent') and isinstance(data.get('_bt_current_selected'), dict):
        return data['_bt_current_selected']
    return None


def account_is_current(data, session=None):
    """Read through the same scoped host; never capture a replacement account."""
    return session is not None and session.account_current(data.get('_account'))


def _service_proof(data, intent, cancelled, session):
    selected = current_selection(data)
    if session is None or selected is None or cancelled():
        return None
    # Rolling an explicitly prepared file advances under a resident-owned
    # request. The original one-file manual receipt remains immutable.
    request = data['request_id']
    if data.get('prepared_resource_id'):
        request = intent.advance_request or request
    if not isinstance(request, str) or not re.fullmatch('[0-9a-f]{32}', request):
        return None
    account = session.capture_account(data, allow_capture=False)
    query = {'request_id': request}
    if intent.direction == -1:
        query['previous'] = True
    status = session.call('status', query, expected_account=account)
    if (cancelled() or status.get('request_id') != request
            or status.get('state') != 'accepted'):
        return None
    proof = status.get('result', {}).get('source_proof')
    if not isinstance(proof, dict) or proof.get('request_id') != request or not proof.get('account'):
        return None
    anchor = checked_video(proof['anchor'])
    tv = data.get('tv_data') or {}
    media = 'tmdb:tv:{}:s{}:e{}'.format((data.get('ids') or {}).get('tmdb_id'), tv.get('season'), tv.get('episode'))
    if (anchor['media_id'] != media or selected != anchor['selected']
            or data.get('prepared_version_key', anchor['release_key']) != anchor['release_key']):
        return None
    return proof


def _match_local_video(data, index):
    """An already qualified copy can identify local BT without another intake."""
    from bobbi_core.prepared_index import selected_cloud
    if (data.get('file_evidence') != 'AUTO_VERIFIED_FILE' or not data.get('_account')
            or index.get('account_scope') != data['_account']):
        return False
    entry = selected_cloud(data, index)
    if not entry or not entry.get('prepared_qualification'):
        return False
    context = checked_video(entry['video_context'])
    if (context['selected'] != current_selection(data) or data.get('video_context', context) != context
            or data.get('prepared_version_key', context['release_key']) != context['release_key']):
        return False
    data.update(video_context=context, prepared_version_key=context['release_key'])
    return True


def _bt_data(data, proof, target, *, same_pack_only, reverse):
    row = proof.get('previous' if reverse else 'next') if proof else None
    if not isinstance(row, dict):
        return None
    anchor, context = checked_video(proof['anchor']), checked_video(row['video_context'])
    tv = data['tv_data']
    next_id = 'tmdb:tv:{}:s{}:e{}'.format(data['ids']['tmdb_id'], *target)
    selected = context['selected']
    if (context['media_id'] != next_id or row.get('account') != proof['account']
            or not different_file(anchor['selected'], selected)
            or (same_pack_only or reverse) and anchor['selected']['source_info_hash'] != selected['source_info_hash']):
        return None
    same = anchor['release_key'] == context['release_key']
    if not same and target[0] == int(tv['season']) and target[0] > 0:
        from pathlib import PurePosixPath
        from bobbi_core.episode_revision import compatible_pair
        first, second = (context, anchor) if reverse else (anchor, context)
        same = compatible_pair(PurePosixPath(first['selected']['torrent_path']).name,
            PurePosixPath(second['selected']['torrent_path']).name, int(tv['season']),
            target[1] if reverse else int(tv['episode']), first['release_key'], second['release_key'])
        if not same:
            from bobbi_core.pack_media_equivalence import web_successor
            same = web_successor(first, second)
    if not same:
        return None
    if selected['torrent_file_id'] < 1:
        return None
    from .direct_continuity import episode_data
    result = episode_data(data, *target)
    magnet = 'magnet:?xt=urn:btih:' + selected['source_info_hash']
    result.update(url=magnet, magnet=magnet, info_hash=selected['source_info_hash'],
        source_title=row['source_title'], size=selected['torrent_file_bytes'], type='Torrent',
        indexer='BT', is_torrent=True, prepared_version_key=context['release_key'],
        video_context=context)
    return result


def _version_labels(step):
    """Only the episode, technical badges and size may leave the private snapshot."""
    from bobbi_core.catalog_display import filename_specs, size_label
    episode = 'S%02dE%02d' % step.target
    return [' · '.join(filter(None, (str(number), episode, filename_specs(entry['title']),
                                    size_label(entry['bytes']))))
            for number, entry in enumerate(step.choices, 1)]


def choose_next(lookup, index, cancelled=lambda: False, fresh=False, fresh_budget=1.0, *, session=None,
                same_pack_only=False, pick_version=None):
    """One request-bound order for both transports, with a fresh final check."""
    handoff = EpisodeHandoff.lookup(lookup)
    current, intent = handoff.media, handoff.intent
    cloud, caption = 'none', None
    point = position(current)
    if cancelled():
        return failed_step(handoff, 'cancelled')
    if not applies(current) or current.get('file_evidence') in PLAY_ONCE_EVIDENCE or not point:
        return failed_step(handoff, 'identity')
    data = deepcopy(current)
    proof = None
    reason = 'unavailable'
    try:
        proof = _service_proof(data, intent, cancelled, session)
        if proof:
            data['prepared_version_key'] = proof['anchor']['release_key']
    except OSError:
        reason = 'offline'
    except (AttributeError, ValueError, KeyError, TypeError, RuntimeError):
        pass  # A qualified cloud anchor can stand on its own.
    if cancelled():
        return failed_step(handoff, 'cancelled')
    from .continuity import next_cloud_data, specials_visible
    try:
        if not proof and data.get('resolved_backend') == 'local_torrserver' and not _match_local_video(data, index):
            return failed_step(handoff, reason)
        step = episode_step(data, index, proof=proof, same_pack_only=same_pack_only, direction=intent.direction)
        if not step:
            return failed_step(handoff, reason)
        if step.order is not None:
            # The resident reads this result from its private worker copy only.
            # Playback IPC and source-picker submissions never supply an order.
            handoff.reply.order = step.order
        reverse = intent.direction == -1
        if not step.target:
            if reverse and point[1:] == (1, 1):
                return failed_step(handoff, 'first_episode')
            return failed_step(handoff, 'confirmed_end' if step.order == [] else 'order_unknown')
        if step.target[0] == 0 and not specials_visible():
            return failed_step(handoff, 'special_hidden')
    except (AttributeError, KeyError, TypeError, ValueError):
        return failed_step(handoff, 'identity')
    try:
        bt = _bt_data(data, proof, step.target, same_pack_only=same_pack_only, reverse=reverse)
    except (ValueError, KeyError, TypeError):
        bt = None
    expected = intent.video
    if step.ambiguous or (step.choices and not bt):
        if expected is not None:
            return failed_step(handoff, 'identity')
        if not (fresh and not same_pack_only and intent.direction is not None
                and intent.final and callable(pick_version)):
            return failed_step(handoff, 'ambiguous' if step.ambiguous else 'other_version', step.target)
        if cancelled() or not account_is_current(data, session):
            return failed_step(handoff, 'cancelled')
        selected = pick_version(_version_labels(step))
        if (type(selected) is not int or not 0 <= selected < len(step.choices)
                or cancelled() or not account_is_current(data, session)):
            return failed_step(handoff, 'cancelled')
        if step.target[0] == 0 and not specials_visible():
            return failed_step(handoff, 'special_hidden')
        from dataclasses import replace
        step = replace(step, cloud=step.choices[selected], ambiguous=False, choices=())
        bt = None  # An explicit cloud file can never authorize the original BT sibling.
    try:
        candidate = next_cloud_data(data, index, step=step)
    except (AttributeError, KeyError, TypeError, ValueError):
        return failed_step(handoff, 'identity')
    if candidate and bt:
        cloud_hash = candidate['prepared_source_info_hash']
        if cloud_hash == bt['info_hash'] and candidate.get('video_context') != bt['video_context']:
            return failed_step(handoff, 'ambiguous', step.target)
        if bt['info_hash'] == proof['anchor']['selected']['source_info_hash'] and cloud_hash != bt['info_hash']:
            candidate = None  # A mirror must not displace the selected pack.
        elif cloud_hash != bt['info_hash']:
            bt = None  # A failed cloud recheck may only fall back to this very file.
    if expected is not None:
        if candidate and candidate.get('video_context') != expected:
            candidate = None
        if bt and bt['video_context'] != expected:
            bt = None
        if not (candidate or bt):
            return failed_step(handoff, 'identity')
    if candidate and fresh and not cancelled():
        from bobbi_core.preparation_client import VerificationFailed
        entries = [row for title in index.get('titles', []) for row in title.get('sources', [])
                   if row.get('key') == candidate.get('prepared_resource_id')]
        try:
            resolved = (session.resolve_entry(candidate, index, entries[0], cancelled,
                                              budget=fresh_budget, pending_on_timeout=True)
                        if session is not None and len(entries) == 1 else None)
            if not resolved or resolved.get('video_context') != candidate.get('video_context'):
                candidate = None
            else:
                from bobbi_core.prepared_transport import project_verified
                project_verified(candidate, index['mount_root'], resolved)
                cloud, caption = 'verified', resolved.get('_caption')
        except TimeoutError:
            # A short preliminary read may defer verification. A final read
            # already spent its budget and must not open a second job.
            if intent.final:
                return failed_step(handoff, 'cancelled' if cancelled() else 'timeout')
            cloud = 'pending'
        except VerificationFailed as error:
            reason = error.reason
            candidate = None
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            from bobbi_core.prepared_transport import verification_reason
            reason = verification_reason(error)
            candidate = None
    if not candidate:
        candidate = bt
    if cancelled() or ((fresh or session is not None) and not account_is_current(data, session)):
        return failed_step(handoff, 'cancelled')
    if not candidate:
        return failed_step(handoff, reason, step.target)
    if fresh and step.target[0] == 0 and not specials_visible():
        return failed_step(handoff, 'special_hidden')
    if candidate is bt:
        handoff.reply.proof = EpisodeProof('bt', recheck=True,
                                            selected=deepcopy(candidate['video_context']['selected']))
    else:
        handoff.reply.proof = EpisodeProof('115', recheck=True, cloud=cloud)
        handoff.reply.caption = caption
    return candidate


def resolve_standard(data, cancelled, client=None, *, proof):
    """Resolve the proved file once, without UI, under the standard EOF budget."""
    selected = proof.selected
    if proof.transport != 'bt' or not selected:
        raise ValueError('BT_NEXT_SELECTION_CHANGED')
    context = checked_video(data['video_context'])
    point = position(data)
    if (not point or context['media_id'] != 'tmdb:tv:{}:s{}:e{}'.format(*point)
            or selected != context['selected'] or data.get('info_hash') != selected['source_info_hash']
            or data.get('size') != selected['torrent_file_bytes']
            or data.get('prepared_version_key', context['release_key']) != context['release_key'] or cancelled()):
        raise ValueError('BT_NEXT_SELECTION_CHANGED')
    if client is None:
        from lib.portable import local_client
        client = local_client()
    def choose(files):
        matches = [file for file in files if (file.id, file.path, file.size) ==
                   (selected['torrent_file_id'], selected['torrent_path'], selected['torrent_file_bytes'])]
        return matches[0] if len(matches) == 1 and not cancelled() else None
    resolved = client.select_source(selected['source_info_hash'], magnet=data['magnet'],
                                    choose_file=choose, cancelled=cancelled, budget=8.0)
    if (cancelled() or resolved.get('info_hash') != selected['source_info_hash']
            or resolved.get('file_id') != selected['torrent_file_id']
            or resolved.get('file_path') != selected['torrent_path']
            or resolved.get('size') != selected['torrent_file_bytes']):
        raise ValueError('BT_NEXT_SELECTION_CHANGED')
    result = deepcopy(data)
    result.pop('magnet', None)
    result.update(url=resolved['url'], is_torrent=False, resolved_backend='local_torrserver',
                  _torrent=dict(info_hash=resolved['info_hash'], file=dict(id=resolved['file_id'],
                      path=resolved['file_path'], length=resolved['size'])),
                  file_id=selected['torrent_file_id'], torrent_path=selected['torrent_path'],
                  torrent_file_bytes=selected['torrent_file_bytes'], file_evidence='AUTO_VERIFIED_FILE')
    return result
