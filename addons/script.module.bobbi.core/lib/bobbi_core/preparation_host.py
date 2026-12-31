"""Opt-in preparation capability, not a prerequisite for the portable host.

One dedicated owner thread owns all SQLite state. The existing bounded IO,
resolver and ASS/font lanes remain separate. Every incarnation captures an
AccountManager generation; logout revokes admission immediately and drains
old work before opening another incarnation. An already sent cloud request
cannot be recalled: its durable uncertainty is retained, never auto-replayed.
"""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
from queue import Queue, Empty, Full
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

DOWNLOADS = '/115open/云下载'


def downloads_enabled(config):
    """Existing permission follows the configured folder, never an unrelated destination."""
    return config.get('reconcile_downloads', config.get('destination') == DOWNLOADS) is True


def _private(path):
    path = Path(path)
    if (not path.is_file() or path.stat().st_size > 16384
            or any(part.is_symlink() for part in (path, *path.parents))):
        raise ValueError('PREPARATION_PRIVATE_INPUT')
    return path.read_text(encoding='utf-8').strip()


def _endpoint(value):
    target = urlsplit(value)
    if (target.scheme != 'http' or target.hostname != '127.0.0.1' or not target.port
            or target.username or target.password or target.path not in ('', '/')
            or target.query or target.fragment):
        raise ValueError('PREPARATION_LOCAL_ENDPOINT')
    return value.rstrip('/')


def _optional_ffprobe(path):
    """Only a private local setting can select a demuxer. No auto-discovery.

    Executable permission alone cannot detect a missing shared library. Check
    once per session, before any provider request, without media or credentials.
    """
    import os
    import subprocess
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    try:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            completed = subprocess.run([path, '-version'], timeout=2, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if completed.returncode == 0:
                return path
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def configuration(path):
    value = json.loads(_private(path))
    required = {'schema', 'enabled', 'cd2_endpoint', 'cd2_token_file', 'account',
                'destination', 'download_capability', 'torrserver_endpoint'}
    optional = {'ffprobe', 'cd2_login_file', 'tmdb_proxy', 'torrserver_pairing_file', 'tmdb_api_key_file',
                'jackett_endpoint', 'jackett_api_key_file', 'font_tool', 'font_native_directory',
                'playback_transport', 'font_decoder', 'font_cache_directory', 'font_work_directory',
                'reconcile_downloads'}
    if (not isinstance(value, dict) or set(value) - required - optional or required - set(value)
            or type(value['schema']) is not int or value['schema'] != 1
            or value['enabled'] is not True or type(value.get('reconcile_downloads', True)) is not bool):
        raise ValueError('PREPARATION_CONFIG')
    for pair in ({'jackett_endpoint', 'jackett_api_key_file'}, {'font_tool', 'font_native_directory'}):
        if set(value) & pair not in (set(), pair):
            raise ValueError('PREPARATION_CONFIG_PAIR')
    for key in ('cd2_endpoint', 'torrserver_endpoint', 'tmdb_proxy'):
        if key in value:
            value[key] = _endpoint(value[key])
    if value.get('playback_transport', 'mount') not in ('mount', 'http'):
        raise ValueError('PREPARATION_TRANSPORT')
    if value.get('font_decoder', 'ce') != 'ce':
        raise ValueError('PREPARATION_FONT_DECODER')
    import re
    from .preparation import scope_path
    if not re.fullmatch('[0-9a-f]{64}', str(value['account'])):
        raise ValueError('PREPARATION_LEGACY_SCOPE')
    scope_path(value['destination'])
    return value


class Lease:
    """Immutable account generation with immediate local revocation."""
    def __init__(self, accounts, scope, current=lambda: True):
        self.accounts, self.scope = accounts, deepcopy(scope)
        self.current = current
        self.revoked = Event()
        self.playback_subtitles = None
        self.download_provider = None
        self.magnet = None

    def valid(self):
        if not self.revoked.is_set():
            try:
                if self.current() is not True:
                    self.revoked.set()
            except Exception:
                self.revoked.set()
        return not self.revoked.is_set() and self.accounts.is_current(self.scope)

    def check(self):
        if not self.valid():
            raise RuntimeError('PREPARATION_ACCOUNT_REVOKED')

    def commit(self, operation):
        self.check()
        def commit_current():
            # Waiting for the account CAS lock must not renew profile authority.
            self.check()
            return operation()
        return self.accounts.run_if_current(self.scope, commit_current)


class ScopedProvider:
    """Verify real CD2 UID and local epoch before each provider operation."""
    def __init__(self, provider, lease, legacy, magnet_tasks=None, magnet_peer=None):
        self.provider, self.lease, self.legacy = provider, lease, legacy
        self.session = provider.session
        self._magnet_tasks = magnet_tasks
        self.magnet_peer = magnet_peer if magnet_tasks else None

    def magnet_tasks(self):
        if self._magnet_tasks is None:
            return None
        self.account_scope()
        try:
            return self._magnet_tasks(dict(self.lease.scope))
        except (OSError, ValueError, RuntimeError) as error:
            if error.args == ('PAN_115_OFFLINE_UNAUTHORIZED',):
                from .manual_magnet import MagnetLoginRequired
                raise MagnetLoginRequired() from None
            return None  # The native API is optional. CD2 remains available.
        finally:
            self.lease.check()

    def account_scope(self):
        self.lease.check()
        identity = self.provider.provider_identity()
        self.lease.check()
        if (identity.get('account_id') != self.lease.scope['account_id']
                or identity.get('legacy_scope') != self.legacy):
            raise RuntimeError('PREPARATION_PROVIDER_ACCOUNT_MISMATCH')
        return self.legacy

    def __getattr__(self, name):
        if name not in {'rpc', 'space', 'files', 'identified_files', 'download_path',
                        'offline_tasks', 'offline_files', 'add_offline', 'search', 'list_directory', 'runtime_info'}:
            raise AttributeError(name)
        operation = getattr(self.provider, name)
        def guarded(*args, **kwargs):
            self.account_scope()
            result = operation(*args, **kwargs)
            self.lease.check()
            return result
        return guarded


class IntentValidationError(ValueError):
    """A safe stage receipt, without provider text, URLs or credentials."""
    def __init__(self, stage, error):
        from .source_intent import SourceIntentError
        from .torrent_metadata import MetadataUnavailable
        from .torrent_selection import ExactSelectionError
        if stage not in ('metadata', 'catalog', 'identity', 'metadata_cache'):
            raise ValueError('PREPARATION_VALIDATION_STAGE')
        super().__init__('PREPARATION_' + stage.upper())
        self.stage = stage
        # Exception names and attributes supplied by adapters are not receipts.
        known = (SourceIntentError, ExactSelectionError, MetadataUnavailable, TimeoutError,
                 ConnectionError, OSError, RuntimeError, ValueError, KeyError, TypeError)
        self.error_type = next((cls.__name__ for cls in known if isinstance(error, cls)), 'Exception')
        self.reason = 'validation_failed'
        if type(error) is MetadataUnavailable:
            if type(error.reason) is str and error.reason in (
                    'torrent_missing', 'torrent_authentication', 'torrent_backend', 'torrent_http_status'):
                self.reason = error.reason
        elif stage == 'identity' and type(error) is ExactSelectionError:
            if type(error.category) is str and error.category in ('target_unresolved', 'no_candidate', 'invalid_binding'):
                self.reason = 'selector_' + error.category
        elif stage == 'identity' and type(error) is SourceIntentError:
            if type(error.reason) is str and error.reason in (
                    'intent_invalid', 'source_hash_mismatch', 'file_table_invalid', 'episode_order_unresolved',
                    'selected_file_mismatch', 'work_identity_unresolved', 'release_family_unresolved'):
                self.reason = error.reason


# Internal completion of an acknowledged 115 task deletion. The external
# JSON transport cannot supply this operation.
_RETIRE_OFFLINE = object()


class _Request:
    def __init__(self, method, body, scope):
        self.method, self.body, self.scope = method, deepcopy(body), deepcopy(scope)
        self.deadline, self.done = time.monotonic() + .23, Event()
        self.result, self.failed, self.expired = None, False, False


class PreparationHost:
    def __init__(self, root, accounts, config, playing=lambda: True,
                 report=lambda code: None, *, session_factory, current=lambda: True):
        if not callable(session_factory):
            raise ValueError('PREPARATION_SESSION_FACTORY_REQUIRED')
        self.root, self.accounts, self.config = Path(root), accounts, deepcopy(config)
        self.playing, self.report = playing, report
        self.factory = session_factory
        self.current = current
        self.stop, self.wake = Event(), Event()
        self.calls = Queue(maxsize=32)
        self.lock = Lock()
        self.lease = None
        self.state, self.last_revoke = 'STARTING', None
        self.dependency = None
        self.unsubscribe = accounts.subscribe(self._changed)
        self.thread = Thread(target=self._run, name='bobbi-preparation-owner', daemon=True)
        self.thread.start()

    def _changed(self, previous, current):
        # Called under AccountManager's brief commit lock: no network/joins.
        with self.lock:
            if self.lease is not None and self.lease.scope == previous:
                self.lease.revoked.set()
                self.last_revoke = dict(account=previous, admission_closed=True, drained=False)
                self.state = 'REVOKING'
                self.dependency = None
        self.wake.set()

    def snapshot(self):
        with self.lock:
            return dict(state=self.state, account=deepcopy(self.lease.scope) if self.lease else None,
                        revoke=deepcopy(self.last_revoke),
                        dependency=deepcopy(self.dependency) if self.state == 'RUNNING'
                        and self.lease is not None and not self.lease.revoked.is_set() else None)

    def retire_offline(self, scope, source_hash, files):
        return self.request(_RETIRE_OFFLINE, (source_hash, files), scope)

    def download_source(self):
        """Local, non-IPC capability. The scanner owns its own bounded CD2 session."""
        with self.lock:
            lease = self.lease
            if (self.state == 'RUNNING' and not self.stop.is_set() and lease is not None
                    and not lease.revoked.is_set() and lease.download_provider is not None
                    and (self.dependency or {}).get('ready') is True):
                return dict(lease.scope), lease.download_provider

    def _playback_lease(self, scope):
        with self.lock:
            lease = self.lease
            if (self.state == 'RUNNING' and not self.stop.is_set() and lease is not None
                    and lease.scope == scope and lease.playback_subtitles is not None):
                return lease

    def claim_video(self, scope, key, video_key):
        """Resident registration only. No database, network or IPC on the player thread."""
        lease = self._playback_lease(scope)
        if lease is None or not lease.valid():
            return None
        proof = lease.playback_subtitles.claim_video(key, video_key)
        return proof if proof and lease.valid() and not self.stop.is_set() else None

    def claim_magnet(self, row, data):
        lease = self._playback_lease(row.account)
        return bool(lease and lease.valid() and lease.magnet and lease.magnet.claim(row, data, lease.playback_subtitles)
                    and lease.valid() and not self.stop.is_set())

    def next_magnet(self, handoff, request, cancelled):
        lease = self._playback_lease(handoff.media['_account'])
        if not lease or not lease.magnet:
            return None
        stopped = lambda: self.stop.is_set() or cancelled() or not lease.valid()
        return lease.magnet.next_file(handoff, request, lease.playback_subtitles, stopped)

    def claim_next_magnet(self, parent, data):
        lease = self._playback_lease(data['_account'])
        return bool(lease and lease.valid() and lease.magnet and parent.account == lease.scope
                    and parent.state in ('playing', 'continued') and not parent.cancel.is_set()
                    and not parent.pending_stop
                    and lease.magnet.claim_next(parent.data, data, lease.playback_subtitles,
                                                playing=parent.state == 'playing') and lease.valid())

    def playback_subtitle(self, scope, key, deadline, cancelled):
        """Resident subtitle worker only. No URL or path comes from the caller."""
        from .runtime_paths import ProfilePath
        lease = self._playback_lease(scope)
        if lease is None:
            return None
        stopped = lambda: self.stop.is_set() or cancelled() or not lease.valid()
        root = ProfilePath('subtitle-browser', profile=self.root)
        result = lease.playback_subtitles.read(key, root, deadline, stopped)
        return result if result and not stopped() else None

    def playback_hdr(self, row, cancelled):
        """Only the resident information dialog can request static video facts."""
        lease = self._playback_lease(row.account)
        if lease is None:
            return None
        stopped = lambda: self.stop.is_set() or cancelled() or not lease.valid()
        source = lease.playback_subtitles
        result = source.qualifier.playback_hdr(row, source.provider_factory, stopped)
        return result if not stopped() else None

    def request(self, method, body, scope):
        from .capabilities import descriptor
        if self.stop.is_set() or self.current() is not True:
            raise RuntimeError('PREPARATION_PROFILE_REVOKED')
        self.accounts.require_current(scope)
        if method == 'ping':
            return dict(ok=True, component=descriptor(), **self.snapshot())
        job = _Request(method, body, scope)
        try:
            self.calls.put_nowait(job)
        except Full:
            raise BlockingIOError('PREPARATION_BUSY') from None
        self.wake.set()
        if not job.done.wait(.23) or job.expired:
            raise TimeoutError('PREPARATION_OWNER_TIMEOUT')
        self.accounts.require_current(scope)
        if job.failed:
            raise RuntimeError('PREPARATION_UNAVAILABLE')
        return dict(ok=True, component=descriptor(), **job.result)

    def _requests(self, session, lease):
        for _ in range(8):
            try:
                job = self.calls.get_nowait()
            except Empty:
                break
            try:
                if session is None or lease is None or job.scope != lease.scope:
                    raise RuntimeError('PREPARATION_STALE_REQUEST')
                def dispatch():
                    if time.monotonic() >= job.deadline:
                        job.expired = True
                        raise TimeoutError('PREPARATION_OWNER_TIMEOUT')
                    return session.dispatch(job.method, job.body)
                job.result = lease.commit(dispatch)
            except Exception:
                job.failed = True
            finally:
                job.done.set()

    def _run(self):
        session, lease, retry, attempted_scope = None, None, 0, None
        try:
            while not self.stop.is_set():
                # Clear before observing work. A request/account change arriving
                # during this pass remains set and cannot be lost before wait().
                self.wake.clear()
                if self.current() is not True:
                    self.stop.set()
                    break
                if lease is not None and not lease.valid():
                    # Stop admissions first; close waits only already-bounded IO.
                    # No finish/publication happens in Session.close().
                    if session is not None:
                        session.close()
                    session, lease = None, None
                    with self.lock:
                        self.lease = None
                        if self.last_revoke:
                            self.last_revoke['drained'] = True
                        self.state = 'WAITING_ACCOUNT'
                scope = self.accounts.snapshot()
                if scope != attempted_scope:
                    retry, attempted_scope = 0, scope
                if session is None and not scope['authenticated']:
                    with self.lock:
                        self.state = 'WAITING_ACCOUNT'
                if session is None and scope['authenticated'] and time.monotonic() >= retry:
                    lease = Lease(self.accounts, scope, self.current)
                    with self.lock:
                        self.lease, self.state = lease, 'STARTING'
                    try:
                        session = self.factory(self.root, self.config, lease, self.playing, self.report)
                        lease.check()
                        if hasattr(session, 'set_waker'):
                            session.set_waker(self.wake.set)
                        with self.lock:
                            self.state, self.dependency = 'RUNNING', None
                    except Exception as error:
                        if session is not None:
                            session.close()
                        session = None
                        lease.revoked.set()
                        with self.lock:
                            self.state = 'UNAVAILABLE'
                            self.lease = None
                        self.report('PREPARATION_START_' + type(error).__name__)
                        self._first_failure(error)
                        # Keep lease until retry, but do not busy-reconstruct.
                        lease = None
                        retry = time.monotonic() + 60
                self._requests(session, lease)
                if session is not None:
                    try:
                        session.tick()
                        # Publish an owner-thread observation, never read the
                        # mutable readiness gate or issue CD2 IO from UI/IPC.
                        readiness = getattr(session, 'readiness', None)
                        dependency = readiness.snapshot() if readiness is not None else None
                        with self.lock:
                            if self.lease is lease and not lease.revoked.is_set():
                                self.dependency = dependency
                    except Exception as error:
                        self.report('PREPARATION_TICK_' + type(error).__name__)
                        self._first_failure(error)
                        retry = time.monotonic() + 60
                        lease.revoked.set()
                delay = getattr(session, 'poll_interval', lambda: 1.0)() if session is not None else 1.0
                self.wake.wait(delay)
        finally:
            if lease is not None:
                lease.revoked.set()
            if session is not None:
                session.close()
            self._requests(None, None)
            with self.lock:
                self.state = 'STOPPED'
                if self.last_revoke:
                    self.last_revoke['drained'] = True

    def _first_failure(self, error):
        import traceback
        path = self.root / 'preparation-first-failure.json'
        record = dict(error=type(error).__name__, frames=[dict(file=Path(f.filename).name,
            line=f.lineno, function=f.name) for f in traceback.extract_tb(error.__traceback__)[-12:]])
        try:
            with path.open('x', encoding='utf-8') as stream:
                json.dump(record, stream, separators=(',', ':'))
        except OSError:
            pass

    def close(self):
        self.stop.set()
        with self.lock:
            if self.lease is not None:
                self.lease.revoked.set()
        self.unsubscribe()
        self.wake.set()
        # Session.close drains admitted provider IO before releasing its DBs.
        # Do not report a quiescent host while that cleanup still owns them.
        self.thread.join()


class Session:
    """Preparation policies with explicit installation-owned capabilities."""
    def __init__(self, root, config, lease, playing, report, *, lock_factory, owner_call,
                 pairing_loader=None, subtitle_exporter=None, magnet_tasks=None):
        if not callable(lock_factory):
            raise ValueError('PREPARATION_LOCK_REQUIRED')
        if not callable(owner_call):
            raise ValueError('PREPARATION_OWNER_CALL_REQUIRED')
        if not callable(subtitle_exporter):
            raise ValueError('PREPARATION_SUBTITLE_EXPORTER_REQUIRED')
        if config.get('torrserver_pairing_file') and not callable(pairing_loader):
            raise ValueError('PREPARATION_PAIRING_REQUIRED')
        if config.get('font_decoder', 'ce') != 'ce':
            raise ValueError('PREPARATION_FONT_DECODER')
        self.lock_factory, self.pairing_loader = lock_factory, pairing_loader
        self.owner_call = owner_call
        self.magnet_tasks = magnet_tasks
        self.subtitle_exporter = subtitle_exporter
        self.resources = ExitStack()
        self.config, self.lease, self.playing_probe, self.report = config, lease, playing, report
        self.future = self.owner = None
        self._advance = None
        self._waker, self._watched_futures = None, set()
        self.playing, self.next_work, self.next_fonts, self.next_publish = True, 0, 0, 0
        self.next_font_prune = 0
        self._published_changes = None
        self._projection_limited = self._projection_dirty = False
        self._projected_playback = None
        self._idle_backoff = 1.0
        try:
            self._initialize(Path(root))
        except BaseException:
            self.resources.close()
            raise

    def _owner_read(self, body):
        self.lease.check()
        result = self.owner_call(body)
        self.lease.check()
        return result

    def _initialize(self, root):
        from concurrent.futures import ThreadPoolExecutor
        from .authenticated_cd2 import AuthenticatedCD2, CD2Authentication
        from .cd2 import CD2
        from .cloud_qualifier import CloudQualifier
        from .ledger import Ledger
        from .preparation import PreparationQueue
        from .preparation_pack import PackHarvest
        from .preparation_intake import Intake
        from .preparation_worker import PreparationWorker
        from .catalog_identity import Catalog
        from .metadata_cache import MetadataCache
        from .account_readiness import AccountReadiness
        from .subtitle_store import SubtitleStore
        from .subtitle_preparation import SubtitlePreparation
        from .torrent_selection import select_exact_file
        from .torrent_subtitles import matching_chinese_sidecars
        from .prepared_protection import PreparedProtection, ProtectionLane
        from .prepared_resolver import PreparedResolver
        from .resolve_lane import ResolveLane
        from .media_profile_refresh import MediaProfileRefresh
        from .direct_cloud import DirectQueue, DirectResolver
        from .direct_cloud_io import DirectIO
        import requests
        c, cancelled = self.config, lambda: not self.lease.valid()
        state = root / 'preparation' / (self.lease.scope['account_id'][4:] + '-' + str(self.lease.scope['epoch']))
        state.mkdir(parents=True, exist_ok=True)
        if any(p.is_symlink() for p in (state, *state.parents)):
            raise ValueError('PREPARATION_STATE_PATH')
        # Runtime teardown may return while bounded old IO drains. Keep this
        # separate inode locked until the last old SQLite connection closes.
        process_lock = self.lock_factory(state / 'owner.lock')
        process_lock.acquire()
        self.resources.callback(process_lock.close)
        self.snapshot_path = root / 'bobi-prepared.json'
        token = _private(c['cd2_token_file'])
        credentials = lambda: json.loads(_private(c['cd2_login_file']))
        authentication = CD2Authentication(token, credentials) if c.get('cd2_login_file') else None
        def provider_client():
            base = c['cd2_endpoint'] + '/clouddrive.CloudDriveFileSrv/'
            raw = (AuthenticatedCD2(token, base, credentials, authentication=authentication)
                   if authentication is not None else CD2(token, base))
            return ScopedProvider(raw, self.lease, c['account'], self.magnet_tasks, provider_client)
        self.provider, resolve_provider = provider_client(), provider_client()
        if downloads_enabled(c):
            self.lease.download_provider = provider_client
        self.resources.callback(self.provider.session.close)
        self.resources.callback(resolve_provider.session.close)
        self.readiness = AccountReadiness(c['account'])
        self.selector = select_exact_file
        self.torrent_session, catalog_session = requests.Session(), requests.Session()
        for session in (self.torrent_session, catalog_session):
            session.trust_env = False
            self.resources.callback(session.close)
        if c.get('torrserver_pairing_file'):
            pair = self.pairing_loader(Path(c['torrserver_pairing_file']))
            if pair is None or pair.endpoint != c['torrserver_endpoint']:
                raise ValueError('PREPARATION_TORRENT_PAIRING')
            self.torrent_session.auth = (pair.username, pair.password)
        if c.get('tmdb_proxy'):
            catalog_session.proxies = {'https': c['tmdb_proxy']}
        from .project_metadata import tmdb_key
        project_key = tmdb_key()
        self.catalog = Catalog(catalog_session, project_key or
                               (_private(c['tmdb_api_key_file']) if c.get('tmdb_api_key_file') else ''))
        self.metadata_cache = MetadataCache(state / 'torrent-file-metadata')
        self.resources.callback(self.metadata_cache.close)
        self.ledger = self.resources.enter_context(Ledger(state / 'resources.sqlite'))
        self.queue = PreparationQueue(self.ledger, account=c['account'], destination=c['destination'])
        self.intake = Intake(self.ledger)
        from .media_probe import qualification_probe
        binary = _optional_ffprobe(c.get('ffprobe'))
        qualifier = CloudQualifier(binary, c['cd2_endpoint'], c['download_capability'], cancelled,
                                   inspect=qualification_probe)
        store = SubtitleStore(self.ledger, state / 'subtitles', metadata_cache=self.metadata_cache,
                              release_matcher=matching_chinese_sidecars)
        self.subtitles = SubtitlePreparation(self.queue, store, self.metadata_cache,
            matching_chinese_sidecars, self.provider, qualifier, cancelled,
            exporter=self.subtitle_exporter, recover_metadata=self._recover_subtitle_metadata)
        self.font_cache = self.font_work = None
        if c.get('font_tool'):
            from .font_cache import FontCache
            from .release_font_loader import ReleaseFontLoader
            from .subtitle_font_preparation import SubtitleFontPreparation
            self.font_cache = FontCache(self.ledger, c.get('font_cache_directory', state / 'fonts'), c['font_native_directory'])
            store.font_cache = self.font_cache
            loader = ReleaseFontLoader(self.provider, qualifier, c.get('font_work_directory', state / 'font-work'), c['font_tool'],
                                       lambda: self.lease.valid() and not self.playing)
            self.font_work = SubtitleFontPreparation(self.subtitles, self.font_cache, loader,
                lambda: self.lease.valid() and not self.playing, exporter=self.subtitle_exporter)
        from .font_playback_preflight import FontPlaybackPreflight
        from .font_preflight_lane import FontPreflightLane
        def font_allowed(body):
            if not self.lease.valid() or not self.resolve_lane.confirms(body):
                return False
            try:
                result = self._owner_read(dict(operation='font_preflight_guard', request_id=body['request_id'],
                                               account=dict(self.lease.scope)))
                return (isinstance(result, dict) and result.get('allowed') is True
                        and self.resolve_lane.confirms(body))
            except (OSError, RuntimeError, ValueError, KeyError):
                return False
        self.font_preflight = FontPreflightLane(FontPlaybackPreflight(self.subtitles, self.font_cache,
            font_allowed, exporter=self.subtitle_exporter, commit=self.lease.commit))
        self.resources.callback(self.font_preflight.close)
        self.worker = PreparationWorker(self.queue, self.provider, qualifier)
        from .manual_magnet import ManualMagnet
        self.lease.magnet = self.magnet = ManualMagnet(self.queue, self.worker, self.catalog, self._magnet_current)
        profile_qualifier = (CloudQualifier(binary, c['cd2_endpoint'], c['download_capability'],
                                            lambda: cancelled() or self.playing) if binary else None)
        self.profile_work = MediaProfileRefresh(self.queue, self.provider, profile_qualifier,
                                                lambda: self.lease.valid() and not self.playing)
        protection = PreparedProtection(self.ledger)
        self.protection_lane = ProtectionLane(protection,
            read=lambda: self._owner_read({'operation': 'resource_snapshot'}))
        self.resources.callback(self.protection_lane.close)
        self.packs = PackHarvest(self.queue, self.provider, self.catalog, self.selector,
                                 self.metadata_cache, self._recover_subtitle_metadata, self.lease,
                                 self.protection_lane.active_file)
        address = None
        if c.get('playback_transport') == 'http' or c['download_capability'] == 'GetDownloadUrlPath':
            from .prepared_transport import resolve_address
            def address(provider, item):
                try:
                    return resolve_address(provider, item, qualifier)
                except (OSError, RuntimeError, ValueError) as error:
                    from .prepared_transport import verification_reason
                    if c.get('playback_transport') == 'http' or verification_reason(error) == 'auth_required':
                        raise
                    return None  # Keep the original mount when the local route is absent.
        from .prepared_subtitles import PreparedSubtitles
        self.lease.playback_subtitles = PreparedSubtitles(provider_client, qualifier, store=store)
        self.resolve_lane = ResolveLane(PreparedResolver(self.queue, c['account'], resolve_provider, protection,
            address=address, subtitles=self.lease.playback_subtitles, allow_mount=c.get('playback_transport') != 'http'))
        self.resources.callback(self.resolve_lane.close)
        direct_io = DirectIO(self.provider, provider_client, qualifier, cancelled, address=address)
        self.direct_queue = DirectQueue(state / 'direct.sqlite3', root / 'bobi-direct.json',
                                       c['account'], c['destination'], direct_io, account_scope=self.lease.scope)
        self.resources.callback(self.direct_queue.close)
        self.direct_resolve = ResolveLane(DirectResolver(self.direct_queue, direct_io))
        self.resources.callback(self.direct_resolve.close)
        self.discovery = None
        if c.get('jackett_endpoint'):
            from .discovery_service import NextDiscovery
            from .jackett_protocol import JackettProtocol
            from .candidate_metadata import candidate_metadata
            from .discovery_playback import owner_allows
            searcher = JackettProtocol(c['jackett_endpoint'], _private(c['jackett_api_key_file']))
            self.discovery = NextDiscovery(self.queue, self.catalog, searcher,
                lambda source, **kw: candidate_metadata(self.torrent_session, c['torrserver_endpoint'], source, **kw),
                self.selector, self.metadata_cache, cancelled,
                may_discover=lambda job: owner_allows(job, self._owner_read, self.lease.scope))
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bobbi-preparation-io')
        # Registered last: drain IO before closing providers/SQLite. Python3.8
        # has no cancel_futures; only one already-running future exists here.
        self.resources.callback(lambda: self.executor.shutdown(wait=True))
        self.generation = self.subtitle_revision = -1

    def _magnet_current(self, body):
        return self._owner_read(dict(operation='preparation_current', method='magnet_status',
            account=self.lease.scope, intent=body)) is True

    def dispatch(self, method, body):
        self.lease.check()
        if method is _RETIRE_OFFLINE:
            self.queue.retire_offline(self.config['account'], self.config['destination'], *body)
            if getattr(self, 'magnet', None):
                self.magnet.retire(body[0])
            self.next_publish = 0
            return {}
        if method == 'jobs':
            from .job_snapshot import preparation
            from .media_library_index import page, identifier
            if type(body) is not dict or set(body) - {'task', 'offset', 'limit'}:
                raise ValueError('JOB_FIELDS_INVALID')
            offset, limit = body.get('offset', 0), body.get('limit', 5)
            page(offset, limit)
            args = [self.config['account']]
            where = "provider='115' AND account=?"
            if body.get('task') is not None:
                where += ' AND id=?'
                args.append(identifier(body['task']))
            rows = self.queue.db.execute('SELECT id,state,updated FROM tasks WHERE ' + where +
                ' ORDER BY updated DESC,id DESC LIMIT ? OFFSET ?', tuple(args + [limit + 1, offset])).fetchall()
            return dict(items=[preparation(row, self.lease.scope) for row in rows[:limit]],
                next_offset=offset + limit if len(rows) > limit else None)
        # Keep automatic intake available during a transient CD2 outage. A new
        # foreground transfer requires a healthy account at admission.
        if method in ('prepare', 'prepare_selected', 'advance', 'catalog_prepare',
                      'resolve', 'catalog_resolve', 'font_preflight'):
            self._idle_backoff = 1.0
            self.next_work = 0
            self.next_publish = 0
        if method in ('prepare_selected', 'manual_magnet', 'magnet_status', 'magnet_retry', 'magnet_prefetch',
                      'resolve', 'catalog_resolve') and not self.readiness.ready:
            reason = 'cloud_dependency_not_ready'
            if (method in ('resolve', 'catalog_resolve', 'prepare_selected', 'manual_magnet', 'magnet_status', 'magnet_retry')
                    and getattr(self.readiness, 'reason', None) == 'auth_required'):
                reason = 'auth_required'
            return dict(state='unavailable', reason=reason, dependency=self.readiness.snapshot())
        if method == 'magnet_prefetch':
            return self.magnet.prefetch(body)
        if method in ('manual_magnet', 'magnet_status', 'magnet_retry'):
            return self.magnet.request(body, status=method != 'manual_magnet', retry=method == 'magnet_retry')
        if method in ('prepare_selected', 'prepare', 'advance'):
            if method == 'prepare_selected' and (not isinstance(body, dict) or body.get('purpose') != 'manual'):
                raise ValueError('PREPARATION_MANUAL_REQUIRED')
            reply = self.intake.accept_advance(body) if method == 'advance' else self.intake.accept(body)
            if reply['state'] in ('queued', 'validating') and getattr(self, 'future', None) is not None:
                selected = body if method == 'advance' else body['selected']
                self.metadata_cache.pin(selected['source_info_hash'])
            return reply
        if method == 'status' and isinstance(body, dict) and set(body) in (
                {'request_id'}, {'request_id', 'previous'}):
            import re
            identifier = body['request_id']
            if (not isinstance(identifier, str) or not re.fullmatch('[0-9a-f]{32}', identifier)
                    or ('previous' in body and body['previous'] is not True)):
                raise ValueError('PREPARATION_REQUEST_ID')
            try:
                return self.intake.status(identifier, previous='previous' in body)
            except KeyError:
                # Explicit negative receipt, unlike an IPC timeout/rejection.
                return dict(request_id=identifier, state='absent')
        if method == 'catalog_prepare':
            return self.direct_queue.accept(body)
        if method == 'catalog_status' and isinstance(body, dict) and set(body) == {'key'}:
            return self.direct_queue.status(body['key'])
        if method == 'catalog_resolve':
            return self.direct_resolve.request(body)
        if method == 'resolve':
            reply = self.resolve_lane.request(body)
            if reply['state'] in ('pending', 'ready') and getattr(self, 'future', None) is not None:
                self.metadata_cache.pin(body['source_info_hash'])
            return reply
        if method == 'font_preflight':
            return (self.font_preflight.request(body) if self.font_cache else
                    dict(state='unavailable', reason='FONT_CACHE_DISABLED'))
        if method == 'subtitle_preflight':
            if (not self.readiness.ready or not self.resolve_lane.confirms(body)):
                return dict(state='unavailable')
            record = self.resolve_lane.records[body['verification_id']]
            return self.lease.playback_subtitles.preflight(
                record, self.snapshot_path.parent, self.lease.valid, self.font_preflight.executor.submit)
        raise ValueError('PREPARATION_METHOD')

    def _submit(self, kind, value, operation, *args):
        self.lease.check()
        writes_metadata = kind in ('discovery', 'pack') or (kind == 'subtitle' and value.get('kind') == 'metadata_recovery')
        if kind == 'intent':
            writes_metadata = value['purpose'] == 'manual' or not self.metadata_cache.indexed(
                value['selected']['source_info_hash'])
        if writes_metadata and self.metadata_cache.full:
            pins = self.subtitles.metadata_pins(fonts=self.font_work is not None)
            pins.update(row[0] for row in self.queue.db.execute('''SELECT t.source_hash
                FROM preparation_pack_jobs j JOIN tasks t ON t.id=j.task WHERE j.retry_at>=0
                AND t.state='ready' AND t.account=? AND t.destination=?''',
                (self.queue.account, self.queue.destination)))
            self.metadata_cache.set_pins(pins)
        self.future, self.owner = self.executor.submit(operation, *args), (kind, value)

    def _accept_intent(self, value, result):
        if not self._has_row("SELECT 1 FROM preparation_intents WHERE id=? AND state='validating'",
                             (value['request_id'],)):
            self._advance = None
            return  # Retired while the file table or catalogue was in flight.
        advance = getattr(self, '_advance', None)
        if advance is not None:
            if (self.intake.advance_context(value) != advance
                    or any(result[0][0][key] != advance[key] for key in
                           ('account', 'destination', 'media_id', 'version_key'))
                    or result[0][1]['metadata_sha256'] != advance['metadata_sha256']):
                raise ValueError('Prepared episode changed during advance')
        accepted, proved = [], []
        for rank, (request, selection) in enumerate(result):
            try:
                task = self.queue.request(request, selection,
                    existing_task=advance['task_id'] if advance else None,
                    origin_id=advance.get('origin_id') if advance else None, target_rank=rank)
            except ValueError:
                if rank == 0:
                    raise
                continue  # An optional sibling cannot cancel the selected episode.
            accepted.append(dict(task, version_key=request['version_key'], media_id=request['media_id']))
            proved.append((request, selection))
        self._advance = None
        if not self.intake.finish(value['request_id'], {'tasks': accepted}, True):
            return
        if getattr(self, '_projection_limited', False) and value['purpose'] in ('manual', 'current'):
            # Reopening an already-qualified selection need not change its token
            # or ledger generation. It must still re-enter a bounded snapshot.
            self._projection_dirty = True
        packs = getattr(self, 'packs', None)
        if packs is not None:
            try:
                packs.schedule(value, accepted)
            except Exception:
                self.report('PREPARATION_PACK_SCHEDULE_UNAVAILABLE')
        if self.discovery and value['purpose'] != 'manual':
            try:
                self.discovery.after_intent(proved, accepted)
            except Exception:
                self.report('NEXT_DISCOVERY_SCHEDULE_UNAVAILABLE')

    def _complete(self, kind, value, result):
        if kind == 'account':
            self.readiness.complete(account=result)
        elif kind == 'intent':
            self._accept_intent(value, result)
        elif kind == 'pack':
            self.packs.complete(value, result, self.playing)
        elif kind == 'worker':
            self.worker.complete(value, result)
        elif kind == 'magnet':
            self.magnet.complete(value, result)
        elif kind == 'discovery':
            self.discovery.complete(value, result)
        elif kind == 'subtitle':
            self.subtitles.complete(value, result)
        elif kind == 'subtitle_fonts':
            self.font_work.complete(value, result)
        elif kind == 'font_bytes':
            self.font_cache.finish_byte_action(value, result)
        elif kind == 'media_profile':
            self.profile_work.complete(value, result)
        elif kind == 'direct':
            self.direct_queue.complete(value, result)

    def _failed(self, kind, value, error):
        # Report an outage once per failure class; keep probing for recovery.
        if kind != 'account' or self.readiness.error != type(error).__name__:
            code = 'PREPARATION_' + kind.upper() + '_' + type(error).__name__
            if isinstance(error, IntentValidationError):
                code += ' stage={} reason={}'.format(error.stage, error.reason)
            self.report(code)
        if kind == 'account':
            self.readiness.complete(error=error)
        elif kind == 'intent':
            self._advance = None
            # _validate and _complete failures used to be indistinguishable.
            # Preserve only fixed diagnostics, never exception text or bodies.
            result = (dict(error=error.error_type, stage=error.stage, reason=error.reason)
                      if isinstance(error, IntentValidationError) else
                      dict(error=type(error).__name__, stage='publication', reason='publication_failed'))
            self.intake.finish(value['request_id'], result, False)
        elif kind == 'pack':
            self.packs.failed(value, interrupted=self.playing and isinstance(error, TimeoutError))
        elif kind == 'worker':
            # Preserve submission uncertainty. Never retry a mutation because
            # a local publication or process was interrupted.
            self.worker.complete(value, {'ok': False, 'error': type(error).__name__})
        elif kind == 'magnet':
            self.magnet.complete(value, dict(state='unavailable'))
        elif kind == 'discovery':
            self.discovery.failed(value)
        elif kind == 'direct':
            self.direct_queue.complete(value, {'ok': False, 'error': type(error).__name__})
        else:
            component = {'subtitle': self.subtitles, 'subtitle_fonts': self.font_work,
                         'media_profile': self.profile_work}.get(kind)
            if component is not None:
                component.pending = None

    def _recover_subtitle_metadata(self, source, *, selected):
        # Existing registered hash only. No candidate add or media reads.
        from .torrent_metadata import registered_metadata
        return registered_metadata(self.torrent_session, self.config['torrserver_endpoint'], source,
            lambda: self.playing or not self.lease.valid(), budget=2.0, selected=selected)

    def _validate(self, value, advance=None):
        from .torrent_metadata import registered_metadata
        from .source_intent import verified_intents
        from .metadata_cache import SELECTED_BACKEND
        # Source proof has no cloud IO. Capture it while the selected torrent
        # is still live, even if CD2 is temporarily offline. Provider identity
        # remains mandatory in the separate cloud readiness/IO lanes.
        self.lease.check()
        stage = 'metadata'
        try:
            # A foreground transfer must match the live file table, including
            # the exact IDs on the backend serving this selection.
            manual = value['purpose'] == 'manual'
            source = value['selected']['source_info_hash']
            def recover(digest, *, selected):
                return registered_metadata(self.torrent_session, self.config['torrserver_endpoint'],
                    digest, lambda: not self.lease.valid(), selected=selected)
            if advance is not None:
                from .preparation_pack import bound_metadata
                if (value['purpose'] != 'current' or advance['account'] != self.config['account']
                        or advance['destination'] != self.config['destination']):
                    raise ValueError('Invalid rolling episode scope')
                held = self.packs.held_table(advance.get('origin_id'))
                metadata, live = bound_metadata(self.metadata_cache, source, advance, recover, held)
            else:
                metadata = None if manual else self.metadata_cache.load(source)
                live = metadata is None
                if live:
                    metadata = recover(source, selected=manual)
            self.lease.check()
            stage = 'catalog'
            catalog = self.catalog.lookup(value['media'])
            self.lease.check()
            stage = 'identity'
            result = verified_intents(value, metadata, self.config['account'], self.config['destination'],
                                      self.selector, catalog, include_next=not manual)
            if metadata.get('backend') == SELECTED_BACKEND:
                for _, selection in result:
                    selection['metadata_backend'] = SELECTED_BACKEND
            stage = 'metadata_cache'
            # A 147 table stays private to the exact selected transfer and its
            # verified members. Ordinary automatic loads remain 144.1.
            if live and not self.lease.commit(lambda: self.metadata_cache.store(metadata)):
                if value['media']['kind'] == 'tv' and getattr(self, 'packs', None) is not None:
                    # Keep one already verified, bounded table for the selected
                    # transfer. It cannot outlive this account/profile lease.
                    origin = advance.get('origin_id') if advance else None
                    self.packs.retained = (origin or value['request_id'], metadata)
                self.report('PREPARATION_METADATA_CACHE_PINNED')
            self.lease.check()
            return result
        except Exception as error:
            raise IntentValidationError(stage, error) from None

    def _publish(self):
        now = time.monotonic()
        if now < self.next_publish:
            return
        self.next_publish = now + getattr(self, '_idle_backoff', 1.0)
        ledger = getattr(self, 'ledger', None)
        changes = ledger.db.total_changes if ledger is not None else None
        active = getattr(getattr(self, 'protection_lane', None), 'active_file', lambda: None)()
        refocus = getattr(self, '_projection_limited', False) and (
            self._projection_dirty or (active and active != self._projected_playback))
        if not refocus and changes is not None and self.generation >= 0 and getattr(self, '_published_changes', None) == changes:
            return
        self.lease.check()
        from .prepared_index import publish
        from .subtitle_projection import generation
        revision = generation(self.queue.db)
        if refocus or self.queue.generation() != self.generation or revision != self.subtitle_revision:
            self.generation, self._projection_limited = publish(
                self.queue, self.snapshot_path, self.config['account'], account_scope=self.lease.scope,
                commit=self.lease.commit, active=active[1] if active else None, with_status=True)
            self._projected_playback, self._projection_dirty = active, False
            self.subtitle_revision = revision
        if ledger is not None:
            self._published_changes = ledger.db.total_changes

    def set_waker(self, wake):
        self._waker = wake

    def poll_interval(self):
        """Wait for due work while keeping in-flight playback verification fast."""
        lanes = (self.protection_lane, self.font_preflight, self.resolve_lane, self.direct_resolve)
        futures = {getattr(lane, 'future', None) for lane in lanes} - {None}
        if self.future is not None:
            futures.add(self.future)
        if futures and self._waker is None:
            return .05
        if self._waker is not None:
            wake = self._waker
            for future in futures - self._watched_futures:
                future.add_done_callback(lambda unused: wake())
            self._watched_futures = futures
        now = time.monotonic()
        deadlines = [now + 1]
        if getattr(self.protection_lane, 'future', None) is None:
            deadlines.append(getattr(self.protection_lane, 'due', now + 1))
        if self.future is None:
            deadlines.append(self.next_work)
            if self.font_cache and not getattr(self, 'playing', False) and getattr(self.font_cache, '_byte_queue', True):
                deadlines.append(self.next_fonts)
            if self.readiness.state not in ('CHECKING', 'ACCOUNT_MISMATCH'):
                deadlines.append(self.readiness.next_check)
            if self.readiness.ready:
                deadlines.append(self.next_publish)
        return max(.05, min(1.0, min(deadlines) - now))

    def _has_row(self, sql, params=()):
        queue = getattr(self, 'queue', None)
        if queue is None:
            return True
        return queue.db.execute(sql, params).fetchone() is not None

    def _start_transfer(self, now):
        action = self.lease.commit(lambda: self.worker.next_action(self.playing))
        if not action:
            return False
        self._idle_backoff = 1.0
        self.next_work = now + 1.0
        self._submit('worker', action, self.worker.perform, action)
        return True

    def _start_pack(self, now, *, window):
        packs = getattr(self, 'packs', None)
        if packs is None or (self.playing and not window):
            return False
        action = self.lease.commit(lambda: packs.next_action(self.playing, window=window))
        if not action:
            return False
        self._idle_backoff = 1.0
        self.next_work = now + 1.0
        self._submit('pack', action, packs.perform, action)
        return True

    def tick(self):
        self.lease.check()
        now = time.monotonic()
        was_playing = getattr(self, 'playing', False)
        self.playing = self.playing_probe() is not False
        if was_playing and not self.playing:
            self._idle_backoff = 1.0
            self.next_work = 0
        if getattr(self.protection_lane, 'future', None) is not None or now >= getattr(self.protection_lane, 'due', 0):
            self.lease.commit(self.protection_lane.tick)
        # Font guards cross to the playback actor, which takes the same
        # account CAS. Keep observation outside that lock; only the final
        # SQL COMMIT is fenced, inside the existing link rollback scope.
        if getattr(self.font_preflight, 'future', None) is not None or getattr(self.font_preflight, 'records', True):
            self.font_preflight.tick()
            self.lease.check()
        if getattr(self.resolve_lane, 'future', None) is not None or getattr(self.resolve_lane, 'records', True):
            self.lease.commit(lambda: self.resolve_lane.tick(allow_submit=self.readiness.ready))
        if getattr(self.direct_resolve, 'future', None) is not None or getattr(self.direct_resolve, 'records', True):
            self.lease.commit(lambda: self.direct_resolve.tick(allow_submit=self.readiness.ready))
        if self.future is not None:
            if not self.future.done():
                return
            kind, value = self.owner
            try:
                result = self.future.result()
                if kind == 'discovery':
                    result = self.discovery.for_delivery(value, result)
                self.lease.commit(lambda: self._complete(kind, value, result))
            except Exception as error:
                self.lease.commit(lambda failure=error: self._failed(kind, value, failure))
            self.future = self.owner = None
            self._idle_backoff = 1.0
            self.next_work = 0
            self.next_publish = 0
        if self.readiness.begin():
            self._submit('account', None, self.provider.account_scope)
            return
        magnet = getattr(self, 'magnet', None)
        if self.readiness.ready and magnet:
            action = magnet.take()
            if action:
                self._submit('magnet', action, magnet.perform, action)
                return
        now = time.monotonic()
        if self.readiness.ready and now >= self.next_publish:
            self._publish()
        work_due = now >= self.next_work
        delay = getattr(self, '_idle_backoff', 1.0)
        if work_due:
            # A due selection owns the next free IO turn. Between polls keep
            # accepting other work, including local validation during outages.
            manual_delay = self.queue.manual_delay() if self.readiness.ready else None
            self.next_work = now + min(delay, manual_delay or delay)
            if self.intake.pending(manual_only=manual_delay == 0):
                intent = self.lease.commit(self.intake.take)
                if intent:
                    self._idle_backoff = 1.0
                    self.next_work = now + 1.0
                    try:
                        context = getattr(self.intake, 'advance_context', None)
                        self._advance = self.lease.commit(lambda: context(intent)) if context else None
                    except (KeyError, ValueError, TypeError) as error:
                        self.lease.commit(lambda failure=error: self._failed('intent', intent, failure))
                        return
                    self._submit('intent', intent, self._validate, intent, self._advance)
                    return
            if manual_delay == 0 and self._start_transfer(now):
                return
        font_work = getattr(self, 'font_work', None)
        if (self.font_cache and not self.playing and hasattr(self.font_cache, 'needs_prune')
                and now >= getattr(self, 'next_font_prune', 0)):
            self.next_font_prune = now + 300
            from . import fonts as _fonts
            soft_limit = _fonts.FONT_CACHE_SOFT_BYTES
            if self.font_cache.needs_prune(limit=(soft_limit * 9) // 10):
                self.lease.commit(lambda: self.font_cache.prune(
                    lambda: self.lease.valid() and not self.playing, limit=soft_limit))
            if font_work is not None and font_work.pending is None:
                font_work.loader.prune_orphans(font_work.referenced_workspaces())
        if self.font_cache and not self.playing and now >= self.next_fonts:
            self.next_fonts = now + 2
            if getattr(self.font_cache, '_byte_queue', True):
                action = self.lease.commit(self.font_cache.next_byte_action)
                if action:
                    self._submit('font_bytes', action, self.font_cache.warm_bytes, action,
                                 lambda: self.lease.valid() and not self.playing)
                    return
        if not self.readiness.ready:
            if work_due:
                self._idle_backoff = min(10.0, delay * 2.0)
            return
        if not work_due:
            return
        direct = self.lease.commit(self.direct_queue.next_action)
        if direct:
            self._idle_backoff = 1.0
            self.next_work = now + 1.0
            self._submit('direct', direct, self.direct_queue.perform, direct)
            return
        if self._start_pack(now, window=True):
            return
        if (manual_delay != 0 and
                self._has_row("SELECT 1 FROM tasks WHERE state NOT IN ('ready','failed','suppressed') LIMIT 1")
                and self._start_transfer(now)):
            return
        if self._start_pack(now, window=False):
            return
        has_bindings = not self.playing and self._has_row('SELECT 1 FROM prepared_bindings LIMIT 1')
        if not self.playing:
            if has_bindings:
                action = self.lease.commit(self.subtitles.next_action)
                if action:
                    self._idle_backoff = 1.0
                    self.next_work = now + 1.0
                    self._submit('subtitle', action, self.subtitles.perform, action)
                    return
            if (font_work is not None and self._has_row(
                    "SELECT 1 FROM subtitle_preparation WHERE state IN "
                    "('CANDIDATE_NOT_READY','READY_NOT_VISUAL_PROOF','STYLE_REVIEW_REQUIRED') LIMIT 1")):
                action = self.lease.commit(font_work.next_action)
                if action:
                    self._idle_backoff = 1.0
                    self.next_work = now + 1.0
                    self._submit('subtitle_fonts', action, font_work.perform, action)
                    return
        discovery = getattr(self, 'discovery', None)
        if (discovery is not None and self._has_row(
                "SELECT 1 FROM next_discovery_jobs WHERE state='waiting' AND next_poll<=? LIMIT 1",
                (self.queue.now(),))):
            action = self.lease.commit(discovery.claim)
            if action:
                self._idle_backoff = 1.0
                self.next_work = now + 1.0
                self._submit('discovery', action, discovery.perform, action)
                return
        if has_bindings:
            action = self.lease.commit(self.profile_work.next_action)
            if action:
                self._idle_backoff = 1.0
                self.next_work = now + 1.0
                self._submit('media_profile', action, self.profile_work.perform, action)
                return
        self._idle_backoff = min(10.0, delay * 2.0)

    def close(self):
        self.lease.revoked.set()
        self.lease.magnet = None
        # ExitStack drains provider IO before SQLite closes. No completion,
        # subtitle activation, index publication or cloud retry runs here.
        self.resources.close()
