"""Stock Kodi watch reports. One bounded outbox, no sign-in, refresh or replay."""
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from threading import Condition, Event, Thread
import time
from urllib.parse import urlencode


def tracking_target(data):
    """Allowlist only the public work identity. Never queue a title, path or locator."""
    if not isinstance(data, dict) or data.get('is_live_tv') or data.get('is_informational_placeholder'):
        return None
    ids, mode = data.get('ids'), data.get('mode')
    if not isinstance(ids, dict) or mode not in ('movies', 'tv'):
        return None

    def number(value):
        if type(value) is str and len(value) <= 10 and value.strip().isascii() and value.strip().isdigit():
            value = int(value)
        return value if type(value) is int and 0 <= value < 10**10 else None

    tmdb = number(ids.get('tmdb_id'))
    if not tmdb:
        return None
    result = dict(mode=mode, ids=dict(tmdb_id=tmdb))
    if mode == 'tv':
        tv = data.get('tv_data')
        if not isinstance(tv, dict):
            return None
        season, episode = number(tv.get('season')), number(tv.get('episode'))
        if season is None or not episode:
            return None
        result['tv_data'] = dict(season=season, episode=episode)
    return result


def _accounts():
    """Read current Kodi settings, never the invoking plugin's cached snapshot."""
    import xbmcaddon
    addon = xbmcaddon.Addon('plugin.video.bobbi')
    get = addon.getSetting

    def enabled(*keys):
        return all(str(get(key)).lower() == 'true' for key in keys)

    result = {}
    if enabled('trakt_enabled', 'is_trakt_auth', 'trakt_scrobbling_enabled'):
        import xbmcgui
        user, client = get('trakt_user'), get('trakt_client')
        if user and user != 'unknown_user' and client:
            # A global window cannot grant access on its own. The worker
            # must verify the token against this Kodi profile's cache.
            result['trakt'] = user, client, xbmcgui.Window(10000).getProperty('trakt_token')
    if enabled('simkl_enabled', 'simkl_authenticated', 'simkl_scrobbling_enabled'):
        token = get('simkl_access_token')
        if token:
            result['simkl'] = token, get('simkl_client_id')
    if enabled('nuvio_enabled', 'nuvio_authenticated'):
        token, profile = get('nuvio_access_token'), get('nuvio_profile_id')
        if token and profile in ('1', '2', '3', '4', '5', '6'):
            result['nuvio'] = token, int(profile)
    if enabled('yamtrack_enabled'):
        url, token = get('yamtrack_base_url'), get('yamtrack_token')
        if url and token:
            result['yamtrack'] = url, token
    return result


def _stamp(login):
    return sha256(repr(login).encode('utf-8')).digest()


class _Backoff(Exception):
    """Only the status and bounded delay leave the wire adapter."""


def _trakt_token(host, window_value):
    from bobbi_platform.paths import ProfileBinding
    from lib.db.cached import cache, cache_profile
    binding = ProfileBinding()
    if binding.root('plugin.video.bobbi') != host.plugin_root or not host.check_profile():
        return None
    with cache_profile(binding):
        token = cache.get('trakt_token')
    if binding.is_current() and isinstance(token, str) and (not window_value or window_value == token):
        return token


def _report(provider, login, action, data, observed_at):
    """Reuse provider payload formats without their interactive reauth or retries."""
    if provider == 'yamtrack':
        from lib.clients.yamtrack import watched_request
        return watched_request(*login, data, datetime.fromtimestamp(observed_at, timezone.utc).isoformat())
    if provider == 'nuvio':
        from lib.api.nuvio import NuvioClient
        entry = NuvioClient.progress_payload(data, now_ms=int(observed_at * 1000))
        if not entry:
            return None
        headers = {'Authorization': 'Bearer ' + login[0], 'apikey': NuvioClient.PUBLISHABLE_KEY}
        return (NuvioClient.BASE_URL + '/rest/v1/rpc/sync_push_watch_progress', headers,
                dict(p_profile_id=login[1], p_entries=[entry]))
    if provider == 'trakt':
        from lib.api.trakt.trakt import TraktScrobble
        if data.get('tv_data', {}).get('season') == 0 or action != 'start' and data['progress'] < 1:
            return None
        headers = {'trakt-api-key': login[1], 'trakt-api-version': '2', 'Authorization': 'Bearer ' + login[2]}
        return 'https://api.trakt.tv/scrobble/' + action, headers, TraktScrobble._scrobble_payload(data)
    from lib.api.simkl import SimklClient, SIMKL_CLIENT_ID, ADDON_VERSION
    key = login[1] or SIMKL_CLIENT_ID
    if not key:
        return None
    query = urlencode({'app-name': 'bobbi-tv', 'app-version': ADDON_VERSION or '1'})
    return (SimklClient.BASE_URL + '/scrobble/' + action + '?' + query,
            {'simkl-api-key': key, 'Authorization': 'Bearer ' + login[0]}, SimklClient.scrobble_payload(data))


def _post(request, current, cancelled, deadline):
    """A single direct POST. Never follow redirects or log an upstream response."""
    from bobbi_core.bounded_http import AttemptHandle, open_connection
    url, headers, payload = request
    if not payload:
        return False
    body = json.dumps(payload, allow_nan=False, separators=(',', ':')).encode('utf-8')
    headers = {'User-Agent': 'BobbiTV/1', 'Content-Type': 'application/json', 'Connection': 'close', **headers}
    if any(not isinstance(v, str) or not v.isascii() or not v.isprintable() for v in headers.values()):
        return False
    with AttemptHandle(deadline=deadline, cancelled=cancelled) as attempt:
        conn, path = open_connection(url, attempt, connect_cap=2)
        with closing(conn):
            conn.connect()
            if not current():
                return False
            attempt.check()
            conn.request('POST', path, body=body, headers=headers)
            with conn.getresponse() as reply:
                attempt.finish()
                if reply.status in (401, 403, 429) or reply.status == 400 and 'simkl-api-key' in headers:
                    delay = reply.getheader('Retry-After', '')
                    seconds = int(delay) if delay.isascii() and delay.isdigit() and len(delay) < 9 else 60
                    raise _Backoff(reply.status, min(3600, max(20, seconds)))
                return 200 <= reply.status < 300


class _Session:
    def __init__(self, event, target, settings):
        self.key = event['request_id'], event['generation']
        self.account, self.target = dict(event['account']), target
        self.grants = {key: _stamp(value) for key, value in settings.items()}
        self.diagnostics = set()
        self.revoked = Event()
        self.previous = self.trakt = None
        self.finished = False

    def permits(self, provider, login):
        if login and self.grants.get(provider) == _stamp(login):
            return True
        self.grants.pop(provider, None)  # A later switch back cannot restore permission.
        return False


class WatchSync:
    """Observe only confirmed public movie/episode playback on one captured host."""

    def __init__(self, host, *, read=_accounts, send=_post, build=_report):
        self.host, self.read, self.send, self.build = host, read, send, build
        self.closed, self.changed = Event(), Condition()
        self.current = self.worker = self.inflight = None
        self.cooldown = {}
        self.pending, self.generation = deque(maxlen=8), 0

    def observe(self, event):
        if self.closed.is_set():
            return
        data, kind = event.get('data'), event.get('event')
        if not isinstance(data, dict) or kind not in ('AV_START', 'PROGRESS', 'TERMINAL'):
            return
        key = event.get('request_id'), event.get('generation')
        if (not key[0] or type(key[1]) is not int or key[0] != data.get('request_id')
                or type(event.get('account')) is not dict or event['account'] != data.get('_account')):
            return
        if kind == 'AV_START':
            if key[1] <= self.generation:
                return
            self.generation = key[1]
            target = tracking_target(data)
            previous, self.current = self.current, None
            if previous and not previous.finished:
                previous.revoked.set()
            # An old terminal may still be queued after another title. Once
            # the same work starts again it owns every subsequent report.
            with self.changed:
                if self.inflight and self.inflight.target == target:
                    self.inflight.revoked.set()
                for pending, *_ in self.pending:
                    if pending.target == target:
                        pending.revoked.set()
            if (not target or data.get('selection_policy') != 'exact'
                    or any(flag in data for flag in ('_pan_file', '_owned_source', '_mounted_path'))
                    or not self.host.check_profile()):
                return
            settings = self.read()
            if not settings or not self.host.check_profile():
                return
            self.current = _Session(event, target, settings)
        session = self.current
        if not session or session.finished or session.key != key or session.revoked.is_set():
            return
        if (session.account != event['account'] or session.target != tracking_target(data)
                or not self.host.check_profile()):
            session.revoked.set()
            return
        if kind != 'AV_START':
            # Revoke individual logins even on a periodic clock sample that
            # does not require a network event. Never add a newly enabled one.
            live = self.read()
            for name in tuple(session.grants):
                session.permits(name, live.get(name))
        terminal = kind == 'TERMINAL'
        if terminal:
            session.finished = True
            if event.get('reason') not in ('NATURAL_EOF', 'STOP', 'ERROR'):
                session.revoked.set()
                return
        position, duration = event.get('position'), event.get('duration')
        if (event.get('observed_clock') is not True or type(position) not in (int, float)
                or type(duration) not in (int, float) or not 0 <= position <= duration < 864000 or duration <= 0):
            if terminal:
                session.revoked.set()
            return
        completed = terminal and event['reason'] == 'NATURAL_EOF'
        action = 'stop' if completed else 'pause' if terminal or event.get('paused') else 'start'
        prior = session.previous
        if prior and prior[0] == action and not terminal:
            return  # StandardSession also emits seek and periodic server progress.
        session.previous = (action, position)
        providers = [p for p in ('trakt', 'simkl') if p in session.grants and prior != session.previous]
        if terminal and event['reason'] != 'ERROR' and 'nuvio' in session.grants:
            providers.append('nuvio')
        if completed and position / duration >= .90 and 'yamtrack' in session.grants:
            providers.append('yamtrack')
        if not providers:
            return
        sample = dict(session.target, current_time=position, total_time=duration, progress=100 * position / duration)
        job = (session, providers, action, sample, time.time(), time.monotonic() + 15)
        with self.changed:
            if self.closed.is_set():
                return
            self.pending.append(job)
            if not self.worker:
                self.worker = Thread(target=self._run, name='bobbi-watch-sync', daemon=True)
                self.worker.start()
            self.changed.notify_all()

    def _deliver(self, session, provider, action, sample, observed, deadline):
        def cancelled():
            return self.closed.is_set() or session.revoked.is_set() or self.host.stopping.is_set()

        def login():
            if cancelled() or time.monotonic() >= deadline:
                return None
            accounts = getattr(self.host, 'playback_accounts', None) or self.host.accounts
            if not self.host.check_profile() or not accounts.is_current(session.account):
                session.revoked.set()
                return None
            value = self.read().get(provider)
            if not session.permits(provider, value):
                return None
            if provider == 'trakt':
                token = _trakt_token(self.host, value[2])
                if not token or session.trakt is not None and _stamp(token) != session.trakt:
                    session.grants.pop(provider, None)
                    return None
                session.trakt = _stamp(token)
                value = (*value[:2], token)
            if not self.host.check_profile():
                session.revoked.set()
            return value if not cancelled() else None

        blocked, until = self.cooldown.get(provider, (None, 0))
        if blocked == session.grants.get(provider) and time.monotonic() < until:
            return
        captured = login()
        if captured:
            request = self.build(provider, captured, action, sample, observed)
            if request and not cancelled():
                return self.send(request, lambda: login() == captured, cancelled, min(deadline, time.monotonic() + 3))

    def _run(self):
        while True:
            with self.changed:
                if not self.pending and not self.closed.is_set():
                    self.changed.wait(10)
                if self.closed.is_set() or not self.pending:
                    self.worker = None
                    return
                session, providers, action, sample, observed, deadline = self.pending.popleft()
                self.inflight = session
            for provider in providers:
                outcome = ''
                try:
                    if self._deliver(session, provider, action, sample, observed, deadline) is False:
                        outcome = 'REJECTED'
                except _Backoff as error:
                    status, delay = error.args
                    if status in (400, 429):
                        outcome = 'BACKOFF'
                        self.cooldown[provider] = session.grants.get(provider), time.monotonic() + delay
                    else:
                        outcome = 'AUTH_REQUIRED'
                        session.grants.pop(provider, None)
                except Exception:
                    # The remote outcome is unknown. Never retry an admitted
                    # write or take another provider's account down with it.
                    outcome = 'UNCONFIRMED'
                if outcome and not self.closed.is_set() and provider not in session.diagnostics:
                    session.diagnostics.add(provider)
                    try:
                        self.host.report('WATCH_SYNC_' + provider.upper() + '_' + outcome)
                    except Exception:
                        pass
            with self.changed:
                self.inflight = None

    def close(self):
        with self.changed:
            self.closed.set()
            self.pending.clear()
            self.changed.notify_all()
            worker = self.worker
        if worker:
            worker.join(4)
            if worker.is_alive():
                raise RuntimeError('WATCH_SYNC_SHUTDOWN_TIMEOUT')
