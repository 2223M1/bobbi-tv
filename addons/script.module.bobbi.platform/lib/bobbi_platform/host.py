"""Portable host with lazy capabilities and one account/renewable-stream owner.

The stock host needs no CD2, ffprobe, BT engine, proxy or native player. When
native Kodi is present its existing playback actor stays on the Kodi thread;
HTTP workers only enqueue bounded requests to that actor.
"""
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import time
from uuid import uuid4

from .account_manager import AccountManager, AccountError
from .runtime import Runtime
from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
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
    def __init__(self, root, report=lambda code: None, stream_factory=None, native_rpc=None,
                 profile_current=None, plugin_root=None, file_history=None, plex_binding=None,
                 subtitle_root=None, native_return_anchor=False, catalog_titles=None):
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
        self.stream_factory, self.native_rpc = stream_factory, native_rpc
        self.native_return_anchor = bool(native_return_anchor and native_rpc is not None)
        self.accounts = self.streams = self.engine = self.images = None
        self.pans = None  # Optional native providers; never replaces the 115 owner.
        self.source_streams = None  # Optional STRM/T4; no listener or IO at startup.
        self.shared_directory = None
        self.catalog = None  # Opt-in personal directory index; no startup IO.
        self.catalog_open = Lock()
        self.playback_accounts = None
        self.pan_unsubscribe = lambda: None
        self.owner = self.preparation = None
        self.preparation_attempted = False
        self.preparation_root = None
        self.playing = True
        self.calls, self.revocations = Queue(maxsize=32), Queue(maxsize=32)
        self.account_changes = Event()
        self._account_retry = False
        self.owner_account_changed = None
        self.playback_observers = []
        self._emby_av_recorded = []
        self.owned_tracks = {}
        self.emby_invalidation = None
        self.emby_sessions = None
        self._registry_mtime_ns = None
        self.lock = Lock()
        self.engine_check = 0
        self.diagnostic_due, self.diagnostic_worker = time.monotonic() + 30, None
        self.engine_worker, self.engine_lock = None, Lock()
        self.refresh = self.refresh_worker = self.refresh_result = None
        self.idle_probe = lambda: False
        self.can_quiesce = lambda: False
        self.refresh_due, self.idle_check, self.idle = 0, 0, False
        self.stopping = Event()
        from .owned_playback import OwnedNextCoordinator
        self.owned_next = OwnedNextCoordinator(stopping=self.stopping, profile_current=self.check_profile)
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
            self.images = ImageService(self.root, report=self.report,
                private_art=reader(self.root, lambda: not self.stopping.is_set() and self.check_profile()))
            self.images.start()
        except (ImportError, OSError, ValueError, RuntimeError):
            if self.images is not None:
                self.images.close()
            self.images = None
            self.report('IMAGE_SERVICE_UNAVAILABLE')

    def _account_changed(self, previous, current):
        # Account callbacks may run on an HTTP worker. Playback and native
        # barrier revocation stay on the existing serialized Kodi owner.
        self.account_changes.set()  # Coalesced current-scope check cannot overflow.
        # This subscriber is registered before ShareStream's own revoke hook.
        # Collect only our unique old stream URLs, never a global player ID.
        streams = self.streams
        if streams is None:
            return
        with streams.lock:
            hashes = {e.transport_hash for e in streams.records.values()
                      if e.scope == previous and e.transport_hash}
        if hashes:
            try:
                self.revocations.put_nowait(hashes)
            except Full:
                self.report('ACCOUNT_STOP_QUEUE_FULL')
                # Stream revocation still runs. Never substitute global Stop.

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
                        source = self.source_libraries.current() if self.source_libraries is not None else None
                        address = resolve(body, client=client, source=source, cache_path=self.share_cache_path)
                        self.accounts.require_current(expected)
                        return address
                    self.streams = ShareStream(self._selected_share, resolve_selected, valid_cdn,
                        report=self.report, observer=lambda row: self.report(observation_line(row)),
                        account=self.accounts, progressive=progressive, origin_factory=installed_reader())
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
                self.pans = PanService(self.root, self.accounts, servers=ServerAccounts(
                    self.root, plex=self.plex_binding,
                    current=lambda: not self.stopping.is_set() and self.check_profile()))
                self.pan_unsubscribe = self.pans.accounts.subscribe(self._pan_account_changed)
            return self.pans

    def _pan_account_changed(self, previous, current):
        # Same serialized playback owner as 115. No global player Stop from
        # an HTTP worker, and no revocation of another provider's selection.
        self.account_changes.set()
        streams = self.pans.streams if self.pans is not None else None
        if streams is None:
            return
        with streams.lock:
            hashes = {e.transport_hash for e in streams.records.values() if e.scope == previous and e.transport_hash}
        if hashes:
            try:
                self.revocations.put_nowait(hashes)
            except Full:
                self.report('PAN_STOP_QUEUE_FULL')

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
                self.emby_sessions = EmbySessionReporter(self.root, self.emby_invalidation, current=self.check_profile)
                self.playback_observers.append(self.emby_sessions.on_playback_event)
            return self.emby_invalidation, self.emby_sessions

    def _observe_server(self, source_id, generation, item_ids):
        """A push is only a refresh hint. Never create an index just for online browsing."""
        if self.stopping.is_set() or not self.check_profile():
            return
        if self.catalog is None and not (self.root / 'media-index.sqlite3').is_file():
            return
        self._catalog().observe_server(source_id, generation, item_ids)

    def emby_widget_sources(self):
        """Worker-only snapshot. Never expose credentials to the widget, even transiently."""
        path = self.root / 'libraries.sqlite3'
        sources = ()
        if path.is_file():
            from .libraries import Registry
            store = Registry(path, read_only=True, timeout=0.05)
            try:
                sources = tuple((src.id, store.source_snapshot(src.id)[1]) for src in store.sources(kind='media_server')
                                if src.metadata.get('provider') in SERVER_PROVIDERS
                                and src.password)
            finally:
                store.close()
        if self.emby_invalidation is not None:
            self.emby_invalidation.retain_ws_listeners(set(sources))
        return sources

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
        from bobbi_catalog.api import Client
        from bobbi_core.share_subtitles import fetch_candidate
        client = Client(session=self.accounts.credentials(expected), account_scope=expected)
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
                        lambda: not self.stopping.is_set() and self.check_profile())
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
                try:
                    history = self._file_history().begin(result['file_ref'])
                    result = dict(result, history={key: history[key] for key in ('generation', 'session_id')}
                                  if history else None)
                except (ImportError, ValueError, OSError, RuntimeError):
                    result = dict(result, history=None)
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
        if action == 'share_open' and 'account' in body:
            expected = self.accounts.require_current(body['account'])
            payload = {key: value for key, value in body.items() if key != 'account'}
            return self._shares().register(payload, account=expected)
        if action == 'share_failure':
            import re
            from bobbi_core.share_stream import checked
            from bobbi_core.share_failure import TUPLE_FIELDS, tuple_hash
            if (set(body) != {'account', 'owner', 'selected'} or type(body['owner']) is not dict
                    or set(body['owner']) != {'boot_id', 'epoch', 'request_id', 'file_identity',
                                              'native_instance', 'url_sha256'}
                    or type(body['selected']) is not dict or set(body['selected']) != set(TUPLE_FIELDS)
                    or type(body['owner']['url_sha256']) is not str
                    or not re.fullmatch('[0-9a-f]{64}', body['owner']['url_sha256'])):
                raise ValueError('SHARE_FAILURE_FIELDS')
            selected = checked(dict(body['selected'], request_id='0'*32))
            expected = self.accounts.require_current(body['account'])
            streams = self.streams  # A diagnostic lookup never constructs a service.
            record = streams.failure_record(expected, selected, body['owner']['url_sha256']) if streams else None
            if record is None:
                return {'matched': False}
            entry, outcome = record
            owner = {key: body['owner'][key] for key in ('boot_id', 'epoch', 'request_id', 'file_identity')}
            fresh = self._owner_request(dict(owner, operation='startup_failure'))
            if (type(fresh) is not dict or fresh.get('failed') is not True
                    or fresh.get('receipt') != body['owner']):
                return {'matched': False}
            def publish_failure():
                with entry.outcome_lock:
                    if entry.outcome is not outcome or entry.revoked.is_set() or entry.diagnostic_expired():
                        return {'matched': False}
                    failure = {key: outcome['failure'][key]
                               for key in ('code', 'http_status', 'api_code', 'invalidation_failed')}
                    if 'share_state' in outcome['failure']:
                        failure['share_state'] = dict(outcome['failure']['share_state'])
                    return dict(matched=True, account=expected, owner=dict(body['owner']),
                                tuple_sha256=tuple_hash(selected), failure=failure)
            return self.accounts.run_if_current(expected, publish_failure)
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
            from bobbi_catalog.api import Client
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
            client = Client(session=self.accounts.credentials(expected), account_scope=expected)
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
                    or saved['provider'] == 'plex' and op in ('favorite', 'unfavorite')):
                raise PanError('PAN_SCOPE_INVALID')
            def before_write():
                from contextlib import closing
                from .libraries import Registry
                from bobbi_core.library_contract import LibraryError
                if (self.stopping.is_set() or not self.check_profile()
                        or self.playback_accounts is None or not self.playback_accounts.is_current(scope_val)):
                    raise PanError('PAN_ACCOUNT_CHANGED')
                # Manual commands belong to the visible card, not a running
                # playback. Its original browse revision must still be current.
                try:
                    with closing(Registry(self.root / 'libraries.sqlite3', read_only=True)) as registry:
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
            if (body.get('operation') == 'playback_presentation' and body.get('include_owner') is True
                    and set(body) == {'operation', 'include_owner'}
                    and self.owner is not None and self.native_rpc is None):
                # Positive stock-adapter capability, not a fallback from a
                # failed native read. This never creates or calls an owner.
                return dict(available=False, mode='standard', transport='standard',
                            reason='NATIVE_KODI_INTERACTION')
            if body.get('operation') == 'transport_capture':
                # Re-read the SAME already completed verification, off the
                # Kodi owner thread and before its short account-CAS commit.
                # A client-supplied ready flag or cached title is never proof.
                from bobbi_core.transport_handoff import VerifiedTransportTarget
                if self.preparation is None or self.native_rpc is None:
                    raise ValueError('TRANSPORT_PREPARATION_UNAVAILABLE')
                scope = self.accounts.require_current(body.get('account_scope'))
                verification = body.get('prepared_verification')
                if (not isinstance(verification, dict)
                        or verification.get('request_id') != body.get('request_id')):
                    raise ValueError('TRANSPORT_VERIFICATION_REQUEST')
                result = self.preparation.request('resolve', verification, scope)
                if result.get('state') != 'ready':
                    return dict(authorized=False, state='NOT_READY')
                proof = VerifiedTransportTarget(result, verification, scope)
                body = dict(body)
                body.pop('prepared_verification')
                body['_verified_transport'] = proof
            if action == 'standard_playback' and self.native_rpc is None:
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
            if body['method'] in ('prepare', 'advance'):
                # Only a native-owner snapshot can grant automatic preparation.
                # UI properties and a manual file choice cannot manufacture it.
                snapshot = self._owner_request({'operation': 'snapshot'})
                desired = snapshot.get('desired') or {}
                if (not isinstance(body['body'], dict)
                        or body['body'].get('request_id') != desired.get('request_id')
                        or desired.get('cancelled')
                        or (snapshot.get('adapter') == 'standard'
                            and desired.get('file_evidence') != 'AUTO_VERIFIED_FILE')
                        or desired.get('file_evidence') in PLAY_ONCE_EVIDENCE):
                    raise ValueError('PREPARATION_CURRENT_VERIFIED_SELECTION_REQUIRED')
            return self.preparation.request(body['method'], body['body'], scope)
        if action == 'status' and not body:
            return dict(ready=True, version='0.1.0', native_owner=self.owner is not None and self.native_rpc is not None,
                        quiesce_protocol=1,
                        return_anchor_protocol=(1 if self.owner is not None and self.native_rpc is not None
                                                and self.native_return_anchor else 0),
                        playback_adapter=('starting' if self.owner is None else
                                          'native' if self.native_rpc is not None else 'standard'),
                        preparation=self.preparation is not None, shares=self.streams is not None,
                        account=self.accounts.snapshot())
        raise ValueError('UNSUPPORTED_ACTION')

    def _conditional_stop(self, hashes):
        if self.native_rpc is None:
            return False  # Standard Kodi has no atomic expected-instance Stop.
        from bobbi_core.native_receipt import receipt
        state = self.native_rpc('Player.BobiState', {})
        if (not isinstance(state, dict) or state.get('protocol') != 1
                or type(state.get('selection_epoch')) is not int or state['selection_epoch'] < 0):
            return False
        current = receipt(state.get('playback'))
        if (current is None or current['phase'] not in ('OPEN', 'AV_STARTED')
                or current['url_sha256'] not in hashes):
            return False
        command = dict(native_instance=current['native_instance'], user_intent=current['user_intent'],
                       expected_sequence=current['sequence'], selection_epoch=state['selection_epoch'],
                       action='stop', command_id=uuid4().hex)
        result = self.native_rpc('Player.BobiControl', command)
        return isinstance(result, dict) and result.get('queued') is True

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

    def owner_work_pending(self):
        """Queued work bypasses the resident's idle interval without doing IO."""
        return (not self.calls.empty() or not self.revocations.empty()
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
                    info = reg_path.stat() if reg_path.is_file() else None
                    reg_stamp = (info.st_mtime_ns, info.st_size) if info is not None else None
                except OSError:
                    reg_stamp = None
                prev_stamp = getattr(self, '_registry_mtime_ns', None)
                stamp_changed = reg_stamp != prev_stamp
                if stamp_changed:
                    if prev_stamp is not None:
                        self.account_changes.set()
                    self._registry_mtime_ns = reg_stamp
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
        for _ in range(8):
            try:
                hashes = self.revocations.get_nowait()
            except Empty:
                break
            try:
                self._conditional_stop(hashes)
            except (ValueError, OSError, RuntimeError):
                self.report('ACCOUNT_STOP_UNAVAILABLE')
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
            if getattr(self, 'catalog', None) is not None and not getattr(self, 'playing', True):
                self.catalog.updates.flush()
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
            from bobbi_core.preparation_host import configuration, PreparationHost, Session
            config = configuration(path)
            from .android_engine import available
            if available():
                if config.get('playback_transport') != 'http':
                    raise ValueError('ANDROID_PREPARATION_REQUIRES_HTTP')
            else:
                from .native_engine import architecture
                architecture()
            from .instance_lock import InstanceLock
            from .pairing import load
            from .android_tools import font_decoder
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
            # Capture installation capabilities here. Session receives the
            # already-bound root/config; no worker resolves the current profile.
            session_factory = partial(Session, lock_factory=InstanceLock,
                pairing_loader=load, font_decoder_factory=font_decoder, owner_call=owner_call,
                subtitle_exporter=self.export_subtitle)
            self.preparation = PreparationHost(self.preparation_root, self.accounts, config,
                playing=lambda: self.playing, report=self.report, session_factory=session_factory,
                current=self.check_profile)
        except (ValueError, OSError, RuntimeError):
            self.report('OPTIONAL_PREPARATION_UNAVAILABLE')

    def close(self):
        if getattr(self, '_shutdown_complete', False):
            return
        self.stopping.set()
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
        for label, component in (('OWNED_NEXT', getattr(self, 'owned_next', None)),
                                 ('EMBY_SESSIONS', getattr(self, 'emby_sessions', None)),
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
        self._shutdown_complete = True
        self.runtime.lease.close()
