"""One shared, drainable dependency worker; the owner only publishes revisions."""
from hashlib import sha256
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic

import xbmc


def _on_home():
    try:
        import xbmcgui
        return xbmcgui.getCurrentWindowId() == 10000
    except (AttributeError, ImportError):
        return bool(getattr(xbmc, 'getCondVisibility', lambda _: False)('Window.IsActive(home)'))


class WidgetRefreshService:
    def __init__(self, monitor=None, host=None, window=None, interval=10, seed_initial=False, player=None):
        self.monitor, self.host, self.window = monitor, host, window
        self.interval, self.player = interval, player
        self.seed_initial = bool(seed_initial)
        self.public_interval = self.public_due = None
        self.stop = Event()
        self.history_changed = Event()
        self.worker = None
        self.mailbox = Queue(maxsize=1)
        self.revisions, self.observed = {}, {}
        self._seeded, self._changed = {}, {}
        self.pending = None
        self.history_stamp = self.history_database = None
        self._history_wait_until = None
        self.catalog_views_revision = ''
        self._emby_seen_revisions = {}
        self._emby_sources_cache = (0.0, ())
        self._active_emby_sources = None
        self._pending_container = None
        self._container_lock = Lock()
        self._last_refreshed_container = None

    @staticmethod
    def _parse_library_folder(folder):
        if not isinstance(folder, str) or 'plugin.video.bobbi.library' not in folder:
            return False, '', ''
        from urllib.parse import parse_qs, urlsplit
        parsed = urlsplit(folder)
        qs = parse_qs(parsed.query)
        return True, qs.get('source', [''])[0], qs.get('revision', [''])[0]

    def _profile_identity(self):
        return (getattr(self.host, 'root', None), getattr(self.host, 'plugin_root', None))

    @property
    def _pending_container_source(self):
        with self._container_lock:
            return None if self._pending_container is None else self._pending_container['source_id']

    @_pending_container_source.setter
    def _pending_container_source(self, value):
        if value is None:
            with self._container_lock:
                self._pending_container = None
            return
        folder = xbmc.getInfoLabel('Container.FolderPath') if hasattr(xbmc, 'getInfoLabel') else ''
        in_lib, sid, gen = self._parse_library_folder(folder)
        matched = folder if (in_lib and (sid == value or (not sid and value in folder))) else None
        record = {
            'profile': self._profile_identity(),
            'source_id': value,
            'generation': gen if matched is not None else '',
            'revision': None,
            'container': matched,
        }
        with self._container_lock:
            self._pending_container = record

    def _schedule_container_refresh(self, source_id, generation, revision, container):
        profile_id = self._profile_identity()
        dedup = (profile_id, source_id, generation, revision, container)
        if revision is not None and self._last_refreshed_container == dedup:
            return
        with self._container_lock:
            self._pending_container = {
                'profile': profile_id,
                'source_id': source_id,
                'generation': generation,
                'revision': revision,
                'container': container,
            }

    def _ack_container_refresh(self, record):
        # Kodi dispatch can release the interpreter while the dependency worker
        # publishes another revision. Acknowledge only our own snapshot.
        with self._container_lock:
            if self._pending_container is record:
                self._pending_container = None

    def start(self):
        if self.worker is None and not self.stop.is_set():
            from bobbi_platform.stop_monitor import StopMonitor
            self.monitor = StopMonitor(self.stop, self.monitor or xbmc.Monitor())
            self.player = self.player or xbmc.Player()
            worker = Thread(target=self.run, name='WidgetRefresh', daemon=True)
            worker.start()
            self.worker = worker

    def close(self):
        self.stop.set()
        self.history_changed.set()
        worker = self.worker
        if worker is not None and worker.is_alive():
            # The Host lease is released only after local IO actually returns.
            worker.join()

    def _offer(self, values):
        if self.stop.is_set() or not values or not self._profile_current():
            return
        dirty = False
        for key, value in values.items():
            if key in self.observed and self.observed[key] == value:
                continue
            self.observed[key] = value
            if self.seed_initial:
                if key not in self._seeded:
                    self._seeded[key] = value
                    continue
                if key not in self._changed and self._seeded[key] == value:
                    continue
            self._changed[key] = value
            dirty = True
        # Keep the cumulative payload for coalescing and failed owner writes,
        # but do not wake the owner to reapply an identical snapshot.
        if not dirty:
            return
        payload = dict(self._changed)
        try:
            self.mailbox.put_nowait(payload)
        except Full:
            try:
                self.mailbox.get_nowait()
            except Empty:
                pass
            self.mailbox.put_nowait(payload)

    def _flush_pending_container_refresh(self):
        with self._container_lock:
            rec = self._pending_container
        if rec is None or self.stop.is_set():
            return
        if rec['profile'] != self._profile_identity():
            self._ack_container_refresh(rec)
            return
        if rec['revision'] is None and 'emby_server' in self.revisions:
            rec['revision'] = self.revisions['emby_server']
        if (
            rec['generation']
            and self._active_emby_sources is not None
            and (rec['source_id'], rec['generation']) not in self._active_emby_sources
        ):
            self._ack_container_refresh(rec)
            return
        folder = xbmc.getInfoLabel('Container.FolderPath') if hasattr(xbmc, 'getInfoLabel') else ''
        in_lib, folder_sid, folder_gen = self._parse_library_folder(folder)
        source_matches = folder_sid == rec['source_id'] if folder_sid else rec['source_id'] in folder
        if not in_lib or not source_matches:
            self._ack_container_refresh(rec)
            return
        if rec['generation'] and folder_gen and folder_gen != rec['generation']:
            self._ack_container_refresh(rec)
            return
        if rec['container'] is not None and folder != rec['container']:
            self._ack_container_refresh(rec)
            return
        if rec['container'] is None:
            rec['container'] = folder
            if not rec['generation'] and folder_gen:
                rec['generation'] = folder_gen
        modal = bool(xbmc.getCondVisibility('System.HasVisibleModalDialog')) if hasattr(xbmc, 'getCondVisibility') else False
        if modal:
            return
        dedup = (rec['profile'], rec['source_id'], rec['generation'], rec['revision'], folder)
        if rec['revision'] is not None and self._last_refreshed_container == dedup:
            self._ack_container_refresh(rec)
            return
        try:
            xbmc.executebuiltin('Container.Refresh')
        except Exception:
            return  # Retain pending state for retry if builtin dispatch fails.
        if rec['revision'] is not None:
            self._last_refreshed_container = dedup
        self._ack_container_refresh(rec)

    def _defer_history_refresh(self):
        # Videos rebuilds the same folder on Stop. Its native list never
        # reports IsUpdating. Keep one coalesced Home update until we leave
        # that folder: changing the revision in GetDirectory ejects it to root.
        try:
            import xbmcgui
            if xbmcgui.getCurrentWindowId() == 10025:
                from lib.cinema.resume_timeline import history_folder
                if history_folder(xbmc.getInfoLabel('Container.FolderPath')):
                    return True
        except (AttributeError, ImportError, RuntimeError):
            pass
        # Kodi briefly shows an idle Home between Stop and the next Open.
        # Changing the provider URL then starts work the next video tears down.
        session = getattr(getattr(self.host, 'playback', None), 'session', None)
        if not getattr(session, 'handoff_pending', False) and not self._loading_history():
            return False
        # One deadline across selections, in-flight jobs and newer writes.
        now = monotonic()
        if self._history_wait_until is None:
            self._history_wait_until = now + self.interval
        return now < self._history_wait_until

    def _loading_history(self):
        from bobbi_platform.home_rails_meta import HOME_RAIL_CONTROL_IDS
        control = HOME_RAIL_CONTROL_IDS['continue_watching']
        condition = f'Window.IsActive(home) + Container({control}).IsUpdating'
        try:
            if xbmc.getCondVisibility(condition) is True:
                return True
            # The new video may already have a clock behind the busy dialog
            # while Home still owns its providers. Finish the same wait.
            return (self._history_wait_until is not None
                    and xbmc.getCondVisibility('Window.IsActive(home) + Player.HasVideo') is True)
        except (AttributeError, RuntimeError):
            return False

    def tick(self):
        """Owner thread: one bounded mailbox read and Window revision updates."""
        if self.pending is None and self.mailbox.empty() and self._pending_container is None:
            return
        if not self._profile_current():
            self.pending = None
            self._history_wait_until = None
            with self._container_lock:
                self._pending_container = None
            self._last_refreshed_container = None
            return
        try:
            self.pending = self.mailbox.get_nowait()
        except Empty:
            pass
        if self.stop.is_set():
            return
        if self.pending is not None:
            from lib.cinema.focus_anchor import bump
            affected = {key for key, value in self.pending.items() if self.revisions.get(key) != value}
            defer_history = False
            if 'emby_resume' in affected:
                affected.add('continue_watching')
                for slot in (1, 2):
                    if xbmc.getCondVisibility(f'Skin.HasSetting(BobbiPinned{slot})'):
                        affected.add(f'pinned_{slot}')
            elif 'continue_watching' in affected and self._defer_history_refresh():
                # On return from playback Kodi may already be loading the new
                # history. Let that handle finish before changing its URL.
                # Server and account revocations never wait behind this check.
                affected.remove('continue_watching')
                defer_history = True
            if 'personal_library' in affected:
                for slot in (1, 2):
                    pin = f'BobbiPinned{slot}'
                    if getattr(xbmc, 'getCondVisibility', lambda _: False)(
                            f'Skin.HasSetting({pin}) + String.IsEqual(Skin.String({pin}Kind),wall)'):
                        affected.add(f'pinned_{slot}')
            # Invalidate the underlying server page before the merged Home
            # row can request it. A local and remote change still cost one bump.
            for key in sorted(affected, key=lambda name: (name == 'continue_watching', name)):
                if not self._profile_current():
                    self.pending = None
                    return
                bump(self.window, key)
            held = {'continue_watching': self.pending.pop('continue_watching')} if defer_history else None
            if not held:
                self._history_wait_until = None
            self.revisions.update(self.pending)
            self.pending = held  # Failed writes stay pending for the next owner tick.
        self._flush_pending_container_refresh()

    def refresh_dependencies(self):
        """Worker only: local reads may be slow; never run on the playback owner."""
        if not self._profile_current():
            return
        from lib.db.pickle_db import PickleDatabase
        from lib.db.file_history import KEY
        from lib.db.catalog_views import KEY as VIEWS_KEY
        from lib.cinema.frontend_contract import history_digest
        from bobbi_platform.paths import file_stamp
        values = {}
        try:
            if self.history_database is None:
                root = getattr(self.host, 'plugin_root', None)
                self.history_database = PickleDatabase(profile_root=root) if root is not None else PickleDatabase()
            database = self.history_database
            stamp = file_stamp(database._database_path)
            if stamp != self.history_stamp:
                snapshot = database.get_keys_checked(('jt:lfh', KEY, VIEWS_KEY))
                values['continue_watching'] = history_digest({key: value for key, value in snapshot.items() if key != VIEWS_KEY})
                # File rows can display progress on a saved view or pinned wall.
                self.catalog_views_revision = history_digest([snapshot.get(VIEWS_KEY), snapshot.get(KEY) or {}])
                self.history_stamp = stamp
        except FileNotFoundError:
            if (self.seed_initial or self.history_stamp is not None) and self.history_stamp != 'ABSENT':
                values['continue_watching'] = history_digest({'jt:lfh': {}, KEY: {}})
                self.catalog_views_revision = history_digest([None, {}])
                self.history_stamp = 'ABSENT'
        except (OSError, ValueError):
            pass
        if self.stop.is_set():
            return
        catalog = getattr(self.host, 'catalog', None)
        # A scanner may own this lock for a long transaction. Skip this sample
        # instead of holding shutdown or the next dependency pass behind it.
        try:
            if catalog is not None and catalog.index.lock.acquire(blocking=False):
                try:
                    row = catalog.index.db.execute('SELECT generation,revision FROM catalog_meta WHERE singleton=1').fetchone()
                    if row is not None:
                        values['personal_library'] = (row['generation'], row['revision'], self.catalog_views_revision)
                    elif self.seed_initial and 'personal_library' not in self._seeded:
                        values['personal_library'] = None
                finally:
                    catalog.index.lock.release()
        finally:
            self._offer(values)

    def _profile_current(self):
        check = getattr(self.host, 'check_profile', None)
        try:
            return check() if check is not None else True
        except (OSError, ValueError, RuntimeError):
            return False

    def _defer_home_reconnect(self, revisions):
        # A single genuine change releases the whole batch, including the
        # catch-up for other servers. Never publish a mix of old and new.
        previous = self._emby_seen_revisions
        if previous == revisions or previous.keys() != revisions.keys():
            return False
        hub = getattr(self.host, 'emby_invalidation', None)
        if hub is None or not all(hub.only_reconnected(*key, previous[key], value)
                                  for key, value in revisions.items() if previous[key] != value):
            return False
        from bobbi_platform.home_rails_meta import HOME_RAIL_CONTROL_IDS as ids
        resume, recent = ids['continue_watching'], ids['emby_recent']
        try:
            return xbmc.getCondVisibility(
                f'Window.IsActive(home) + [Container({resume}).IsUpdating | Container({recent}).IsUpdating]') is True
        except (AttributeError, RuntimeError):
            return False

    def refresh_emby_realtime(self):
        """Sample cached server revisions only while Home or a directory is visible."""
        if not self._profile_current():
            return
        read_sources = getattr(self.host, 'emby_widget_sources', None)
        if not callable(read_sources):
            return
        now = monotonic()
        cached_at, emby_sources = self._emby_sources_cache
        if self._active_emby_sources is None or now - cached_at >= 5.0:
            try:
                emby_sources = read_sources()
                self._emby_sources_cache = (now, emby_sources)
            except Exception:
                return
            self._active_emby_sources = set(emby_sources)
        if not emby_sources:
            self._emby_seen_revisions.clear()
            # Seed the empty state too: the first add and last removal are
            # both visible changes even when no active browsing account exists.
            if self.seed_initial or 'emby_server' in self.observed:
                self._offer(dict.fromkeys(('emby_server', 'emby_resume', 'emby_recent'), 'ABSENT'))
            return
        on_home = _on_home()
        folder = xbmc.getInfoLabel('Container.FolderPath') if hasattr(xbmc, 'getInfoLabel') else ''
        in_lib, folder_sid, folder_gen = self._parse_library_folder(folder)
        if not on_home and not in_lib:
            return
        revisions = {}
        for sid, gen in emby_sources:
            if self.stop.is_set():
                return
            revision = self.host.emby_widget_revision(sid, gen)
            # A browse switch rotates the local generation even when the
            # new server's status snapshot has the same remote revision.
            revisions[sid, gen] = revision
            prev_rev = self._emby_seen_revisions.get((sid, gen))
            if prev_rev is not None and revision != prev_rev:
                source_matches = folder_sid == sid if folder_sid else sid in folder
                if in_lib and source_matches and (not folder_gen or folder_gen == gen):
                    # Synced confirmation happens in emby_dynamic only after directory readback succeeds.
                    self._schedule_container_refresh(sid, gen, revision, folder)
        if on_home and not in_lib and self._defer_home_reconnect(revisions):
            return  # Retain the previous sample. The hub remains dirty.
        self._emby_seen_revisions = revisions
        revs = ','.join(f'{sid}:{gen}:{rev}' for (sid, gen), rev in revisions.items())
        joined = sha256(revs.encode('ascii')).hexdigest()
        self._offer(dict.fromkeys(('emby_server', 'emby_resume', 'emby_recent'), joined))

    def _wait(self, monitor, seconds=None):
        deadline = monotonic() + (self.interval if seconds is None else seconds)
        while not self.stop.is_set() and not monitor.abortRequested():
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            if self.worker is not None:
                if self.history_changed.wait(min(1.0, remaining)):
                    return self.stop.is_set()
            elif monitor.waitForAbort(min(1.0, remaining)):
                return True
        return True

    def _schedule_public(self, now):
        # A clock is a request to refresh our own public rows, never Kodi's
        # library. No account-backed rows or network IO on the owner thread.
        from lib.utils.kodi.utils import get_setting
        minutes = int(get_setting('widget_refresh_timer', 60))
        if minutes != self.public_interval:
            self.public_interval, self.public_due = minutes, now + minutes * 60
            return
        if minutes <= 0 or now < self.public_due or xbmc.getGlobalIdleTime() < 30:
            return
        if not self._profile_current() or self.stop.is_set():
            return
        self.public_due = now + minutes * 60
        from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT
        keys = [key for key, url in HOME_RAIL_CONTENT.items() if
                'action=am6b_streaming_catalog' in url or 'action=search_item' in url]
        for key in keys:
            self._seeded.setdefault(key, 0)
        self._offer(dict.fromkeys(keys, self.public_due))
        if keys and get_setting('widget_refresh_notification', True) and not self.stop.is_set():
            from lib.utils.kodi.utils import notification
            from bobbi_platform.i18n import is_english
            notification('Refreshing Home' if is_english() else '正在刷新首页栏目', time=2500)

    def _prime_shelves(self):
        from bobbi_core.rail_properties import RailProperties as Keys
        if not self.seed_initial or not self.window or self.window.getProperty(Keys.READY):
            return
        visit = self.window.getProperty(Keys.PUBLIC_VISIT)
        root = getattr(self.host, 'plugin_root', None)
        prepared = False
        try:
            if (root and (root / 'plugin.video.bobbi.cached.sqlite').is_file()
                    and not self.player.isPlayingVideo() and self._profile_current()):
                from lib.clients.tmdb.anime_fast_catalog import prime_public_shelves
                prepared = prime_public_shelves(self.window, self.monitor)
        finally:
            # Only advance this visit. Kodi may have already released every
            # provider while a slow disk was serving the local read.
            if (not self.stop.is_set() and self._profile_current() and visit
                    and self.window.getProperty(Keys.PUBLIC_VISIT) == visit
                    and not self.window.getProperty(Keys.READY)):
                self.window.setProperty(Keys.READY, 'true' if prepared else 'local')

    def _home_idle(self):
        return (not self.stop.is_set() and not self.monitor.abortRequested()
                and xbmc.getGlobalIdleTime() >= 4 and not self.player.isPlaying()
                and not xbmc.getCondVisibility('System.HasVisibleModalDialog | Container.IsUpdating')
                and _on_home() and xbmc.getSkinDir() == 'skin.bobbi.cinema' and self._profile_current())

    def _picker_idle(self):
        # A finished picker can remain over Home or a directory for minutes.
        # Never use an arbitrary Python dialog ID as evidence of that window.
        try:
            import xbmcgui
            from bobbi_platform.glass_settings import is_source_selector
            dialog = xbmcgui.getCurrentWindowDialogId()
            return (is_source_selector(dialog) and xbmc.getGlobalIdleTime() >= 2
                    and xbmc.getInfoLabel(f'Window({dialog}).Property(source_loading)') == 'false'
                    and not self.stop.is_set() and not self.monitor.abortRequested()
                    and not self.player.isPlaying() and self._profile_current()
                    and xbmc.getSkinDir() == 'skin.bobbi.cinema' and xbmcgui.getCurrentWindowDialogId() == dialog)
        except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return False

    def run(self):
        from bobbi_core.ui_properties import ServiceProperties
        from bobbi_platform.ce_memory import IdleHeap
        from lib.utils.kodi.utils import get_property, kodilog
        monitor, player = self.monitor, self.player
        try:
            self._prime_shelves()
        except (AttributeError, ImportError, OSError, KeyError, TypeError, ValueError, RuntimeError):
            kodilog('Home will use ordinary directories', level=xbmc.LOGDEBUG)
        next_local_due = next_picker_due = 0.0
        heap = IdleHeap()
        while not self.stop.is_set() and not monitor.abortRequested():
            try:
                if self.history_changed.is_set():
                    self.history_changed.clear()
                    if xbmc.getSkinDir() == 'skin.bobbi.cinema' and self._profile_current():
                        # A first commit can race the initial background sample.
                        # Sample this visit's storage even while Home is opening.
                        self._seeded.setdefault('continue_watching', None)
                        self.refresh_dependencies()
                if (xbmc.getSkinDir() == 'skin.bobbi.cinema' and not player.isPlayingVideo()
                        and get_property(ServiceProperties.PAUSE_SERVICES) != 'true'):
                    now = monotonic()
                    if now >= next_local_due:
                        if _on_home():
                            self.refresh_dependencies()
                            next_local_due = now + self.interval
                            self._schedule_public(now)
                            heap.check(lambda: self._home_idle() or self._picker_idle())
                        elif heap.threshold is not None and now >= next_picker_due:
                            next_picker_due = now + self.interval
                            if self._picker_idle():
                                heap.check(self._picker_idle)
                    self.refresh_emby_realtime()
            except Exception as error:
                kodilog('WidgetRefresh error: ' + type(error).__name__, level=xbmc.LOGERROR)
            delay = min(1.0, self.interval) if self._active_emby_sources else self.interval
            if self._wait(monitor, seconds=delay):
                return
