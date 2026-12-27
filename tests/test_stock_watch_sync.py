"""No live tracker calls. Exercise the stock lifecycle, privacy and wire contracts."""
from contextlib import nullcontext
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from bobbi_platform.kodi import make_item
from bobbi_platform.standard_session import StandardSession
from test_standard_product import product, selected, handoff

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = dict(account_id='', authenticated=False, epoch=0)
LOGIN = dict(trakt=('user', 'fixture-client', 'fixture-trakt'), simkl=('fixture-simkl', 'fixture-simkl-app'),
             nuvio=('fixture-nuvio', 2), yamtrack=('https://tracker.invalid', 'fixture-yamtrack'))


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    from lib.playback import watch_sync
    return watch_sync


@pytest.fixture
def sync(module, monkeypatch):
    monkeypatch.setattr(module, '_trakt_token', lambda host, window: window)
    return module


def data(request='a', **extra):
    return dict(dict(request_id=request * 32, _account=ACCOUNT, selection_policy='exact', mode='tv',
                     url='https://media.invalid/private.mkv', title='Private Title', ids=dict(tmdb_id='42', other='secret'),
                     tv_data=dict(season='1', episode=3, extra='private')), **extra)


def sample(kind, *, entry=None, generation=1, position=42., **extras):
    item = entry or data()
    return dict(dict(request_id=item['request_id'], generation=generation, data=item, account=ACCOUNT, event=kind,
                     observed_clock=True, paused=False, position=position, duration=100.), **extras)


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(.005)
    assert predicate()


@pytest.fixture
def run(sync):
    live = SimpleNamespace(login=deepcopy(LOGIN), profile=True, account=True, sent=[], block=None, reports=[])
    host = SimpleNamespace(stopping=Event(), check_profile=lambda: live.profile, report=live.reports.append,
                           playback_accounts=SimpleNamespace(is_current=lambda value: live.account and value == ACCOUNT))

    def send(request, current, cancelled, deadline):
        if live.block:
            live.block(request, cancelled)
        if current() and not cancelled():
            live.sent.append(request)
            return True
    live.observer = sync.WatchSync(host, read=lambda: dict(live.login), send=send,
                                   build=lambda name, login, action, media, at: (name, action, media))
    live.actions = lambda: [(name, action) for name, action, _ in live.sent]
    yield live
    live.observer.close()


def test_real_stock_clock_and_transitions_do_not_emit_periodic_duplicates(run):
    clock, paused = [10.], [False]
    accounts = SimpleNamespace(require_current=lambda *a, **kw: True, is_current=lambda _: True)
    session = StandardSession(accounts, clock=lambda: clock[0], observer=run.observer.observe, paused=lambda: paused[0])
    item = data()
    request = item['request_id']
    session.select(request, ACCOUNT)
    session.register(request, item)
    assert not run.sent and run.observer.worker is None
    assert not session.observe(request, 'https://other.invalid', 10, 100)
    assert session.observe(request, item['url'], 10, 100)
    wait_until(lambda: len(run.sent) == 2)
    for i in range(1, 5):
        clock[0] += 11
        session.observe(request, item['url'], 10 + i * 11, 100)
    paused[0] = True
    session.observe(request, item['url'], 54, 100)
    wait_until(lambda: len(run.sent) == 4)
    paused[0] = False
    session.observe(request, item['url'], 54, 100)
    wait_until(lambda: len(run.sent) == 6)
    session.observe(request, item['url'], 99.9, 100)
    assert session.terminal(request, 'ENDED')
    wait_until(lambda: len(run.sent) == 10)
    session.terminal(request, 'ENDED')
    run.observer.close()
    assert run.actions() == [(p, action) for action in ('start', 'pause', 'start', 'stop') for p in ('trakt', 'simkl')] + [
        ('nuvio', 'stop'), ('yamtrack', 'stop')]
    document = json.dumps(run.sent)
    assert all(token not in document for token in ('Private', 'private', 'secret', 'https://'))
    assert run.sent[-1][2]['tv_data'] == dict(season=1, episode=3)
    assert run.sent[-1][2]['ids'] == dict(tmdb_id=42)


def test_pause_then_stop_preserves_the_actual_position_and_sends_nuvio_once(run):
    observe = run.observer.observe
    observe(sample('AV_START'))
    observe(sample('PROGRESS', paused=True, position=67))
    observe(sample('TERMINAL', reason='STOP', position=67))
    observe(sample('TERMINAL', reason='NATURAL_EOF', position=99))
    wait_until(lambda: len(run.sent) == 5)
    assert run.actions() == [('trakt', 'start'), ('simkl', 'start'), ('trakt', 'pause'), ('simkl', 'pause'),
                             ('nuvio', 'pause')]
    assert run.sent[-1][2]['progress'] == 67


@pytest.mark.parametrize('change', ['profile', 'source', 'new-selection', 'signup', 'permission', 'shutdown'])
def test_revocation_during_resolution_and_a_b_a_never_publish_stale_events(run, change):
    opened, resume = Event(), Event()
    def barrier(request, cancelled):
        opened.set()
        while not cancelled() and not resume.wait(.01):
            pass
    run.block = barrier
    run.login = dict(simkl=LOGIN['simkl'])
    run.observer.observe(sample('AV_START'))
    assert opened.wait(2)
    if change == 'profile':
        run.profile = False
    elif change == 'source':
        run.account = False
    elif change == 'new-selection':
        run.observer.observe(sample('AV_START', generation=2, entry=data('b', _pan_file=True)))
    elif change == 'signup':
        run.login = dict(simkl=('new-token', 'new-client'))
    elif change == 'permission':
        run.login.clear()
    else:
        run.observer.close()
        assert not run.observer.worker
    resume.set()
    if change != 'shutdown':
        wait_until(lambda: run.observer.current is None or run.observer.current.revoked.is_set()
                   or not run.observer.current.grants)
    run.profile = run.account = True
    run.login = dict(simkl=LOGIN['simkl'])
    run.observer.observe(sample('TERMINAL', position=100, reason='NATURAL_EOF'))
    run.observer.close()
    assert not run.sent


@pytest.mark.parametrize('extra', [dict(is_live_tv=True), dict(is_informational_placeholder=True),
    dict(_owned_source=dict(provider='plex')), dict(_mounted_path=True), dict(_pan_file={'name':'private'}),
    dict(ids={}), dict(ids={'tmdb_id': True}), dict(mode='unknown'), dict(tv_data={}), dict(tv_data={'season':1,'episode':0})])
def test_no_file_or_unknown_title_is_automatically_reported(run, extra):
    entry = data(**extra)
    run.observer.observe(sample('AV_START', entry=entry))
    run.observer.observe(sample('TERMINAL', entry=entry, reason='NATURAL_EOF'))
    assert run.observer.worker is None and not run.sent


def test_disabling_one_account_never_enables_or_retargets_another_mid_playback(run):
    run.login.pop('yamtrack')
    run.observer.observe(sample('AV_START'))
    wait_until(lambda: len(run.sent) == 2)
    run.login.update(yamtrack=LOGIN['yamtrack'], nuvio=('different-profile', 4), trakt=('other', 'key', 'token'))
    run.observer.observe(sample('TERMINAL', position=100, reason='NATURAL_EOF'))
    wait_until(lambda: len(run.sent) == 3)
    run.observer.close()
    assert run.actions() == [('trakt', 'start'), ('simkl', 'start'), ('simkl', 'stop')]


def test_kodi_settings_require_explicit_grants_and_a_valid_nuvio_profile(module, monkeypatch):
    settings = dict(trakt_user='user', trakt_client='fixture-client', is_trakt_auth='true',
                    simkl_access_token='fixture-simkl', simkl_client_id='fixture-simkl-app',
                    simkl_authenticated='true', nuvio_access_token='fixture-nuvio', nuvio_profile_id='2',
                    nuvio_authenticated='true', yamtrack_base_url=LOGIN['yamtrack'][0], yamtrack_token='fixture-yamtrack')
    addon = SimpleNamespace(getSetting=lambda key: settings.get(key, ''))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda _: addon))
    window = SimpleNamespace(getProperty=lambda _: 'fixture-trakt')
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda _: window))
    assert module._accounts() == {}
    settings.update({p + '_enabled': 'true' for p in LOGIN})
    assert set(module._accounts()) == {'nuvio', 'yamtrack'}
    settings.update(trakt_scrobbling_enabled='true', simkl_scrobbling_enabled='true')
    assert module._accounts() == LOGIN
    settings.update(nuvio_profile_id='7', simkl_access_token='', is_trakt_auth='false', yamtrack_enabled='false')
    assert not module._accounts()


def test_a_global_trakt_window_never_authenticates_another_kodi_profile(module, tmp_path, monkeypatch):
    from bobbi_platform import paths
    host = SimpleNamespace(plugin_root=tmp_path, check_profile=lambda: True)
    bound = SimpleNamespace(root=lambda _: tmp_path, is_current=lambda: True)
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: bound)
    cache = SimpleNamespace(get=lambda k: 'local-token' if k == 'trakt_token' else None)
    monkeypatch.setitem(sys.modules, 'lib.db.cached', SimpleNamespace(cache=cache, cache_profile=lambda _: nullcontext()))
    assert module._trakt_token(host, 'different-token') is None
    assert module._trakt_token(host, 'local-token') == 'local-token'
    assert module._trakt_token(host, '') == 'local-token'
    bound.root = lambda _: tmp_path / 'other'
    assert module._trakt_token(host, 'local-token') is None


def test_even_a_quiet_clock_observation_revokes_a_switched_remote_profile(run):
    run.observer.observe(sample('AV_START'))
    wait_until(lambda: len(run.sent) == 2)
    run.login['nuvio'] = ('fixture-nuvio', 4)
    run.observer.observe(sample('PROGRESS', position=50))
    run.login['nuvio'] = LOGIN['nuvio']
    run.observer.observe(sample('TERMINAL', position=100, reason='NATURAL_EOF'))
    wait_until(lambda: run.sent[-1][0] == 'yamtrack')
    assert 'nuvio' not in [p for p, _ in run.actions()]


def test_replaying_a_after_b_revokes_unfinished_old_a_writes(run):
    blocked, release = Event(), Event()
    def hold(_, cancelled):
        blocked.set()
        assert release.wait(2)
    run.block = hold
    run.login = dict(simkl=LOGIN['simkl'])
    run.observer.observe(sample('AV_START'))
    assert blocked.wait(2)
    run.observer.observe(sample('TERMINAL', position=91, reason='STOP'))
    other = data('b', ids={'tmdb_id': 88})
    run.observer.observe(sample('AV_START', entry=other, generation=2))
    run.observer.observe(sample('TERMINAL', entry=other, generation=2, reason='STOP'))
    run.observer.observe(sample('AV_START', entry=data('c'), generation=3, position=4))
    release.set()
    wait_until(lambda: run.sent and run.sent[-1][2]['current_time'] == 4)
    assert [s['current_time'] for _, _, s in run.sent if s['ids']['tmdb_id'] == 42] == [4]


@pytest.mark.parametrize('status', [401, 403, 429])
def test_rejections_do_not_retry_or_interrupt_other_services(sync, run, status):
    attempts = []
    def reject(request, _):
        if request[0] == 'trakt':
            attempts.append(request[1])
            raise sync._Backoff(status, 60)
    run.block = reject
    run.observer.observe(sample('AV_START'))
    run.observer.observe(sample('PROGRESS', paused=True, position=55))
    run.observer.observe(sample('TERMINAL', position=100, reason='NATURAL_EOF'))
    wait_until(lambda: run.sent and run.sent[-1][0] == 'yamtrack')
    assert attempts == ['start']
    assert [action for name, action in run.actions() if name == 'simkl'] == ['start', 'pause', 'stop']


def test_disabled_settings_and_clock_unavailable_do_not_emit_fictional_zero(run):
    run.login.clear()
    run.observer.observe(sample('AV_START'))
    run.login.update(LOGIN)
    run.observer.observe(sample('PROGRESS', paused=True))
    run.observer.observe(sample('TERMINAL', reason='STOP'))
    assert run.observer.worker is None and not run.sent
    run.observer.observe(sample('AV_START', generation=2, observed_clock=False))
    assert not run.sent and run.observer.worker is None
    run.observer.observe(sample('PROGRESS', generation=2, position=8))
    wait_until(lambda: len(run.sent) == 2)
    assert run.sent[0][2]['current_time'] == 8


def test_outbox_pressure_is_bounded_and_close_cancels_the_single_worker(run):
    blocked = Event()
    def slow(_, cancelled):
        blocked.set()
        while not cancelled():
            time.sleep(.01)
    run.block = slow
    run.observer.observe(sample('AV_START'))
    assert blocked.wait(2)
    for i in range(80):
        run.observer.observe(sample('PROGRESS', paused=i % 2 == 0, position=i))
    assert len(run.observer.pending) <= 8
    run.observer.close()
    assert not run.observer.pending and not run.observer.worker and not run.sent


def test_host_subscription_and_provider_error_cannot_interrupt_local_history(product, sync, run, monkeypatch):
    from lib.services import startup_tracks
    monkeypatch.setattr(startup_tracks, '_audio', lambda: None)
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: None)
    host = product.actor.host
    listeners = []
    host.subscribe_playback = listeners.append
    host.notify_playback_event = lambda e: [fn(e) for fn in listeners]
    host.check_profile = lambda: True
    host.playback_accounts = host.accounts
    monkeypatch.setattr(sync, 'WatchSync', lambda h: run.observer)
    product.actor.close()
    product.actor = product.module.StandardPlayback(host)
    def fail_one(request, cancelled):
        if request[0] == 'trakt':
            raise OSError('private upstream body')
    run.block = fail_one
    entry = selected(product)
    entry['ids'] = dict(tmdb_id=11)
    handoff(product, entry)
    wait_until(lambda: len(run.sent) == 1)
    assert run.actions() == [('simkl', 'start')]
    assert product.state.saved[-1]['terminal_reason'] == 'STARTED'
    assert run.reports == ['WATCH_SYNC_TRAKT_UNCONFIRMED']
    assert not product.state.reports


def test_provider_payloads_use_original_clients_without_transmitting_tokens_in_urls(sync, monkeypatch):
    from test_trakt_decomposition import _install_trakt_stubs
    _install_trakt_stubs(monkeypatch)
    entry = dict(sync.tracking_target(data()), current_time=91, total_time=100, progress=91)
    for provider, account in LOGIN.items():
        url, headers, payload = sync._report(provider, account, 'stop', entry, 1700000000)
        assert 'fixture-' not in url and 'fixture-' not in str(payload)
        if provider == 'yamtrack':
            assert url == 'https://tracker.invalid/api/v1/media/episode/'
            assert headers['X-API-Key'] == 'fixture-yamtrack' and payload['episode_number'] == 3
        elif provider == 'nuvio':
            assert payload['p_profile_id'] == 2 and payload['p_entries'][0]['position'] == 91000
            assert payload['p_entries'][0]['last_watched'] == 1700000000000
        else:
            assert headers['Authorization'] == 'Bearer fixture-' + provider
            assert payload['show']['ids'] == {'tmdb': 42} and payload['episode'] == dict(season=1, number=3)
            assert urlsplit(url).path == '/scrobble/stop'
    assert not sync._report('trakt', LOGIN['trakt'], 'start', dict(entry, tv_data=dict(season=0, episode=1)), 0)
    movie = sync._report('yamtrack', LOGIN['yamtrack'], 'stop', dict(entry, mode='movies'), 1700000000)
    assert movie[0].endswith('/media/movie/') and movie[2]['status'] == 3 and movie[2]['media_id'] == '42'
    assert not sync._report('yamtrack', LOGIN['yamtrack'], 'stop', dict(entry, progress=0), 1700000000)
    with pytest.raises(ValueError):
        sync._report('yamtrack', ('http://public.invalid', 'secret'), 'stop', entry, 1700000000)


def test_real_loopback_post_checks_lease_after_connect_and_never_follows_redirects(sync):
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            received.append((self.path, self.headers.get('X-API-Key'), json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(302 if self.path == '/redirect' else 201)
            self.send_header('Location', '/untrusted')
            self.send_header('Content-Length', '0')
            self.end_headers()
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        worker.start()
        def post(path, allowed=True):
            url = 'http://127.0.0.1:%d' % server.server_port + path
            return sync._post((url, {'X-API-Key': 'fixture-only'}, dict(progress=89)), lambda: allowed,
                              lambda: False, time.monotonic() + 2)
        try:
            assert not post('/revoked', False)
            assert not post('/redirect')
            assert post('/accepted')
            assert received == [(p, 'fixture-only', dict(progress=89)) for p in ('/redirect', '/accepted')]
        finally:
            server.shutdown()
            worker.join(1)


def test_four_providers_use_only_anonymous_work_fields_and_header_auth_over_loopback(sync, monkeypatch):
    from test_trakt_decomposition import _install_trakt_stubs
    from bobbi_core import bounded_http
    _install_trakt_stubs(monkeypatch)
    sent, reports = [], []
    host = SimpleNamespace(check_profile=lambda: True, stopping=Event(), report=reports.append,
                           accounts=SimpleNamespace(is_current=lambda value: value == ACCOUNT))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            sent.append((self.path, self.headers, self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(201)
            self.send_header('Content-Length', '0')
            self.end_headers()

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        original = bounded_http.open_connection
        def isolated(url, handle, **kwargs):
            parts = urlsplit(url)
            assert parts.hostname in ('api.trakt.tv', 'api.simkl.com', 'api.nuvio.tv', 'tracker.invalid')
            path = parts.path + ('?' + parts.query if parts.query else '')
            return original('http://127.0.0.1:%d%s' % (server.server_port, path), handle, **kwargs)
        monkeypatch.setattr(bounded_http, 'open_connection', isolated)
        worker = Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        worker.start()
        try:
            actor = sync.WatchSync(host, read=lambda: LOGIN)
            actor.observe(sample('AV_START', position=10))
            actor.observe(sample('TERMINAL', position=100, reason='NATURAL_EOF'))
            wait_until(lambda: len(sent) == 6)
        finally:
            actor.close()
            server.shutdown()
            worker.join(1)
    assert not reports
    assert [urlsplit(path).path for path, _, _ in sent] == [
        '/scrobble/start', '/scrobble/start', '/scrobble/stop', '/scrobble/stop',
        '/rest/v1/rpc/sync_push_watch_progress', '/api/v1/media/episode/']
    assert sent[0][1]['trakt-api-key'] == 'fixture-client' and sent[0][1]['Authorization'] == 'Bearer fixture-trakt'
    assert sent[1][1]['simkl-api-key'] == 'fixture-simkl-app' and sent[1][1]['Authorization'] == 'Bearer fixture-simkl'
    assert sent[4][1]['Authorization'] == 'Bearer fixture-nuvio' and sent[5][1]['X-API-Key'] == 'fixture-yamtrack'
    for path, _, raw in sent:
        assert 'fixture-' not in path and not any(v in raw.lower() for v in (b'fixture-', b'private', b'http', b'secret'))


@pytest.mark.parametrize('values,expected', [
    (dict(_bobbi_resume_percent=40, trakt_resume_progress=12), '40.0'),
    (dict(trakt_resume_progress='32.5'), '32.5'), (dict(trakt_resume_progress=80), None),
    (dict(simkl_resume_progress=79), '79.0'), (dict(nuvio_resume_percent=45), '45.0'),
    (dict(nuvio_resume_percent=95), None), (dict(nuvio_resume_percent='nan'), None),
    (dict(nuvio_resume_percent=55, simkl_resume_progress=66), None),
    (dict(_bobbi_resume_percent=21, _bobbi_start_over=True), None),
    (dict(_bobbi_resume_percent=35, _pan_file=dict(file_id='act')), None),
    (dict(_bobbi_resume_percent=42, playnext_context=True), None),
    (dict(_bobbi_resume_percent=60, _resume_offset_seconds=300), None),
])
def test_explicit_resume_is_a_single_listitem_hint_never_a_late_seek(product, values, expected):
    row = make_item('https://media.invalid/42', data(**values))
    assert row.props.get('StartPercent') == expected
    assert not product.state.opened
