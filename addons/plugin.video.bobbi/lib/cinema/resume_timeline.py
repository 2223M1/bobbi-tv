"""One Continue Watching listing and an explicit, single-use server cache fill."""
from contextlib import closing, suppress
from hashlib import sha256
from heapq import merge
from itertools import islice
import json
import re
import time

from bobbi_core.resume_identity import Resume, personal_file, work
from bobbi_core.server_ref import PROVIDERS
from bobbi_core.ui_properties import RailProperties as Rail
from bobbi_platform.directory import DirectoryDelivery
from bobbi_platform.paths import ProfileBinding
from .frontend_contract import history_identity
from .history_visibility import visible_history

_REVISION = Rail.revision_key('continue_watching')


def notify_history_changed():
    """Wake the resident after a foreground edit. No history crosses interpreters."""
    try:
        import xbmc
        if xbmc.getSkinDir() == 'skin.bobbi.cinema':
            xbmc.executebuiltin('NotifyAll(bobbi.history,BobbiHistoryChanged)')
    except (ImportError, AttributeError, RuntimeError):
        pass  # The existing periodic dependency check is still available.


def _hidden(xbmc, key):
    return xbmc.getCondVisibility(_hidden_condition(key)) is True


def _hidden_condition(key):
    return 'Skin.HasSetting(BobbiHideRail_' + key + ')'


def _directory_tag(params):
    # Kodi assigns the new path only after GetDirectory returns. Compare
    # normalized paging and filters without persisting a user's folder path.
    values = dict(params, action='continue_watching_menu', page=str(params.get('page') or 1))
    return sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def history_folder(path):
    """Return the foreground Continue Watching query, including its page and filters."""
    if path.startswith('plugin://plugin.video.bobbi/?'):
        from urllib.parse import parse_qsl
        params = dict(parse_qsl(path.partition('?')[2]))
        if params.get('action') == 'continue_watching_menu':
            return params


def _surface(xbmc, xbmcgui):
    window = xbmcgui.getCurrentWindowId()
    path = xbmc.getInfoLabel('Container.FolderPath') if window == 10025 else ''
    params = history_folder(path)
    if params:
        return [window, _directory_tag(params)]
    return [window, sha256(path.encode('utf-8')).hexdigest()]


def _same_surface(owner, current):
    if len(owner) == 3 and current == [10025, owner[2]]:
        owner[:] = current  # One-way handoff. Back cannot reactivate the old page.
    return owner == current or (len(owner) == 3 and owner[:2] == current)


def _pending(window):
    try:
        data = json.loads(window.getProperty(Rail.RESUME_WARM))
        if (isinstance(data, list) and len(data) == 6 and type(data[1]) in (int, float)
                and 0 < data[1] - time.monotonic() <= 15):
            return data
    except (TypeError, ValueError, RecursionError):
        pass
    return None


def _reserve(binding, window, change):
    # Skin properties are shared by invokers. Serialize only the short claim,
    # never hold a lock during HTTP, artwork processing or RunPlugin.
    from bobbi_platform.instance_lock import InstanceLock
    with closing(InstanceLock(binding.root() / 'emby_resume_warm.lock')) as lock:
        lock.acquire()
        value = change(_pending(window))
        if value is not None and binding.is_current():
            raw = json.dumps(value, separators=(',', ':')) if value else ''
            window.setProperty(Rail.RESUME_WARM, raw)
            return raw
    return ''


def warm(params):
    """A stale URL, another profile or a duplicate invocation has no fetch authority."""
    import xbmc
    import xbmcgui
    from .focus_anchor import bump
    from bobbi_platform.emby_dynamic import ResumePage
    ticket = params.get('ticket')
    if not isinstance(ticket, str) or not re.fullmatch('[0-9a-f]{32}', ticket):
        return
    window, monitor = xbmcgui.Window(10000), xbmc.Monitor()
    running = ''
    replacement = []
    try:
        binding = ProfileBinding()
        request = _pending(window)
        if not request or request[0] != ticket or request[2] != 'queued':
            return
        _, deadline, _, scope, original, revision = request
        if not isinstance(original, list) or len(original) not in (2, 3):
            return
        owner = original.copy()
        revoked = False

        def stopped():
            nonlocal revoked
            if not revoked:
                revoked = bool(monitor.abortRequested() or time.monotonic() >= deadline
                               or not binding.is_current() or _hidden(xbmc, 'emby_resume')
                               or not _same_surface(owner, _surface(xbmc, xbmcgui)) or window.getProperty(_REVISION) != revision
                               or (running and window.getProperty(Rail.RESUME_WARM) != running))
            return revoked

        if stopped() or not isinstance(scope, str) or not re.fullmatch('[0-9a-f]{64}', scope):
            _reserve(binding, window, lambda prior: [] if prior == request else None)
            return
        running = _reserve(binding, window, lambda prior:
                           [ticket, deadline, 'running', scope, owner, revision] if prior == request else None)
        if not running:
            return
        with closing(ResumePage(binding, window, stopped, expected=scope)) as page:
            page.read()
            if (page.rows and page.current() and page.cache is not None
                    and (page.cache.written or page.cache.expires is not None) and not stopped()):
                # Only Home and the personal preview subscribe to this revision.
                # An open directory keeps its current rows and selection.
                bump(window, 'continue_watching')
            elif page.outcome == 'unavailable' and not stopped():
                # A failing server must not be hammered by repeated Home
                # opens. A manual retry changes the revision immediately.
                from bobbi_platform.emby_home_cache import PARTIAL_TTL
                replacement = [ticket, time.monotonic() + PARTIAL_TTL, 'failed', scope, owner, revision]
    except (OSError, RuntimeError, ValueError, TypeError):
        return  # Optional background I/O cannot invalidate an already delivered local page.
    finally:
        if running:
            try:
                _reserve(binding, window, lambda prior: replacement if prior and prior[0] == ticket else None)
            except (OSError, RuntimeError, ValueError):
                pass  # A replacement lease belongs to the newer request.


def _not_server(row):
    data = row[1]
    record = data.get('_file_record')
    owner = record['file_ref'] if record else data.get('_account')
    return not isinstance(owner, dict) or owner.get('provider') not in PROVIDERS


def has_destination(read_history):
    """An enabled server makes the menu useful even before the first cache fill."""
    import xbmc
    servers = not _hidden(xbmc, 'emby_resume')
    if not _hidden(xbmc, 'continue_watching'):
        rows = read_history()
        if next(visible_history(rows if servers else filter(_not_server, rows)), None) is not None:
            return True
    if not servers:
        return False
    binding = ProfileBinding()
    path = binding.root() / 'libraries.sqlite3'
    if not path.is_file():
        return False
    from bobbi_platform.libraries import ProfileRegistryGate
    with closing(ProfileRegistryGate(path.parent, binding.is_current).open(read_only=True, timeout=0)) as store:
        return bool(any(source.password and revision for source, revision, _ in store.directory_rows(servers_only=True))
                    and binding.is_current())


def _local(rows, parse_time):
    for row, gate in rows:
        key, data, _ = row
        record = data.get('_file_record')
        file_key = public = None
        if record:
            file_key = personal_file(record['file_ref'])
            when = record['updated_at']
        else:
            stamp = parse_time((key, data))
            try:
                when = stamp if type(stamp) in (int, float) else stamp.timestamp()
            except (OSError, OverflowError, ValueError):
                when = 0
            identity = history_identity(data)
            if identity[0] in ('movie', 'tv'):
                public = work(*identity)
            if not public and (data.get('file_identity') or data.get('prepared_resource_id') or data.get('video_context')):
                from .focus_anchor import resume_key
                ref = resume_key(data)
                if ref:
                    file_key = 'local', ref
        yield Resume(when, public, file_key, (row, gate))


def _file_work(link):
    if not link or link.get('review_state') not in ('confirmed', 'auto_matched'):
        return None
    match = re.fullmatch(r'tmdb:(movie|tv):([1-9][0-9]{0,8})', str(link.get('metadata_key') or ''))
    if match and link.get('media_kind') == match[1] and not link.get('supplement'):
        return work(match[1], match[2], link.get('season'), link.get('episode'))
    return None


def merged_page(local, remote, start, count, cancelled, describe):
    """Select whole records before pagination. Never copy timing or actions between editions."""
    by_time = lambda r: r.when
    ordered = merge(local, sorted(remote, key=by_time, reverse=True), key=by_time, reverse=True)
    works, files, result, selected = set(), {}, [], 0
    while len(result) < count:
        if cancelled():
            return []
        batch = list(islice(ordered, min(20, start + count - selected)))
        if not batch:
            break
        ids = [entry.payload[0][1]['_file_record']['id'] for entry in batch
               if not entry.remote and '_file_record' in entry.payload[0][1]]
        links = describe(ids) if ids else {}
        for entry in batch:
            public, link = entry.work, None
            if not entry.remote:
                record = entry.payload[0][1].get('_file_record')
                if record:
                    item = links.get(record['id'])
                    expected = item.get('expected') if isinstance(item, dict) else None
                    if isinstance(expected, dict) and all(expected.get(k) == record['file_ref'][k]
                                                          for k in ('provider', 'account_id')):
                        link = item
                        public = _file_work(link)
            if public and public in works:
                if entry.file:
                    files.setdefault(entry.file, public)
                continue
            if entry.file in files and (not public or not files[entry.file]):
                if public:
                    works.add(public)
                    files[entry.file] = public
                continue
            if public:
                works.add(public)
            if entry.file:
                files[entry.file] = public
            if selected >= start:
                result.append((entry, link))
            selected += 1
    return result


class ResumeListing:
    """One Kodi handle. The cache collector never submits or ends this directory."""

    def __init__(self, params, handle, submit, complete):
        import xbmc
        import xbmcgui
        import xbmcplugin
        self.xbmc, self.gui = xbmc, xbmcgui
        self.window = xbmcgui.Window(10000)
        self.binding = ProfileBinding()
        self.monitor = xbmc.Monitor()
        self.revision = params.get('revision', self.window.getProperty(_REVISION))
        self.local = params.get('local_resume') != '0' and not _hidden(xbmc, 'continue_watching')
        self.servers = params.get('server_resume') != '0' and not _hidden(xbmc, 'emby_resume')
        self.revocation = ' | '.join(_hidden_condition(key) for key, active in (
            ('continue_watching', self.local), ('emby_resume', self.servers)) if active)
        self.destination = (None if params.get('rail') or params.get('resume_preview') == 'true'
                            else _directory_tag(params))
        self.owner = None
        # A replacement may arrive while local history is being read, even on
        # profiles without a server registry. Keep Kodi's one-way parent handoff.
        if self.destination and hasattr(xbmcgui, 'getCurrentWindowId'):
            origin = _surface(xbmc, xbmcgui)
            if origin[0] == 10025:
                self.owner = origin + [self.destination]
        self.invalid = ''
        self.server = None
        self.scopes = {}
        self.link_budget = .15
        self.history_rpc = None
        self.empty_state = ''

        def finish(ok):
            if not ok:
                return xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
            if self.destination is not None:
                from lib.utils.kodi.directory_focus import mark_results
                mark_results(handle, empty_state=self.empty_state)
            return complete(cache=False)

        self.delivery = DirectoryDelivery(submit, finish,
            self.stopped, self.current, probe=lambda: xbmcplugin.addDirectoryItems(handle, [], 0))

    def stopped(self):
        if self.invalid:
            return True
        if self.monitor.abortRequested() is True:
            self.invalid = 'ABORT'
        elif self.window.getProperty(_REVISION) != self.revision:
            self.invalid = 'REVISION'
        elif self.server is not None and not self._on_surface():
            self.invalid = 'NAVIGATION'
        return bool(self.invalid)

    def _on_surface(self):
        return self.owner is None or _same_surface(self.owner, _surface(self.xbmc, self.gui))

    def current(self):
        # A skin condition can wait a full display frame. Read it at admission,
        # on the directory probe, on both sides of delivery and before scheduling.
        # The network worker has its own stricter, per-request visibility guard.
        if self.invalid:
            return False
        if not self.binding.is_current():
            self.invalid = 'PROFILE'
        elif self.revocation and self.xbmc.getCondVisibility(self.revocation) is True:
            self.invalid = 'HIDDEN'
        elif any(self.window.getProperty(k) != value for k, value in self.scopes.items()):
            self.invalid = 'ACCOUNT'
        elif self.server is not None:
            if not self.server.current():
                self.invalid = self.invalid or 'SERVER'
        elif not self._on_surface():
            self.invalid = 'NAVIGATION'
        return not self.invalid

    def close(self):
        try:
            self.delivery.finish()
            if not self.delivery.accepted:
                with suppress(RuntimeError, AttributeError):
                    self.xbmc.log('[bobbi] RESUME_DIRECTORY_' + (self.invalid or 'REJECTED'), self.xbmc.LOGDEBUG)
        finally:
            if self.server is not None:
                self.server.close()
                self.server = None
            self.history_rpc = None
            self.delivery = None  # Drop bound callbacks before the invoker can be reused.

    def page(self, history, parse_time, start, count):
        remote = ()
        if self.servers and (self.binding.root() / 'libraries.sqlite3').is_file():
            from bobbi_platform.emby_dynamic import ResumePage
            if self.owner is None:
                self.owner = _surface(self.xbmc, self.gui)
                if self.destination:
                    self.owner.append(self.destination)
            self.server = ResumePage(self.binding, self.window, self.stopped)
            self.server.read()
            if self.server.succeeded:
                remote = self.server.rows
        visible = history if self.servers else filter(_not_server, history)
        local = _local(visible_history(visible, scopes=self.scopes), parse_time)
        return merged_page(local, remote, start, count, self.delivery.cancelled, self.describe)

    def describe(self, ids):
        """One shared deadline across deep pages. Never resolve a new profile's runtime."""
        if self.link_budget <= 0 or self.delivery.cancelled():
            return {}
        started = time.monotonic()
        try:
            from bobbi_platform.runtime import bind_call
            self.binding.require_current()
            if self.history_rpc is None:
                self.history_rpc = bind_call(self.binding.root() / 'runtime.json')
            rows = self.history_rpc('catalog_history_links', dict(history_ids=ids), timeout=self.link_budget)['items']
            self.binding.require_current()
            return {row['entity_id']: row for row in rows if row['entity_id'] in ids}
        except (ImportError, OSError, ValueError, RuntimeError, TypeError, KeyError):
            self.link_budget = 0
            return {}  # The original file remains usable when the index is offline.
        finally:
            self.link_budget -= time.monotonic() - started

    def _server_entry(self):
        """The existing server view uses the warmed result or fetches on selection."""
        from lib.utils.kodi.utils import build_url, translation
        target = build_url('emby_rail', section='resume', rail='emby_resume',
                           revision=self.server.cache.revision)
        label = (translation(91932) or '媒体服务器') + ' · ' + (translation(90200) or '继续观看')
        item = self.gui.ListItem(label=label, offscreen=True)
        item.setProperty('IsPlayable', 'false')
        return target, item, True

    def publish(self, rows):
        outcome = self.server.outcome if self.server else None
        if self.destination is not None and not rows and not self.empty_state:
            if outcome == 'cold':
                rows = [self._server_entry()]
            else:
                self.empty_state = 'history_error' if outcome == 'unavailable' else 'history'
        if not self.delivery.publish(rows):
            return False
        if outcome == 'cold' and self.delivery.active():
            self._schedule()
        return True

    def _schedule(self):
        from secrets import token_hex
        from bobbi_platform.emby_directory_fence import profile_tag
        try:
            if self.server.cache.key is None:
                tag = profile_tag(self.binding.root())
                self.window.setProperty(Rail.RESUME_BOOT, tag)
                if not self.server.cache.can_warm() or not self.delivery.active():
                    return
                if self.window.getProperty(Rail.RESUME_BOOT) == tag:
                    self.window.setProperty(Rail.RESUME_BOOT, '')
            scope, ticket = self.server.scope(), token_hex(16)
            target = [scope, self.owner, self.revision]
            def reserve(prior):
                if prior and prior[3:] == target:
                    return None
                return [ticket, time.monotonic() + 12, 'queued', *target]
            if _reserve(self.binding, self.window, reserve):
                if self.delivery.active():
                    self.xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_refresh_resume&ticket='
                                             + ticket + ')')
                else:
                    _reserve(self.binding, self.window, lambda prior: [] if prior and prior[0] == ticket else None)
        except (OSError, RuntimeError, ValueError):
            pass
