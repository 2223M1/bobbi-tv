"""Kodi directory cancellation with a temporary registry and synthetic transport."""
import sys
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from bobbi_platform import emby_dynamic, runtime, server_http
from bobbi_platform.libraries import Registry, Source
from bobbi_platform.pan_accounts import PanError
from test_library_plugin import plugin


@pytest.fixture
def directory(plugin, monkeypatch):
    source = Source('b' * 32, 'Fixture', 'media_server', 'https://emby.example.test',
                    password='fixture-token', metadata=dict(schema=1, provider='emby', server_id='s', user_id='u'))
    store = Registry(plugin.path)
    try:
        store.save(source)
        revision = store.source_snapshot(source.id)[1]
    finally:
        store.close()
    state = SimpleNamespace(status=[], requests=[], on_identity=lambda: None)

    def status(action, body, timeout):
        assert action == 'emby_invalidation_status'
        state.status.append(body)
        return {'revision': 7}

    def request(session, path, **kwargs):
        state.requests.append(path)
        assert session.cancelled() is False
        if path == '/System/Info/Public':
            return {'Id': 's'}
        if path == '/Users/u':
            state.on_identity()
            return {'Id': 'u'}
        assert path in ('/Users/u/Items', '/Users/u/Items/Resume')
        rows = [dict(Id=str(i), Type='Movie', Name='Movie %s' % i) for i in range(3)]
        return dict(Items=rows, TotalRecordCount=len(rows))

    def visit(home=False):
        if home:
            emby_dynamic.execute_home_rail(17, {'section': 'recent'})
        else:
            plugin.module.execute(17, dict(action='emby_page', source=source.id, revision=revision, parent='recent'))

    monkeypatch.setattr(runtime, 'bind_call', lambda _: status)
    monkeypatch.setattr(server_http.Session, 'request', request)
    state.visit = visit
    state.search = dict(action='emby_search', source=source.id, revision=revision)
    return state


def assert_cancelled(plugin, directory):
    assert plugin.ended == [((17,), dict(succeeded=False, cacheToDisc=False))]
    assert not plugin.calls and not plugin.rows and not plugin.resolved
    assert not any(record.get('confirm') for record in directory.status)


@pytest.mark.parametrize('home', [False, True])
def test_aborted_entry_skips_all_requests(plugin, directory, home):
    plugin.aborted = True
    directory.visit(home)
    assert_cancelled(plugin, directory)
    assert not directory.status and not directory.requests


def test_cancelled_search_skips_even_the_revision_lookup(plugin, directory, monkeypatch):
    monkeypatch.setattr(plugin.module.xbmcgui, 'Dialog', lambda: SimpleNamespace(input=lambda _: ''))
    plugin.module.execute(17, directory.search)
    assert_cancelled(plugin, directory)
    assert not directory.status and not directory.requests


@pytest.mark.parametrize('home', [False, True])
@pytest.mark.parametrize('failed', [False, True])
def test_abort_during_identity_skips_page_and_error_dialog(plugin, directory, home, failed):
    def stop():
        plugin.aborted = True
        if failed:
            raise PanError('PAN_NETWORK_ERROR')

    directory.on_identity = stop
    directory.visit(home)
    assert_cancelled(plugin, directory)
    assert directory.requests == ['/System/Info/Public', '/Users/u']


@pytest.mark.parametrize('home', [False, True])
def test_abort_during_projection_stops_remaining_cards(plugin, directory, monkeypatch, home):
    projected = []
    original = emby_dynamic.projection

    def project(record):
        projected.append(record['Id'])
        plugin.aborted = True
        return original(record)

    monkeypatch.setattr(emby_dynamic, 'projection', project)
    directory.visit(home)
    assert_cancelled(plugin, directory)
    assert projected == ['0']


@pytest.mark.parametrize('home', [False, True])
@pytest.mark.parametrize('result', ['reject', 'abort', 'lost_handle'])
def test_kodi_rejection_or_abort_at_publication_never_confirms(plugin, directory, monkeypatch, home, result):
    counts = []

    def publish(handle, rows, count):
        if not rows:
            return True
        counts.append(count)
        plugin.aborted = result != 'reject'
        if result == 'lost_handle':
            raise RuntimeError('directory no longer active')
        return result != 'reject'

    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', publish)
    directory.visit(home)
    assert_cancelled(plugin, directory)
    assert counts == [3]


def test_cancelled_directory_without_monitor_notification_skips_network(plugin, directory, monkeypatch):
    calls = []
    def rejected(handle, rows, count):
        calls.append((handle, rows, count))
        return False
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', rejected)
    directory.visit()
    assert_cancelled(plugin, directory)
    assert not plugin.aborted and not directory.status and not directory.requests
    assert calls == [(17, [], 0)]


def test_directory_checks_are_bounded_and_stop_at_first_rejection():
    now, attempts = [0.0], []
    def post(handle, rows, count):
        assert not rows and count == 0
        attempts.append(now[0])
        return len(attempts) < 2
    cancelled = emby_dynamic._directory_cancelled(
        SimpleNamespace(addDirectoryItems=post), 17, lambda: False, lambda: now[0])
    for i in range(200):
        now[0] = i / 1000
        assert cancelled() == (i >= 50)
    assert attempts == [0.0, 0.05]


def test_busy_back_before_network_never_acknowledges_or_opens_an_error(plugin, directory):
    plugin.props['Bobbi.CancelRead'] = 'true'
    directory.visit()
    assert_cancelled(plugin, directory)
    assert not plugin.aborted and not directory.status and not directory.requests


def test_cancel_then_reopen_directory_skips_cloud_provider_ui(plugin, directory, monkeypatch):
    monkeypatch.setitem(sys.modules, 'bobbi_platform.pan_ui', None)
    plugin.props['Bobbi.CancelRead'] = 'true'
    directory.visit()
    assert_cancelled(plugin, directory)
    plugin.props.clear()
    directory.visit()
    assert len(plugin.rows) == 3
    assert plugin.ended[1:] == [((17,), dict(succeeded=True, cacheToDisc=False))]
    assert len(directory.status) == 2 and directory.status[1]['confirm'] is True
    assert directory.status[1]['expected_revision'] == 7


def test_busy_back_during_socket_read_is_sticky_and_does_not_touch_the_completed_handle():
    now = [0.0]
    pending = {'Bobbi.CancelRead': ''}
    checks = []
    def post(handle, rows, count):
        assert handle == 17 and not rows and count == 0
        checks.append(now[0])
        return True
    cancelled = emby_dynamic._directory_cancelled(
        SimpleNamespace(addDirectoryItems=post), 17, lambda: False, lambda: now[0],
        window=SimpleNamespace(getProperty=pending.get))
    assert not cancelled()
    pending['Bobbi.CancelRead'] = 'true'
    now[0] += .06
    assert cancelled()
    pending.clear()
    now[0] += 1
    assert cancelled() and checks == [0.0]


def test_stop_after_directory_completion_suppresses_late_ack(plugin, directory, monkeypatch):
    end = plugin.module.xbmcplugin.endOfDirectory

    def stop(*args, **kwargs):
        end(*args, **kwargs)
        plugin.aborted = True

    monkeypatch.setattr(plugin.module.xbmcplugin, 'endOfDirectory', stop)
    directory.visit()
    assert plugin.ended == [((17,), dict(succeeded=True, cacheToDisc=False))]
    assert len(plugin.rows) == 3 and len(directory.status) == 1
    assert not directory.status[0].get('confirm')


def test_real_auth_error_remains_visible(plugin, directory):
    def unauthorized():
        raise PanError('PAN_SERVER_UNAUTHORIZED')

    directory.on_identity = unauthorized
    directory.visit()
    assert [kind for kind, _ in plugin.calls] == ['dialog']
    assert plugin.ended == [((17,), dict(succeeded=False, cacheToDisc=False))]
    assert len(directory.status) == 1 and not directory.status[0].get('confirm')


@pytest.mark.parametrize('kind', ['auth', 'generic'])
@pytest.mark.parametrize('cancel', ['handle', 'back', 'shutdown'])
def test_cancel_during_error_message_skips_dialog_and_observation(
        plugin, directory, monkeypatch, kind, cancel):
    from bobbi_platform import optimization, pan_ui

    observed = []
    check = emby_dynamic._directory_cancelled
    monkeypatch.setattr(emby_dynamic, '_directory_cancelled',
                        lambda *a, **kw: check(*a, clock=lambda: 0, **kw))
    monkeypatch.setattr(optimization, 'observe', lambda *args: observed.append(args))

    def fail():
        if kind == 'auth':
            raise PanError('PAN_SERVER_UNAUTHORIZED')
        raise ValueError('malformed reply')

    def prepare_message(*args):
        if cancel == 'handle':
            monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', lambda *a: False)
        elif cancel == 'back':
            plugin.props['Bobbi.CancelRead'] = 'true'
        else:
            plugin.aborted = True
        return 'Error'

    directory.on_identity = fail
    if kind == 'auth':
        monkeypatch.setattr(pan_ui, '_failure', prepare_message)
    else:
        monkeypatch.setattr(emby_dynamic, '_t', prepare_message)
    directory.visit()
    assert_cancelled(plugin, directory)
    assert not observed


@pytest.mark.parametrize('wrapped', [False, True])
def test_cancel_interrupts_active_socket_and_prevents_next_open(wrapped):
    calls, shutdowns = [], []

    def open_request(request, timeout):
        calls.append(request.full_url)
        attempt = session._active_attempt
        attempt.attach_tcp(SimpleNamespace(shutdown=shutdowns.append))
        try:
            # Connect/TLS/read waits all poll remaining() on this same attempt.
            attempt.remaining()
        except OSError as exc:
            if wrapped:
                raise URLError(exc) from exc
            raise
        pytest.fail('cancelled transport continued waiting')

    session = server_http.Session('emby', 'https://emby.example.test', 'fixture-token',
                                  opener=SimpleNamespace(open=open_request))
    session.cancelled = lambda: bool(calls)
    for _ in range(2):
        with pytest.raises(PanError, match='^PAN_OPERATION_CANCELLED$'):
            session.request('/System/Info/Public')
    assert len(calls) == len(shutdowns) == 1
    assert session._active_attempt is None


@pytest.mark.parametrize('section', ['resume', 'recent'])
@pytest.mark.parametrize('when', ['entry', 'identity', 'projection'])
def test_home_cancellation_belongs_to_the_rail_not_the_invoker(plugin, directory, monkeypatch, section, when):
    from bobbi_platform import optimization
    now, probes, observed, projected = [0.0], [], [], []
    check, project = emby_dynamic._directory_cancelled, emby_dynamic.projection
    def with_clock(*args, **kwargs):
        return check(*args, clock=lambda: now[0], **kwargs)
    def expire():
        now[0] += .06
    def post(handle, rows, count):
        assert not plugin.ended and not rows and not count
        probes.append(handle)
        return when != 'entry' and now[0] == 0
    def render(row):
        projected.append(row)
        expire()
        return project(row)
    monkeypatch.setattr(emby_dynamic, '_directory_cancelled', with_clock)
    monkeypatch.setattr(emby_dynamic, 'projection', render)
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', post)
    monkeypatch.setattr(optimization, 'observe', lambda *args: observed.append(args))
    if when == 'identity':
        directory.on_identity = expire
    # The foreground Back property must never cancel an unrelated Home rail.
    plugin.props['Bobbi.CancelRead'] = 'true'
    emby_dynamic.execute_home_rail(17, {'section': section})
    assert_cancelled(plugin, directory)
    assert not plugin.aborted and not observed
    assert probes == ([17] if when == 'entry' else [17, 17])
    assert len(directory.requests) == {'entry': 0, 'identity': 2, 'projection': 3}[when]
    assert len(projected) == int(when == 'projection')


def test_home_rejection_does_not_cancel_sibling_or_probe_after_publish(plugin, directory, monkeypatch):
    sent, probes = [], []
    def post(handle, rows, count):
        assert not any(args[0] == handle for args, _ in plugin.ended)
        assert not sent
        if not rows:
            probes.append(handle)
            return handle != 17
        sent.append((handle, count))
        return True
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', post)
    emby_dynamic.execute_home_rail(17, {'section': 'resume'})
    emby_dynamic.execute_home_rail(18, {'section': 'recent'})
    assert probes[0] == 17 and set(probes[1:]) == {18}
    assert sent == [(18, 3)] and len(directory.requests) == 3
    assert plugin.ended == [((17,), dict(succeeded=False, cacheToDisc=False)),
                            ((18,), dict(succeeded=True, cacheToDisc=False))]


@pytest.mark.parametrize('home', [False, True])
def test_handle_vanishes_at_publish_before_monitor_stops(plugin, directory, monkeypatch, home):
    from bobbi_platform import optimization
    observed, submitted = [], []
    def post(handle, rows, count):
        assert not submitted, 'no further probes after publication'
        if rows:
            submitted.append(count)
            raise RuntimeError('listing handle closed')
        return True
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', post)
    monkeypatch.setattr(optimization, 'observe', lambda *args: observed.append(args))
    directory.visit(home)
    assert_cancelled(plugin, directory)
    assert submitted == [3] and not plugin.aborted and not observed


@pytest.mark.parametrize('step', ['identity', 'last_card'])
def test_foreground_back_inside_poll_interval_prevents_new_page_or_publication(
        plugin, directory, monkeypatch, step):
    check, original = emby_dynamic._directory_cancelled, emby_dynamic.projection
    def stop():
        plugin.props['Bobbi.CancelRead'] = 'true'
    def render(row):
        if row['Id'] == '2':
            stop()
        return original(row)
    monkeypatch.setattr(emby_dynamic, '_directory_cancelled',
                        lambda *a, **kw: check(*a, clock=lambda: 0, **kw))
    if step == 'identity':
        directory.on_identity = stop
    else:
        monkeypatch.setattr(emby_dynamic, 'projection', render)
    directory.visit()
    assert_cancelled(plugin, directory)
    assert len(directory.requests) == (2 if step == 'identity' else 3)
    assert not plugin.aborted


@pytest.mark.parametrize('stage', ['network_error', 'publish', 'end'])
def test_busy_back_on_final_callbacks_never_shows_error_or_acknowledges(
        plugin, directory, monkeypatch, stage):
    check = emby_dynamic._directory_cancelled
    monkeypatch.setattr(emby_dynamic, '_directory_cancelled',
                        lambda *a, **kw: check(*a, clock=lambda: 0, **kw))
    kodi = plugin.module.xbmcplugin
    add, end = kodi.addDirectoryItems, kodi.endOfDirectory
    posted = []
    def cancel():
        plugin.props['Bobbi.CancelRead'] = 'true'
    def fail():
        cancel()
        raise PanError('PAN_NETWORK_ERROR')
    def submit(handle, rows, count):
        assert not posted and not plugin.ended
        if rows:
            posted.append(count)
            if stage == 'publish':
                cancel()
        return add(handle, rows, count)
    def finish(*args, **kwargs):
        end(*args, **kwargs)
        if stage == 'end':
            cancel()
    monkeypatch.setattr(kodi, 'addDirectoryItems', submit)
    monkeypatch.setattr(kodi, 'endOfDirectory', finish)
    if stage == 'network_error':
        directory.on_identity = fail
    directory.visit()
    assert not plugin.calls and not plugin.aborted
    assert len(plugin.ended) == 1 and plugin.ended[0][1]['succeeded'] is (stage == 'end')
    assert not any(record.get('confirm') for record in directory.status)


@pytest.fixture
def folder_pair(plugin, directory, monkeypatch):
    from urllib.parse import parse_qsl, urlsplit
    registration = {'token': 'a' * 64}
    monkeypatch.setattr(runtime, '_registration', lambda _: registration)
    parent = dict(directory.search, action='emby_page', parent='folder:show',
                  profile=emby_dynamic._profile_tag(plugin.path.parent))
    reads = []
    def page_rows(client, query, *args, **kwargs):
        reads.append(query)
        if query == 'folder:season':
            plugin.props['Bobbi.CancelRead'] = 'true'
        return [dict(Type='Season', Name='Season 1', Id='season',
                     MediaSources=[{'Path': 'https://private', 'Id': 'raw'}])], 1

    def open_page(params):
        plugin.rows.clear()
        plugin.module.execute(17, params)

    from bobbi_platform import server_emby
    monkeypatch.setattr(server_emby.Client, 'page_rows', page_rows)
    open_page(parent)
    target, item, folder = plugin.rows[0]
    assert folder
    for key, value in item.properties.items():
        plugin.info_labels[f'ListItem.Property({key})'] = value
    child = dict(parse_qsl(urlsplit(target).query))
    open_page(child)
    assert not plugin.rows and not plugin.ended[-1][1]['succeeded']
    plugin.props.clear()
    return SimpleNamespace(parent=parent, child=child, reads=reads, open=open_page, registration=registration)


def test_cancel_restores_only_the_visible_parent_once(plugin, directory, folder_pair):
    pair = folder_pair
    assert all(secret not in repr(emby_dynamic._visible_page)
               for secret in ('https://private', 'fixture-token', 'a' * 64))
    pair.open(pair.parent)
    assert pair.reads == ['folder:show', 'folder:season']
    assert plugin.rows[0][1].label == 'Season 1' and plugin.rows[0][2]
    assert plugin.ended[-1][1] == dict(succeeded=True, cacheToDisc=False)
    assert directory.requests == ['/System/Info/Public', '/Users/u'] * 3
    assert sum(bool(body.get('confirm')) for body in directory.status) == 1
    pair.open(pair.parent)
    assert pair.reads[-1] == 'folder:show' and len(pair.reads) == 3


@pytest.mark.parametrize('change', ['focus', 'host', 'page', 'revision', 'child', 'elapsed'])
def test_parent_recovery_rechecks_scope_and_expires(plugin, directory, folder_pair, monkeypatch, change):
    pair = folder_pair
    request = pair.parent
    if change == 'focus':
        plugin.info_labels.clear()
    elif change == 'host':
        pair.registration['token'] = 'b' * 64
    elif change == 'page':
        request = dict(request, page='2')
    elif change == 'revision':
        monkeypatch.setattr(runtime, 'bind_call', lambda _: lambda *a: {'revision': 8})
    elif change == 'child':
        request = pair.child
    elif change == 'elapsed':
        now = emby_dynamic.time.monotonic()
        monkeypatch.setattr(emby_dynamic.time, 'monotonic', lambda: now + 2)
    pair.open(request)
    assert len(pair.reads) == 3
    plugin.props.clear()
    pair.open(pair.parent)
    assert len(pair.reads) == 4


@pytest.mark.parametrize('change', ['profile', 'account', 'auth', 'back', 'host', 'focus'])
def test_parent_recovery_never_publishes_after_a_switch(plugin, directory, folder_pair, monkeypatch, change):
    pair = folder_pair
    def on_identity():
        if change == 'auth':
            raise PanError('PAN_SERVER_UNAUTHORIZED')
        if change == 'back':
            plugin.props['Bobbi.CancelRead'] = 'true'
        elif change == 'account':
            store = Registry(plugin.path)
            try:
                store.remove(pair.parent['source'])
            finally:
                store.close()
        elif change == 'profile':
            monkeypatch.setattr(emby_dynamic.ProfileBinding, 'is_current', lambda self: False)
        elif change == 'host':
            pair.registration['token'] = 'b' * 64
        elif change == 'focus':
            plugin.info_labels.clear()
    directory.on_identity = on_identity
    pair.open(pair.parent)
    assert not plugin.rows and not plugin.ended[-1][1]['succeeded']
    assert sum(bool(body.get('confirm')) for body in directory.status) == 1
    if change == 'auth':
        assert [kind for kind, _ in plugin.calls] == ['dialog']


def test_parent_invalidated_during_identity_requires_live_read(directory, folder_pair, monkeypatch):
    def invalidate():
        monkeypatch.setattr(runtime, 'bind_call', lambda _: lambda *a: {'revision': 8})
    directory.on_identity = invalidate
    folder_pair.open(folder_pair.parent)
    assert folder_pair.reads == ['folder:show', 'folder:season', 'folder:show']


@pytest.mark.parametrize('other', ['root', 'nas', 'play', 'widget', 'abort', 'removed'])
def test_any_intervening_library_call_consumes_parent(plugin, folder_pair, other):
    source = plugin.source.id
    if other == 'removed':
        store = Registry(plugin.path)
        try:
            store.remove(folder_pair.parent['source'])
        finally:
            store.close()
        with pytest.raises(plugin.module.LibraryError):
            folder_pair.open(folder_pair.parent)
    else:
        plugin.aborted = other == 'abort'
        plugin.module._dispatch(17, {
            'root': {},
            'nas': dict(action='browse', source=source),
            'play': dict(action='play', source=source, relative='film.mkv'),
            'widget': dict(action='home_browse', source=source),
            'abort': folder_pair.parent,
        }[other])
    assert emby_dynamic._visible_page is None


def test_parent_deadline_includes_revision_lookup(folder_pair, monkeypatch):
    now = [emby_dynamic._visible_page.restore_until - .05]
    def status(*args):
        now[0] += .03
        return {'revision': 7}
    monkeypatch.setattr(runtime, 'bind_call', lambda _: status)
    monkeypatch.setattr(emby_dynamic.time, 'monotonic', lambda: now[0])
    folder_pair.open(folder_pair.parent)
    assert folder_pair.reads == ['folder:show', 'folder:season', 'folder:show']


def test_parent_invalidated_by_kodi_before_submission(plugin, folder_pair, monkeypatch):
    def invalidate(*args):
        monkeypatch.setattr(runtime, 'bind_call', lambda _: lambda *a: {'revision': 8})
    monkeypatch.setattr(plugin.module.xbmcplugin, 'setContent', invalidate)
    folder_pair.open(folder_pair.parent)
    assert not plugin.rows and not plugin.ended[-1][1]['succeeded']
