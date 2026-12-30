"""Read-only adjacent BT proof from service-owned intake/target evidence.

This is not cloud readiness or playback authority. It never fetches metadata,
searches, submits a cloud task or turns a next-purpose target into a current.
"""
import json
import re

from .next_release import episode_id, same_release, window_target
from .source_intent import checked_body, checked_target_offset
from .video_context import video_identity


def _target(db, task, media_id, version):
    row = db.execute('''SELECT p.payload,t.source_hash,t.account,t.destination,t.state
        FROM preparation_targets p JOIN tasks t ON t.id=p.task
        WHERE p.task=? AND p.media_id=? AND p.version_key=? AND t.provider='115' ''',
        (task, media_id, version)).fetchone()
    if row is None or row['state'] == 'suppressed':
        return None
    request = json.loads(row['payload'])
    selected = request['_selection']
    file, work = selected['file'], selected['work_identity']
    match = re.fullmatch(r'tmdb:tv:([1-9]\d*):s(0|[1-9]\d*):e([1-9]\d*)', media_id)
    if (not match or request['media_id'] != media_id or request['version_key'] != version
            or request['source_info_hash'] != row['source_hash'] or request['account'] != row['account']
            or request['destination'] != row['destination'] or work.get('provider') != 'tmdb'
            or work.get('id') != int(match[1]) or work.get('kind') != 'tv'
            or not re.fullmatch('[0-9a-f]{64}', selected.get('metadata_sha256', ''))):
        return None
    context = video_identity(media_id, version, dict(source_info_hash=row['source_hash'],
        torrent_file_id=file['id'], torrent_path=file['path'], torrent_file_bytes=file['length']))
    proof = dict(video_context=context, source_title=selected['release_title'],
                 account=row['account'], destination=row['destination'],
                 metadata_sha256=selected['metadata_sha256'])
    return proof, selected


def _discovered_task(db, current, next_id):
    """Only the exact receipt of a current -> following discovery is reusable."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='next_discovery_jobs'").fetchone():
        return None
    context = current['video_context']
    row = db.execute('''SELECT payload,result FROM next_discovery_jobs WHERE account=?
        AND destination=? AND media_id=? AND version_key=? AND state='prepared' ''',
        (current['account'], current['destination'], next_id, context['release_key'])).fetchone()
    if not row:
        return None
    payload, result = json.loads(row['payload']), json.loads(row['result'])
    anchor, selection = payload['anchor'], payload['selection']
    media, selected, _ = checked_body(anchor)
    offset = checked_target_offset(payload.get('target_offset', 1))
    target = window_target(media, selection, offset)
    if (anchor['purpose'] != 'current' or not target or episode_id(target) != next_id
            or result.get('state') != 'PREPARATION_REQUESTED_NOT_READY'):
        return None
    original = _target(db, payload['task'], episode_id(media), context['release_key'])
    if not original:
        return None
    proof, admitted = original
    if (proof['video_context']['selected'] != selected or proof['metadata_sha256'] != selection['metadata_sha256']
            or any(proof[k] != current[k] for k in ('account', 'destination'))
            or window_target(media, admitted, offset) != target):
        return None
    if offset == 1:
        if proof['video_context'] != context:
            return None
    else:
        # E -> second is not adjacent until the independently accepted current
        # really is the first coordinate of that same frozen window.
        first = window_target(media, selection, 1)
        if not first or episode_id(first) != context['media_id'] or window_target(media, admitted, 1) != first:
            return None
    return result.get('task_id')


def _previous_target(db, task, media):
    """Only on explicit Back. Do not scan unrelated tasks or initiate discovery."""
    from .preparation import TV_EPISODE
    rows = db.execute('''SELECT media_id FROM preparation_targets
        WHERE task=? AND json_valid(payload)
        AND json_extract(payload,'$._selection.work_identity.following[0]')=json_array(?,?) LIMIT 2''',
        (task, media['season'], media['episode'])).fetchall()
    if len(rows) == 1:
        match = TV_EPISODE.fullmatch(rows[0]['media_id'])
        if match and int(match[1]) == media['tmdb_id']:
            return dict(media, season=int(match[2]), episode=int(match[3]))


def _adjacent(db, body, current, selection, task, target, tasks, *, previous):
    next_id = episode_id(target)
    def versions(key):
        return db.execute('SELECT version_key FROM preparation_targets WHERE task=? AND media_id=? LIMIT 2',
                          (key, next_id)).fetchall()
    rows = versions(task)
    same_pack = bool(rows)
    if not same_pack:
        if previous:
            return None
        task = _discovered_task(db, current, next_id)
        if not task:
            return None
        rows = versions(task)
    if len(rows) != 1:
        return None
    version = rows[0]['version_key']
    hit = _target(db, task, next_id, version)
    if not hit:
        return None
    candidate, evidence = hit
    selected = candidate['video_context']['selected']
    if any(candidate[k] != current[k] for k in ('account', 'destination')):
        return None
    if same_pack:
        # A later harvest has no slot in the immutable foreground receipt.
        # It still has to come from this admission and this exact file table.
        listed = [t for t in tasks if t.get('media_id') == next_id]
        if listed and not previous:
            if len(listed) != 1 or listed[0].get('task_id') != task or listed[0].get('version_key') != version:
                return None
        elif not evidence['request_id'] == selection['request_id'] == body['request_id']:
            return None
        if (candidate['metadata_sha256'] != current['metadata_sha256']
                or any(selected[k] == body['selected'][k] for k in ('torrent_file_id', 'torrent_path'))):
            return None
    elif selected['source_info_hash'] == body['selected']['source_info_hash']:
        return None
    first, second = current['video_context'], candidate['video_context']
    if previous:
        work = evidence['work_identity']
        if 'following' not in work or window_target(target, evidence, 1) != body['media']:
            return None
        candidate.update(season=target['season'], episode=target['episode'], following=work['following'])
        first, second = second, first
        body, target = dict(media=target, selected=selected), body['media']
    if same_release(body, target, first['release_key'], second['release_key'], second['selected']['torrent_path']):
        return candidate
    if same_pack:
        from .pack_media_equivalence import web_successor
        if web_successor(first, second):
            return candidate


def project(db, body, accepted, *, previous=False):
    """At most one adjacent file, bound to this accepted current request/tuple."""
    try:
        media, selected, _ = checked_body(body)
        if body['purpose'] != 'current' or media['kind'] != 'tv':
            return None
        current_id = episode_id(media)
        tasks = accepted.get('tasks', [])
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 3:
            return None
        anchors = [item for item in tasks if item.get('media_id') == current_id]
        if len(anchors) != 1:
            return None
        task = anchors[0]['task_id']
        hit = _target(db, task, current_id, anchors[0]['version_key'])
        if not hit:
            return None
        current, selection = hit
        if current['video_context']['selected'] != selected:
            return None
        target = window_target(media, selection, 1)
        if previous:
            target = _previous_target(db, task, media)
        proof = dict(request_id=body['request_id'], anchor=current['video_context'], account=current['account'], next=None)
        work = selection['work_identity']
        if 'following' in work:
            proof['following'] = work['following']
        if target:
            try:
                proof['previous' if previous else 'next'] = _adjacent(
                    db, body, current, selection, task, target, tasks, previous=previous)
            except (ValueError, KeyError, TypeError, AttributeError):
                pass  # A damaged sibling does not invalidate the exact current file.
        # Host IPC currently uses JSON's ASCII escaping. Budget those exact
        # bytes, leaving room for task receipts and the component envelope.
        return proof if len(json.dumps(proof).encode('utf-8')) <= 12288 else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
