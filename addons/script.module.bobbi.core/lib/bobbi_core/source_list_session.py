"""One bounded source-list subscription, independent of the playback authority.

Workers publish copies. Only the existing window loop renders snapshots. A
visible card is identified by a stable key, never by an old list ordinal.
"""
from copy import deepcopy
import base64
from hashlib import sha256
import json
import re
from threading import RLock
from uuid import uuid4
from urllib.parse import urlsplit
import time

from bobbi_core.playback_request import source_identity


class SourceListSession:
    TERMINAL = {'COMPLETE', 'PARTIAL', 'FAILED', 'TIMEOUT', 'CANCELLED'}

    def __init__(self, media, rank, limit=100, capacity=2048, *, share_reader=None):
        if not 1 <= limit <= capacity <= 4096:
            raise ValueError('Bounded candidate and visible budgets required')
        self.media = json.dumps(media, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        self.epoch = uuid4().hex
        self.rank, self.limit, self.capacity = rank, limit, capacity
        self.lock = RLock()
        self.entries, self.providers = {}, {}
        self._provider_keys = {}  # Unique accepted candidates, not HTTP response counts.
        self.revision = 0
        self.content_revision = 0
        self._ranked_cache = None
        self.cancelled = False
        self.focus_key = None
        self.focus_position = 0
        self.confirmed = None
        self._collect_siblings = False
        self.metadata = {}
        self.share_scope = None
        self.share_scope_polled = 0
        self.share_reader = share_reader

    def key(self, source):
        metadata = getattr(source, 'stremioMetadata', {}) or {}
        if not isinstance(metadata, dict):
            metadata = {}
        # Without a verified BT/cloud exact-file mapping these stay separate.
        # Identical URLs or paths never establish cross-transport equivalence.
        info_hash = getattr(source, 'infoHash', '')
        release = ('bt:' + base64.b32decode(info_hash.upper()).hex()
                   if isinstance(info_hash, str) and re.fullmatch('[a-zA-Z2-7]{32}', info_hash)
                   else source_identity(source))
        if (release.startswith('transport:') and getattr(source, 'indexer', '') == 'Jackett'
                and getattr(source, 'type', '') == 'Torrent'):
            # Jackett's encrypted download URL rotates between queries. Its
            # site-scoped RSS permalink remains the same release; titles do not.
            guid, provider = getattr(source, 'guid', ''), getattr(source, 'provider', '')
            try:
                locator = (urlsplit(guid) if isinstance(guid, str) and len(guid) <= 8192
                           and not any(ord(char) <= 32 or ord(char) == 127 for char in guid) else None)
                if (isinstance(provider, str) and provider and locator
                        and locator.scheme in ('http', 'https') and locator.hostname
                        and not locator.username and not locator.password
                        and (locator.path not in ('', '/') or locator.query)):
                    release = 'indexer-guid:' + sha256((provider + '\0' + guid).encode()).hexdigest()
            except ValueError:
                pass  # Unknown identity retains its original transport card.
        identity = dict(media=self.media, release=release,
                        transport=(getattr(source, 'preparedResourceId', '') or
                                   getattr(source, 'debridType', '') or 'unprepared'),
                        file_index=metadata.get('fileIdx'), file_path=metadata.get('filename'))
        # A swarm/file can be offered with different subtitle attachments or
        # playback hints. Preserve that choice before preprocessing and the
        # progressive pool coalesce it; rank_sources cannot recover a lost row.
        # Names, descriptions, display size and provider-specific extras are
        # not playback choices. A torrent also ignores metadata.url in favour
        # of its source locator; short-lived display copies must not split it.
        playback_metadata = {name: metadata[name] for name in (
            'ytId', 'externalUrl', 'videoHash', 'subtitles', 'sources', 'trackers',
            'fileMustInclude', 'nzbUrl', 'archiveUrls', 'servers',
            'behaviorHints', 'proxyHeaders', 'proxy_headers', 'headers',
            '_invalid_file_index') if metadata.get(name)}
        payload = dict(metadata=playback_metadata,
                       subtitles=getattr(source, 'streamSubtitles', []) or [],
                       local_subtitles=getattr(source, 'localSubtitles', []) or [],
                       prepared_subtitle=getattr(source, 'preparedSubtitle', {}) or {})
        if any(payload.values()):
            identity['payload'] = payload
        return sha256(json.dumps(identity, sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=False).encode('utf-8')).hexdigest()

    def publish(self, epoch, provider, sources=(), state='COMPLETE', error='', completion=None):
        from bobbi_core.share_failure import valid_card_state
        if state not in self.TERMINAL | {'PENDING', 'RUNNING'}:
            raise ValueError('Explicit provider lifecycle required')
        if completion is not None:
            from dataclasses import asdict
            from bobbi_core.search_completion import SearchCompletion
            if not isinstance(completion, SearchCompletion):
                raise ValueError('Explicit provider completion receipt required')
        copies = [(self.key(source), deepcopy(source)) for source in sources]
        with self.lock:
            if epoch != self.epoch or self.cancelled or (self.confirmed and not self._collect_siblings):
                return False
            if self.confirmed:
                # Keep the captured row immutable. Other results will be visible
                # if this resolver fails and the same picker reopens.
                copies = [pair for pair in copies if pair[0] != self.confirmed]
            if self.providers.get(provider, {}).get('state') in self.TERMINAL:
                return False  # A timed-out producer cannot revive its subscription.
            if len(self.entries.keys() | {key for key, _ in copies}) > self.capacity:
                copies, state, error = [], 'FAILED', 'CANDIDATE_CAPACITY_EXCEEDED'
            changed = False
            for key, source in copies:
                changed |= key not in self.entries
                retained = self.entries.setdefault(key, source)
                if retained is not source and getattr(source, 'sourceStations', None):
                    from bobbi_core.library_labels import merge_stations
                    changed |= merge_stations(retained, source)
                libraries = getattr(source, 'sourceLibraries', None)
                if (libraries and retained is not source and source.type == 'Direct'
                        and source.indexer == retained.indexer and source.guid == retained.guid
                        and source.guid.startswith('sharelib:') and source.url == retained.url
                        and libraries != getattr(retained, 'sourceLibraries', {})):
                    # The final search batch includes all claims in this captured catalogue.
                    retained.sourceLibraries, retained.subindexer = libraries, source.subindexer
                    changed = True
                share_state = getattr(source, 'shareState', {})
                if valid_card_state(share_state):
                    changed |= self._merge_share_state(retained, source, share_state)
                elif not getattr(retained, 'shareState', {}) and getattr(source, 'shareFailure', '') in ('share_revoked', 'identity_changed'):
                    changed |= (getattr(retained, 'shareFailure', '') != source.shareFailure
                                or getattr(retained, 'verifiedShareFile', False) is not False)
                    retained.shareFailure = source.shareFailure
                    retained.verifiedShareFile = False
                if getattr(source, 'requiresCatalogEpisodeProof', False):
                    changed |= getattr(retained, 'requiresCatalogEpisodeProof', False) is not True
                    retained.requiresCatalogEpisodeProof = True
            if changed:
                self._content_changed()
            if copies:
                self._provider_keys.setdefault(provider, set()).update(key for key, _ in copies)
            previous_completion = self.providers.get(provider, {}).get('completion')
            self.providers[provider] = dict(state=state, error=str(error)[:120],
                                           count=len(self._provider_keys.get(provider, ())))
            if completion is not None:
                self.providers[provider]['completion'] = asdict(completion)
            elif previous_completion is not None:
                # Forced timeout/cancellation must not erase the already
                # published snapshot age/incompleteness evidence.
                self.providers[provider]['completion'] = previous_completion
            self.revision += 1
            from bobbi_core.search_trace import observe_providers
            observe_providers(self.epoch, self.providers)
            return True

    def _content_changed(self):
        # Called under the session lock. Lifecycle text alone never invalidates
        # the pure identity/filter/rank projection or its copied UI payload.
        self.content_revision += 1
        self._ranked_cache = None

    def _ranked(self):
        if self._ranked_cache is None:
            from bobbi_core.search_trace import observe
            rows = list(self.entries.values())
            ranked = self.rank(rows)
            self._ranked_cache = [(self.key(source), source) for source in ranked]
            observe('session_pool', rows, invocation=self.epoch)
            observe('ranked', ranked, invocation=self.epoch)
        return self._ranked_cache

    def _merge_share_state(self, retained, source, state):
        # Host epochs are monotonic across account switches and logout. Never
        # let a late provider's old account or old empty observation win.
        scope = (state['epoch'], state['account'])
        if self.share_scope and scope != self.share_scope and scope[0] <= self.share_scope[0]:
            if retained is source:
                retained.shareFailure, retained.shareState = '', {}
                retained.verifiedShareFile = False
                return True
            return False
        changed = False
        if self.share_scope != scope:
            self.share_scope = scope
            for item in self.entries.values():
                old = getattr(item, 'shareState', {})
                if old and (old.get('epoch'), old.get('account')) != scope:
                    item.shareFailure, item.shareState = '', {}
                    item.verifiedShareFile = False
                    changed = True
        old = getattr(retained, 'shareState', {})
        if old and retained is not source and (old['tuple'] != state['tuple'] or old['observed'] >= state['observed']):
            return changed
        verified = bool(not state['code'] and getattr(source, 'verifiedShareFile', False))
        changed |= (old != state or getattr(retained, 'shareFailure', '') != state['code']
                    or getattr(retained, 'verifiedShareFile', False) != verified)
        retained.shareState = deepcopy(state)
        retained.shareFailure = state['code']
        retained.verifiedShareFile = verified
        return changed

    def focus(self, key, position):
        with self.lock:
            if key in self.entries and not self.cancelled and not self.confirmed:
                self.focus_key, self.focus_position = key, max(0, int(position))

    def capture(self, epoch, key, *, collect_siblings=False):
        with self.lock:
            if epoch != self.epoch or self.cancelled or self.confirmed or key not in self.entries:
                return None
            # A newer provider may supersede a card already rendered by the
            # GUI. Never resolve that stale key or silently substitute a file.
            if key not in {identity for identity, _ in self._ranked()}:
                return None
            self.confirmed = key
            self._collect_siblings = collect_siblings
            self.revision += 1
            return deepcopy(self.entries[key])

    def inspect(self, epoch, key):
        """Read one card for an explicit advanced action without claiming playback."""
        with self.lock:
            if epoch != self.epoch or self.cancelled or key not in self.entries:
                return None
            if key not in {identity for identity, _ in self._ranked()}:
                return None
            return deepcopy(self.entries[key])

    def reopen(self):
        with self.lock:
            if not self.cancelled:
                self.confirmed = None
                self._collect_siblings = False
                self.revision += 1

    def retry_providers(self, providers):
        """Reopen failed subscriptions only after their coordinator has drained.

        Cards, account scope, metadata and selection identity are unchanged.
        The caller owns IO drainage; a terminal record alone does not prove it.
        """
        from bobbi_core.search_completion import provider_failed
        with self.lock:
            if (self.cancelled or self.confirmed or not providers
                    or any(row['state'] not in self.TERMINAL for row in self.providers.values())
                    or any(not provider_failed(self.providers.get(key, {})) for key in providers)):
                return False
            for key in providers:
                self.providers[key] = dict(state='PENDING', error='', count=self.providers[key]['count'])
            self.providers['setup'] = dict(state='PENDING', error='', count=0)
            self.revision += 1
            return True

    def invalidate_share(self, epoch, source, code='', state=None):
        """Downgrade only the captured exact card; do not remove any candidate."""
        from bobbi_core.share_failure import valid_card_state, tuple_hash
        key = self.key(source)
        with self.lock:
            retained = self.entries.get(key)
            fields = ('url', 'guid', 'title', 'size', 'indexer', 'type')
            if (epoch != self.epoch or self.cancelled or self.confirmed != key or retained is None
                    or any(getattr(retained, name, None) != getattr(source, name, None) for name in fields)):
                return False
            if code in ('share_revoked', 'identity_changed'):
                if valid_card_state(state):
                    media = json.loads(self.media)
                    media_id = media.get('media_key')
                    if not media_id and isinstance(media.get('ids'), dict):
                        from bobbi_catalog.identity import media_key
                        media_id = media_key(media['ids'].get('tmdb_id'), media.get('mode'),
                                             media.get('season'), media.get('episode'))
                    selected = dict(locator=source.url, guid=source.guid, title=source.title,
                                    size=source.size, media=media_id or '')
                    old = getattr(retained, 'shareState', {})
                    expected = old.get('tuple') or tuple_hash(selected)
                    if state['tuple'] != expected or state['code'] != code:
                        return False
                    self._merge_share_state(retained, source, state)
                elif state is not None:
                    return False
                elif (getattr(retained, 'shareState', {}) and self.share_scope ==
                      (retained.shareState['epoch'], retained.shareState['account'])):
                    # Legacy callers may downgrade an already scoped capture;
                    # never invent an account for an unscoped error string.
                    retained.shareFailure = code
                    retained.shareState = dict(retained.shareState, observed=time.perf_counter_ns(), code=code)
                else:
                    return False
            retained.verifiedShareFile = False
            self.revision += 1
            self._content_changed()
            return True

    def cancel(self):
        with self.lock:
            self.cancelled = True
            self.stop_queries()

    def stop_queries(self):
        with self.lock:
            for record in self.providers.values():
                if record['state'] not in self.TERMINAL:
                    record['state'] = 'CANCELLED'
            self.revision += 1
            from bobbi_core.search_trace import observe_providers
            observe_providers(self.epoch, self.providers)

    def snapshot(self, full=False, after_content_revision=None, *, pin_focus=True):
        from bobbi_core.search_trace import observe
        with self.lock:
            # Rank the complete bounded set before the display cap.
            ranked = self._ranked()
            recommended = next((key for key, source in ranked
                if not getattr(source, 'shareFailure', '')), None)
            cap = self.capacity if full else self.limit
            visible = None
            if after_content_revision != self.content_revision:
                visible = ranked[:cap]
                eligible_keys = {key for key, _ in ranked}
                if pin_focus and self.focus_key in eligible_keys:
                    focused = (self.focus_key, self.entries[self.focus_key])
                    visible = [pair for pair in visible if pair[0] != self.focus_key]
                    visible.insert(min(self.focus_position, len(visible)), focused)
                    visible = visible[:cap]
                observe('visible', [source for _, source in visible], invocation=self.epoch)
            return deepcopy(dict(epoch=self.epoch, revision=self.revision, cancelled=self.cancelled,
                content_revision=self.content_revision,
                providers=self.providers, metadata=self.metadata, recommended_key=recommended,
                superseded_count=len(self.entries) - len(ranked),
                entries=visible))

    def status(self):
        self._refresh_share_scope()
        with self.lock:
            return deepcopy(dict(revision=self.revision, providers=self.providers,
                                 cancelled=self.cancelled, confirmed=self.confirmed))

    def _refresh_share_scope(self):
        # Account UI can change while every provider is stalled or has finished.
        # The existing window status tick clears old presentation without a new
        # query, a new worker, or resetting cards. Unknown IPC is not a failure.
        with self.lock:
            now = time.monotonic()
            if (not self.entries or self.cancelled or self.confirmed
                    or now - self.share_scope_polled < 1):
                return
            self.share_scope_polled = now
        from bobbi_core.share_failure import account_scope, _scope_key
        current = account_scope(include_signed_out=True, timeout=.1, reader=self.share_reader)
        if current is None:
            return
        scope = (current['epoch'], _scope_key(current))
        with self.lock:
            if self.cancelled or self.confirmed or (self.share_scope and scope[0] <= self.share_scope[0]):
                return
            self.share_scope = scope
            for item in self.entries.values():
                state = getattr(item, 'shareState', {})
                if state and (state['epoch'], state['account']) != scope:
                    item.shareFailure, item.shareState = '', {}
                    item.verifiedShareFile = False
            self.revision += 1
            self._content_changed()

    def set_metadata(self, metadata):
        with self.lock:
            if not self.cancelled and not self.confirmed:
                self.metadata = deepcopy(metadata)
                self.revision += 1
                self._content_changed()
