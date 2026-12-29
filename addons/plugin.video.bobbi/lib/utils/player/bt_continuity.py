"""Cloud-first continuation of the exact service-proved adjacent BT release."""
from copy import deepcopy
import re

from lib.cinema import _shared
from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
from bobbi_core.prepared_continuity import different_file, episode_step, position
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


def _service_proof(data, cancelled, session):
    selected = current_selection(data)
    if session is None or selected is None or cancelled():
        return None
    # Rolling an explicitly prepared file advances under a resident-owned
    # request. The original one-file manual receipt remains immutable.
    request = data['request_id']
    if data.get('prepared_resource_id'):
        request = data.get('_continuation_request_id', request)
    if not isinstance(request, str) or not re.fullmatch('[0-9a-f]{32}', request):
        return None
    account = session.capture_account(data, allow_capture=False)
    status = session.call('status', {'request_id': request}, expected_account=account)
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


def _bt_data(data, proof, target, *, same_pack_only):
    row = proof.get('next') if proof else None
    if not isinstance(row, dict):
        return None
    anchor, context = checked_video(proof['anchor']), checked_video(row['video_context'])
    tv = data['tv_data']
    next_id = 'tmdb:tv:{}:s{}:e{}'.format(data['ids']['tmdb_id'], *target)
    selected = context['selected']
    if (context['media_id'] != next_id or row.get('account') != proof['account']
            or not different_file(anchor['selected'], selected)
            or same_pack_only and anchor['selected']['source_info_hash'] != selected['source_info_hash']):
        return None
    same = anchor['release_key'] == context['release_key']
    if not same and target[0] == int(tv['season']) and target[0] > 0:
        from pathlib import PurePosixPath
        from bobbi_core.episode_revision import compatible_pair
        same = compatible_pair(PurePosixPath(anchor['selected']['torrent_path']).name,
            PurePosixPath(context['selected']['torrent_path']).name, int(tv['season']), int(tv['episode']),
            anchor['release_key'], context['release_key'])
        if not same:
            from bobbi_core.pack_media_equivalence import web_successor
            same = web_successor(anchor, context)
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
        _bt_next_selected=deepcopy(selected), video_context=context,
        _next_recheck=True, _next_transport='bt')
    return result


def choose_next(current, index, cancelled=lambda: False, fresh=False, fresh_budget=1.0, *, session=None,
                same_pack_only=False):
    """One request-bound order for both transports, with a fresh EOF recheck."""
    if (not applies(current) or current.get('file_evidence') in PLAY_ONCE_EVIDENCE
            or not position(current) or cancelled()):
        return None
    data = deepcopy(current)
    proof = None
    try:
        proof = _service_proof(data, cancelled, session)
        if proof:
            data['prepared_version_key'] = proof['anchor']['release_key']
    except (AttributeError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass  # A qualified cloud anchor can stand on its own.
    if cancelled():
        return None
    from .continuity import next_cloud_data, specials_visible
    try:
        if not proof and data.get('resolved_backend') == 'local_torrserver' and not _match_local_video(data, index):
            return None
        step = episode_step(data, index, proof=proof, same_pack_only=same_pack_only)
        if not step:
            return None
        if step.order is not None:
            # The resident reads this result from its private worker copy only.
            # Playback IPC and source-picker submissions never supply an order.
            current['_continuation_order'] = step.order
        if (not step.target or step.ambiguous or (step.target[0] == 0 and not specials_visible())):
            return None
        candidate = next_cloud_data(data, index, step=step)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    try:
        bt = _bt_data(data, proof, step.target, same_pack_only=same_pack_only)
    except (ValueError, KeyError, TypeError):
        bt = None
    if candidate and bt:
        cloud_hash = candidate['prepared_source_info_hash']
        if cloud_hash == bt['info_hash'] and candidate.get('video_context') != bt['video_context']:
            return None  # Conflicting files in the same pack require a choice.
        if bt['info_hash'] == proof['anchor']['selected']['source_info_hash'] and cloud_hash != bt['info_hash']:
            candidate = None  # A mirror must not displace the selected pack.
        elif cloud_hash != bt['info_hash']:
            bt = None  # A failed cloud recheck may only fall back to this very file.
    expected = data.get('_continuation_video_context')
    if expected is not None:
        if candidate and candidate.get('video_context') != expected:
            candidate = None
        if bt and bt['video_context'] != expected:
            bt = None
    if candidate and fresh and not cancelled():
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
                candidate['_next_cloud_verified'] = True
                if resolved.get('_caption'):
                    candidate['_verified_caption'] = resolved['_caption']
        except TimeoutError:
            # A pending cloud read does not justify replacing the selected
            # episode. The final stock handoff must verify this file again.
            candidate['_next_cloud_pending'] = True
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            candidate = None
    if candidate:
        candidate.update(_next_recheck=True, _next_transport='115')
    else:
        candidate = bt
    if (cancelled() or ((fresh or session is not None) and not account_is_current(data, session))
            or (candidate and fresh and step.target[0] == 0 and not specials_visible())):
        return None
    return candidate


def resolve_standard(data, cancelled, client=None):
    """Resolve the proved file once, without UI, under the standard EOF budget."""
    selected = data['_bt_next_selected']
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
