"""Atomic bounded UI projection of qualified bindings, not the whole 115 drive."""
from hashlib import sha256
from itertools import groupby, islice
import json
from operator import itemgetter
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from bobbi_core.preparation import TV_EPISODE, scope_path
from bobbi_core.prepared_qualification import binding_token
from bobbi_core.video_context import video_identity, checked_video, migrate_entry

MAX_BYTES = 4 * 1024 * 1024
MAX_SOURCES = 8192
MAX_TITLES = 1000
MOUNT_ROOT = '/storage/videos/Clouddrive/CloudDrive'


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _preferred(queue, account, active):
    """Scheduling hints only. Keep the playing file and latest admission with their proved windows."""
    from .episode_sequence import following
    base = '''SELECT b.media_id,t.source_hash,p.payload
        FROM prepared_bindings b JOIN tasks t ON t.id=b.task
        JOIN preparation_targets p USING(task,media_id,version_key)
        JOIN resources r ON r.id=b.resource AND json_extract(r.payload,'$.state')='ready'
            AND NOT json_extract(r.payload,'$.suppressed') '''
    rows = []
    if active:
        rows.append(queue.db.execute(base + 'WHERE t.account=? AND b.resource=? LIMIT 1',
                                     (account, active)).fetchone())
    rows.append(queue.db.execute(base + '''
        JOIN preparation_intents i ON i.id=json_extract(p.payload,'$._selection.request_id')
        WHERE t.account=? AND i.state='accepted' AND json_valid(i.result)
          AND json_extract(i.result,'$.tasks[0].task_id')=b.task
          AND json_extract(i.result,'$.tasks[0].media_id')=b.media_id
          AND json_extract(i.result,'$.tasks[0].version_key')=b.version_key
          AND json_extract(p.payload,'$.purpose') IN ('manual','current')
        ORDER BY i.updated DESC,i.rowid DESC LIMIT 1''', (account,)).fetchone())
    anchors, neighbours = [], []
    for row in rows:
        if row is None:
            continue
        media, digest = row['media_id'], row['source_hash']
        anchors.append((media, digest))
        match = TV_EPISODE.fullmatch(media)
        work = json.loads(row['payload']).get('_selection', {}).get('work_identity', {})
        if match and 'following' in work:
            neighbours.extend(('tmdb:tv:{}:s{}:e{}'.format(match[1], *pair), digest)
                              for pair in following(int(match[2]), int(match[3]), work))
    return list(dict.fromkeys(anchors + neighbours))


class _ProjectionLimit(ValueError):
    pass


def _media_groups(queue, account, preferred, focused):
    # Order by the ledger's media identity so even a conflicting binding is
    # checked alongside the other claims for this file. Keep output order
    # independent of the resolver's task order used to hash the evidence.
    # Rank entire episodes together. Splitting a set of competing releases at
    # a cutoff could make an ambiguous selection appear to have a single match.
    rows = queue.db.execute('''WITH focus AS (
        SELECT key AS priority,json_extract(value,'$[0]') AS media,json_extract(value,'$[1]') AS source
        FROM json_each(?)
    ), recent AS (
        SELECT json_extract(r.payload,'$.media_id') AS media,
            MAX(MAX(COALESCE(json_extract(r.payload,'$.qualification.at'),0),
                    COALESCE(json_extract(r.payload,'$.last_access_at'),0))) AS touched
        FROM prepared_bindings b JOIN tasks t ON t.id=b.task JOIN resources r ON r.id=b.resource
        WHERE t.account=? AND json_extract(r.payload,'$.state')='ready' AND NOT json_extract(r.payload,'$.suppressed')
        GROUP BY media)
        SELECT m.media,b.task,b.resource,b.media_id,b.version_key,b.evidence,t.account,t.source_hash,
        p.payload,r.payload AS resource_payload
        FROM prepared_bindings b JOIN tasks t ON b.task=t.id
        JOIN preparation_targets p ON p.task=b.task AND p.media_id=b.media_id AND p.version_key=b.version_key
        LEFT JOIN resources r ON r.id=b.resource
        LEFT JOIN recent m ON m.media=json_extract(r.payload,'$.media_id')
        WHERE t.account=? AND (?=0 OR EXISTS(
            SELECT 1 FROM focus f WHERE f.media=m.media AND f.source=t.source_hash))
        ORDER BY COALESCE((SELECT MIN(priority) FROM focus f WHERE f.media=m.media),?),
            m.touched DESC,m.media,b.resource,t.source_hash,b.task
        LIMIT ?''', (json.dumps(preferred), account, account, int(focused), len(preferred), MAX_SOURCES + 1))

    def bounded(group):
        for count, row in group:
            if count > MAX_SOURCES:
                raise _ProjectionLimit('Prepared projection exceeds source budget')
            yield row

    for media, group in groupby(enumerate(rows, 1), lambda pair: pair[1]['media']):
        yield media, bounded(group)


def _qualified_rows(rows, account):
    for (resource, digest), group in groupby(rows, itemgetter('resource', 'source_hash')):
        bindings = list(islice(group, 17))
        if bindings[0]['resource_payload'] is None:
            raise KeyError(resource)
        item = json.loads(bindings[0]['resource_payload'])
        if item['state'] != 'ready' or item['suppressed']:
            continue
        if len(bindings) > 16:
            raise ValueError('Missing or excessive exact source bindings')
        token = None
        for row in bindings:
            selected = json.loads(row['payload']).get('_selection')
            if not selected:
                continue  # Historical/manual rows are not generic-service proof.
            if item['account'] != account or item['resource_id'] != resource:
                raise ValueError('Mismatched qualified resource')
            if token is None:
                token = binding_token(item, digest, bindings)
            yield row, item, selected, token


def _entries(rows, subtitles):
    for row, item, selected, token in rows:
        match = re.fullmatch(r'tmdb:(movie|tv):([1-9]\d*)(?::s(\d+):e([1-9]\d*))?', row['media_id'])
        if not match or (match[1] == 'tv') != bool(match[3]):
            raise ValueError('Invalid bound media identity')
        key = 'tmdb:{}:{}'.format(match[1], match[2])
        title = dict(key=key, kind=match[1], tmdb_id=match[2], title=selected['title'],
                     original_title=selected['title'], year=0, anime=selected['anime'], sources=[])
        source = dict(key=row['resource'], title=selected['release_title'], path=item['cloud_path'], bytes=item['bytes'],
                      origin='bt-anime' if selected['anime'] else 'bt-video', subtitles=[],
                      prepared_version_key=row['version_key'], prepared_source_info_hash=row['source_hash'],
                      prepared_account=row['account'], prepared_file_id=item['file_id'], state='qualified')
        source['prepared_qualification'] = token
        for field in ('media_profile', 'pack_profile'):
            if item['qualification'].get(field):
                from bobbi_core.release_media_profile import checked_profile
                source['prepared_' + field] = checked_profile(item['qualification'][field])
        file = selected['file']
        source['video_context'] = video_identity(row['media_id'], row['version_key'],
            dict(source_info_hash=row['source_hash'], torrent_file_id=file['id'],
                 torrent_path=file['path'], torrent_file_bytes=file['length']))
        subtitle = subtitles.get(source['video_context']['key'])
        if subtitle:
            source['prepared_subtitle'] = subtitle
        if match[1] == 'tv':
            source.update(season=int(match[3]), episode=int(match[4]))
            work = selected['work_identity']
            if 'following' in work:
                from bobbi_core.episode_sequence import following
                if (work.get('provider') != 'tmdb' or work.get('kind') != 'tv'
                        or type(work.get('id')) is not int or work['id'] != int(match[2])):
                    raise ValueError('Episode sequence belongs to another work')
                source['following'] = following(source['season'], source['episode'], work)
        yield title, source


def document(queue, account, account_scope=None, active=None, allow_partial=False):
    if not isinstance(account, str) or not account:
        raise ValueError('Current cloud account scope required')
    from bobbi_core.subtitle_projection import records, generation as subtitle_generation
    try:
        subtitles = records(queue.db)
        subtitle_revision = subtitle_generation(queue.db)
    except (ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        subtitles, subtitle_revision = {}, 0
    value = dict(schema_version=1, prepared_schema=2, generation=queue.generation(), account=account,
                 subtitle_generation=subtitle_revision, mount_root=MOUNT_ROOT, titles=[])
    if account_scope is not None:
        from bobbi_core.account_scope import validate_snapshot
        value['account_scope'] = validate_snapshot(account_scope, authenticated=True)
    preferred = _preferred(queue, account, active)
    if not _collect(queue, value, preferred, subtitles, allow_partial):
        # Competing editions of one episode alone can crowd out its successor.
        # Retry only the exact source windows, with all their binding conflicts.
        value.update(truncated=True, same_pack_only=True)
        _collect(queue, value, preferred, subtitles, allow_partial)
    return value


def _collect(queue, value, preferred, subtitles, allow_partial):
    # Charge actual UTF-8 bytes while streaming. Never build an oversized
    # full-library document (or serialize it) just to discover the cutoff.
    remaining = MAX_BYTES - len(_encoded(value))
    titles, last = {}, None
    account, focused = value['account'], value.get('same_pack_only', False)
    groups = _media_groups(queue, account, preferred, focused)
    try:
        for media, group in groups:
            batch, size = [], 0
            for title, source in _entries(_qualified_rows(group, account), subtitles):
                if not batch:
                    key = title['key']
                    if key not in titles:
                        if len(titles) >= MAX_TITLES:
                            raise _ProjectionLimit('Prepared projection exceeds title budget')
                        size += len(_encoded(title)) + bool(titles)
                size += len(_encoded(source)) + bool(batch or key in titles)
                if size > remaining:
                    if not batch and not titles:
                        raise ValueError('Prepared source exceeds byte budget')
                    raise _ProjectionLimit('Prepared snapshot exceeds byte budget')
                batch.append(source)
            if batch:
                titles.setdefault(key, title)['sources'].extend(batch)
                last = key, len(batch)
                remaining -= size
    except _ProjectionLimit:
        if not allow_partial:
            raise
        if not focused and any(media == wanted for wanted, _ in preferred):
            return False
        if not focused and last and remaining < len(b',"truncated":true'):
            # Leave exact-size complete documents intact. Only a partial view
            # may need to release its last whole group to fit this marker.
            key, count = last
            del titles[key]['sources'][-count:]
            if not titles[key]['sources']:
                del titles[key]
        value['truncated'] = True
    # Admission order decides membership only. Preserve canonical display
    # order and keep the stable per-resource qualification tokens unchanged.
    for key in sorted(titles):
        title = titles[key]
        title['sources'].sort(key=lambda item: (item['video_context']['media_id'], item['key']))
        value['titles'].append(title)
    return True


def publish(queue, destination, account, account_scope=None, *, commit=None, active=None, with_status=False):
    """Stage both files before the optional synchronous commit guard."""
    target = Path(destination)
    value = document(queue, account, account_scope, active, True)
    raw = _encoded(value)
    if len(raw) > MAX_BYTES:
        raise ValueError('Prepared snapshot exceeds byte budget')
    stamp = '{}:{}'.format(account, value['generation'])
    if value['subtitle_generation']:
        stamp += ':sub:{}'.format(value['subtitle_generation'])
    if account_scope is not None:
        stamp += ':epoch:{}'.format(value['account_scope']['epoch'])
    if value.get('truncated'):
        # A reselection can change this bounded view without requalifying any file.
        stamp = 'partial:' + sha256(raw).hexdigest()
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = []
    try:
        for path, data in ((target, raw), (target.with_name(target.name + '.generation'), stamp.encode('utf-8'))):
            descriptor, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.pending', dir=str(path.parent))
            pending.append((temporary, path))
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

        # Recheck the lease once for both renames. The invalidation stamp
        # must never become visible before the snapshot it announces.
        def replace():
            for temporary, path in pending:
                os.replace(temporary, path)

        if commit is None:
            replace()
        else:
            commit(replace)
    except BaseException:
        for temporary, _ in pending:
            Path(temporary).unlink(missing_ok=True)
        raise
    if os.name != 'nt':
        directory = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return (value['generation'], value.get('truncated', False)) if with_status else value['generation']


def read_generation(path):
    try:
        with open(str(path) + '.generation', 'rb') as stream:
            raw = stream.read(129)
        return raw.decode('utf-8') if 1 <= len(raw) <= 128 else None
    except (OSError, UnicodeError, TypeError):
        return None


def load(path, *, account_current=None):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Prepared snapshot exceeds byte budget')
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get('prepared_schema') not in (1, 2) or value.get('schema_version') != 1
            or value.get('mount_root') != MOUNT_ROOT or type(value.get('generation')) is not int
            or not isinstance(value.get('account'), str) or not value['account']
            or value['generation'] < 0 or not isinstance(value.get('titles'), list) or len(value['titles']) > MAX_TITLES
            or type(value.get('truncated', False)) is not bool
            or ('same_pack_only' in value and (value['same_pack_only'] is not True or not value.get('truncated')))
            or type(value.get('subtitle_generation', 0)) is not int or value.get('subtitle_generation', 0) < 0):
        raise ValueError('Invalid prepared snapshot')
    count = 0
    for title in value['titles']:
        if title.get('kind') not in {'movie', 'tv'} or not isinstance(title.get('sources'), list):
            raise ValueError('Invalid prepared title')
        for item in title['sources']:
            migrate_entry(item)
            count += 1
            for field in ('prepared_media_profile', 'prepared_pack_profile'):
                if field in item:
                    from bobbi_core.release_media_profile import checked_profile
                    checked_profile(item[field])
            if (count > MAX_SOURCES or item.get('state') != 'qualified' or type(item.get('bytes')) is not int
                    or item['bytes'] <= 0 or not item.get('prepared_file_id') or not item.get('prepared_account')
                    or item['prepared_account'] != value['account']
                    or not re.fullmatch('[0-9a-f]{64}', item.get('prepared_version_key', ''))
                    or not re.fullmatch('[0-9a-f]{40}', item.get('prepared_source_info_hash', ''))):
                raise ValueError('Unqualified prepared source')
            scope_path(item['path'])
            if ('prepared_qualification' in item and
                    (not isinstance(item['prepared_qualification'], str) or
                     not re.fullmatch('[0-9a-f]{64}', item['prepared_qualification']))):
                raise ValueError('Invalid per-resource qualification')
            if 'video_context' in item:
                context = checked_video(item['video_context'])
                media = ('tmdb:tv:{}:s{}:e{}'.format(title['tmdb_id'], item.get('season'), item.get('episode'))
                         if title['kind'] == 'tv' else 'tmdb:movie:{}'.format(title['tmdb_id']))
                if (context['media_id'] != media or context['release_key'] != item['prepared_version_key']
                        or context['selected']['source_info_hash'] != item['prepared_source_info_hash']
                        or context['selected']['torrent_file_bytes'] != item['bytes']):
                    raise ValueError('Video context does not belong to the prepared file')
            if 'following' in item:
                from bobbi_core.episode_sequence import following
                if title['kind'] != 'tv' or not item.get('prepared_qualification') or not item.get('video_context'):
                    raise ValueError('Episode sequence requires a qualified video')
                following(item.get('season'), item.get('episode'), item)
            if 'prepared_subtitle' in item:
                from bobbi_core.subtitle_projection import checked
                try:
                    checked(item['prepared_subtitle'], checked_video(item.get('video_context')))
                except (ValueError, TypeError, KeyError):
                    # Optional subtitle metadata cannot revoke a qualified video.
                    item.pop('prepared_subtitle', None)
    value['prepared_schema'] = 2
    if 'account_scope' in value and not scope_is_current(value['account_scope'], account_current):
        return dict(value, titles=[])
    return value


def scope_is_current(scope, account_current=None):
    """Old projection bytes never advertise another generation as ready."""
    from bobbi_core.account_scope import validate_snapshot, AccountError
    try:
        scope = validate_snapshot(scope, authenticated=True)
        return callable(account_current) and account_current(scope) is True
    except (AccountError, OSError, RuntimeError, ValueError, TypeError):
        return False


def selected_cloud(data, snapshot):
    """Reuse only the exact already-qualified source hash and episode identity."""
    info_hash = str(data.get('info_hash') or '').lower()
    if not re.fullmatch('[0-9a-f]{40}', info_hash):
        return None
    wanted_kind = 'tv' if data.get('mode') in {'tv', 'anime', 'episode'} else 'movie'
    tmdb = str((data.get('ids') or {}).get('tmdb_id') or '')
    television = data.get('tv_data') or {}
    found = []
    for title in snapshot.get('titles', []):
        if title.get('kind') != wanted_kind or str(title.get('tmdb_id')) != tmdb:
            continue
        for item in title['sources']:
            if item.get('prepared_source_info_hash') != info_hash or item.get('state') != 'qualified':
                continue
            if wanted_kind == 'tv' and any(str(item.get(k)) != str(television.get(k)) for k in ('season', 'episode')):
                continue
            found.append(item)
    if len(found) != 1:
        return None
    return found[0]
