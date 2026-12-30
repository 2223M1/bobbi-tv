"""A profile-bound stock Kodi host. HTTP workers submit bounded requests to the playback owner."""
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import time

from .account_manager import AccountManager, AccountError
from .paths import file_stamp
from .runtime import Runtime
from bobbi_core.server_ref import PROVIDERS as SERVER_PROVIDERS


_OWNER_ADMISSION = .25
_STANDARD_OWNER_REPLY = 1.0


class _Call:
    def __init__(self, value, lifecycle=False, *, admission=_OWNER_ADMISSION):
        self.value, self.deadline = value, time.monotonic() + admission
        self.lifecycle = lifecycle
        self.done, self.lock = Event(), Lock()
        self.admission_lock = Lock()
        self.started = False
        self.cancelled, self.result, self.error = False, None, False

    def admit(self):
        # The caller can cancel while profile or quiescence checks are blocked.
        # Only the final claim is locked; dispatch and checks remain outside it.
        with self.admission_lock:
            if self.cancelled or time.monotonic() >= self.deadline:
                return False
            self.started = True
            return True

    def timeout(self, *, wait_started=False):
        with self.admission_lock:
            if wait_started and self.started:
                return True
            self.cancelled = True
            return False


class Host:
    def __init__(self, root, report=lambda code: None, stream_factory=None,
                 profile_current=None, plugin_root=None, file_history=None, plex_binding=None,
                 subtitle_root=None, catalog_titles=None):
        self.root, self.report = Path(root), report
        self.profile_current = profile_current or (lambda: True)
        self.plugin_root = Path(plugin_root) if plugin_root is not None else None
        self.subtitle_root = Path(subtitle_root) if subtitle_root is not None else None
        from bobbi_core.source_library import Store
        self.source_libraries = (Store(self.plugin_root, active=self.check_profile)
                                 if self.plugin_root is not None else None)
        self.share_cache_path = (self.plugin_root.parent / 'script.module.bobbi.catalog' / 'cache.sqlite3'
                                if self.plugin_root is not None else None)
        self.file_history = file_history  # Profile-bound adapter supplied by plugin composition.
        self.catalog_titles = catalog_titles
        self.plex_binding, self.server_poll_due = plex_binding, 0
        self.profile_revoked = False
        self.stream_factory = stream_factory
        self.media_gateway = None
        self.accounts = self.streams = self.engine = self.images = self.primary_art = None
        self.pans = None  # Optional native providers; never replaces the 115 owner.
        self.source_streams = None  # Optional STRM/T4; no listener or IO at startup.
        self.shared_directory = None
        self.share_reads = None
        self.catalog = None  # Opt-in personal directory index; no startup IO.
        self.catalog_open = Lock()
        self.server_inbox, self.index_worker = deque(maxlen=64), None
        self.check_saved_index = True
        self.downloads = None
        self.playback_accounts = None
        self.pan_unsubscribe = lambda: None
        self.owner = self.preparation = None
        self.preparation_attempted = False
        self.preparation_root = None
        self.playing = True
        self.calls = Queue(maxsize=32)
        self._owner_wake = Event()
        self.account_changes = Event()
        self._account_retry = False
        self.owner_account_changed = None
        self.playback_observers = []
        self._emby_av_recorded = []
        self.owned_tracks = {}
        self.emby_invalidation = None
        self.emby_sessions = None
        self._registry_stamp = None
        self.lock = Lock()
        self.engine_check = 0
        self.diagnostic_due, self.diagnostic_worker = time.monotonic() + 30, None
        self.engine_worker, self.engine_lock = None, Lock()
        self.refresh = self.refresh_worker = self.refresh_result = None
        self.idle_probe = lambda: False
        self.can_quiesce = lambda: False
        self.refresh_due, self.idle_check, self.idle = 0, 0, False
        self.stopping = Event()
        self.runtime = Runtime(self.dispatch, self.root / 'runtime.json')
        self.runtime.report = report
        self.unsubscribe = lambda: None

    def start(self):
        if not self.check_profile():
            raise ValueError('PROFILE_CHANGED')
        def prepare():
            self.accounts = AccountManager(self.root / '115-os_linux.json')
            from .playback_accounts import PlaybackAccounts
            self.playback_accounts = PlaybackAccounts(
                self.accounts,
                lambda: None if self.stopping.is_set() else self._pans(),
                registry_root=self.root,
                current=lambda: not self.stopping.is_set() and self.check_profile(),
            )
            self.unsubscribe = self.accounts.subscribe(self._account_changed)
        self.runtime.start(prepare=prepare)
        try:
            from bobbi_core.image_cache import ImageService
            from .emby_artwork import reader
            self.primary_art = reader(self.root, lambda: not self.stopping.is_set() and self.check_profile())
            self.images = ImageService(self.root, report=self.report, private_art=self.primary_art)
            self.images.start()
        except (ImportError, OSError, ValueError, RuntimeError):
            if self.images is not None:
                self.images.close()
            self.images = self.primary_art = None
            self.report('IMAGE_SERVICE_UNAVAILABLE')

    def _account_changed(self, previous, current):
        # Each stream owner revokes its own leases. Kodi has no conditional
        # global Stop, so a late account callback must never stop a new film.
        self.account_changes.set()
        self._owner_wake.set()
        if getattr(self, 'share_reads', None) is not None:
            self.share_reads.clear()

    def _share_reader(self, expected):
        """Only the profile owner can share normalized rows between requests."""
        from bobbi_catalog.api import Client, ShareReadCache
        client = Client(session=self.accounts.credentials(expected), account_scope=expected)
        with self.lock:
            if self.share_reads is None:
                self.share_reads = ShareReadCache(lambda account: not self.stopping.is_set()
                    and self.check_profile() and self.accounts.is_current(account))
            client.read_cache = self.share_reads
        return client

    def _media_gateway(self):
        # Always under self.lock. Attaching the first stream starts the listener.
        if self.media_gateway is None:
            from bobbi_core.share_stream import MediaGateway
            self.media_gateway = MediaGateway(lambda: not self.stopping.is_set() and self.check_profile())
        return self.media_gateway

    def _shares(self):
        with self.lock:
            if self.stopping.is_set():
                raise ValueError('RUNTIME_NOT_READY')
            if self.streams is None:
                if self.stream_factory is not None:
                    self.streams = self.stream_factory(self.accounts)
                else:
                    from bobbi_core.share_stream import ShareStream, observation_line
                    from bobbi_core.share_catalog import resolve
                    from .paste_share import registration
                    from bobbi_catalog.api import Client, valid_cdn
                    from .transport_preferences import load as transport_mode
                    from .ce_share_origin import installed_reader
                    try:
                        progressive = transport_mode(self.root)
                    except (OSError, ValueError):
                        progressive = False
                        self.report('SHARE_PREFERENCE_INVALID_USING_BLOCK')
                    def resolve_selected(body, expected):
                        session = self.accounts.credentials(expected)
                        client = Client(session=session, account_scope=expected)
                        if '_paste' in body:
                            address = body['_paste'].resolve(client)
                        else:
                            source = self.source_libraries.current() if self.source_libraries is not None else None
                            address = resolve(body, client=client, source=source, cache_path=self.share_cache_path)
                        self.accounts.require_current(expected)
                        return address
                    def validate(body):
                        if '_paste' not in body:
                            self._selected_share(body)
                    self.streams = ShareStream(validate, resolve_selected, valid_cdn, body_check=registration,
                        report=self.report, observer=lambda row: self.report(observation_line(row)),
                        account=self.accounts, progressive=progressive, origin_factory=installed_reader(),
                        gateway=self._media_gateway())
            return self.streams

    def _selected_share(self, body):
        from bobbi_core.share_catalog import selected
        source = self.source_libraries.current() if self.source_libraries is not None else None
        return selected(body, source=source, cache_path=self.share_cache_path)

    def _pans(self):
        with self.lock:
            if self.stopping.is_set():
                raise ValueError('RUNTIME_NOT_READY')
            if self.pans is None:
                from .pan_service import PanService
                from .server_accounts import Accounts as ServerAccounts
                servers = ServerAccounts(self.root, plex=self.plex_binding,
                    current=lambda: not self.stopping.is_set() and self.check_profile())
                self.pans = PanService(self.root, self.accounts, servers=servers, gateway=self._media_gateway())
                self.pans.offline_removed = self._offline_removed
                self.pan_unsubscribe = self.pans.accounts.subscribe(self._account_changed)
            return self.pans

    def _offline_removed(self, expected, source_hash, files):
        from .pan_115_accounts import legacy_scope
        preparation = self.preparation
        if preparation is not None:
            try:
                preparation.retire_offline(legacy_scope(expected), source_hash, files)
            except (OSError, RuntimeError, ValueError):
                # The remote write has already succeeded. Never repeat it.
                self.report('PREPARATION_RETIRE_UNCONFIRMED')

    def _catalog(self):
        if self.catalog is not None and not self.stopping.is_set():
            return self.catalog
        pans = self._pans()
        # A first upgrade can rebuild many thousands of projections. Serialize
        # only this owner, so playback and account revocation can still proceed.
        with self.catalog_open:
            if self.stopping.is_set() or not self.check_profile():
                raise ValueError('RUNTIME_NOT_READY')
            if self.catalog is None:
                from .catalog_service import CatalogService
                opened = CatalogService(self.root, pans, playing=lambda: self.playing,
                    file_facts=getattr(self.file_history, 'media_facts', None), profile_current=self.check_profile,
                    catalog_titles=self.catalog_titles)
                if self.stopping.is_set() or not self.check_profile():
                    opened.close()
                    raise ValueError('RUNTIME_NOT_READY')
                self.catalog = opened
            return self.catalog

    def _emby_runtime(self, *, playback=True):
        with self.lock:
            if self.stopping.is_set():
                raise ValueError('RUNTIME_NOT_READY')
            if self.emby_invalidation is None:
                from .emby_session import EmbyInvalidationHub
                self.emby_invalidation = EmbyInvalidationHub(self.root, observe_server=self._observe_server)
            if playback and self.emby_sessions is None:
                from .emby_session import EmbySessionReporter
                self.emby_sessions = EmbySessionReporter(self.root, self.emby_invalidation,
                    current=lambda: not self.stopping.is_set() and self.check_profile())
                self.playback_observers.append(self.emby_sessions.on_playback_event)
            return self.emby_invalidation, self.emby_sessions

    def _observe_server(self, source_id, generation, item_ids, added=()):
        """The socket reader must never open SQLite or wait for a scanner."""
        if not self.stopping.is_set():
            self.server_inbox.append((source_id, generation, item_ids, added))

    def _open_existing_index(self):
        from sqlite3 import Error as SQLiteError
        try:
            if self.check_profile() and (self.root / 'media-index.sqlite3').is_file():
                self._catalog()  # An existing index may need a first-use migration.
            else:
                self.server_inbox.clear()
        except (OSError, ValueError, RuntimeError, SQLiteError):
            self.server_inbox.clear()

    def emby_widget_sources(self):
        """Worker-only snapshot. Never expose credentials to the widget, even transiently."""
        path = self.root / 'libraries.sqlite3'
        sources = ()
        if path.is_file():
            from .libraries import ProfileRegistryGate
            store = ProfileRegistryGate(self.root, self.check_profile).open(read_only=True, timeout=0.05)
            try:
                sources = tuple((src.id, rev) for src, rev, _ in store.directory_rows(servers_only=True)
                                if src.password and rev)
            finally:
                store.close()
        if self.emby_invalidation is not None:
            self.emby_invalidation.retain_ws_listeners(set(sources))
        return sources

    def leave_home(self):
        """Drop browse-only work, keeping the player's original session and credentials."""
        self.idle = False
        self.idle_check = 0
        if getattr(self, 'downloads', None) is not None:
            self.downloads.interrupt()
        if self.catalog is not None:
            self.catalog.updates.idle = False
            self.catalog.keywords.interrupt()
        if self.emby_invalidation is not None:
            self.emby_invalidation.retain_ws_listeners(set())

    def emby_widget_revision(self, source_id, generation):
        hub, _ = self._emby_runtime(playback=False)
        hub.ensure_ws_listener(source_id, generation)
        # A visible widget samples memory only. A missing WebSocket must not
        # turn every Kodi idle tick into an authenticated server poll.
        return hub.snapshot(source_id, generation)['revision']

    def _maybe_attach_emby_observer(self, data):
        if isinstance(data, dict):
            meta = data.get('_owned_source')
            if isinstance(meta, dict) and meta.get('provider') in SERVER_PROVIDERS:
                self._emby_runtime()

    def bind_owner(self, dispatch, account_changed=None):
        # A startup reservation belongs to neither adapter. It cannot be
        # imported into a newly bound player without its selection epoch.
        with self.lock:
            pending = getattr(self, '_active_owned_request', None)
            if pending is not None:
                if pending in self.owned_tracks:
                    self.owned_tracks[pending]['cancelled'] = True
                self._active_owned_request = None
            self.owner = dispatch  # Only the owner thread binds an adapter.
            self.owner_account_changed = account_changed

    def bind_preparation(self, dispatch):
        self.preparation = dispatch  # An explicit capability, not a guessed endpoint.

    def configure_preparation(self, root):
        self.preparation_root = Path(root)

    def subtitle_candidates(self):
        if self.plugin_root is None or self.subtitle_root is None or not self.check_profile():
            raise ValueError('SUBTITLE_PROFILE_UNAVAILABLE')
        from bobbi_core.subtitle_candidates import AssrtCandidates
        return AssrtCandidates(None, self.plugin_root / 'subtitle-cache283',
            token_file=self.plugin_root / 'assrt-token', preparation_root=self.plugin_root / 'preparation',
            accounts=self.accounts, current=self.check_profile)

    def export_subtitle(self, store, record):
        from bobbi_core.subtitle_export import export
        return export(store, record, root=self.subtitle_root, current=self.check_profile)

    def configure_catalog_refresh(self, refresh, idle, delay=60):
        self.refresh, self.idle_probe = refresh, idle
        self.refresh_due = time.monotonic() + max(0, delay)

    def sidecar_candidate(self, body, context, deadline, cancelled):
        if self.subtitle_root is None or not self.check_profile():
            raise ValueError('SUBTITLE_PROFILE_UNAVAILABLE')
        if not isinstance(body, dict) or 'account' not in body:
            raise AccountError('ACCOUNT_SCOPE_INVALID')
        expected = self.accounts.require_current(body['account'])
        selected = {key: body[key] for key in ('locator', 'guid', 'title', 'size', 'media')}
        from bobbi_core.share_subtitles import fetch_candidate
        client = self._share_reader(expected)
        candidate = fetch_candidate(selected, context, deadline,
                                   lambda: cancelled() or not self.check_profile(), client=client,
                                   account_guard=lambda: self.accounts.is_current(expected),
                                   account_scope=expected, selected=self._selected_share, root=self.subtitle_root)
        if candidate.get('account_scope') != expected:
            raise AccountError('SUBTITLE_ACCOUNT_SCOPE_MISSING')
        return self.accounts.run_if_current(expected, lambda: candidate)

    def _owner_request(self, body, lifecycle=False, *, admission=_OWNER_ADMISSION, finish_admitted=False):
        if self.owner is None:
            raise ValueError('NATIVE_OWNER_UNAVAILABLE')
        job = _Call(body, lifecycle=lifecycle, admission=admission)
        try:
            self.calls.put_nowait(job)
            self._owner_wake.set()
        except Full:
            raise OSError('NATIVE_OWNER_BUSY') from None
        if not job.done.wait(max(0, job.deadline - time.monotonic())):
            # The stock resident can finish Emby selection after the caller's
            # normal admission window; wait for that same job, never replay it.
            # A queued select still expires at the original deadline.
            finish_by = job.deadline + (_STANDARD_OWNER_REPLY - admission)
            if not job.timeout(wait_started=finish_admitted):
                raise TimeoutError('NATIVE_OWNER_TIMEOUT')
            if not job.done.wait(max(0, finish_by - time.monotonic())):
                job.timeout()
                raise TimeoutError('NATIVE_OWNER_TIMEOUT')
        if job.error:
            if job.error == 'unavailable':
                raise OSError('NATIVE_OWNER_UNAVAILABLE')
            raise ValueError('NATIVE_OWNER_REJECTED')
        return job.result

    def check_profile(self):
        """Revoke this host permanently; the owning loop performs its drain."""
        if not self.profile_revoked:
            try:
                if self.profile_current() is not True:
                    self.profile_revoked = True
            except (OSError, ValueError, RuntimeError):
                self.profile_revoked = True
            if self.profile_revoked:
                self.stopping.set()
                try:
                    self.report('PROFILE_CHANGED')
                except Exception:
                    pass
        return not self.profile_revoked

    def _file_history(self):
        if self.file_history is None:
            raise OSError('FILE_HISTORY_UNAVAILABLE')
        return self.file_history

    def _reserve_file_writer(self, claim):
        ref = claim['file_ref']
        personal_115 = ref['provider'] == '115'
        # A folder click has no prior selection. Consume its ticket first, then
        # let select queue the old session's final report before begin advances the writer.
        if claim.pop('from_directory', False) and personal_115 and self.owner is not None:
            request, account = claim['request_id'], claim['account']
            selected = self._owner_request(dict(operation='select', request_id=request, account=account))
            if not selected or selected.get('request_id') != request or not self.check_profile():
                raise OSError('NATIVE_OWNER_UNAVAILABLE')
            self._pans().accounts.require_current(account)
            claim['owner_selected'] = True
        try:
            files = self._file_history()
            writer = getattr(getattr(self, 'playback', None), 'history', None)
            pending = getattr(writer, 'pending_file', None)
            if personal_115 and pending:
                history = files.begin(ref, pending=pending(self.plugin_root, claim['account'], ref))
            else:
                history = files.begin(ref)
            return {key: history[key] for key in ('generation', 'session_id')} if history else None
        except (ImportError, ValueError, OSError, RuntimeError):
            return None

    def dispatch(self, action, body):
        if not self.check_profile():
            raise OSError('PROFILE_CHANGED')
        result = self._dispatch(action, body)
        if not self.check_profile():
            raise OSError('PROFILE_CHANGED')
        return result

    def _dispatch(self, action, body):
        if self.stopping.is_set() or self.accounts is None:
            raise ValueError('RUNTIME_NOT_READY')
        if not isinstance(body, dict):
            raise ValueError('RUNTIME_FIELDS')
        if action == 'refresh_owned_glass' and set(body) == {'tx'} and isinstance(body['tx'], str):
            from .glass_settings import refresh_owned
            return refresh_owned(tx=body['tx'], current=lambda: (
                not self.stopping.is_set() and self.check_profile() and self.can_quiesce()))
        if action == 'server_art_page' and set(body) == {'source', 'generation', 'issued', 'pairs', 'signature'}:
            return bool(self.primary_art and self.primary_art.observe(**body))
        if action == 'library_directory' and set(body) == {'source', 'rev', 'relative', 'offset', 'limit'}:
            with self.lock:
                if self.shared_directory is None:
                    from .shared_directory import SharedDirectory
                    self.shared_directory = SharedDirectory(
                        self.root, lambda: not self.stopping.is_set() and self.check_profile())
            return self.shared_directory.read(**body)
        if action == 'source_stream_open':
            with self.lock:
                if self.stopping.is_set():
                    raise ValueError('RUNTIME_NOT_READY')
                if self.source_streams is None:
                    from .source_streams import SourceStreams
                    self.source_streams = SourceStreams(self.root,
                        lambda: not self.stopping.is_set() and self.check_profile(), gateway=self._media_gateway())
                streams = self.source_streams
            return streams.open(body)
        if action == 'pan_prepare_history_play' and {'history_id', 'request_id'} <= set(body) <= {
                'history_id', 'request_id', 'start_only', 'continuation', 'resumable'}:
            from .pan_history import prepare_history_play
            return prepare_history_play(self._pans(), self._file_history().get(body['history_id']), body['request_id'],
                start_only=body.get('start_only', False), continuation=body.get('continuation'), resumable=body.get('resumable', False))
        if isinstance(action, str) and action.startswith('pan_'):
            if action == 'pan_claim_play' and set(body) == {'ticket'} and self.catalog is not None:
                result = self.catalog.claim_play(body['ticket'])
            else:
                result = self._pans().dispatch(action, body)
            if action == 'pan_directory' and self.file_history is not None and 'expected' in result:
                from .pan_directory import attach_progress
                attach_progress(result, self.file_history)
                self._pans().accounts.require_current(result['expected'])
            if action == 'pan_claim_play' and isinstance(result, dict) and result.get('file_ref'):
                result['history'] = self._reserve_file_writer(result)
            return result
        if action == 'catalog_history' and 'expected' in body and set(body) <= {'expected', 'offset', 'limit'}:
            from .pan_history import history_summary
            return history_summary(self._pans(), history=self._file_history(), catalog=self._catalog(), **body)
        if action == 'catalog_history_links' and set(body) == {'history_ids'}:
            from .catalog_navigation import history_links
            history = self._file_history()
            return history_links(self._catalog(), self._pans(), history=history, **body)
        if action == 'catalog_picker_variants' and set(body) in ({'target'}, {'provider', 'target'}):
            from .catalog_picker import discover
            return discover(self, **body)
        if action == 'catalog_public_holdings' and set(body) == {'identities'}:
            from .catalog_navigation import public_holdings
            return public_holdings(self._catalog(), self._pans(), **body)
        if isinstance(action, str) and action.startswith('catalog_'):
            return self._catalog().dispatch(action, body)
        if action == 'jobs' and set(body) <= {'kind', 'expected', 'task', 'offset', 'limit'}:
            if body.get('kind') == 'scan':
                return self._catalog().dispatch('catalog_jobs', {k: v for k, v in body.items() if k != 'kind'})
            if body.get('kind') == 'preparation':
                scope = self.accounts.require_current(body.get('expected'))
                if self.preparation is None:
                    return dict(items=[], next_offset=None, state='NOT_CONFIGURED')
                return self.preparation.request('jobs', {k: v for k, v in body.items() if k not in ('kind', 'expected')}, scope)
            raise ValueError('JOB_KIND_INVALID')
        if action == 'quiesce' and body == {'protocol': 1} and type(body['protocol']) is int:
            # Serialized with playback, never decide isPlaying on an HTTP
            # worker. The existing per-instance bearer token scopes this call.
            return self._owner_request(body, lifecycle=True)
        if action == 'account_status' and not body:
            return self.accounts.snapshot()
        if action == 'cloud_status' and not body:
            # A local view of the existing owners, not another health checker.
            # Account->preparation lock ordering matches account revocation.
            scope = self.accounts.snapshot()
            def view():
                if self.preparation is not None:
                    state = self.preparation.snapshot()
                    if state.get('account') is not None and state['account'] != scope:
                        state = dict(state='WAITING_ACCOUNT' if not scope['authenticated'] else 'STARTING')
                else:
                    state = dict(state='UNAVAILABLE' if self.preparation_attempted else
                                 'STARTING' if (self.root / 'preparation.json').is_file() else 'NOT_CONFIGURED')
                dependency = state.get('dependency') or {}
                return dict(authenticated=scope['authenticated'], preparation=dict(
                    state=state['state'], dependency=dependency.get('state', 'UNVERIFIED'),
                    ready=dependency.get('ready') is True))
            return self.accounts.run_if_current(scope, view, authenticated=False)
        if action == 'account_install' and set(body) == {'credentials', 'expected'}:
            return self.accounts.install(body['credentials'], body['expected'])
        if action == 'account_logout' and set(body) == {'expected'}:
            return self.accounts.logout(body['expected'])
        if action == 'share_paste':
            from .paste_share import dispatch
            return dispatch(body, self.accounts, self._shares,
                            lambda: not self.stopping.is_set() and self.check_profile())
        if action == 'share_open' and 'account' in body:
            expected = self.accounts.require_current(body['account'])
            payload = {key: value for key, value in body.items() if key != 'account'}
            return self._shares().register(payload, account=expected)
        if action == 'share_known_failures':
            from bobbi_core.share_failure import proofs
            if set(body) != {'account', 'proofs'}:
                raise ValueError('SHARE_PROOFS_INVALID')
            submitted = proofs(body['proofs'])
            expected = self.accounts.require_current(body['account'])
            streams = self.streams
            return self.accounts.run_if_current(expected,
                lambda: dict(account=expected, denied=[dict(tuple_sha256=key, checked_at=submitted[key])
                    for key in (streams.denied_proofs(expected, submitted) if streams else [])]))
        if action == 'share_open_diagnostic':
            # Explicit maintainer experiment; no preference, second daemon or
            # change to an existing ordinary registration is permitted. Both
            # open_range modes pass the same closed mode/duration validator.
            from bobbi_core.share_stream import checked, checked_diagnostic
            if set(body) != {'request_id','locator','guid','title','size','media','account','diagnostic'}:
                raise ValueError('SHARE_DIAGNOSTIC_INVALID')
            diagnostic = checked_diagnostic(body['diagnostic'])
            payload = checked({key: value for key, value in body.items() if key not in ('account','diagnostic')})
            expected = self.accounts.require_current(body['account'])
            return self._shares().register_diagnostic(payload, expected, diagnostic)
        if action == 'share_subtitle_context' and 'account' in body:
            expected = self.accounts.require_current(body['account'])
            value = self._selected_share({key: body[key] for key in ('locator', 'guid', 'title', 'size', 'media')})
            self.accounts.require_current(expected)
            return dict(account=expected, selected=value)
        if action == 'share_search' and set(body) == {'account', 'share', 'query'}:
            import json
            import re
            expected = self.accounts.require_current(body['account'])
            share, query = body['share'], body['query']
            if (not isinstance(share, dict)
                    or not isinstance(share.get('code'), str)
                    or not re.fullmatch(r'[A-Za-z0-9]{1,128}', share['code'])
                    or not isinstance(share.get('password'), str)
                    or not re.fullmatch(r'[A-Za-z0-9]{0,32}', share['password'])
                    or not isinstance(query, str) or not 1 <= len(query) <= 1024
                    or re.search(r'[\x00-\x1f\x7f]', query)):
                raise ValueError('SHARE_SEARCH_FIELDS')
            client = self._share_reader(expected)
            rows = client.search({'code': share['code'], 'password': share['password']}, query,
                deadline=time.monotonic() + 6,
                cancelled=lambda: self.stopping.is_set() or not self.accounts.is_current(expected))
            result = dict(account=expected, rows=rows)
            if len(json.dumps(result, ensure_ascii=True).encode('utf-8')) > 15500:
                raise ValueError('SHARE_SEARCH_REPLY_LIMIT')
            return self.accounts.run_if_current(expected, lambda: result)
        if action == 'owned_playback_reserve' and set(body) == {'request_id', 'account'}:
            import re
            req_id = body.get('request_id')
            if not isinstance(req_id, str) or not re.fullmatch(r'[0-9a-f]{32}', req_id):
                raise ValueError('OWNED_TRACK_INVALID')
            if self.playback_accounts is not None:
                self.playback_accounts.require_current(body['account'])
            with self.lock:
                if self.owner is not None:
                    raise ValueError('OWNED_SELECTION_SUPERSEDED')
                self._active_owned_request = req_id
                self.owned_tracks[req_id] = dict(account=dict(body['account']), data=None, cancelled=False)
                while len(self.owned_tracks) > 32:
                    self.owned_tracks.pop(next(iter(self.owned_tracks)))
            return {'reserved': True, 'request_id': req_id}
        if action == 'owned_playback_current' and set(body) == {'request_id'}:
            req_id = body.get('request_id')
            with self.lock:
                entry = self.owned_tracks.get(req_id)
                active = getattr(self, '_active_owned_request', None) == req_id
            if not entry or not active or entry.get('cancelled'):
                return {'current': False}
            ok = self.playback_accounts.is_current(entry['account']) if self.playback_accounts else True
            # Registry IO can span an adapter bind or another selection.
            with self.lock:
                current = (ok and self.owner is None and self.owned_tracks.get(req_id) is entry
                           and self._active_owned_request == req_id and not entry.get('cancelled'))
            return {'current': bool(current)}
        if action == 'owned_playback_cancel' and set(body) == {'request_id'}:
            req_id = body.get('request_id')
            with self.lock:
                entry = self.owned_tracks.get(req_id)
                if entry is not None:
                    entry['cancelled'] = True
                if getattr(self, '_active_owned_request', None) == req_id:
                    self._active_owned_request = None
            return {'cancelled': True}
        if action == 'owned_playback_track' and set(body) == {'request_id', 'account', 'data'}:
            import re
            req_id = body.get('request_id')
            if not isinstance(req_id, str) or not re.fullmatch(r'[0-9a-f]{32}', req_id):
                raise ValueError('OWNED_TRACK_INVALID')
            if self.playback_accounts is not None:
                self.playback_accounts.require_current(body['account'])
            with self.lock:
                entry = self.owned_tracks.get(req_id)
                if entry is not None and (entry.get('cancelled') or getattr(self, '_active_owned_request', req_id) != req_id):
                    raise ValueError('OWNED_SELECTION_SUPERSEDED')
                self.owned_tracks[req_id] = dict(account=dict(body['account']), data=dict(body['data']), cancelled=False)
                while len(self.owned_tracks) > 32:
                    self.owned_tracks.pop(next(iter(self.owned_tracks)))
            self._maybe_attach_emby_observer(body['data'])
            return {'tracked': True}
        if action == 'emby_user_state' and set(body) == {'source_scope', 'item_id', 'operation'}:
            from .emby_session import _load_emby_client
            from .server_online import protocol
            from .pan_accounts import PanError
            scope_val = body['source_scope']
            op = body['operation']
            if (
                not isinstance(scope_val, dict)
                or scope_val.get('kind') != 'emby_source'
                or op not in ('played', 'unplayed', 'favorite', 'unfavorite')
                or not isinstance(body.get('item_id'), str)
            ):
                raise ValueError('EMBY_USER_STATE_INVALID')
            if self.playback_accounts is not None and not self.playback_accounts.is_current(scope_val):
                raise PanError('PAN_ACCOUNT_CHANGED')
            hub, _ = self._emby_runtime(playback=False)
            sid, gen = scope_val['source_id'], scope_val['generation']
            client, saved = _load_emby_client(self.root, sid, gen)
            if (any(saved[key] != scope_val.get(key) for key in ('provider', 'server_id', 'user_id'))
                    or op in ('favorite', 'unfavorite') and not protocol(saved['provider']).favorites):
                raise PanError('PAN_SCOPE_INVALID')
            def before_write():
                from contextlib import closing
                from .libraries import ProfileRegistryGate
                from bobbi_core.library_contract import LibraryError
                if (self.stopping.is_set() or not self.check_profile()
                        or self.playback_accounts is None or not self.playback_accounts.is_current(scope_val)):
                    raise PanError('PAN_ACCOUNT_CHANGED')
                # Manual commands belong to the visible card, not a running
                # playback. Its original browse revision must still be current.
                try:
                    with closing(ProfileRegistryGate(self.root, self.check_profile).open(read_only=True)) as registry:
                        if registry.source_snapshot(sid)[1] != gen:
                            raise PanError('PAN_ACCOUNT_CHANGED')
                except LibraryError:
                    raise PanError('PAN_ACCOUNT_CHANGED') from None

            before_write()
            client.before_write = before_write
            try:
                with client.session.budget(8):
                    if op in ('played', 'unplayed'):
                        res = client.set_played(body['item_id'], op == 'played')
                    else:
                        res = client.set_favorite(body['item_id'], op == 'favorite')
            except PanError as exc:
                if str(exc) == 'PAN_SERVER_UNAUTHORIZED':
                    hub.mark_auth_state(sid, gen, 'AUTH_REQUIRED')
                elif str(exc) == 'PAN_SERVER_FORBIDDEN':
                    hub.mark_auth_state(sid, gen, 'FORBIDDEN')
                raise
            before_write()
            hub.notify_event(sid, gen, item_ids=[body['item_id']], kind='ManualUserState')
            return res
        if action == 'emby_invalidation_status' and {'source_id', 'generation'} <= set(body) <= {
            'source_id', 'generation', 'confirm', 'expected_revision', 'enable_ws', 'poll_fallback'
        }:
            import re
            sid = body.get('source_id')
            gen = body.get('generation')
            if (
                not isinstance(sid, str)
                or not re.fullmatch(r'[0-9a-f]{32}', sid)
                or not isinstance(gen, str)
                or not re.fullmatch(r'[0-9a-f]{64}', gen)
            ):
                raise ValueError('EMBY_INVALIDATION_INVALID')
            hub, _ = self._emby_runtime(playback=False)
            if body.get('enable_ws') is True:
                hub.ensure_ws_listener(sid, gen)
            if body.get('poll_fallback') is True:
                hub.poll_server_digest(sid, gen)
            if body.get('confirm') is True:
                expected = body.get('expected_revision')
                if type(expected) is not int or expected < 0:
                    raise ValueError('EMBY_INVALIDATION_REVISION_REQUIRED')
                return hub.mark_confirmed(sid, gen, offline=False, expected_revision=expected)
            return hub.snapshot(sid, gen)
        if action in ('playback', 'standard_playback'):
            if body.get('operation') == 'register' and isinstance(body.get('data'), dict):
                self._maybe_attach_emby_observer(body['data'])
            if '_verified_transport' in body:
                raise ValueError('PRIVATE_TRANSPORT_PROOF_REQUIRED')
            if action == 'standard_playback':
                if body.get('operation') == 'current':
                    # Read-only; the resident rechecks the request and account
                    # when it can run, including after a directory transition.
                    return self._owner_request(body, admission=_STANDARD_OWNER_REPLY)
                account = body.get('account')
                if (body.get('operation') == 'select' and isinstance(account, dict)
                        and account.get('kind') == 'emby_source'):
                    return self._owner_request(body, finish_admitted=True)
            return self._owner_request(body)
        if action == 'preparation':
            from bobbi_core.capabilities import IPC_PROTOCOL
            if (set(body) != {'method', 'body', 'protocol', 'account'}
                    or type(body['protocol']) is not int or body['protocol'] != IPC_PROTOCOL):
                raise ValueError('PREPARATION_PROTOCOL')
            if self.preparation is None:
                raise ValueError('PREPARATION_NOT_CONFIGURED')
            # The preparation implementation owns its own deadline/queue. This
            # bridge never fabricates a completed file, subtitle or font proof.
            scope = self.accounts.require_current(body['account'])
            if body['method'] in ('prepare', 'advance', 'prepare_selected', 'manual_magnet', 'magnet_status', 'magnet_retry'):
                # Automatic requests need an observed playback clock. Explicit
                # pre-play requests need the actor's own selected BT reservation.
                check = dict(operation='preparation_current', method=body['method'], account=scope, intent=body['body'])
                if self._owner_request(check) is not True:
                    raise ValueError('PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED')
            return self.preparation.request(body['method'], body['body'], scope)
        if action == 'status' and not body:
            return dict(ready=True, version='0.1.0', quiesce_protocol=1,
                        playback_adapter='starting' if self.owner is None else 'standard',
                        preparation=self.preparation is not None, shares=self.streams is not None,
                        account=self.accounts.snapshot())
        raise ValueError('UNSUPPORTED_ACTION')

    def subscribe_playback(self, listener):
        with self.lock:
            self.playback_observers.append(listener)

    def notify_playback_event(self, payload):
        if isinstance(payload, dict) and payload.get('event') == 'AV_START':
            data_obj = payload.get('data')
            meta = payload.get('source_meta') or (data_obj.get('_owned_source') if isinstance(data_obj, dict) else None)
            req_id = payload.get('request_id')
            if isinstance(meta, dict) and meta.get('provider') in SERVER_PROVIDERS and isinstance(req_id, str) and req_id:
                record_now = False
                with self.lock:
                    if req_id not in self._emby_av_recorded:
                        self._emby_av_recorded.append(req_id)
                        if len(self._emby_av_recorded) > 128:
                            del self._emby_av_recorded[:-128]
                        record_now = True
                if record_now and self.check_profile():
                    try:
                        started_m = float(meta.get('handoff_monotonic') or time.monotonic())
                    except (TypeError, ValueError):
                        started_m = time.monotonic()
                    from .optimization import observe
                    observe(self.root, 'emby_play', 'ok', started_m)
        with self.lock:
            listeners = tuple(self.playback_observers)
        for fn in listeners:
            try:
                fn(payload)
            except Exception:
                pass

    def wake_owner(self):
        self._owner_wake.set()

    def wait_for_work(self, monitor, pending=None):
        """Wake for a local request without polling Kodi more often while idle."""
        self._owner_wake.clear()
        # A producer between clear and wait either left queued work or set
        # the event. Nobody else consumes this queue.
        if not (self.owner_work_pending() or self.stopping.is_set() or pending and pending()):
            self._owner_wake.wait(getattr(self, 'owner_idle_wait', .099))
        # Kodi 21 pumps Python callbacks here. A zero timeout waits forever.
        return monitor.waitForAbort(.001)

    def owner_work_pending(self):
        """Queued work bypasses the resident's idle interval without doing IO."""
        return (not self.calls.empty()
                or (self.owner_account_changed is not None and self.account_changes.is_set()))

    def tick(self):
        if not self.check_profile() or self.stopping.is_set():
            return
        if (getattr(self.pans, 'servers', None) is not None or getattr(self, 'root', None) is not None) and time.monotonic() >= getattr(self, 'server_poll_due', float('inf')):
            self.server_poll_due = time.monotonic() + 1
            root = getattr(self, 'root', None)
            stamp_changed = True
            if root is not None:
                reg_path = root / 'libraries.sqlite3'
                try:
                    reg_stamp = file_stamp(reg_path)
                except OSError:
                    reg_stamp = None
                prev_stamp = getattr(self, '_registry_stamp', None)
                stamp_changed = reg_stamp != prev_stamp
                if stamp_changed:
                    if prev_stamp is not None:
                        self.account_changes.set()
                    self._registry_stamp = reg_stamp
            servers = getattr(self.pans, 'servers', None)
            if servers is not None:
                try:
                    # Gate idle 1Hz SQLite polling on libraries.sqlite3 metadata
                    # while keeping explicit initial/failed/rootless polls live.
                    if root is not None and not stamp_changed:
                        servers.poll(if_changed=True)
                    else:
                        servers.poll()  # Local Registry changes; never network IO.
                except (ValueError, OSError, RuntimeError):
                    self.account_changes.set()
        # Revoke old scopes before accepting later opens/continuations. The
        # authority also guards each scoped command under AccountManager CAS.
        if self.owner_account_changed is not None and (
                self.account_changes.is_set() or self._account_retry):
            # A new signal wakes the owner. An incomplete revocation waits for
            # the next normal poll so Kodi can deliver the stop notification.
            self.account_changes.clear()
            try:
                self._account_retry = self.owner_account_changed() == 'pending'
            except (ValueError, OSError, RuntimeError):
                self._account_retry = True
                self.report('ACCOUNT_OWNER_REVOKE_UNAVAILABLE')
        for _ in range(8):
            try:
                job = self.calls.get_nowait()
            except Empty:
                break
            with job.lock:
                if job.cancelled or time.monotonic() >= job.deadline:
                    job.error = 'unavailable'
                else:
                    try:
                        if not self.check_profile() or self.stopping.is_set():
                            raise OSError('NATIVE_OWNER_UNAVAILABLE')
                        # The profile fence can outlive the caller's deadline.
                        # Recheck before starting either owner or lifecycle work.
                        if job.cancelled or time.monotonic() >= job.deadline:
                            raise OSError('NATIVE_OWNER_UNAVAILABLE')
                        if job.lifecycle:
                            if self.can_quiesce() is not True:
                                raise ValueError('PLAYBACK_ACTIVE_OR_UNKNOWN')
                            # Quiescence observation can also block before commit.
                            if not job.admit():
                                raise OSError('NATIVE_OWNER_UNAVAILABLE')
                            self.stopping.set()
                            job.result = {'accepted': True}
                        else:
                            if not job.admit():
                                raise OSError('NATIVE_OWNER_UNAVAILABLE')
                            job.result = self.owner(job.value)
                    except OSError:
                        job.error = 'unavailable'
                    except Exception:
                        job.error = True
                job.done.set()
        if self.stopping.is_set():
            return
        self._tick_catalog()
        self._tick_preparation()
        # Import/start the optional native BT engine only after explicit local
        # installation. Empty config never imports subprocess, ctypes or CD2.
        now = time.monotonic()
        if now >= self.diagnostic_due:
            self.diagnostic_due = now + 30
            from .optimization import FILE, flush_one
            if ((self.root / FILE).is_file() and
                    (self.diagnostic_worker is None or not self.diagnostic_worker.is_alive())):
                self.diagnostic_worker = Thread(target=flush_one, args=(self.root,
                    lambda: not self.stopping.is_set() and self.check_profile()), name='bobbi-diagnostics', daemon=True)
                self.diagnostic_worker.start()
        if now < self.engine_check or getattr(self, 'engine_worker', None) is not None:
            return
        self.engine_check = now + 5
        if (self.root / 'engine/enabled').is_file():
            def start_engine():
                engine = None
                try:
                    from .native_engine import Engine
                    engine = Engine()
                    engine.tick(cancelled=self.stopping.is_set)
                except (ValueError, OSError, RuntimeError):
                    self.report('OPTIONAL_ENGINE_UNAVAILABLE')
                finally:
                    # Hashing the 60MB binary, health IO and process startup
                    # never run on the serialized native actor. A close racing
                    # startup still owns and stops only our child process.
                    with self.engine_lock:
                        closing = self.stopping.is_set()
                        if not closing:
                            self.engine = engine
                    if closing and engine is not None:
                        engine.close()
            self.engine_worker = Thread(target=start_engine, name='bobbi-optional-engine', daemon=True)
            self.engine_worker.start()

    def _tick_catalog(self):
        now = time.monotonic()
        if now >= self.idle_check:
            try:
                self.idle = self.idle_probe() is True
            except Exception:
                self.idle = False
            self.idle_check = now + (1.0 if (self.idle and not getattr(self, 'playing', True)) else .5)
            catalog = getattr(self, 'catalog', None)
            playing = getattr(self, 'playing', True)
            if catalog is not None:
                catalog.updates.flush(getattr(self, 'server_inbox', None), idle=self.idle and not playing)
            elif not playing:
                inbox = getattr(self, 'server_inbox', None)
                cold = self.idle and getattr(self, 'check_saved_index', False)
                if (cold or inbox) and not self.stopping.is_set() and not (self.index_worker and self.index_worker.is_alive()):
                    self.check_saved_index = False
                    if inbox or (self.root / 'media-index.sqlite3').is_file():
                        self.index_worker = Thread(target=self._open_existing_index, name='bobbi-catalog-open', daemon=True)
                        self.index_worker.start()
            if catalog is not None:
                catalog.keywords.tick(self.idle)
            if getattr(self, 'downloads', None) is not None:
                if self.idle and not self.playing:
                    self.downloads.tick(self, now)
                else:
                    self.downloads.interrupt()
        # Idle observation also throttles preparation when no catalogue runs.
        if self.refresh is None:
            return
        if self.refresh_worker is not None:
            if self.refresh_worker.is_alive():
                return
            self.refresh_worker.join()
            self.refresh_worker = None
            state = self.refresh_result.get('state') if isinstance(self.refresh_result, dict) else None
            active = {'FETCHED', 'IMPORTING', 'VALIDATED', 'DIRECTORY_PROGRESS', 'DIRECTORY_READY'}
            self.refresh_due = now + (.1 if state in active else 60)
        if not self.idle or now < self.refresh_due:
            return
        def work():
            try:
                self.refresh_result = self.refresh(deadline=time.monotonic() + 12,
                    cancelled=lambda: self.stopping.is_set() or not self.idle)
            except Exception:
                self.refresh_result = {'state': 'UNAVAILABLE'}
        self.refresh_worker = Thread(target=work, name='bobbi-idle-catalog', daemon=True)
        self.refresh_worker.start()

    def _tick_preparation(self):
        path = self.root / 'preparation.json'
        if self.preparation_attempted or self.preparation_root is None or not path.is_file():
            return
        self.preparation_attempted = True
        try:
            from functools import partial
            from bobbi_core.preparation_host import configuration, downloads_enabled, PreparationHost, Session
            config = configuration(path)
            from .native_engine import architecture
            architecture()
            from .instance_lock import InstanceLock
            from .pairing import load
            dispatch = self.dispatch
            def owner_call(body):
                if self.stopping.is_set():
                    raise OSError('NATIVE_OWNER_UNAVAILABLE')
                # dispatch fences this actual Host's profile before/after the
                # existing .25s actor queue, never a current-runtime locator.
                result = dispatch('playback', body)
                if self.stopping.is_set():
                    raise OSError('NATIVE_OWNER_UNAVAILABLE')
                return result
            def magnet_tasks(scope):
                if self.root != path.parent or self.stopping.is_set() or not self.check_profile():
                    raise OSError('NATIVE_OWNER_UNAVAILABLE')
                return self._pans().magnet_tasks(scope)

            # Capture installation capabilities here. Session receives the
            # already-bound root/config; no worker resolves the current profile.
            session_factory = partial(Session, lock_factory=InstanceLock,
                pairing_loader=load, owner_call=owner_call,
                magnet_tasks=magnet_tasks,
                subtitle_exporter=self.export_subtitle)
            self.preparation = PreparationHost(self.preparation_root, self.accounts, config,
                playing=lambda: self.playing, report=self.report, session_factory=session_factory,
                current=self.check_profile)
            if downloads_enabled(config):
                from .catalog_downloads import IdleDownloads
                self.downloads = IdleDownloads()
        except (ValueError, OSError, RuntimeError):
            self.report('OPTIONAL_PREPARATION_UNAVAILABLE')

    def close(self):
        if getattr(self, '_shutdown_complete', False):
            return
        self.stopping.set()
        if getattr(self, 'share_reads', None) is not None:
            self.share_reads.clear()
            self.share_reads = None
        self.idle = False
        errors = []
        def report(code):
            try:
                self.report(code)
            except Exception:
                pass  # Observability must not interrupt ownership drainage.
        def drain(close, label):
            report('SHUTDOWN_BEGIN_' + label)
            try:
                if close() is False:
                    raise RuntimeError(label + '_DRAIN_PENDING')
            except BaseException as error:
                errors.append(error)
                report('SHUTDOWN_FAILED_' + label + '_' + type(error).__name__)
            else:
                report('SHUTDOWN_DRAINED_' + label)
        # Reject queued owner calls before draining HTTP. No new work may be
        # admitted after stopping; every already admitted consumer stays owned.
        while True:
            try:
                job = self.calls.get_nowait()
            except Empty:
                break
            job.error = True
            job.done.set()
        with self.lock:
            pans = self.pans
        with getattr(self, 'catalog_open', self.lock):
            catalog = self.catalog
        if catalog is not None:
            drain(catalog.close, 'LIBRARY_SCANNER')
        if pans is not None:
            drain(pans.close, 'NATIVE_CLOUD')
        drain(lambda: self.runtime.close(release_lease=False), 'RUNTIME')
        playback = getattr(self, 'playback', None)
        if playback is not None:
            drain(playback.close, 'PLAYBACK')
        for label, component in (('EMBY_SESSIONS', getattr(self, 'emby_sessions', None)),
                                 ('EMBY_INVALIDATION', getattr(self, 'emby_invalidation', None)),
                                 ('IMAGES', self.images), ('PREPARATION', self.preparation), ('STREAMS', self.streams),
                                 ('SOURCE_STREAMS', getattr(self, 'source_streams', None))):
            if component is not None:
                drain(component.close, label)
        drain(self.unsubscribe, 'ACCOUNT_SUBSCRIPTION')
        drain(self.pan_unsubscribe, 'PAN_ACCOUNT_SUBSCRIPTION')
        with self.engine_lock:
            engine = self.engine
        if engine is not None:
            drain(engine.close, 'ENGINE')
        for label, worker in (('ENGINE_WORKER', self.engine_worker), ('CATALOG_WORKER', self.refresh_worker),
                              ('INDEX_WORKER', getattr(self, 'index_worker', None)),
                              ('DIAGNOSTIC_WORKER', self.diagnostic_worker)):
            if worker is not None:
                drain(worker.join, label)
        self.shutdown_errors = tuple(type(error).__name__ for error in errors)
        if errors:
            # Unknown drainage is not quiescence. Retain the OS descriptor;
            # retry may finish cleanup, or actual process exit reclaims it.
            # The installer still has its independent 15-second refusal bound.
            raise errors[0]
        self.owner = self.preparation = self.engine = None
        # Close over no Kodi player after this interpreter has left its loop.
        self.can_quiesce = self.idle_probe = None
        self._shutdown_complete = True
        self.runtime.lease.close()
