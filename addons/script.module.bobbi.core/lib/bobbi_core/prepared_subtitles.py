"""Sidecars of a freshly verified 115 file, independent of the video transport.

The resolve worker already lists this directory. Keep at most two small file
identities for the matching playback. Only the subtitle worker can read them.
Neither an index path nor a Kodi request can supply a subtitle download URL.
"""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from threading import Lock
import time

from .fonts import subtitle_utf8
from .torrent_subtitles import MAX_SUBTITLE_BYTES, sidecar_rank, torrent_sidecar_rank


def magnet_lookup(data):
    """Separate from a prepared resource key. Only the resident claims a magnet."""
    return ('magnet', data['request_id'], data['info_hash'], hashlib.sha256(data['url'].encode()).hexdigest())


def siblings(video, rows):
    """Prefer explicit simplified, then traditional. Never choose between ties."""
    parent, media = video['path'].rsplit('/', 1)
    ranked = {}
    for row in rows:
        name = row.get('name')
        if (not isinstance(name, str) or not 1 <= len(name) <= 1024
                or not name.lower().endswith(('.ass', '.srt', '.ssa', '.vtt'))
                or any(c in name for c in ('/', '\\', '|', '\x00', '\r', '\n'))
                or row.get('path') != parent + '/' + name
                or row.get('directory') or row.get('forbidden')
                or not isinstance(row.get('file_id'), str) or not 1 <= len(row['file_id']) <= 256
                or row['file_id'] == video['file_id']
                or type(row.get('bytes')) is not int or not 0 < row['bytes'] <= MAX_SUBTITLE_BYTES):
            continue
        rank = sidecar_rank(media, name, allow_unlabelled=True)
        if rank is not None:
            ranked[rank] = row if rank not in ranked else None
    result = []
    for rank in sorted(ranked):
        item = ranked[rank]
        if item is None:
            break
        hashes = item.get('hashes')
        sha1 = hashes.get('sha1') if isinstance(hashes, dict) else None
        if sha1 is not None and (not isinstance(sha1, str) or not re.fullmatch('[a-f0-9]{40}', sha1)):
            continue
        result.append(dict(path=item['path'], file_id=item['file_id'], bytes=item['bytes'],
                           sha1=sha1, rank=rank))
        if len(result) == 2:
            break
    return result


def exported_caption(db, result):
    """Project the current immutable export, including SRT and ASS without fonts."""
    video = result['video_context']
    try:
        row = db.execute('''SELECT s.detail, r.payload FROM subtitle_preparation s
            JOIN subtitle_current c ON c.binding_key=json_extract(s.detail,'$.binding_key')
                AND c.video_key=s.video_key
            JOIN subtitle_revisions r ON r.seq=c.revision
            WHERE s.resource=? AND s.video_key=?''', (result['resource_id'], video['key'])).fetchone()
        if row is None:
            return None
        detail, record = map(json.loads, row)
        native = detail.get('native_file')
        digest, extension = record['subtitle_sha256'], record['extension']
        if (record['video'] != video or record['key'] != detail['binding_key'] or record['manual_intent'] != 0
                or record['state'] != 'READY_NOT_VISUAL_PROOF' or record['chinese_ready'] is not True
                or record['full_dialogue'] is not True or record['forced'] is not False
                or extension not in ('.ass', '.ssa', '.srt', '.vtt')
                or not re.fullmatch('[a-f0-9]{64}', digest) or detail['subtitle_sha256'] != digest
                or type(record['bytes']) is not int or not 0 < record['bytes'] <= MAX_SUBTITLE_BYTES
                or (native is not None and (native['sha256'] != digest or native['bytes'] != record['bytes']))):
            return None
        selection = (record.get('timing') or {}).get('selection') or {}
        path = (selection.get('subtitle_file') or {}).get('path') or ''
        rank = torrent_sidecar_rank(video['selected']['torrent_path'], path)
        # Derive the actual path from the captured profile, never from the DB.
        traditional = rank == 1 or record.get('language') in ('tc', 'cht', 'big5', 'zh-hant', 'zh-tw', 'zh-hk')
        return dict(sha256=digest, bytes=record['bytes'], extension=extension, traditional=traditional)
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error):
        return None  # An optional export cannot veto playback.


def playback_copy(root, descriptor, current, *, tagged=False):
    """Verify the original hash before creating a separate UTF-8 playback file."""
    from .runtime_paths import _no_links
    from .subtitle_candidates import LookupStopped, publish, TEXT_EXTENSIONS
    root = Path(root)
    digest, size = descriptor['sha256'], descriptor['bytes']
    extension = descriptor.get('extension') or Path(descriptor['path']).suffix.lower()
    if (not re.fullmatch('[a-f0-9]{64}', digest) or extension not in TEXT_EXTENSIONS
            or type(size) is not int or not 0 < size <= MAX_SUBTITLE_BYTES or not current()):
        raise ValueError('Invalid prepared subtitle')
    path = root / (digest[:32] + ('.zh' if tagged else '') + extension)
    if 'path' in descriptor and Path(descriptor['path']) != path:
        raise ValueError('Wrong prepared subtitle path')
    _no_links(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o222 or info.st_size != size:
        raise ValueError('Prepared subtitle changed')
    with path.open('rb') as stream:
        raw = stream.read(size + 1)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest or not current():
        raise ValueError('Prepared subtitle changed')
    if tagged:
        return dict(path=str(path), sha256=digest, bytes=size)
    encoded = subtitle_utf8(raw, traditional=descriptor.get('traditional') is True)
    try:
        # A bare digest can be displayed as undetermined by stock Kodi even
        # for UTF-8. Keep this language-tagged copy in the existing quota.
        return publish(encoded, extension, root, current=current, chinese=True)
    except LookupStopped as error:
        if str(error) == 'SUBTITLE_CACHE_CAPACITY' and encoded == raw and current():
            return dict(path=str(path), sha256=digest, bytes=size)
        raise


def mounted_caption(session, verification, cancelled):
    """Poll this exact resolve before AV handoff, without extending its lifetime."""
    body = {k: verification[k] for k in ('request_id', 'verification_id', 'resource_id', 'source_info_hash')}
    deadline = time.monotonic() + 1.2
    while not cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            result = session.call('subtitle_preflight', body, timeout=min(.3, remaining))
        except OSError:
            result = dict(state='pending')  # Same nonce polls the same future.
        if cancelled() or time.monotonic() >= deadline:
            return None
        if result.get('state') != 'pending':
            if (result.get('state') == 'ready' and result.get('extension') == '.ass'
                    and all(result.get(k) == body[k] for k in ('request_id', 'verification_id'))):
                return result
            return None
        time.sleep(min(.05, max(0, deadline - time.monotonic())))


class PreparedSubtitles:
    """One account lease. No worker shares a requests session or a DB connection."""

    def __init__(self, provider_factory, qualifier, *, store=None):
        self.provider_factory, self.qualifier = provider_factory, qualifier
        self.store = store
        self.lock, self.pending = Lock(), {}
        self.preflight_job = None

    def _stage(self, caption, choices, account, root, current):
        # A database binding can outlive the browser copy. Recover only the
        # exact immutable object held by this account, without sharing SQLite.
        if (self.store and caption.get('sha256') and caption.get('extension') == '.ass'
                and not caption.get('traditional') and current()):
            from .runtime_paths import _no_links
            from .subtitle_candidates import publish
            try:
                _no_links(self.store.objects)
                raw = self.store._read(dict(subtitle_sha256=caption['sha256'],
                                            bytes=caption['bytes'], extension=caption['extension']))
                return publish(subtitle_utf8(raw), caption['extension'], root, current=current, chinese=True)
            except (OSError, ValueError):
                pass
        return self._download(choices[:1], account, root, current)

    def preflight(self, record, profile, valid, submit):
        """One optional read per confirmed mount nonce on the existing pre-AV IO worker."""
        from .runtime_paths import ProfilePath
        result = record['result']
        unavailable = dict(state='unavailable')
        if (not (result.get('caption') or {}).get('mounted') or result.get('playback_url')
                or not valid() or not record['plan'].get('siblings')):
            return unavailable
        future = record.get('subtitle_preflight')
        if future is None:
            if self.preflight_job and not self.preflight_job.done():
                return unavailable
            until = time.monotonic() + 8
            current = lambda: time.monotonic() < until and valid()
            root = ProfilePath('subtitle-browser', profile=profile)
            # Never consume the playback proof or block resolution of the video.
            future = submit(self._stage, result['caption'], record['plan']['siblings'], result['account'], root, current)
            record['subtitle_preflight'] = self.preflight_job = future
            from .prepared_index import MOUNT_ROOT
            key = (result['request_id'], result['resource_id'],
                   hashlib.sha256((MOUNT_ROOT + result['path']).encode()).hexdigest())
            with self.lock:
                plan = self.pending.get(key)
                if plan and plan[4] and plan[4][2] == result['verification_id']:
                    self.pending[key] = (plan[0], plan[1], {'staging': future}, plan[3], plan[4])
        if not future.done():
            return dict(state='pending')
        try:
            file = future.result()
        except (OSError, ValueError, RuntimeError):
            return unavailable
        if not file or not valid():
            return unavailable
        return dict(state='ready', request_id=result['request_id'], verification_id=result['verification_id'],
                    sha256=file['sha256'], bytes=file['bytes'], extension=Path(file['path']).suffix)

    def remember(self, result, siblings):
        from .prepared_index import MOUNT_ROOT
        url = result.get('playback_url') or MOUNT_ROOT + result['path']
        key = (result['request_id'], result['resource_id'], hashlib.sha256(url.encode()).hexdigest())
        # Keep the completed file verification on this lease even when Kodi
        # will use embedded tracks. No address or credential enters the key.
        verification = None
        if result.get('state') == 'ready' and result.get('qualification'):
            # Only the mount lets Kodi pick up these files on its own. Keep
            # the exact pair as a fact on the receipt, never pass paths to IPC.
            stem = result['path'].rsplit('.', 1)[0]
            pair = ()
            if (not result.get('playback_url') and len(siblings) == 2
                    and siblings[0]['file_id'] != siblings[1]['file_id']):
                for tags in (('sc', 'tc'), ('gb', 'big5')):
                    if all(item['path'].startswith(stem) and item['path'][len(stem):].casefold() == '.' + tag + '.ass'
                           for item, tag in zip(siblings, tags)):
                        pair = tags
                        break
            verification = (result['video_context']['key'], result['qualification'], result['verification_id'], pair)
        if (result.get('caption') or {}).get('prefer_simplified'):
            siblings = siblings[:1]  # The existing local export is the traditional fallback.
        self._remember(key, result['account'], result.get('caption'), siblings, verification)

    def remember_magnet(self, data, account, siblings):
        self._remember(magnet_lookup(data), account, None, siblings, None)

    def _remember(self, key, account, caption, siblings, verification):
        now = time.monotonic()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now and k != key}
            if verification or siblings or caption:
                if len(self.pending) >= 32:
                    self.pending.pop(next(iter(self.pending)))
                self.pending[key] = (now + 90, account, caption, siblings, verification)

    def claim_video(self, key, video_key):
        """Registration consumes the video proof, leaving the sidecars for their worker."""
        with self.lock:
            plan = self.pending.get(key)
            if not plan:
                return None
            expires, account, caption, siblings, verification = plan
            if expires <= time.monotonic() or not verification or verification[0] != video_key:
                return None
            if caption or siblings:
                self.pending[key] = (expires, account, caption, siblings, None)
            else:
                del self.pending[key]
            return verification[1:]

    def read(self, key, root, deadline, cancelled):
        with self.lock:
            plan = self.pending.pop(key, None)
        if not plan:
            return None
        expires, account, caption, choices, _ = plan
        deadline = min(deadline, expires)
        current = lambda: not cancelled() and time.monotonic() < deadline
        if not current():
            return None
        if caption and 'staging' in caption:
            # The player can start before the bounded preflight completes.
            # Await the same verified read instead of issuing another request.
            future = caption['staging']
            while current() and not future.done():
                time.sleep(.04)
            return future.result() if current() and future.done() else None
        prefer_simplified = caption and caption.get('prefer_simplified')
        if caption and not prefer_simplified:
            try:
                return playback_copy(root, caption, current)
            except (OSError, ValueError):
                pass
        if not choices or not current():
            return None
        # A failed or slow optional upgrade cannot consume the remaining time
        # for a ready local track. The original request deadline still applies.
        until = min(deadline, time.monotonic() + 8)
        try:
            downloaded = self._download(choices, account, root, lambda: current() and time.monotonic() < until)
        except (OSError, ValueError):
            if not prefer_simplified:
                raise
            downloaded = None
        if not downloaded and prefer_simplified and current():
            return playback_copy(root, caption, current)
        return downloaded

    def _download(self, choices, account, root, current):
        from .cd2 import CD2Error
        from .media_probe import ProbeError
        from .subtitle_candidates import inspect_text, publish
        provider = self.provider_factory()
        try:
            for item in choices:
                if not current():
                    return None
                try:
                    raw = _read(provider, self.qualifier, item, account, current)
                except (OSError, ProbeError, CD2Error):
                    continue  # Rejected HTTP ranges do not invalidate a different sibling or export.
                extension = PurePosixPath(item['path']).suffix.casefold()
                try:
                    text, _ = inspect_text(subtitle_utf8(raw, traditional=item['rank'] == 1), extension,
                                           unlabelled=item['rank'] == 3)
                except ValueError:
                    continue  # A malformed simplified track may have a valid traditional sibling.
                return publish(text, extension, root, current=current, chinese=True)
        finally:
            provider.session.close()
        return None


def _read(provider, qualifier, item, account, current):
    from .media_probe import http_range_reader
    from .prepared_transport import resolve_address
    url = resolve_address(provider, item, qualifier)  # ScopedProvider checks the actual 115 UID.
    if not current():
        raise ValueError('Subtitle request expired')
    size = item['bytes']
    reader = http_range_reader(provider.session, url, size)(0, size - 1)
    raw = bytearray()
    try:
        for chunk in reader:
            if not current() or len(raw) + len(chunk) > size:
                raise ValueError('Subtitle read budget')
            raw.extend(chunk)
    finally:
        reader.close()
    if len(raw) != size or not current():
        raise ValueError('Subtitle read incomplete')
    if item['sha1']:
        if hashlib.sha1(raw).hexdigest() != item['sha1']:
            raise ValueError('Subtitle content changed')
    else:
        # Some CD2 versions omit the content hash. Recheck the exact file ID.
        rows = provider.identified_files(item['path'].rsplit('/', 1)[0])
        found = [r for r in rows if r.get('path') == item['path']]
        if (len(found) != 1 or found[0].get('file_id') != item['file_id'] or found[0].get('bytes') != size
                or found[0].get('forbidden') or found[0].get('directory')):
            raise ValueError('Subtitle identity changed')
    if not current():
        raise ValueError('Subtitle request expired')
    if provider.account_scope() != account:
        raise RuntimeError('Subtitle account changed')
    if not current():
        raise ValueError('Subtitle request expired')
    return bytes(raw)
