"""One bounded source-list subscription, independent of the playback authority.

Workers publish copies. Only the existing window loop renders snapshots. A
visible card is identified by a stable key, never by an old list ordinal.
"""
from copy import deepcopy
import json
from threading import RLock
from uuid import uuid4
import time

from bobbi_core.source_candidates import discovery_keys, merge_candidate, raw_bt_hash


class SourceListSession:
    TERMINAL = {'COMPLETE', 'PARTIAL', 'FAILED', 'TIMEOUT', 'CANCELLED'}

    def __init__(self, media, rank, limit=100, capacity=2048, *, share_reader=None, score_cache=None):
        if not 1 <= limit <= capacity <= 4096:
            raise ValueError('Bounded candidate and visible budgets required')
        self.media = json.dumps(media, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        self.epoch = uuid4().hex
        self.rank, self.limit, self.capacity = rank, limit, capacity
        self.lock = RLock()
        self.entries, self.providers = {}, {}
        self._retain_titles = media.get('mode') in ('movies', 'movie', 'tv', 'anime')
        self._claims, self._strict_choices = {}, set()
        self._provider_keys = {}  # Unique accepted candidates, not HTTP response counts.
        self.revision = 0
        self.content_revision = 0
        self._ranked_cache = None
        self._score_cache = score_cache
        self.cancelled = False
        self.focus_key = None
        self.focus_position = 0
        self.confirmed = None
        self._collect_siblings = False
        self._strict_on_reopen = None
        self.metadata = {}
        self.share_scope = None
        self.share_scope_polled = 0
        self.share_reader = share_reader

    def key(self, source):
        return self._keys(source)[1]

    def _keys(self, source):
        return discovery_keys(source, self.media, retain_titles=self._retain_titles)

    def publish(self, epoch, provider, sources=(), state='COMPLETE', error='', completion=None):
        if state not in self.TERMINAL | {'PENDING', 'RUNNING'}:
            raise ValueError('Explicit provider lifecycle required')
        if completion is not None:
            from dataclasses import asdict
            from bobbi_core.search_completion import SearchCompletion
            if not isinstance(completion, SearchCompletion):
                raise ValueError('Explicit provider completion receipt required')
        copies = [(*self._keys(source), deepcopy(source)) for source in sources]
        with self.lock:
            if epoch != self.epoch or self.cancelled or (self.confirmed and not self._collect_siblings):
                return False
            if self.providers.get(provider, {}).get('state') in self.TERMINAL:
                return False  # A timed-out producer cannot revive its subscription.
            if len(self.entries.keys() | {key for _, key, _ in copies}) > self.capacity:
                copies, state, error = [], 'FAILED', 'CANDIDATE_CAPACITY_EXCEEDED'
            changed = False
            append_only = True
            for choice, key, source in copies:
                # Repeated identical releases do not invalidate other scores.
                # Share epochs and stricter proof can still revise older siblings.
                existed = key in self.entries
                if key != self.confirmed and self._merge_row(key, source):
                    changed = True
                    if existed or getattr(source, 'shareState', None):
                        append_only = False
                if self._propagate_episode_proof(choice, key, source):
                    append_only = False
                    changed = True
            if changed:
                self._content_changed(append_only=append_only)
            if copies:
                self._provider_keys.setdefault(provider, set()).update(
                    key for _, key, _ in copies if key != self.confirmed)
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

    def _require_episode_proof(self, key):
        if key == self.confirmed:
            # The running resolver owns an immutable copy until the picker reopens.
            self._strict_on_reopen = key
            return False
        row = self.entries[key]
        if getattr(row, 'requiresCatalogEpisodeProof', False):
            return False
        row.requiresCatalogEpisodeProof = True
        return True

    def _propagate_episode_proof(self, choice, key, source):
        """All names for one file inherit the strictest episode check."""
        required = bool(getattr(source, 'requiresCatalogEpisodeProof', False))
        if key == self.confirmed and not required:
            return False
        if choice == key:
            return required and self._require_episode_proof(key)

        group = self._claims.setdefault(choice, set())
        group.add(key)
        if choice in self._strict_choices:
            return self._require_episode_proof(key)
        if not required:
            return False

        # Only the first strict claim needs to visit previously published cards.
        self._strict_choices.add(choice)
        changed = False
        for sibling in group:
            changed |= self._require_episode_proof(sibling)
        return changed

    def _merge_row(self, key, source):
        from bobbi_core.share_failure import valid_card_state
        changed = key not in self.entries
        retained = self.entries.setdefault(key, source)
        if retained is not source:
            changed |= merge_candidate(retained, source)
            # Trackers report overlapping swarms. Keep the highest observed
            # count for this exact choice, never sum them or replace its URL.
            count = getattr(source, 'seeders', 0)
            known = getattr(retained, 'seeders', 0)
            if (type(count) is int and count > 0 and (type(known) is not int or count > known)
                    and raw_bt_hash(source) is not None and raw_bt_hash(retained) is not None):
                retained.seeders = count
                changed = True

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
        return changed

    def _content_changed(self, *, append_only=False):
        # Only pure appends preserve earlier per-row scores. Eligibility,
        # ordering and deduplication always run on the entire changed pool.
        self.content_revision += 1
        self._ranked_cache = None
        if not append_only and self._score_cache is not None:
            self._score_cache.clear()

    def _ranked(self):
        if self._ranked_cache is None:
            from bobbi_core.search_trace import observe
            rows = list(self.entries.values())
            ranked = self.rank(rows)
            keys = {id(row): key for key, row in self.entries.items()}
            self._ranked_cache = [(keys.get(id(row)) or self.key(row), row) for row in ranked]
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
                if self._strict_on_reopen:
                    self.entries[self._strict_on_reopen].requiresCatalogEpisodeProof = True
                    self._strict_on_reopen = None
                    self._content_changed()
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
        from bobbi_core.share_failure import PERMANENT, valid_card_state, tuple_hash
        key = self.key(source)
        with self.lock:
            retained = self.entries.get(key)
            fields = ('url', 'guid', 'title', 'size', 'indexer', 'type')
            if (epoch != self.epoch or self.cancelled or self.confirmed != key or retained is None
                    or any(getattr(retained, name, None) != getattr(source, name, None) for name in fields)):
                return False
            if code:
                if code not in PERMANENT:
                    return False
                if valid_card_state(state):
                    scope = (state['epoch'], state['account'])
                    if self.share_scope is not None and scope != self.share_scope:
                        return False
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
                    if not self._merge_share_state(retained, source, state):
                        return False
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
            if self.cancelled:
                return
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

    @staticmethod
    def _display_copy(key, row, previous):
        # A single window may retain *its own* deep copies across updates.
        # Compare every field, including dynamic and dataclass compare=False
        # annotations. A changed GUI copy must never leak back to the pool.
        if previous:
            old = previous.get(key)
            if (old is not row and type(old) is type(row) and hasattr(row, '__dict__')
                    and vars(old) == vars(row)):
                return old
        return deepcopy(row)

    def snapshot(self, full=False, after_content_revision=None, *, pin_focus=True, previous=None):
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
                if pin_focus and self.focus_key and any(key == self.focus_key for key, _ in ranked):
                    focused = (self.focus_key, self.entries[self.focus_key])
                    visible = [pair for pair in visible if pair[0] != self.focus_key]
                    visible.insert(min(self.focus_position, len(visible), cap - 1), focused)
                    visible = visible[:cap]
                observe('visible', [source for _, source in visible], invocation=self.epoch)
                visible = [(key, self._display_copy(key, row, previous)) for key, row in visible]
            return dict(epoch=self.epoch, revision=self.revision, cancelled=self.cancelled,
                content_revision=self.content_revision,
                providers=deepcopy(self.providers), metadata=deepcopy(self.metadata), recommended_key=recommended,
                superseded_count=len(self.entries) - len(ranked), entries=visible)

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
            # capture() already gave the resolver an independent copy. Late
            # identity evidence still invalidates the ranking for any reopen.
            if not self.cancelled:
                self.metadata = deepcopy(metadata)
                self.revision += 1
                self._content_changed()
