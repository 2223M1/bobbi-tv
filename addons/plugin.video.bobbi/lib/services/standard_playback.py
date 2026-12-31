"""Resident standard-Kodi observation and shared cinema policy adapters."""
from copy import deepcopy
from queue import Queue, Empty, Full
from uuid import uuid4
from threading import Event, Thread, Lock
import time

from bobbi_platform.standard_session import StandardSession
from bobbi_core.file_evidence import PLAY_ONCE_EVIDENCE
from bobbi_core.next_episode_summary import episode_ref


class HistoryWriter:
    """Bounded single writer; a slow disk must not stall callbacks or IPC."""
    def __init__(self, report, profile_root=None):
        from bobbi_platform.paths import profile_root as current_profile_root
        # Capture the owning runtime's path before the worker can outlive a
        # Kodi profile switch. Opening the database remains worker-only IO.
        self.profile_root = (profile_root if profile_root is not None else
                             current_profile_root('plugin.video.bobbi'))
        self.queue, self.done, self.report = Queue(maxsize=32), Event(), report
        self.admission = Lock()
        # References to the Queue's own jobs, including its one in-flight job.
        # This is not another consumption queue; it is bounded by 32 + 1.
        self._jobs = {}
        self.accepted = self.completed = self.failed = self.diagnostic_failures = 0
        self.worker_failed = False
        self.worker = Thread(target=self.run, name='bobbi-standard-history', daemon=True)
        self.started = False
        self.ready = Event()
        self.home_history_changed = None
        self._trim = None

    def save(self, data):
        """True means admitted, not durable. Only saturation coalesces reports."""
        snapshot = deepcopy(data)
        key = None
        if isinstance(snapshot, dict) and snapshot.get('_pan_file') is True:
            from lib.db.file_history import coalescing_key
            key = coalescing_key(snapshot, self.profile_root)
        with self.admission:
            if self.done.is_set():
                return False
            if not self.started:
                self.worker.start()  # A profile that never plays has no writer thread.
                self.started = True
            job = dict(key=key, latest=snapshot, revision=1)
            try:
                if len(self._jobs) >= self.queue.maxsize + 1:
                    raise Full
                self.queue.put_nowait(job)
                self._jobs[id(job)] = job
                self.accepted += 1
                self.ready.set()
                return True
            except Full:
                if key is not None and self._coalesce(key, snapshot):
                    self.accepted += 1
                    return True
        self.diagnose('HISTORY_QUEUE_FULL')
        return False

    def _coalesce(self, key, snapshot):
        """Admission lock held. Accept only a newer, complete observation."""
        field = '_file_history_sequence'
        matches = (job for job in self._jobs.values() if job['key'] == key)
        latest = max(matches, default=None, key=lambda job: job['latest'][field])
        if latest is None or snapshot[field] <= latest['latest'][field]:
            return False
        # Missing facts invalidate old facts. Never inherit them by merging dicts.
        latest.update(latest=snapshot, revision=latest['revision'] + 1)
        return True

    def pending_file(self, root, account, ref):
        """Borrow immutable reports from this profile's queue, including the write in flight."""
        if root is None or root != self.profile_root:
            return ()
        with self.admission:
            return tuple(job['latest'] for job in self._jobs.values()
                         if job['key'] and job['key'][2] == ref and job['latest'].get('_account') == account)

    def pending_episode(self, data):
        """Read through the same 32 + 1 write slots on an immediate return."""
        resource = data.get('prepared_resource_id')
        with self.admission:
            return tuple(job['latest'] for job in self._jobs.values()
                         if job['latest'].get('prepared_resource_id')
                         and (not resource or job['latest']['prepared_resource_id'] == resource)
                         and job['latest'].get('_account') == data['_account'])

    def directory_offset(self, file):
        from lib.db.pickle_db import directory_position
        with self.admission:
            for job in reversed(self._jobs.values()):
                if job['latest'].get('directory_key') == file.key:
                    return file.position(job['latest'])
        try:
            return file.position(directory_position(self.profile_root, file.key))
        except (OSError, ValueError, TypeError, AttributeError):
            self.diagnose('DIRECTORY_HISTORY_UNAVAILABLE')
            return 0

    def diagnose(self, code):
        try:
            self.report(code)
        except Exception:
            self.diagnostic_failures += 1

    def trim_when_idle(self, eligible, *, playing=False):
        # Never wait behind history, start a writer or consume a history slot.
        if not self.admission.acquire(blocking=False):
            return
        try:
            if self.started and not self.done.is_set():
                self._trim = eligible, playing
                self.ready.set()
        finally:
            self.admission.release()

    def run(self):
        self._database = None
        playback_heap = None
        while True:
            self.ready.wait()
            with self.admission:
                empty = self.queue.empty()
                if empty:
                    if self.done.is_set():
                        return
                    self.ready.clear()
                    eligible, playing = self._trim or (None, False)
                    self._trim = None
            if empty:
                if eligible is not None:
                    try:
                        if playback_heap is None:
                            from bobbi_platform.ce_memory import PlaybackHeap
                            playback_heap = PlaybackHeap()
                        playback_heap.check(eligible)
                    except Exception:
                        self.diagnose('PLAYBACK_HEAP_UNAVAILABLE' if playing else 'SWITCH_HEAP_UNAVAILABLE')
                    finally:
                        del eligible  # Do not hold the old selection while waiting.
                continue
            # Only one consumer. Producers can still coalesce with the indexed
            # job between queue removal and the first write.
            self._drain(self.queue.get_nowait())
            if self.worker_failed:
                return

    def _drain(self, job):
        accounted = 0
        while True:
            with self.admission:
                snapshot, revision = job['latest'], job['revision']
            try:
                self._persist(snapshot)
            except BaseException:
                with self.admission:
                    self.worker_failed = True
                    self.done.set()  # Never admit work behind a dead worker.
                try:
                    self.diagnose('HISTORY_WORKER_FAILED')
                except BaseException:
                    pass  # A failing diagnostic cannot prevent drain accounting.
            with self.admission:
                # Count reports covered by this attempt, including superseded ones.
                self.completed += revision - accounted
                if self.worker_failed or job['revision'] == revision:
                    self._finish(job)
                    return
                accounted = revision

    def _persist(self, data):
        try:
            from lib.db.pickle_db import PickleDatabase
            from lib.utils.general.utils import set_watched_file
            if self._database is None:
                self._database = PickleDatabase(profile_root=self.profile_root)
            if 'directory_key' in data:
                saved = dict(current_time=data['current_time'], total_time=data['total_time'],
                             completed=data['completed'], updated_at=time.time())
                self._database.begin_file_session('jt:directory', data['directory_key'], lambda _: saved)
                return
            if set_watched_file(data, database=self._database) is not False:
                # This is a wakeup after the write, never a grant or a row.
                changed = self.home_history_changed
                if changed is not None and data.get('terminal_reason') not in (None, 'STARTED', 'PROGRESS'):
                    changed.set()
                return
        except Exception:
            pass
        except BaseException:
            self.failed += 1
            raise
        self.failed += 1
        self.diagnose('HISTORY_WRITE_FAILED')

    def _finish(self, job):
        """Admission lock held: remove exactly this Queue job once."""
        if self._jobs.get(id(job)) is job:
            del self._jobs[id(job)]
            self.queue.task_done()

    def close(self):
        with self.admission:
            # A wakeup is not a data job. If Kodi ends an idle worker during a
            # profile switch, there must be no phantom work holding its lease.
            self.done.set()
            self._trim = None
            self.ready.set()
        if self.started:
            self.worker.join()
        if self.worker_failed or self.completed != self.accepted or self._jobs or not self.queue.empty():
            raise RuntimeError('HISTORY_DRAIN_INCOMPLETE')


def discover(data, host, deadline, cancelled):
    from lib.services.subtitle_fallback import playback_context, discover_candidate, kodi_candidate
    from bobbi_core.subtitle_language import CHINESE_CODES
    from lib.services.startup_tracks import preferred_subtitle
    if cancelled() or not host.check_profile() or (preferred_subtitle() or '').casefold() not in CHINESE_CODES:
        return None
    stopped = lambda: cancelled() or not host.check_profile()
    if data.get('_cd2_lookup'):
        try:
            from pathlib import Path
            descriptor = host.preparation.playback_subtitle(
                data['_account'], data['_cd2_lookup'], deadline, stopped)
            if descriptor and Path(descriptor['path']).parent == Path(host.subtitle_root) and not stopped():
                return dict(file=descriptor['path'], bytes=descriptor['bytes'], sha256=descriptor['sha256'],
                            account_scope=data['_account'])
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            host.report('SUBTITLE_CD2_UNAVAILABLE')
        if data.get('_mounted_only') or stopped() or time.monotonic() >= deadline:
            return None
    provider = host.subtitle_candidates()
    context = playback_context(data, None)
    evidence = None
    if data.get('_torrent'):
        from bobbi_core.playback_request import torrent_file_identity
        from bobbi_core.torrent_subtitles import checked_context
        metadata = data['_torrent']
        file = metadata['file']
        identity = torrent_file_identity(metadata['info_hash'], file['id'], file['path'], file['length'])
        context['_torrent'] = checked_context(metadata, identity)
        evidence = dict(file_identity=identity)
    candidate = discover_candidate(context, deadline, stopped, provider, host.sidecar_candidate,
                                   evidence, root=host.subtitle_root)
    if candidate and str(candidate.get('origin', '')).startswith('local:'):
        from bobbi_core.prepared_subtitles import playback_copy
        local = playback_copy(host.subtitle_root, candidate['file'],
                              lambda: not stopped() and provider.candidate_current(candidate))
        candidate = dict(candidate, file=local)
    return kodi_candidate(candidate, provider, host.subtitle_root, stopped)


def resolve_selected_cloud(data, cancelled, session):
    '''Read-only compatibility for an explicitly selected old personal copy.'''
    if data.get('direct_cloud_required') or data.get('direct_cloud_key'):
        resolved = session.direct_resolve(data, cancelled) if session else None
        if not resolved:
            raise ValueError('SELECTED_CLOUD_FILE_UNAVAILABLE')
        data.update(url=resolved['path'], direct_cloud_key=resolved['key'], size=resolved['bytes'])
        data.pop('direct_cloud_required', None)


def resolve_selected(data, cancelled, *, session=None, proof=None):
    """Reuse verified resolvers without depending on native player receipts."""
    if proof and proof.transport == 'direct':
        from lib.utils.player.direct_continuity import resolve_direct
        data['url'] = resolve_direct(data, cancelled)
    resolve_selected_cloud(data, cancelled, session)
    if data.get('prepared_resource_id'):
        from lib.clients.bobbi_library import load_prepared_index
        from bobbi_core.preparation_client import VerificationFailed
        from bobbi_core.prepared_transport import project_verified
        snapshot = load_prepared_index(session=session)
        entries = [entry for title in snapshot['titles'] for entry in title['sources']
                   if entry['key'] == data['prepared_resource_id']]
        if not session or len(entries) != 1:
            raise VerificationFailed('index')
        if '_probe_qualification' in data and (not data['_probe_qualification']
                or entries[0].get('prepared_qualification') != data['_probe_qualification']):
            raise VerificationFailed('qualification')
        verified = session.resolve_entry(data, snapshot, entries[0], cancelled, return_verification=True)
        if not verified:
            raise VerificationFailed('unavailable')
        entry = verified['entry']
        project_verified(data, snapshot['mount_root'], entry, recheck=bool(proof and proof.recheck))
        data.pop('_probe_qualification', None)
        if not cancelled() and not data.get('_manual_subtitles'):
            _prepare_caption(session, data, verified['verification'], cancelled, entry.get('_caption'))
    if cancelled():
        raise RuntimeError('SELECTION_CANCELLED')
    return data


def _prepare_caption(session, data, verification, cancelled, caption):
    """Use the exact completed file probe. Cold or stale fonts cannot block video."""
    try:
        from lib.services.startup_tracks import preferred_subtitle
        from bobbi_core.subtitle_language import CHINESE_CODES
        from bobbi_core.prepared_subtitles import mounted_caption, playback_copy
        from bobbi_core.runtime_paths import ProfilePath
        from pathlib import Path
        mounted = bool(caption and caption.get('mounted'))
        if ((preferred_subtitle() or '').casefold() not in CHINESE_CODES
                or (caption and caption.get('prefer_simplified') and not mounted)):
            return
        root = Path(ProfilePath('subtitle-browser', profile=session.root))
        current = lambda: not cancelled() and session.account_current(data['_account'])
        if verification is not None:
            context = {k: verification[k] for k in ('request_id', 'verification_id')}
            if (context['request_id'] != data['request_id'] or verification['resource_id'] != data['prepared_resource_id']
                    or verification['source_info_hash'] != data.get('prepared_source_info_hash')):
                return
            if mounted:
                if caption.get('sha256') and not caption.get('traditional'):
                    try:
                        local = playback_copy(root, caption, current)
                    except (OSError, ValueError):
                        pass  # The verified account store can still hold the original.
                    else:
                        if current() and (preferred_subtitle() or '').casefold() in CHINESE_CODES:
                            data.update(subtitles_path=[local['path']], _auto_subtitles=True)
                        return
                caption = mounted_caption(session, verification, lambda: cancelled()
                                          or (preferred_subtitle() or '').casefold() not in CHINESE_CODES)
            elif not caption or caption.get('extension') in ('.ass', '.ssa'):
                try:
                    result = session.prepare_fonts(data, context, cancelled)
                except (AttributeError, OSError, RuntimeError, ValueError):
                    result = {}  # Optional fonts cannot hide an independently prepared file.
                descriptor = result.get('file')
                if (result.get('state') == 'ready' and result.get('request_id') == data['request_id']
                        and isinstance(descriptor, dict) and descriptor.get('sha256') == result.get('subtitle_sha256')):
                    caption = dict(descriptor, traditional=bool(caption and caption.get('traditional')))
        if caption and not cancelled() and not data.get('_manual_subtitles'):
            local = playback_copy(root, caption, current, tagged=mounted)
            if current() and (preferred_subtitle() or '').casefold() in CHINESE_CODES:
                data.update(subtitles_path=[local['path']], _auto_subtitles=True)
    except (AttributeError, ImportError, KeyError, OSError, ValueError, RuntimeError, TypeError):
        return


def _is_valid_standard_emby_url(data, proof=None):
    meta = data.get('_owned_source') if isinstance(data, dict) else None
    from bobbi_core.server_ref import PROVIDERS
    if not isinstance(meta, dict) or meta.get('provider') not in PROVIDERS:
        return True
    if proof and proof.recheck:
        return False
    raw_url = str(data.get('url') or '')
    base_url = raw_url.partition('|')[0]
    if '/Videos/' in base_url:
        return False
    next_spec = data.get('_owned_next')
    if isinstance(next_spec, dict) and next_spec.get('resolver') == 'emby_same_season':
        from urllib.parse import urlsplit
        parts = urlsplit(raw_url)
        if '|' in raw_url or parts.scheme != 'http' or parts.hostname != '127.0.0.1' or '/stream/' not in parts.path:
            return False
    return True


def next_data(lookup, cancelled, *, session=None, host=None):
    from bobbi_core.episode_handoff import EpisodeHandoff, EpisodeProof
    handoff = EpisodeHandoff.lookup(lookup)
    current, intent, reply = handoff.media, handoff.intent, handoff.reply
    if current.get('_folder_series'):
        from bobbi_platform.directory_playback import resolve
        return resolve(handoff, host, cancelled)
    if current.get('file_evidence') in PLAY_ONCE_EVIDENCE or cancelled():
        return None
    same_pack, is_final = intent.same_pack, intent.final
    options = {}
    if is_final and intent.direction:
        from lib.services.standard_osd import choose_episode_version
        def choose(labels):
            if hasattr(cancelled, 'choose'):
                return cancelled.choose(choose_episode_version, labels)
            return None if cancelled() else choose_episode_version(labels)

        options['pick_version'] = choose
    if current.get('resolved_backend') == 'cloud_magnet_115':
        from lib.utils.player.direct_continuity import episode_data
        from lib.utils.player.continuity import specials_visible
        resolver = getattr(getattr(host, 'preparation', None), 'next_magnet', None)
        target = resolver(handoff, uuid4().hex, cancelled) if resolver else None
        if not target or cancelled() or (target['season'] == 0 and not specials_visible()):
            return None
        data = episode_data(current, target.pop('season'), target.pop('episode'))
        data.update(target, transient_url=True, source_title=current['source_title'],
                    direct_playback_handoff=True, resolved_backend='cloud_magnet_115')
        reply.proof = EpisodeProof('magnet', recheck=not is_final)
        return data
    if isinstance(current.get('_owned_next'), dict):
        if same_pack:
            return None
        from bobbi_platform import owned_playback as op
        req_id = uuid4().hex
        host_call = None
        if is_final and host is not None and hasattr(host, '_dispatch'):
            def host_call(action, body, timeout=24):
                if host.stopping.is_set() or (hasattr(host, 'check_profile') and not host.check_profile()):
                    raise OSError('PROFILE_CHANGED')
                return host._dispatch(action, body)
        res = op.resolve_owned_next_result(
            current,
            current['_owned_next'],
            cancelled,
            open_session=is_final, intent=intent,
            host_call=host_call,
            request_id=req_id if is_final else None,
            **options,
        )
        if res.outcome != 'candidate' or not isinstance(res.candidate, dict) or cancelled():
            reply.reject(NextResolution('cancelled') if cancelled() else res)
            if is_final and host is not None and getattr(host, 'source_streams', None) is not None:
                host.source_streams.revoke(req_id)
            return None
        next_item, reply.proof = res.candidate, res.proof
        if is_final:
            expected_sel = intent.identity
            if expected_sel and op.next_selection_identity(next_item) != expected_sel:
                if host is not None and getattr(host, 'source_streams', None) is not None:
                    host.source_streams.revoke(req_id)
                return None
        next_item.update(
            request_id=req_id,
            selection_policy='exact',
            _account=deepcopy(current['_account']),
            direct_playback_handoff=True,
        )
        return next_item
    from lib.utils.player.direct_continuity import is_catalog_source, next_direct_data
    if is_catalog_source(current):
        if same_pack:
            return None
        data, reason = next_direct_data(current, cancelled, direction=intent.direction)
        if not data:
            from bobbi_core.prepared_continuity import failed_step
            return failed_step(handoff, reason.lower())
        reply.proof = EpisodeProof('direct', recheck=not is_final)
        previous = intent.direct
        if previous is not None and data['direct_source'] != previous:
            return None  # The original candidate disappeared; do not resolve its replacement.
    else:
        from lib.utils.player.continuity import next_cloud_data
        from lib.utils.player.bt_continuity import applies, choose_next
        if same_pack and not applies(current):
            return None
        try:
            from lib.clients.bobbi_library import load_prepared_index
            index = load_prepared_index(session=session)
        except (OSError, ValueError, RuntimeError):
            index = {'titles': []}
        if same_pack:
            # Index/status only. Do not age a transport, probe a video, prepare
            # captions or reserve a stream on the strength of a countdown.
            candidate = choose_next(handoff, index, cancelled, session=session, same_pack_only=True)
            return candidate if candidate and not cancelled() else None
        data = (choose_next(handoff, index, cancelled, fresh=is_final, fresh_budget=3.0,
                            session=session, **options)
                if applies(current) else next_cloud_data(current, index, direction=intent.direction))
    if not data or cancelled():
        return None
    proof = reply.proof
    if not is_final and proof.transport == '115' and proof.recheck and data.get('video_context'):
        # The preview already has a bound file. Even with prefetch enabled,
        # leave the fresh address, playback lease and captions to EOF.
        return data
    # A completed cloud resolve already armed protection for this request.
    request = data['request_id'] if proof.verified else uuid4().hex
    data.update(request_id=request, selection_policy='exact',
                _account=deepcopy(current['_account']), direct_playback_handoff=True)
    if proof.transport == 'direct' and not is_final:
        return data  # Metadata only. A long pause must not age a playable URL or register a stream.
    if proof.transport == 'bt':
        from lib.utils.player.bt_continuity import resolve_standard
        # Keep a proved tuple provisional while the current episode plays.
        # Open the BT transport only after EOF's final cloud-first recheck.
        return resolve_standard(data, cancelled, proof=proof) if is_final else data
    if proof.verified:
        caption, reply.caption = reply.caption, None
        if caption and not cancelled():
            verification = caption.pop('verification', None) if caption.get('mounted') else None
            _prepare_caption(session, data, verification, cancelled, caption)
        return data if not cancelled() else None
    return resolve_selected(data, cancelled, session=session, proof=proof)


def _next_enabled(prefetch):
    """Only the foreground profile's own settings permit background work or playback."""
    try:
        from lib.utils.kodi.utils import get_setting
        if prefetch:
            return get_setting('autoscrape_next_episode', False) is True
        return get_setting('cinema_continuity_enabled', False) is True
    except (ImportError, AttributeError, OSError, TypeError, ValueError, RuntimeError):
        return False


def _next_prompt():
    from bobbi_core.next_episode_summary import NextPrompt
    try:
        from lib.utils.kodi.utils import get_setting
        return NextPrompt.read(get_setting)
    except (ImportError, AttributeError, OSError, TypeError, ValueError, RuntimeError):
        return NextPrompt(enabled=False, threshold=1)


def _visible_next(data):
    episode = data.get('tv_data')
    if isinstance(episode, dict) and episode.get('season') in (0, '0'):
        from lib.utils.player.continuity import specials_visible
        return specials_visible()
    return True


def _verified_bt_next(data, proof=None):
    """A successor has no picker reservation. Bind it to resolve_standard's proof."""
    if (not proof or proof.transport != 'bt' or data.get('resolved_backend') != 'local_torrserver'
            or data.get('file_evidence') != 'AUTO_VERIFIED_FILE' or data.get('prepared_resource_id')):
        return False
    from bobbi_core.video_context import checked_video
    try:
        selected = checked_video(data['video_context'])['selected']
        return (selected == proof.selected and data['size'] == data['torrent_file_bytes']
                and selected == dict(source_info_hash=data['info_hash'], torrent_file_id=data['file_id'],
                                     torrent_path=data['torrent_path'], torrent_file_bytes=data['torrent_file_bytes'])
                and data['_torrent'] == dict(info_hash=data['info_hash'], file=dict(
                    id=data['file_id'], path=data['torrent_path'], length=data['torrent_file_bytes'])))
    except (KeyError, TypeError, ValueError):
        return False


def _trace_bt(request, event, elapsed_ms):
    """Debug-only milestones. No paths, playback positions, titles or account details."""
    import xbmc
    if event not in ('REGISTERED', 'MATCHED_VIDEO', 'AV_STARTED', 'CLOCK_ADVANCING',
                     'STOP', 'ERROR', 'EARLY_END', 'NATURAL_EOF', 'UNCONFIRMED_START',
                     'SUPERSEDED', 'CANCELLED', 'EXTERNAL_PLAYBACK', 'ACCOUNT_CHANGED',
                     'SERVICE_CLOSED', 'EVENT_OVERFLOW'):
        event = 'RETIRED'
    xbmc.log('[BOBBI-BT-PLAYBACK] request_id={} event={} elapsed_ms={}'.format(
        request, event, elapsed_ms), xbmc.LOGDEBUG)


class StandardPlayback:
    def __init__(self, host):
        import xbmc
        self.host = host
        from lib.services.next_episode_summary import Display, LastChapter
        self.next_display = Display('standard')
        self.next_display.clear()
        self.closed = False
        self.prepared_request = None
        self.prepare_worker = None
        self.prepared_session = None
        self.events = Queue(maxsize=64)
        self.bound = ''
        self.bound_epoch = 0
        self.stream_epoch = uuid4().hex
        self.stream_revision = 0
        self.av_generation = 0
        self.av_started_at = None
        self._heap_sample = None
        self._heap_checked = 0
        self._item_key, self._item_request = None, ''
        self.on_video_read = None
        self.last_seek = (0, None)
        self.seek_gates = []
        self._overflow_lock = Lock()
        self._overflowed = []
        self.last_handoff = None
        self.subtitle_worker = self.subtitle_job = None
        self.history = HistoryWriter(host.report, profile_root=getattr(host, 'plugin_root', None))
        self.session = StandardSession(getattr(host, 'playback_accounts', host.accounts), history=self.history.save,
            next_loader=self.next_with_subtitle, open_next=self.open_next, next_policy=_next_enabled,
            next_prompt=_next_prompt, next_chapters=LastChapter(self),
            paused=lambda: xbmc.getCondVisibility('Player.Paused'),
            observer=getattr(host, 'notify_playback_event', None), trace=_trace_bt, discard=self.discard_episode)
        parent = self
        class Player(xbmc.Player):
            def onAVStarted(self):
                if parent.closed:
                    return
                parent.av_generation += 1
                parent.av_started_at = parent.session.clock()
                parent.stream_revision += 1
            def onAVChange(self):
                if not parent.closed:
                    parent._item_key = None
                    parent.stream_revision += 1
            def onPlayBackSeek(self, time, seekOffset):
                # Native Kodi reports the requested absolute time in milliseconds.
                # Count all senders so a newer phone seek supersedes an OSD tap.
                parent.last_seek = (parent.last_seek[0] + 1, time)
                parent.event('SEEK', parent.session.clock(), parent.revision(), time, seekOffset)
            def onPlayBackSeekChapter(self, chapter):
                self.onPlayBackSeek(None, None)
            def onPlayBackPaused(self):
                parent.event('PAUSE')
            def onPlayBackEnded(self):
                parent.event('ENDED', parent.revision())
            def onPlayBackStopped(self):
                parent.event('STOPPED')
            def onPlayBackError(self):
                parent.event('ERROR')
        self.player = Player()
        self.watch_sync = None
        if hasattr(host, 'subscribe_playback'):
            from lib.playback.watch_sync import WatchSync
            self.watch_sync = WatchSync(host)
            host.subscribe_playback(self.watch_sync.observe)
        host.bind_owner(self.dispatch)
        host.playback = self  # Host owns final draining AND the runtime lease.

    def _rolling_player_current(self, row):
        """Recheck Kodi on the resident after a worker crossed the owner queue."""
        import xbmc
        try:
            return bool(not self.closed and row and row.state == 'playing'
                and row.clock.revision == self.revision()
                and self.host.check_profile() is True and not self.session.paused() and self.player.isPlaying()
                and not xbmc.getCondVisibility('Player.Caching | Player.Seeking | Player.Forwarding | Player.Rewinding')
                and self._bound_url(row))
        except (RuntimeError, AttributeError, KeyError, TypeError, OSError, ValueError):
            return False

    def _prepare_after_start(self, row):
        """Only a configured, account-bound preparation owner can accept work."""
        if row.preparation.state != 'open' or not row.clock.has_progress:
            return
        rolling = row.rolling_episode
        if rolling and not row.rolling_started:
            return
        if self.prepare_worker and self.prepare_worker.is_alive():
            return
        # A transient cache/seek at the first advancing sample must not spend
        # the grant. Once a worker starts, its write still cannot be replayed.
        if rolling and not self._rolling_player_current(row):
            return
        prepared = self.prepared_session
        if (prepared is None or self.prepared_request != row.request_id
                or not getattr(self.host, 'preparation', None) or not row.account.get('authenticated')
                or rolling and getattr(prepared, 'account', None) != row.account):
            row.preparation.state = 'closed'
            return
        from bobbi_core.preparation_client import submit_verified
        intent = self.session.reserve_preparation(row)
        if intent is None:
            return

        def work():
            try:
                confirmed = submit_verified(prepared, intent, row.cancel)
            except Exception:
                confirmed = False  # Optional work must not stop the player.
            if not confirmed and not row.cancel.is_set():
                self.host.report('PREPARATION_NOT_CONFIRMED')
        worker = Thread(target=work, name='BobbiPreparation', daemon=True)
        worker.start()
        self.prepare_worker = worker

    def _bound_url(self, row):
        """Recheck the Kodi item and generation on both sides of the path read."""
        from bobbi_platform.standard_subtitle_ui import request_id
        if not row or row.state != 'playing' or not self.player.isPlayingVideo():
            return None
        request = row.request_id
        if self.bound != request or self.bound_epoch != row.generation or request_id(self.player) != request:
            return None
        url = self.player.getPlayingFile()
        if (url and url == row.data['url'].partition('|')[0] and request_id(self.player) == request
                and self.session.current_request(request) and self.session.current is row):
            return url

    def _discovery_allowed(self, body):
        """Only the currently observed, opted-in selection can search another pack."""
        from bobbi_core.discovery_playback import matches_current
        row = self.session.current
        try:
            if not self._rolling_player_current(row):
                return False
            return matches_current(row, self.session.admitted_rolling(row), body)
        except (RuntimeError, AttributeError, KeyError, TypeError, OSError, ValueError):
            return False

    def _resource_snapshot(self):
        """Read the currently attached prepared file. Never grant a player command."""
        from hashlib import sha256

        unknown = {'state': 'unknown'}
        row = self.session.current
        try:
            if not self.player.isPlaying():
                # A submitted handoff may still be opening, or Kodi may be
                # seeking while the playback clock is temporarily unavailable.
                if row and row.state in ('submitted', 'playing'):
                    return unknown
                return {'state': 'idle'}
            resource = row.data.get('prepared_resource_id') if row else None
            url = self._bound_url(row) if resource else None
            if not url:
                return unknown
            return dict(state='playing', request_id=row.request_id, resource_id=resource,
                        url_sha256=sha256(url.encode('utf-8')).hexdigest())
        except (RuntimeError, AttributeError, TypeError, OSError, ValueError):
            return unknown

    def dispatch(self, body):
        if self.closed:
            raise RuntimeError('STANDARD_PLAYBACK_CLOSED')
        operation = body.get('operation')
        if operation == 'login_checkpoint':
            return {} if self.player.isPlaying() else self.session.dispatch(body)
        if operation == 'resource_snapshot' and len(body) == 1:
            return self._resource_snapshot()
        if operation == 'discovery_guard':
            return {'allowed': self._discovery_allowed(body)}
        if operation == 'font_preflight_guard':
            row = self.session.current
            if (not row or row.state != 'selected' or row.request_id != body.get('request_id')
                    or row.account != body.get('account') or not self.host.check_profile()):
                return {'allowed': False}
            def idle():
                return (not self.closed and not row.cancel.is_set() and self.session.current is row
                        and not self.player.isPlaying() and self.host.check_profile())
            return {'allowed': self.host.accounts.run_if_current(row.account, idle) is True}
        if operation in ('torrent_reserve', 'torrent_current', 'torrent_bind'):
            return self.session.torrent_ticket(body, self.host.check_profile)
        if operation == 'select':
            return self._select(body)
        if operation in ('watch_picker', 'picker_offer'):
            from lib.utils.player.next_source_picker import picker_request
            return picker_request(self, body)
        if operation in ('subtitle_context', 'video_context', 'subtitle_manual'):
            from bobbi_platform.kodi import rpc
            from lib.services.osd_session import observation
            if operation != 'subtitle_manual':
                return observation(self, rpc, subtitles=operation == 'subtitle_context',
                                   metadata=body.get('metadata') is True)
            request, row, revision = body.get('request_id'), self.session.current, self.stream_revision
            if (set(body) != {'operation', 'request_id', 'proof'} or not request
                    or not self.session.current_request(request)):
                return {}
            proof = observation(self, rpc, subtitles=True)['proof']
            if (body['proof'] != proof or not self.session.current_request(request) or not self.host.check_profile()
                    or self.closed or self.host.stopping.is_set() or self.session.current is not row
                    or self.stream_revision != revision):
                return {}
            # Consume the exact menu observation before the script loads its
            # inspected file. No filename or player command crosses this IPC.
            row.tracks.manual_choice('subtitle')
            self.stream_revision += 1
            return {'accepted': True, 'proof': proof}
        if operation == 'subtitle_candidate':
            request = body['request_id']
            row = self.session.current
            if self.session.current_request(request) and row.state == 'playing':
                candidate = row.tracks.candidate
                if candidate and self._candidate_current(candidate):
                    return dict(candidate, request_id=request)
            return {}
        if operation == 'subtitle_start':
            request, data = body['request_id'], body['data']
            row = self.session.current
            if (not self.session.current_request(request) or data.get('_account') != row.account
                    or row.data.get('_manual_subtitles')):
                return {'state': 'stale'}
            row.tracks.context = deepcopy(data)
            return {'state': 'pending'}
        if operation == 'register':
            return self._register(body)
        if operation == 'preparation_current':
            result = self.session.preparation_current(body, self._rolling_player_current)
        else:
            result = self.session.dispatch(body)
        self._publish_next_summary()
        return result

    def _register(self, body):
        self._subtitles()
        row = self.session.current
        request, data = body['request_id'], deepcopy(body['data'])
        resume = data.pop('_episode_bookmark', None)
        if data.get('resolved_backend') == 'cloud_magnet_115':
            return {'accepted': False}  # Only the resident may mark this transport.
        if row and row.source.ticket:
            if row.source.mode == 'offline_115' and '_torrent' not in data:
                # A magnet resolved entirely by 115 has no local BT file ID.
                # Only this Host's single-use cloud grant may replace it.
                claim = getattr(self.host.preparation, 'claim_magnet', None)
                if not claim or request != row.request_id or not claim(row, data):
                    return {'accepted': False}
                data['resolved_backend'] = 'cloud_magnet_115'
            elif not row.source.accepts_file(data):
                return {'accepted': False}
        if row and request == row.request_id:
            candidate = row.tracks.candidate
            if data.get('_manual_subtitles'):
                row.tracks.candidate = None
            elif candidate and not data.get('subtitles_path') and self._candidate_current(candidate):
                data['subtitles_path'] = [candidate['file']]
        result = self.session.register(request, data)
        if result['accepted']:
            pending, row.preparation.pending_history = row.preparation.pending_history, ()
            choices, row.tracks.replacement = row.tracks.replacement, None
            self._bind_prepared(row)
            if row.directory:
                row.clock.expected_av = self.av_generation + 1
                if not data.get('_bobbi_start_over'):
                    result['resume_seconds'] = self.history.directory_offset(row.directory)
                    row.clock.resume_target = result['resume_seconds'] or None
            if row.preparation.binding and row.rolling_episode and '_episode_bookmark' in body['data']:
                if choices and choices[0] == episode_ref(row.data):
                    row.tracks.precise = choices[1]
                row.clock.expected_av = self.av_generation + 1
                self._resume_selected(row, result, resume, pending)
            if data.get('_pan_file') is True and data.get('_file_history'):
                row.facts_av = self.av_generation + 1
                read = getattr(getattr(self.host, 'file_history', None), 'track_choices', None)
                if read and row.account.get('provider') == '115' and self.host.check_profile():
                    choices = read(row.data)
                    if choices:
                        row.tracks.personal = choices
            result['subtitles_path'] = data.get('subtitles_path', [])
            if row.source.ticket and data.get('_torrent'):
                self._attach_seek_gate(row, result)
        return result

    def _resume_selected(self, row, receipt, position, before):
        from bobbi_platform.kodi import resume_position
        if row.data.get('_bobbi_start_over') or any(resume_position(row.data)):
            return
        # A terminal report not yet on disk wins, even when it says 'completed'.
        pending = self.history.pending_episode(row.data) or tuple(
            r for r in before if r['prepared_resource_id'] == row.data['prepared_resource_id'])
        if pending:
            from lib.cinema.episode_resume import bookmark
            position = bookmark(row.data, pending=pending)
        if type(position) in (float, int) and 0 < position < 864000:
            row.data['_resume_offset_seconds'] = receipt['resume_seconds'] = position
            row.clock.resume_target = position

    def _select(self, body):
        if 'retry_of' in body:
            if self.player.isPlaying() or not self.session.can_retry_source(body):
                return {}  # Check before clearing anyone's subtitle/preparation state.
        if 'after_login' in body:
            if self.player.isPlaying() or not self.session.can_select_after_login(body['after_login']):
                return {}  # Superseded during QR. Leave the newer subtitles and preparation alone.
        prior = self.session.current
        target = body.get('replace_request')
        if (target and prior and prior.state in ('selected', 'submitted', 'playing')
                and target != prior.request_id):
            return {}  # Another selection won while the picker was closing.
        replacing = (prior and prior.state == 'playing' and target == prior.request_id
                     and body['request_id'] != target and prior.account == body['account'])
        self.clear_subtitle_state()
        from bobbi_platform.prepared_sessions import from_host
        self.prepared_request = body.get('request_id')
        self.prepared_session = from_host(self.host, body.get('account'))
        result = self.session.dispatch(body)
        selected = result.get('request_id') == body['request_id']
        if selected and body['account'].get('authenticated') and getattr(self.history, 'profile_root', None):
            # The old final report can leave the queue between the picker's
            # atomic disk snapshot and its reply. Retain only this account's
            # immutable reports for the lifetime of this selection.
            row = self.session.current
            row.preparation.pending_history = self.history.pending_episode({'_account': row.account})
        if replacing and selected:
            # Preserve confirmed choices only across an explicit switch of the
            # active episode. A new file must match its own fresh receipt.
            if prior.preparation.binding and prior.tracks.precise:
                episode = episode_ref(prior.data)
                if episode:
                    self.session.current.tracks.replacement = episode, prior.tracks.precise
                    prior.tracks.precise = {}
            # Kodi can Stat the old URL synchronously while it handles Stop.
            # Close its listener here, before that call can block the owner
            # tick which normally reaps the retired gate.
            for gate in self.seek_gates:
                if gate.row is prior:
                    gate.stop()
            self._stop_replaced_video(prior, body['request_id'])
        self._publish_next_summary()
        return result

    def _stop_replaced_video(self, prior, request):
        """Release the old decoder on a manual switch, before slow source IO."""
        from bobbi_platform.kodi import rpc
        from bobbi_platform.standard_session import matches_path
        from bobbi_platform.standard_subtitle_ui import request_id
        try:
            if (self.bound == prior.request_id and self.bound_epoch == prior.generation
                    and self.session.current_request(request) and self.player.isPlayingVideo()
                    and matches_path(prior.data, self.player.getPlayingFile())
                    and request_id(self.player) == self.bound and self.host.check_profile()):
                # Kodi 21 queues this RPC. Player.stop() blocks the
                # selection call while Kodi drains the decoder and audio sink.
                if rpc('Player.Stop', {'playerid': 1}) == 'OK':
                    self.session.current.replacing_video = (self.bound, self.bound_epoch, self.av_generation)
        except (AttributeError, RuntimeError, ValueError, OSError):
            self.host.report('REPLACED_VIDEO_STOP_UNCONFIRMED')  # Never resend a late stop.

    def _switch_idle(self, row):
        generation, row.switch_stopped = row.switch_stopped, None
        if row.state != 'selected':
            return

        def idle():
            # The last history write may have outlived the entire gap. Recheck
            # after reading procfs and before touching the process allocator.
            return (not self.closed and not self.host.stopping.is_set() and self.host.check_profile()
                    and not self.player.isPlaying() and self.av_generation == generation
                    and self.session.current is row and not row.cancel.is_set() and row.state == 'selected')

        self.history.trim_when_idle(idle)

    def _trim_after_start(self, row):
        # Reuse matched samples. Never poll the player or procfs for a trim.
        if self._heap_checked == row.generation:
            return
        clock = row.clock
        if not clock.av_started or not clock.live:
            self._heap_sample = None
            return
        now = self.session.clock()
        revision = clock.revision
        sample = self._heap_sample
        if sample is None or sample[0] != row.generation or sample[1] != revision:
            self._heap_sample = row.generation, revision, now, clock.position
            return
        elapsed = now - sample[2]
        if elapsed < 3:
            return
        self._heap_sample = None
        if not 2 <= clock.position - sample[3] <= elapsed + 1:
            return
        self._heap_checked = row.generation

        def settled():
            # Recheck after the queue drains. An input or another selection
            # during a slow write should cost this generation its one chance.
            import xbmc
            from bobbi_platform.standard_session import matches_path
            from bobbi_platform.standard_subtitle_ui import request_id
            if (self.closed or self.host.stopping.is_set() or not self.host.check_profile()
                    or not self.player.isPlayingVideo() or request_id(self.player) != row.request_id
                    or not matches_path(row.data, self.player.getPlayingFile())
                    or xbmc.getCondVisibility('Player.Paused | Player.Caching | Player.Seeking | '
                                              'Player.Forwarding | Player.Rewinding | System.HasVisibleModalDialog')
                    or self.session.current is not row or row.state != 'playing' or row.pending_stop
                    or row.cancel.is_set() or not clock.live
                    or revision != self.revision()):
                return False
            images = getattr(self.host, 'images', None)
            if images is not None:
                images.cache.release_hot()
            return True

        self.history.trim_when_idle(settled, playing=True)

    def _publish_next_summary(self):
        try:
            summary = self.session.next_summary()
        except Exception:
            # Presentation has no playback authority. Clear an old caption and
            # keep observing the actual session if its projection is unavailable.
            summary = None
        self.next_display.publish(summary)

    def _bind_prepared(self, row):
        if row and row.data.get('prepared_resource_id'):
            from bobbi_core.prepared_transport import bind_playback
            bind_playback(row, getattr(self.host, 'preparation', None))
        elif row and row.data.get('resolved_backend') == 'cloud_magnet_115':
            # Both registration paths consume a one-use resident grant first.
            from lib.services.native_streams import magnet_projection
            row.source.magnet_projection = magnet_projection(row)

    def _attach_seek_gate(self, row, receipt):
        if row.data.get('selection_policy') == 'exact':
            from lib.services.torrent_seek import SeekGate
            gate = SeekGate.attach(row, receipt)
            if gate:
                self.seek_gates.append(gate)

    def clear_subtitle_state(self):
        row = self.session.current
        if not row:
            return
        import xbmcgui
        window = xbmcgui.Window(10000)
        if window.getProperty('AM6B.SubtitleStateOwner') == row.request_id:
            for key in ('AM6B.SubtitleStateOwner', 'AM6B.SubtitleState', 'bobbi.standard.subtitle'):
                window.clearProperty(key)

    def next_with_subtitle(self, lookup, cancelled):
        from bobbi_core.episode_handoff import EpisodeHandoff
        handoff = EpisodeHandoff.lookup(lookup)
        current = handoff.media
        prepared = self.prepared_session if self.prepared_request == current.get('request_id') else None
        data = next_data(handoff, cancelled, session=prepared, host=self.host)
        if (data and handoff.intent.direction and data.get('prepared_resource_id')
                and getattr(self.history, 'profile_root', None) and not cancelled()):
            from lib.cinema.episode_resume import restore_position
            restore_position(data, profile_root=self.history.profile_root, pending=self.history.pending_episode(data))
        # Observe the next item's embedded tracks before spending provider quota.
        if data and cancelled():
            self.discard_episode(data)
            return None
        return data

    def decide_next(self, request, choice):
        row = self.session.current
        if (not row or self.bound != request or self.bound_epoch != row.generation
                or not self.session.decide_next(request, choice, self.revision())):
            raise ValueError('NEXT_DECISION_STALE')
        self._publish_next_summary()

    def _candidate_current(self, candidate):
        scope = candidate.get('account_scope')
        return scope is None or self.host.accounts.is_current(scope) is True

    def _subtitles(self):
        if self.subtitle_worker and not self.subtitle_worker.is_alive():
            self.subtitle_worker.join()
            job, self.subtitle_job, self.subtitle_worker = self.subtitle_job, None, None
            row = self.session.current
            # A manual pick or an embedded track may have won after the
            # worker's final cancellation check, before this owner tick.
            if (job.get('result') and not job['stop'].is_set() and not self.host.stopping.is_set()
                    and self.session.current_request(job['request_id']) and row.cancel is job['cancel']
                    and not row.tracks.manual_subtitle and not row.data.get('_manual_subtitles')
                    and self.host.check_profile() and self._candidate_current(job['result'])
                    and time.monotonic() < job['deadline']):
                row.tracks.candidate = job['result']

    def start_discovery(self, row, stop, *, mounted_only=False):
        from bobbi_platform.playback import compact_subtitle_data
        if self.subtitle_worker is not None:
            return False
        data = dict(row.tracks.context, **compact_subtitle_data(row.data))
        # A subtitle_start hint cannot redirect an authenticated cloud read.
        # Bind only to this registered player's request, source and transport.
        data.pop('_cd2_lookup', None)
        data.pop('_mounted_only', None)
        if mounted_only:
            data['_mounted_only'] = True
        if row.data.get('resolved_backend') == 'cloud_magnet_115':
            from bobbi_core.prepared_subtitles import magnet_lookup
            data['_cd2_lookup'] = magnet_lookup(row.data)
        elif row.data.get('prepared_resource_id'):
            from bobbi_platform.playback import selected_identity
            data['_cd2_lookup'] = (row.request_id, row.data['prepared_resource_id'],
                                   selected_identity(row.data['url']))
        job = self.subtitle_job = dict(request_id=row.request_id, data=deepcopy(data),
            cancel=row.cancel, stop=stop, deadline=time.monotonic() + 30)
        def work():
            try:
                accounts = getattr(self.host, 'playback_accounts', None) or self.host.accounts
                cancelled = lambda: (stop.is_set() or job['cancel'].is_set() or self.host.stopping.is_set()
                                     or not accounts.is_current(job['data']['_account']))
                job['result'] = discover(job['data'], self.host, job['deadline'], cancelled)
                if cancelled():
                    job['result'] = None
                elif not job['result']:
                    self.host.report('SUBTITLE_DISCOVERY_NO_MATCH')
            except Exception as error:
                from bobbi_core.subtitle_candidates import public_failure_reason
                self.host.report('SUBTITLE_DISCOVERY_' + public_failure_reason(error))
                job['result'] = None
        self.subtitle_worker = Thread(target=work, name='bobbi-standard-subtitles', daemon=True)
        self.subtitle_worker.start()
        return True

    def revision(self):
        return self.stream_revision, self.last_seek[0]

    def event(self, kind, *details):
        if getattr(self, 'closed', False):
            return
        # Callback captures the association established by actual AV samples
        # once on entry. Overflow records THIS captured request/epoch for the
        # serial resident tick; a callback thread never retires a newer session.
        request = getattr(self, 'bound', '') or ''
        epoch = getattr(self, 'bound_epoch', 0)
        try:
            self.events.put_nowait((request, epoch, kind, *details))
        except Full:
            if request and not getattr(self, 'closed', False):
                lock = getattr(self, '_overflow_lock', None)
                if lock is None:
                    self._overflow_lock = lock = Lock()
                with lock:
                    overflowed = getattr(self, '_overflowed', None)
                    if overflowed is None:
                        self._overflowed = overflowed = []
                    entry = (request, epoch)
                    if entry not in overflowed:
                        overflowed.append(entry)
                        while len(overflowed) > 16:
                            overflowed.pop(0)
            host = getattr(self, 'host', None)
            if host is not None and hasattr(host, 'report'):
                try:
                    host.report('STANDARD_EVENT_OVERFLOW')
                except Exception:
                    pass

    def discard_episode(self, data):
        if data.get('_folder_series'):
            from bobbi_platform.directory_playback import release
            return release(self.host, data)
        streams = getattr(self.host, 'source_streams', None)
        if streams is not None and hasattr(streams, 'revoke') and data.get('request_id'):
            streams.revoke(data['request_id'])

    def open_next(self, data, *, direction=None, require_current=None, proof=None):
        """One submission path for EOF and the two transport buttons."""
        from bobbi_platform.kodi import apply_registration, resume_position, standard_handoff
        from bobbi_platform.playback import selected_identity
        session, parent = self.session, self.session.current
        request = data.get('request_id')
        handoff = child = None
        status = 'cancelled'

        def ready():
            if (session.current is not parent or not self.host.check_profile() or not _visible_next(data)
                    or self.closed or not session.accounts.is_current(child.account)):
                return False
            if require_current:
                try:
                    require_current()
                except (AttributeError, OSError, RuntimeError, ValueError):
                    return False  # Back during ListItem construction is a cancellation.
            elif self.player.isPlaying() or not direction and not session.next_policy(False):
                return False
            # Kodi can pump callbacks during ListItem construction. Reconcile
            # the batch on the owner, ignoring only duplicate end signals.
            if not self.events.empty() and self._terminal_events(self.player.isPlaying()):
                return False
            if parent and parent.state == 'continued' and not parent.clock.tail_current(self.revision()):
                return False
            pending = getattr(self.host, 'owner_work_pending', None)
            if (self.host.stopping.is_set() or pending and pending()
                    or parent and (parent.cancel.is_set() or session.current is not parent)):
                return False
            if data.get('resolved_backend') == 'cloud_magnet_115':
                if not self.host.preparation.claim_next_magnet(parent, data):
                    return False
                self._bind_prepared(child)
            self.clear_subtitle_state()
            if not session.select_successor(child):
                return False
            self.prepared_request = request  # The same account/Host binding follows the child.
            return self.host.check_profile() and session.current_request(request)

        try:
            if not _is_valid_standard_emby_url(data, proof) or not require_current and self.player.isPlaying():
                return status
            child = session.stage_episode(data, expected_av=self.av_generation + 1, direction=direction)
            if data.get('prepared_resource_id'):
                self._bind_prepared(child)
                if direction and child.preparation.binding and child.rolling_episode:
                    child.clock.resume_target = resume_position(child.data)[0]
                if parent and proof and proof.verified and not child.preparation.binding:
                    raise ValueError('MISSING_EPISODE_GRANT')
            if _verified_bt_next(data, proof):
                receipt = {}
                self._attach_seek_gate(child, receipt)
                child.source.verified_successor = True
                data = dict(data)
                apply_registration(data, receipt)
            playback = data
            if child.directory and data.get('_folder_series'):
                from bobbi_platform.directory_playback import playback_data
                playback = playback_data(self.host, data)
                if direction:
                    apply_registration(playback, dict(resume_seconds=self.history.directory_offset(child.directory)))
            identity = selected_identity(playback['url'])
            handoff = standard_handoff(identity, -1, ready=ready)
            status = handoff.submit(identity, playback)['status']
        except Exception:
            # A lost acknowledgement cannot authorize a second play. Keep
            # matching the submitted file until AV start or the start deadline.
            status = ('submission_unknown' if handoff and handoff.state == 'submission_unknown'
                      else 'before_submission_failed')
            self.host.report('STANDARD_NEXT_' + status.upper())
        finally:
            self.last_handoff = dict(request_id=request, status=status)
            if status not in ('submitted', 'submission_unknown'):
                if child:
                    child.cancel.set()
                    if session.current is child:
                        session.retire('CANCELLED')
                if (parent and session.current is parent and parent.request_id == request
                        and parent.state == 'selected'):
                    session.retire('CANCELLED')
                self.discard_episode(data)
        if status == 'submission_unknown' and not require_current and session.current is child:
            try:
                from lib.services.osd_playback import _notice
                _notice('pending')
            except (ImportError, AttributeError, RuntimeError):
                pass
        if status == 'submitted' and not data.get('subtitles_path') and session.current_request(request):
            self.dispatch(dict(operation='subtitle_start', request_id=request, data=data))
        return status

    def _consume_overflows(self):
        lock = getattr(self, '_overflow_lock', None)
        if lock is None:
            return
        with lock:
            overflowed = getattr(self, '_overflowed', None)
            if not overflowed:
                return
            pending = list(overflowed)
            overflowed.clear()
        for request, epoch in pending:
            if (request and self.session.current_request(request)
                    and (not epoch or self.session.current.generation == epoch)):
                self.session.retire('EVENT_OVERFLOW')

    def _playing_request(self, url):
        # Kodi allocates a SWIG ListItem for every read. Even an empty token
        # belongs to this observation until Kodi signals another AV change.
        from bobbi_platform.standard_subtitle_ui import request_id
        key = (url, self.av_generation)
        if key != self._item_key:
            self._item_request = request_id(self.player)
            self._item_key = key
            if self.on_video_read:
                self.on_video_read()
        return self._item_request

    def _terminal_events(self, playing):
        # Reconcile a batch before publishing completion. A later STOP/ERROR
        # or a dropped event cannot retract an already sent watched report.
        ended = None
        interrupted = False
        while True:
            try:
                queued = self.events.get_nowait()
            except Empty:
                break
            request, epoch, kind, *details = queued
            row = self.session.current
            if (kind == 'STOPPED' and row and row.replacing_video is not None
                    and row.replacing_video == (request, epoch, self.av_generation)):
                row.replacing_video = None
                row.switch_stopped = self.av_generation
            if kind == 'STOPPED' and row and (not request or row.state == 'submitted' and not playing):
                # Before the first matched sample there is no bound request.
                # A possible user stop can suppress a prompt, never start one.
                row.recovery.block()
            if (not request or not row or row.request_id != request
                    or (epoch and row.generation != epoch)):
                continue
            if kind != 'ENDED':
                interrupted = True
            if kind in ('SEEK', 'PAUSE') and row.state in ('ended', 'continued'):
                self.session.retire('CANCELLED')
                continue
            if kind == 'SEEK' and row.clock:
                # A new seek wins even if its end event closes the OSD before
                # it can revoke an older, still pending episode button.
                self.session.cancel_change()
                row.clock.seek(*details)
            elif kind == 'PAUSE' and row.clock:
                row.clock.pause()
            elif kind == 'ENDED':
                ended = (row, details[0] if details else None)
            else:
                self.session.terminal(request, kind, playing)
        self._consume_overflows()
        if ended and ended[0] is self.session.current and ended[0].state == 'playing':
            row, revision = ended
            if revision is None or revision == self.revision():
                self.session.terminal(row.request_id, 'ENDED', playing, revision=revision)
        return interrupted

    def tick(self):
        if self.closed:
            return
        self._subtitles()
        playing = self.player.isPlaying()
        row = self.session.current
        if playing and row and row.state == 'playing' and row.inactive:
            row.clock.gap()  # Resuming after an idle sample breaks a held seek.
        self._terminal_events(playing)
        if row and row.state == 'ended' and not row.clock.tail_current(self.revision()):
            self.session.retire('CANCELLED')
        for gate in tuple(getattr(self, 'seek_gates', ())):
            if not gate.current():
                gate.stop()
                if not gate.worker.is_alive():
                    self.seek_gates.remove(gate)
        if playing:
            row = self.session.current
            unmatched = row.clock if row and row.state == 'playing' else None
            try:
                revision = self.revision()
                url = self.player.getPlayingFile()
                # Music items need not expose a VideoInfoTag. Read their path
                # without asking a video-only API before checking takeover.
                video = self.player.isPlayingVideo()
                if not video:
                    self._item_key = None
                request = self._playing_request(url) if video else ''
                if self.session.observe_other(request, url):
                    self.bound = ''
                    self.bound_epoch = 0
                elif video:
                    position, duration = self.player.getTime(), self.player.getTotalTime()
                    row = self.session.current
                    if (row and row.facts_av is not None and self.av_generation >= row.facts_av
                            and request == row.request_id and url == row.data.get('url')
                            and row.clock.valid(position, duration)):
                        from lib.services.playback_history import capture_start
                        capture_start(self, row)
                    if self.session.observe(request, url, position, duration, revision=revision,
                                            av_started_at=self.av_started_at, av_generation=self.av_generation):
                        unmatched = None
                        self.bound = request
                        self.bound_epoch = self.session.current.generation
                        self._prepare_after_start(self.session.current)
                        self._trim_after_start(row)
                        from lib.services.startup_tracks import PlaybackSubtitleController
                        if row.tracks.controller is None:
                            row.tracks.controller = PlaybackSubtitleController(self.session.clock())
                        row.tracks.controller.observe(self, row)
            except RuntimeError:
                pass  # Opening/seeking is not evidence of end or error.
            finally:
                if unmatched:
                    unmatched.gap()
        playing = self.player.isPlaying()
        row = self.session.current
        if not playing:
            self._item_key = None
        if not playing and row and row.state == 'submitted' and row.recovery.picker:
            streams = getattr(self.host, 'streams', None)
            selection = row.data.get('_share_selection')
            if streams and selection:
                row.recovery.failure = streams.failed_start(row.account, selection, row.data['url'])
        self.session.tick(playing=playing, revision=self.revision() if row and row.pending_stop else None)
        row = self.session.current
        if not playing and row and row.switch_stopped is not None:
            self._switch_idle(row)
        if row and row.recovery.picker and row.state in ('ended', 'retired'):
            from lib.utils.player.next_source_picker import offer
            try:
                offer(self, row)
            except (AttributeError, OSError, ValueError, TypeError, RuntimeError):
                row.recovery.picker = None  # Optional UI cannot interrupt monitoring.
        self._publish_next_summary()
        if self.session.current and self.session.current.cancel.is_set():
            self.clear_subtitle_state()

    def close(self):
        self.closed = True
        self.next_display.clear()
        errors = []
        # Revoke all accepted jobs before any possibly slow drain. Cancellation
        # is not completion; their code must leave before the host releases its
        # replacement lease. Keep attempting cleanup after a component error.
        if self.subtitle_job:
            self.subtitle_job['cancel'].set()
        gates = getattr(self, 'seek_gates', ())
        for gate in gates:
            gate.stop()
        sync = getattr(self, 'watch_sync', None)
        for close in ((sync.close,) if sync else ()) + (self.clear_subtitle_state, self.session.close, self.history.close):
            try:
                close()
            except BaseException as error:
                errors.append(error)
        for worker in (self.subtitle_worker, self.prepare_worker, *(gate.worker for gate in gates)):
            if worker:
                try:
                    worker.join()
                except BaseException as error:
                    errors.append(error)
        # Break the native callback -> owner -> player cycle before Kodi
        # destroys this profile's Python interpreter.
        self.player = None
        if errors:
            raise errors[0]
