"""Two bounded, profile-private display snapshots shared by Kodi plugin invokers."""
from contextlib import closing
import hmac
import json
import os
import re
import secrets
import tempfile

from bobbi_core.library_contract import LibraryError
from bobbi_core.resume_identity import server_time, server_work
from bobbi_core.server_ref import identifier
from .instance_lock import InstanceLock
from .paths import runtime_registration

TTL = 25.0
PARTIAL_TTL = 5.0
MAX_BYTES = 128 * 1024
MAC_BYTES = 32  # SHA-256
_PRIVATE = re.compile(r'(?i)://|[/\\]{2}|%2f%2f|(?:api[_-]?key|token|authorization|password)\s*[:=]')


def _key(root, scope):
    # A service restart invalidates even a same-path profile with reset widget
    # counters. No runtime token, source key, route or remote address is saved.
    token = runtime_registration(root / 'runtime.json')['token']
    if not re.fullmatch('[a-f0-9]{64}', token):
        raise ValueError
    return hmac.digest(bytes.fromhex(token), b'bobbi/home/emby/v1\0' + scope, 'sha256')


def _card(record):
    # Never serialize server objects wholesale, especially MediaSources, which
    # can contain authenticated streams, filenames and embedded HTTP headers.
    card = {k: record[k] for k in ('ProductionYear', 'IndexNumber', 'ParentIndexNumber', 'RunTimeTicks')
            if type(record.get(k)) is int and 0 <= record[k] < 2**63}
    if record['Type'] not in ('Movie', 'Episode', 'Series', 'Season', 'BoxSet', 'Genre', 'Folder',
                              'CollectionFolder', 'UserView', 'MusicVideo', 'Video'):
        raise ValueError
    if record.get('IsFolder') is True:
        card['IsFolder'] = True
    card.update(Id=identifier(record['Id']), Type=record['Type'])
    for key, limit in (('Name', 512), ('SeriesName', 512), ('Overview', 4096)):
        if isinstance(record.get(key), str):
            if key == 'Overview' and _PRIVATE.search(record[key][:limit]):
                continue
            card[key] = record[key][:limit]
    if isinstance(record.get('Genres'), list):
        card['Genres'] = [s[:80] for s in record['Genres'][:16] if isinstance(s, str)]
    data = record.get('UserData')
    if isinstance(data, dict):
        card['UserData'] = {k: data[k] for k in ('IsFavorite', 'Played') if type(data.get(k)) is bool}
        if server_time(record):
            card['UserData']['LastPlayedDate'] = data['LastPlayedDate']
        ticks = data.get('PlaybackPositionTicks')
        if type(ticks) is int and 0 < ticks < 2**63:
            card['UserData']['PlaybackPositionTicks'] = ticks
    tags = record.get('ImageTags')
    if isinstance(tags, dict) and tags.get('Primary'):
        card['ImageTags'] = {'Primary': identifier(tags['Primary'])}
    versions = record.get('MediaSources')
    if isinstance(versions, list) and len(versions) == 1 and isinstance(versions[0], dict):
        card['MediaSources'] = [{'Id': identifier(versions[0].get('Id'))}]
    public = server_work(record)
    if public:
        card['SeriesProviderIds' if public[0] == 'tv' else 'ProviderIds'] = {'Tmdb': str(public[1])}
    return card


def _cache_body(created, partial, pages, sources):
    clean = {}
    for index, rows in pages.items():
        safe = []
        for row in rows:
            try:
                card = _card(row)
                text = json.dumps(card, ensure_ascii=False, separators=(',', ':'))
                if _PRIVATE.search(text) or any(source.password in text for source, _ in sources):
                    partial = True
                    continue
                safe.append(card)
            except (KeyError, TypeError, ValueError):
                partial = True
        if safe or not rows:
            clean[index] = safe
    if not clean:
        return None
    for lean in (False, True):
        if lean:
            for rows in clean.values():
                for card in rows:
                    card.pop('Overview', None)
                    card.pop('Genres', None)
        body = json.dumps([created, partial, clean], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        if len(body) + MAC_BYTES <= MAX_BYTES:
            return body
    return None


class HomeCache:
    """A cache miss always falls back to the normal authenticated page read."""

    def __init__(self, profile, window, rail, revision, binding, sources, *, view=()):
        root = profile.root()
        self.path = root / (rail + '.cache')
        self.window = window
        self.prop = 'Bobbi.Rail.Revision.' + rail
        self.revision = revision
        self.profile, self.binding, self.sources, self.view = profile, binding, sources, view
        self.scope = self._scope(revision)
        try:
            self.key = _key(root, self.scope)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            # The window's widget revision is still authoritative without a host.
            self.key = None
        self.lock_path = root / (rail + '.lock')
        self.ticket = None
        self.expires = None
        self.written = False

    def _scope(self, revision):
        return json.dumps([str(self.path.parent), str(self.profile.root('plugin.video.bobbi')),
                           self.path.stem, revision, self.binding, self.view,
                           [(s.id, rev) for s, rev in self.sources]]).encode()

    def matches_revision(self):
        try:
            return self.window.getProperty(self.prop) == self.revision
        except (AttributeError, RuntimeError):
            return False

    def can_warm(self):
        """Recheck a cold-boot race after the caller leaves its startup marker."""
        if self.key is not None:
            return True
        try:
            return bool(_key(self.path.parent, self.scope))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return False

    def current(self, now):
        try:
            return ((self.expires is None or now < self.expires)
                    and self.matches_revision()
                    and (self.key is None or self.key == _key(self.path.parent, self.scope)))
        except (AttributeError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            return False

    def read(self, now):
        if self.key is None:
            return None
        # A miss reserves the next write before network and Kodi callbacks.
        # Invokers share neither a Python lock nor necessarily a unique clock
        # tick. Byte zero belongs to InstanceLock on Windows.
        try:
            with closing(InstanceLock(self.lock_path)) as lock:
                lock.acquire()
                pages = self._read(now)
                if pages is None:
                    ticket = secrets.token_hex(16).encode('ascii')
                    os.lseek(lock.fd, 1, os.SEEK_SET)
                    if os.write(lock.fd, ticket) == len(ticket):
                        self.ticket = ticket
                return pages
        except (OSError, ValueError):
            # Lock contention never delays listing or grants write permission.
            return self._read(now)

    def peek(self, now):
        """Foreground reads must never supersede the worker's pending write ticket."""
        return self._read(now) if self.key is not None else None

    def sources_current(self, store):
        from .emby_directory_fence import same_server_selection, same_source
        return (same_server_selection(store, self.binding)
                and all(same_source(store, source, rev) for source, rev in self.sources))

    def _read(self, now):
        try:
            if self.path.is_symlink() or not self.path.is_file():
                return None
            with self.path.open('rb') as stream:
                raw = stream.read(MAX_BYTES + 1)
            mac, body = raw[:MAC_BYTES], raw[MAC_BYTES:]
            if len(raw) > MAX_BYTES or not hmac.compare_digest(mac, hmac.digest(self.key, body, 'sha256')):
                return None
            created, partial, pages = json.loads(body)
            expires = created + (PARTIAL_TTL if partial else TTL)
            if created <= now < expires:
                self.expires = expires
                return pages
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        return None

    def write(self, created, partial, pages, store, stopped, *, refresh=None):
        # No Kodi handle probes after endOfDirectory. A switch during
        # publication invalidates even a successfully submitted listing.
        try:
            self.written = False
            if (self.ticket is None or self.path.is_symlink() or stopped() or not self.profile.is_current()
                    or not self.sources_current(store)):
                return
            body = _cache_body(created, partial, pages, self.sources)
            if body is None:
                return
            # An unfocused Home rail may read the completed snapshot immediately.
            # Sign for the exact URL it will receive. A busy page keeps its revision.
            revision = None
            if refresh and re.fullmatch('[0-9]{0,18}', self.revision) and refresh():
                revision = str(int(self.revision or 0) + 1)
                next_key = _key(self.path.parent, self._scope(revision))
            fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix='.emby-home-')
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(hmac.digest(self.key, body, 'sha256') + body)
                    if stopped() or not self.profile.is_current() or not self.current(created):
                        return
                    # A skin query may take a frame. Recheck focus outside the
                    # short write lease, then validate all owners once more.
                    if revision and refresh():
                        stream.seek(0)
                        stream.write(hmac.digest(next_key, body, 'sha256'))
                    else:
                        revision = None
                # Compare and replace under the same short lease. A nested
                # refresh of this rail can supersede us during endOfDirectory.
                with closing(InstanceLock(self.lock_path)) as lock:
                    lock.acquire()
                    os.lseek(lock.fd, 1, os.SEEK_SET)
                    if (os.read(lock.fd, len(self.ticket)) == self.ticket and not stopped()
                            and self.profile.is_current() and self.sources_current(store) and self.current(created)):
                        os.replace(temp, self.path)
                        self.written = True
                if self.written and revision and not stopped() and self.profile.is_current() and self.matches_revision():
                    self.window.setProperty(self.prop, revision)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        except (LibraryError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
