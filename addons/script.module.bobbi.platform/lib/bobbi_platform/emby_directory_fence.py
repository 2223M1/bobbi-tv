"""Deep Emby directory & Home rail fence behind explicit listing/origin adapters.

Owns cancellation fencing, Kodi profile checks, source-account revision
revalidation, single-shot visible-page recovery, and Home rail lifecycle
without Kodi globals or cross-module sys.modules reach-in.
"""
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_hex
import time
from urllib.parse import parse_qsl

from bobbi_core.library_contract import LibraryError
from bobbi_core.ui_properties import EmbyProperties
from bobbi_core.server_ref import PROVIDERS, identifier
from .directory import directory_cancelled, publish_rows
from .pan_accounts import PanError
from .server_online import protocol

PAGE = 20
MAX_PAGE = 10000
HOME_RAIL_TOTAL_BUDGET_SECONDS = 6.0
HOME_SOURCE_MAX_BUDGET_SECONDS = 4.5
HOME_MAX_SOURCES = 6
HOME_REGISTRY_TIMEOUT_SECONDS = 0.3
FOCUS_TICKET_PROPERTY = EmbyProperties.FOLDER_TICKET


def profile_tag(root) -> str:
    """Display-route fence, not a credential; registered accounts still revalidate."""
    return sha256(str(root).encode('utf-8')).hexdigest()


def same_source(store, source, revision) -> bool:
    try:
        return store.source_snapshot(source.id) == (source, revision)
    except LibraryError:
        return False


def same_server_selection(store, expected_binding) -> bool:
    try:
        return store.server_selections() == expected_binding
    except LibraryError:
        return False


def home_source_budget(remaining: float, count: int, index: int) -> float:
    """Reserve time for remaining accounts; cap one stalled account at 1/4 budget."""
    if count == 1:
        return min(HOME_SOURCE_MAX_BUDGET_SECONDS, remaining)
    return min(HOME_RAIL_TOTAL_BUDGET_SECONDS / 4, remaining / (count - index))


def collect_home_sources(store, stopped, provider='all', source_id=''):
    """Read at most one directory snapshot. A pin opens only its named source."""
    binding = store.server_selections()
    if source_id:
        source, rev = store.source_snapshot(source_id)
        candidates = [(source, rev, True)]
    else:
        candidates = store.directory_rows(servers_only=True)
        candidates.sort(key=lambda row: not row[2])  # Stable, active accounts first.
    sources = []
    for source, revision, _ in candidates:
        if stopped() or len(sources) >= HOME_MAX_SOURCES:
            break
        if (source.kind == 'media_server' and source.password and revision
                and provider in ('all', source.metadata['provider'])):
            sources.append((source, revision))
    return sources, binding


# A reused Kodi invoker runs serially. Keep at most the visible display
# projection, never a client, credential, Kodi object or raw server response.
@dataclass
class VisiblePage:
    scope: tuple
    route: dict
    cards: list
    total: int
    targets: dict
    expires: float
    restore: str = ''
    restore_until: float = 0


class VisiblePageHandoff:
    """Single owner of single-shot parent-page recovery across reused invokers."""

    def __init__(self):
        self._page = None

    def take(self):
        previous, self._page = self._page, None
        return previous

    def clear(self):
        self._page = None

    def peek(self):
        return self._page

    @staticmethod
    def page_scope(
        profile_root,
        plugin_root,
        runtime_token,
        source,
        revision,
        read_revision,
    ):
        if read_revision is None or not isinstance(runtime_token, str) or not runtime_token:
            return None
        try:
            return (
                profile_root,
                plugin_root,
                sha256(runtime_token.encode()).digest(),
                source.id,
                revision,
                source.metadata['server_id'],
                source.metadata['user_id'],
                read_revision,
            )
        except (KeyError, TypeError, ValueError):
            return None

    def remember(self, scope, request, cards, total, targets, *, expires):
        if targets:
            self._page = VisiblePage(scope, request, cards, total, targets, expires)

    def can_restore(self, previous, *, scope, focus, request, now) -> bool:
        return bool(
            previous is not None
            and scope is not None
            and scope == previous.scope
            and focus
            and previous.restore == focus
            and previous.route == request
            and now < previous.restore_until
        )

    def arm_restore(self, previous, *, focus, request, now, max_window: float = 1.0) -> bool:
        if (
            previous is not None
            and focus
            and not previous.restore
            and previous.targets.get(focus) == request
        ):
            previous.restore = focus
            previous.restore_until = min(previous.expires, now + max_window)
            self._page = previous
            return True
        return False

    @staticmethod
    def assign_folder_tickets(rows, set_property) -> dict:
        targets = {}
        for url, card, folder in rows:
            if folder:
                ticket = token_hex(16)
                set_property(card, FOCUS_TICKET_PROPERTY, ticket)
                targets[ticket] = dict(parse_qsl(url.partition('?')[2]))
        return targets


VISIBLE_PAGE_HANDOFF = VisiblePageHandoff()


def resolve_emby_source(store, action: str, params: dict, expected_profile_tag: str):
    """Validate route profile tag, source revision, and Emby account eligibility."""
    checked = dict(params)
    if 'profile' in checked:
        if checked.pop('profile') != expected_profile_tag:
            raise PanError('PAN_ACCOUNT_CHANGED')
    try:
        if action == 'browse' and (set(checked) - {'action', 'source', 'revision'} or 'source' not in checked):
            raise PanError('PAN_ROUTE_REJECTED')
        source, rev = store.source_snapshot(checked.get('source', ''))
        # Old play/mark URLs must never mint a fresh grant after A -> B -> A.
        # Only a new root link can omit a revision. Existing player sessions
        # have their own credential-epoch fence, outside this directory.
        if (action != 'browse' or 'revision' in checked) and checked.get('revision') != rev:
            raise PanError('PAN_ACCOUNT_CHANGED')
    except LibraryError as exc:
        raise PanError('PAN_ACCOUNT_CHANGED') from exc
    if (
        source.kind != 'media_server'
        or source.metadata.get('provider') not in PROVIDERS
        or not source.password
    ):
        raise PanError('PAN_ACCOUNT_CHANGED')
    return source, rev, checked


class EmbyDirectoryFence:
    """Fences foreground Emby directory browsing, recovery, and publication."""

    def __init__(
        self,
        *,
        listing,
        binding,
        store,
        source,
        revision: str,
        browsing: bool,
        aborted,
        clock=time.monotonic,
        runtime_token_reader=None,
        invalidation_reader=None,
        invalidation_confirmer=None,
        handoff: VisiblePageHandoff = VISIBLE_PAGE_HANDOFF,
    ):
        self.listing = listing
        self.binding = binding
        self.store = store
        self.source = source
        self.revision = revision
        self.browsing = browsing
        self._aborted = aborted
        self.clock = clock
        self._runtime_token_reader = runtime_token_reader
        self._invalidation_reader = invalidation_reader
        self._invalidation_confirmer = invalidation_confirmer
        self.handoff = handoff
        self.read_revision = None
        self.scope = None
        self.focus = ''
        self.restoring = False

    def cancelled(self, *, boundary: bool = False) -> bool:
        if boundary and self.browsing and self.listing.has_handle:
            return self._aborted(boundary=True)
        return self._aborted()

    def dismissed(self) -> bool:
        return self.listing.dismissed()

    def is_source_current(self) -> bool:
        if self._aborted() or not self.binding.is_current():
            return False
        try:
            # In-flight presentation must use this exact browse revision.
            # An existing player has a separate credential-epoch check.
            cur_src, cur_rev = self.store.source_snapshot(self.source.id)
            return cur_src == self.source and cur_rev == self.revision
        except LibraryError:
            return False

    def require_current(self):
        if not self.is_source_current():
            raise PanError('PAN_ACCOUNT_CHANGED')

    def directory_revision(self):
        if self._invalidation_reader is None:
            return None
        try:
            value = self._invalidation_reader(self.source.id, self.revision)
            if type(value) is int and value >= 0:
                return value
        except Exception:
            pass  # Live browsing still works without a Host.
        return None

    def compute_scope(self, read_revision):
        if read_revision is None or self._runtime_token_reader is None:
            return None
        try:
            token = self._runtime_token_reader()
            return self.handoff.page_scope(
                self.binding.root(),
                self.binding.root('plugin.video.bobbi'),
                token,
                self.source,
                self.revision,
                read_revision,
            )
        except (OSError, ValueError, KeyError, RuntimeError):
            return None

    def prepare_browse_scope(self, previous, parent: str, param_revision: str):
        self.read_revision = self.directory_revision()
        if self._aborted():
            return False
        if self.listing.has_handle and parent != 'search' and param_revision == self.revision:
            self.scope = self.compute_scope(self.read_revision)
            if previous and self.scope == previous.scope and self.clock() < previous.expires:
                self.focus = self.listing.focus_ticket()
        return True

    def evaluate_restore_after_identity(self, previous, request: dict) -> bool:
        """Return False if aborted at boundary; updates self.restoring in place."""
        if self.cancelled(boundary=True):
            return False
        self.require_current()
        now = self.clock()
        self.restoring = self.handoff.can_restore(
            previous,
            scope=self.scope,
            focus=self.focus,
            request=request,
            now=now,
        )
        if self.restoring and (
            self.directory_revision() != self.read_revision
            or self.clock() >= previous.restore_until
        ):
            if self.cancelled(boundary=True):
                return False
            self.require_current()
            self.restoring = False
            self.scope = self.read_revision = None  # Do not acknowledge across invalidation.
        return True

    def assign_tickets(self, rows) -> dict:
        if not self.scope:
            return {}
        return self.handoff.assign_folder_tickets(rows, self.listing.set_item_property)

    def publish_browse(self, rows, *, category: str, content: str, targets: dict, request: dict,
                       cards: list, total: int, previous) -> bool:
        if self.cancelled(boundary=True):
            return False
        self.require_current()
        self.listing.set_category(category)
        self.listing.set_content(content)
        # Both a fresh browse and a restore can lose their owner while Kodi
        # processes the category and content callbacks.
        if not self.is_source_current():
            return False
        if self.restoring and (
            self.dismissed()
            or self.directory_revision() != self.read_revision
            or not same_source(self.store, self.source, self.revision)
            or self.compute_scope(self.read_revision) != self.scope
            or self.listing.focus_ticket() != self.focus
            or self.clock() >= previous.restore_until
        ):
            return False
        if not publish_rows(self.listing.submit_items, rows, lambda: self.dismissed() or not self.binding.is_current()):
            return False
        if targets:
            expires = previous.expires if self.restoring else self.clock() + 30
            self.handoff.remember(self.scope, request, cards, total, targets, expires=expires)
        return True

    def finish_browse(self, *, succeeded: bool, previous, request: dict) -> bool:
        """Single-shot endOfDirectory, restore arming, and invalidation ack.

        Returns True when the caller should clear outcome (dismissed).
        """
        if not succeeded and self.focus and previous is not None:
            try:
                if not self.listing.is_aborted() and self.listing.cancel_read_active():
                    self.handoff.arm_restore(
                        previous,
                        focus=self.focus,
                        request=request,
                        now=self.clock(),
                    )
            except RuntimeError:
                pass  # The window can disappear before the terminal callback.
        self.listing.end_directory(succeeded=succeeded, cache_to_disc=False)
        if self.dismissed():
            return True
        if succeeded and not self.restoring and self.read_revision is not None and self._invalidation_confirmer is not None:
            try:
                self._invalidation_confirmer(self.source.id, self.revision, self.read_revision)
            except Exception:
                pass
        return False


def finish_home_listing(listing, rows, succeeded: bool, stopped, *, confirm=None) -> bool:
    """Recheck ownership after Kodi copies the batch, without probing its handle again."""
    published = False
    try:
        published = (succeeded and publish_rows(listing.submit_items, rows, stopped)
                     and (confirm is None or confirm()))
        return published
    finally:
        listing.end_directory(succeeded=published, cache_to_disc=False)


def _recent_batches(sources, load, current, browsing):
    """One bounded read per source. Only the directory thread ever probes Kodi."""
    from queue import Empty, SimpleQueue
    from threading import Event, Thread

    ready, stop, workers = SimpleQueue(), Event(), []

    def fetch(index, source, revision):
        try:
            page = load(source, revision, stop.is_set)
        except (PanError, LibraryError, ValueError, OSError, RuntimeError):
            page = None
        except BaseException as error:
            ready.put((index, error))
            return
        ready.put((index, page))

    try:
        if any(source.location.startswith('https://') for source, _ in sources):
            # The TLS context is cached, but concurrent first misses would each
            # load the operating system trust store into this same interpreter.
            from bobbi_core.bounded_http import default_tls_context
            try:
                default_tls_context()
            except OSError:
                pass  # Independent HTTP sources can still be used.
        for index, (source, revision) in enumerate(sources):
            if not current():
                return
            worker = Thread(target=fetch, args=(index, source, revision), name='BobbiRecent')
            worker.start()
            workers.append(worker)
        remaining = len(workers)
        for initial in (True, False):
            pages, failed, until = {}, False, None
            while remaining:
                if not current():
                    return
                timeout = .05 if until is None else until - time.monotonic()
                if timeout <= 0:
                    # A focused row stays usable while Kodi fetches its replacement.
                    # A subset could drop the selected path without refilling it
                    # under the cursor. Finish these same bounded reads.
                    if browsing():
                        initial, until = False, None
                        continue
                    break
                try:
                    index, page = ready.get(timeout=timeout)
                except Empty:
                    continue
                if isinstance(page, BaseException):
                    raise page
                remaining -= 1
                if page is None:
                    failed = True
                else:
                    pages[str(index)] = page
                    if initial and page and until is None:
                        # A small grace period avoids reloading a row of equally fast servers.
                        until = time.monotonic() + .03
            yield pages, remaining, failed
            if not remaining:
                return
    finally:
        stop.set()
        for worker in workers:
            worker.join()


class EmbyHomeRailFence:
    """Deep Home rail orchestrator behind explicit listing, store, cache, and origin adapters."""

    def __init__(
        self,
        *,
        listing,
        binding_factory,
        registry_opener,
        cache_factory,
        origin_fetcher,
        card_renderer,
        content_type_fn,
        clock=time.monotonic,
        observer=None,
        recent_fetcher=None,
    ):
        self.listing = listing
        self.binding_factory = binding_factory
        self.registry_opener = registry_opener
        self.cache_factory = cache_factory
        self.origin_fetcher = origin_fetcher
        self.card_renderer = card_renderer
        self.content_type_fn = content_type_fn
        self.clock = clock
        self.observer = observer
        self.recent_fetcher = recent_fetcher

    def execute(self, params: dict, *, cache_only=False):
        started = self.clock()
        outcome = 'ok'
        succeeded = False
        root = None
        store = None
        close_store = False
        rows = []
        media_types = []
        published_sources = []
        emby_sources = []
        cache = cached_pages = None
        recent = None
        pending = 0
        pages = {}
        assembled = started
        confirm = None

        stopped = self.listing.is_aborted

        try:
            section = params.get('section', '')
            provider = params.get('provider', 'all')
            source_id = params.get('source', '')
            if (provider != 'all' and provider not in PROVIDERS
                    or section not in ('resume', 'recent', 'nextup', 'favorites', 'genres', 'collections', 'library')
                    or stopped()):
                return outcome
            if section == 'library':
                if not source_id:
                    return outcome
                try:
                    query = 'folder:' + identifier(params.get('library'))
                except ValueError:
                    return outcome
            else:
                query = 'view:' + section
            try:
                binding = self.binding_factory()
                root = binding.root()
            except (OSError, ValueError, RuntimeError):
                return outcome

            tag = profile_tag(root)
            try:
                store, close_store, missing_registry = self.registry_opener(root)
            except LibraryError:
                # Transient boot lock contention or read-only schema lag must
                # yield an empty Home widget rather than a Kodi GetDirectory error.
                outcome = 'unavailable'
                succeeded = True
                return outcome
            if missing_registry:
                succeeded = True
                return outcome

            try:
                emby_sources, browse_binding = collect_home_sources(store, stopped, provider, source_id)
            except LibraryError:
                outcome = 'unavailable'
                succeeded = True
                return outcome
            if stopped():
                return outcome
            if not emby_sources:
                succeeded = True
                return outcome

            cancelled = self.listing.make_cancel_probe(stopped, self.clock)

            def owned(registry, at=None):
                # Both live workers and the publisher use this same authority.
                # Only a cache hit also depends on the snapshot key and TTL.
                return ((cache is None or (cache.matches_revision() if at is None else cache.current(at)))
                        and binding.is_current() and same_server_selection(registry, browse_binding))

            def current() -> bool:
                nonlocal outcome
                if cancelled():
                    outcome = None
                    return False
                if not owned(store):
                    outcome = 'changed'
                    return False
                return True

            multi_source = len(emby_sources) > 1
            per_source_limit = min(PAGE, max(4, PAGE // len(emby_sources)))
            rail_deadline = started + HOME_RAIL_TOTAL_BUDGET_SECONDS

            if 'rail' in params:
                rail = params['rail']
                expected = ('emby' if provider == 'all' else provider) + '_' + section
                if rail not in (expected, 'pinned_1', 'pinned_2'):
                    outcome = 'changed'
                    return outcome
                try:
                    cache = self.cache_factory(
                        binding, rail, params.get('revision', ''), browse_binding, emby_sources
                    )
                except (AttributeError, OSError, ValueError, TypeError, KeyError, RuntimeError):
                    outcome = 'changed'
                    return outcome
                now = self.clock()
                if not cache.matches_revision():
                    outcome = 'changed'
                    return outcome
                if not current():
                    return outcome
                # If host runtime.json rotated at Kodi boot while the widget
                # revision still matches, skip the disk cache and fall back to
                # a live read instead of failing GetDirectory with succeeded=False.
                if cache.current(now):
                    cached_pages = cache.peek(now) if cache_only else cache.read(now)
                else:
                    cache.ticket = None

            if cache_only and cached_pages is None:
                succeeded = current()
                return 'cold' if succeeded else outcome

            hit = cached_pages is not None
            if (not hit and multi_source and section == 'recent' and params.get('rail') == 'emby_recent'
                    and cache.ticket is not None and self.recent_fetcher is not None):
                budget = home_source_budget(rail_deadline - self.clock(), len(emby_sources), 0)

                def load(source, rev, stop):
                    return self.recent_fetcher(binding, source, rev, per_source_limit, budget, stop, owned)

                recent = _recent_batches(emby_sources, load, current, self.listing.browsing_recent)
                first = next(recent, None)
                if first is None:
                    return outcome
                cached_pages, pending, failed = first
                if failed:
                    outcome = 'unavailable'

            for index, (source, rev) in enumerate(emby_sources):
                if len(rows) >= PAGE:
                    break
                if section in ('favorites', 'genres') and not protocol(source.metadata['provider']).favorites:
                    continue
                if cached_pages is not None:
                    if str(index) not in cached_pages:
                        continue
                    page_rows = cached_pages[str(index)]
                else:
                    if not current():
                        return outcome
                    if not same_source(store, source, rev):
                        continue
                    remaining = rail_deadline - self.clock()
                    if remaining <= 0.25:
                        outcome = 'unavailable'
                        break
                    budget = home_source_budget(remaining, len(emby_sources), index)
                    try:
                        page_rows = self.origin_fetcher(
                            source, rev, query, per_source_limit, budget,
                            cancelled=cancelled, current=current, store=store,
                        )
                    except (PanError, LibraryError, ValueError, OSError) as error:
                        if cancelled() or str(error) == 'PAN_OPERATION_CANCELLED':
                            outcome = None
                            return outcome
                        outcome = 'unavailable'
                        continue

                if page_rows is None or not current():
                    return outcome
                if not same_source(store, source, rev):
                    continue

                # Remember a confirmed empty page separately from an absent
                # source, a failed read or a nonempty page with invalid cards.
                if not page_rows and cache is not None and cache.ticket is not None:
                    pages[index] = []
                start = len(rows)
                # Six full four-card responses must not crowd out the last
                # account. Redistribute unused places as each result arrives.
                remaining_sources = len(emby_sources) - index
                slots = min(per_source_limit, (PAGE - start + remaining_sources - 1) // remaining_sources)
                for record in page_rows:
                    if cancelled():
                        outcome = None
                        return outcome
                    if len(rows) - start >= slots:
                        break
                    try:
                        rendered = self.card_renderer(
                            root, store, record, source, rev, tag,
                            resume=section == 'resume', multi_source=multi_source,
                        )
                    except (PanError, ValueError, TypeError, KeyError, AttributeError):
                        outcome = 'unavailable'
                        continue  # A malformed item cannot swallow another account's page.
                    if rendered is None:
                        continue
                    row, media_type = rendered
                    rows.append(row)
                    media_types.append(media_type)
                    if cache is not None and cache.ticket is not None:
                        pages.setdefault(index, []).append(record)
                if len(rows) > start:
                    published_sources.append((source, rev, start, len(rows)))

            if not current():
                return outcome
            if self.listing.has_handle and media_types:
                try:
                    self.listing.set_content(self.content_type_fn(media_types))
                except RuntimeError:
                    outcome = None
                    return outcome
            live_rows, live_sources = [], []
            for source, rev, lo, hi in published_sources:
                if same_source(store, source, rev):
                    live_rows.extend(rows[lo:hi])
                    live_sources.append((source, rev))
            if len(live_rows) != len(rows):
                pages.clear()
            rows = live_rows

            assembled = self.clock()
            if not owned(store, assembled if hit else None):
                outcome = 'changed'
                return outcome

            def confirm():
                # Selection alone cannot detect removal of a non-active account.
                return (owned(store, self.clock() if hit else None)
                        and all(same_source(store, source, rev) for source, rev in live_sources))

            succeeded = True
        finally:
            try:
                if self.listing.has_handle:
                    published = finish_home_listing(self.listing, rows, succeeded, stopped, confirm=confirm)
                    if published and pages and cache is not None:
                        complete_empty = (outcome == 'ok' and not rows
                                          and len(pages) == len(emby_sources))
                        if rows or complete_empty:
                            partial = bool(pending) or outcome != 'ok' or complete_empty
                            cache.write(assembled, partial, pages, store, stopped)
                        if pending and cache.written:
                            # Kodi's manual-reset SetDone releases the directory job.
                            # Never probe its handle or create more ListItems afterwards.
                            cancelled = stopped
                            completed = next(recent, None)
                            if completed is not None and current():
                                late, _, failed = completed
                                if failed:
                                    outcome = 'unavailable'
                                if late:
                                    pages.update(late)
                                    refresh = self.listing.can_refresh_recent if any(late.values()) else None
                                    cache.write(self.clock(), outcome != 'ok', pages, store, stopped, refresh=refresh)
                    if succeeded and not published:
                        outcome = None
            finally:
                if recent is not None:
                    recent.close()
                if store is not None and close_store:
                    store.close()
            if emby_sources and outcome is not None and not stopped() and self.observer is not None:
                self.observer(root, 'emby_browse', outcome, started)
        return outcome
