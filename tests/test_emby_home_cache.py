"""Home skin routes against a real temporary Registry and a simulated Emby clock."""
from contextlib import closing, nullcontext
import json
from threading import Event, current_thread, enumerate as active_threads
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from bobbi_platform import emby_dynamic, emby_home_cache, server_http
from bobbi_platform.libraries import LibraryError, Registry, Source
from test_library_plugin import plugin


@pytest.fixture
def home(plugin, monkeypatch):
    state = SimpleNamespace(now=100., calls=[], limits=[], slow=set(), title='Movie', delay=.1, on_page=lambda: None)
    monkeypatch.setattr(emby_dynamic, 'time', SimpleNamespace(monotonic=lambda: state.now))

    def save(user):
        with closing(Registry(plugin.path)) as store:
            store.save(Source(user * 32, 'Local ' + user, 'media_server', 'https://private.example.test',
                       password='private-key-' + user,
                       metadata=dict(schema=1, provider='emby', server_id='server', user_id=user)),
                       activate_emby=store.emby_binding()[1])

    def request(session, path, **kwargs):
        user = session.secret[-1]
        state.calls.append((user, path))
        state.now += (session.deadline - state.now if user in state.slow else state.delay)
        session._check_budget()
        if path == '/System/Info/Public':
            return {'Id': 'server'}
        if path == '/Users/' + user:
            return {'Id': user}
        assert path in ('/Users/' + user + '/Items', '/Users/' + user + '/Items/Resume')
        state.limits.append(kwargs['query']['Limit'])
        state.on_page()
        item = dict(Id='m1', Type='Movie', Name=state.title, RunTimeTicks=1000_000_000,
                    UserData={'PlaybackPositionTicks': 500_000_000, 'Played': False},
                    ImageTags={'Primary': 'art1'}, Overview='https://private.example.test/movie',
                    MediaSources=[dict(Id='secret-cut', Path='file:///private', AccessToken=session.secret)])
        return dict(Items=[item], TotalRecordCount=1)

    from bobbi_platform import server_emby
    client = server_emby.Client

    def mock_client(provider, saved):
        session = server_http.Session(provider, saved['location'], saved['token'], clock=lambda: state.now)
        return client(provider, saved, session=session)

    monkeypatch.setattr('bobbi_platform.server_emby.Client', mock_client)
    monkeypatch.setattr(server_http.Session, 'request', request)

    def visit(section='resume'):
        rail = 'emby_' + section
        rev = plugin.props.setdefault('Bobbi.Rail.Revision.' + rail, '1')
        plugin.rows.clear()
        plugin.ended.clear()
        state.calls.clear()
        before = state.now
        emby_dynamic.execute_home_rail(17, dict(action='emby_rail', section=section, rail=rail, revision=rev))
        assert len(plugin.ended) == 1 and not plugin.ended[0][1]['cacheToDisc']
        return len(state.calls), round(state.now - before, 3), len(plugin.rows)

    save('a')
    state.visit = visit
    state.save = save
    state.file = plugin.path.parent / 'emby_resume.cache'
    (plugin.path.parent / 'runtime.json').write_text(json.dumps(dict(port=12345, token='f' * 64)))
    return state


@pytest.mark.parametrize('section', ['resume', 'recent'])
def test_home_cold_warm_and_refresh(home, plugin, section):
    cold = home.visit(section)
    old_url = plugin.rows[0][0]
    warm = home.visit(section)
    print(section, 'cold/warm', cold, warm)
    assert cold == (3, .3, 1)
    assert warm == (0, 0., 1)
    assert plugin.rows[0][0] == old_url
    assert ('resume_mode=resume' in old_url) == (section == 'resume')
    assert plugin.rows[0][1].properties['PercentPlayed'] == '50'
    home.title = 'Changed'
    plugin.props['Bobbi.Rail.Revision.emby_' + section] = '2'
    assert home.visit(section) == cold
    assert plugin.rows[0][1].label == 'Changed'


@pytest.mark.parametrize('accounts, limit', [(1, 20), (2, 10), (3, 6), (6, 4)])
def test_rail_requests_only_its_share_of_each_account(home, accounts, limit):
    for user in 'bcdef'[:accounts-1]:
        home.save(user)
    assert home.visit()[2] == accounts
    assert home.limits == [limit] * accounts
    assert home.visit() == (0, 0., accounts)


@pytest.mark.parametrize('section', ['resume', 'recent'])
def test_six_full_sources_share_twenty_places_and_cached_order(home, plugin, monkeypatch, section):
    from collections import Counter
    for user in 'bcdef':
        home.save(user)
    if section == 'recent':
        home.delay = .01  # All 18 calls fit even if the simulated clock advances serially.
    original = server_http.Session.request

    def full_page(session, path, **kwargs):
        value = original(session, path, **kwargs)
        if 'Items' not in value:
            return value
        values = [dict(value['Items'][0], Id=f'm{n}') for n in range(4)]
        return dict(Items=values, TotalRecordCount=4)

    monkeypatch.setattr(server_http.Session, 'request', full_page)
    first = home.visit(section)
    labels = [item.properties['Bobbi.Emby.SourceId'] for _, item, _ in plugin.rows]
    assert first[0] == 18 and 0 < len(labels) <= 20 and home.limits == [4] * 6
    assert home.visit(section) == (0, 0., 20)
    complete = [item.properties['Bobbi.Emby.SourceId'] for _, item, _ in plugin.rows]
    if section == 'resume' or len(labels) == 20:
        assert labels == complete
    labels = complete
    assert labels[0] == 'f' * 32
    assert sorted(Counter(labels).values()) == [3, 3, 3, 3, 4, 4]
    assert home.visit(section) == (0, 0., 20)
    assert [item.properties['Bobbi.Emby.SourceId'] for _, item, _ in plugin.rows] == labels


def test_replaced_rail_skips_remaining_accounts_and_cache(home, plugin):
    home.save('b')
    home.on_page = lambda: plugin.props.update({'Bobbi.Rail.Revision.emby_resume': '2'})
    assert home.visit() == (3, .3, 0)
    assert not plugin.ended[0][1]['succeeded']
    assert not home.file.exists()
    assert home.visit() == (6, .6, 2)


def test_home_slow_active_and_fast_second(home, plugin):
    home.save('b')
    home.slow.add('b')
    cold = home.visit()
    warm = home.visit()
    print('slow/fast cold/warm', cold, warm)
    assert cold[0] == 4 and cold[1] <= 1.8 and cold[2] == 1
    assert warm == (0, 0., 1)
    assert plugin.rows[0][1].properties['Bobbi.Emby.SourceId'] == 'a' * 32

    home.now += emby_home_cache.PARTIAL_TTL
    home.slow.clear()
    assert home.visit() == (6, .6, 2)


def test_home_rail_cache_isolated_scoped_and_bounded(home, plugin):
    assert home.visit() == (3, .3, 1)
    raw = home.file.read_bytes()
    assert 0 < len(raw) <= emby_home_cache.MAX_BYTES
    for secret in (b'private-key', b'private.example', b'file:', b'://', b'plugin:', b'f' * 64,
                   b'AccessToken', b'Path', b'Overview', b'a' * 32):
        assert secret not in raw
    home.title = 'Recent'
    assert home.visit('recent') == (3, .3, 1)
    assert home.visit() == (0, 0., 1)
    assert plugin.rows[0][1].label == 'Movie'
    assert home.visit('recent') == (0, 0., 1)
    assert plugin.rows[0][1].label == 'Recent'
    assert home.file.read_bytes() == raw  # Reads cannot extend the TTL.
    home.now += emby_home_cache.TTL
    home.slow.add('a')
    assert home.visit() == (1, 4.5, 0)
    home.slow.clear()
    assert home.visit() == (3, .3, 1)


@pytest.mark.parametrize('fault', ['tamper', 'oversize', 'future', 'restart', 'different_profile'])
def test_untrusted_or_stale_cache_reloads(home, plugin, monkeypatch, fault):
    home.visit()
    if fault == 'tamper':
        home.file.write_bytes(home.file.read_bytes().replace(b'Movie', b'Wrong'))
    elif fault == 'oversize':
        home.file.write_bytes(b'x' * (emby_home_cache.MAX_BYTES + 1))
    elif fault == 'future':
        home.now -= 10
    elif fault == 'restart':
        (plugin.path.parent / 'runtime.json').write_text(json.dumps(dict(port=12345, token='e' * 64)))
    else:
        monkeypatch.setattr(plugin.module.xbmcvfs, 'translatePath',
            lambda path: str(plugin.path.parent / 'other' if path.endswith('plugin.video.bobbi') else plugin.path.parent))
    home.title = 'Fresh'
    assert home.visit() == (3, .3, 1)
    assert plugin.rows[0][1].label == 'Fresh'


def test_account_aba_and_remove_recreate_bypass_cache(home, plugin):
    home.save('b')
    assert home.visit() == (6, .6, 2)
    first = [r[0] for r in plugin.rows]
    assert home.visit() == (0, 0., 2)
    home.save('a')
    home.save('b')
    assert home.visit() == (6, .6, 2)
    assert all(previous != row[0] for previous, row in zip(first, plugin.rows))
    with closing(Registry(plugin.path)) as store:
        store.remove('a' * 32)
        store.remove('b' * 32)
    assert home.visit() == (0, 0., 0)
    home.save('a')
    home.save('b')
    assert home.visit() == (6, .6, 2)


@pytest.mark.parametrize('event', ['remove', 'revision', 'cancel', 'profile', 'expired'])
def test_cache_hit_revoked_before_publication(home, plugin, monkeypatch, event):
    home.visit()
    project = emby_dynamic.projection

    def revoke(record):
        if event == 'remove':
            with closing(Registry(plugin.path)) as store:
                store.remove('a' * 32)
        elif event == 'revision':
            plugin.props['Bobbi.Rail.Revision.emby_resume'] = '2'
        elif event == 'cancel':
            plugin.aborted = True
        elif event == 'profile':
            monkeypatch.setattr(plugin.module.xbmcvfs, 'translatePath', lambda _: str(plugin.path.parent / 'other'))
        else:
            home.now += emby_home_cache.TTL
        return project(record)

    monkeypatch.setattr(emby_dynamic, 'projection', revoke)
    home.visit()
    assert home.calls == [] and plugin.rows == []
    assert not plugin.ended[0][1]['succeeded']


@pytest.mark.parametrize('event', ['rejected', 'switched', 'late_revocation', 'io_error', 'credential', 'url'])
def test_failed_publication_or_unsafe_data_never_seeds_cache(home, plugin, monkeypatch, event):
    if event == 'rejected':
        monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', lambda h, rows, n: not rows)
    elif event == 'switched':
        home.on_page = lambda: plugin.props.update({'Bobbi.Rail.Revision.emby_resume': '2'})
    elif event == 'late_revocation':
        end = plugin.module.xbmcplugin.endOfDirectory

        def finish(*args, **kwargs):
            end(*args, **kwargs)
            with closing(Registry(plugin.path)) as store:
                store.remove('a' * 32)
        monkeypatch.setattr(plugin.module.xbmcplugin, 'endOfDirectory', finish)
    elif event == 'io_error':
        def failed(*args):
            raise OSError
        monkeypatch.setattr(emby_home_cache.os, 'replace', failed)
    elif event == 'credential':
        home.title = 'private-key-a'
    else:
        home.title = 'https://private.example.test/path'
    home.visit()
    assert plugin.ended[0][1]['succeeded'] == (event not in ('rejected', 'switched'))
    assert not home.file.exists()
    assert not list(home.file.parent.glob('.emby-home-*'))


def test_no_runtime_registration_uses_live_listing(home, plugin):
    home.visit()
    (plugin.path.parent / 'runtime.json').unlink()
    home.title = 'Updated'
    assert home.visit() == (3, .3, 1)
    assert plugin.rows[0][1].label == 'Updated'


@pytest.mark.parametrize('revoked', [True, False])
def test_cached_card_has_no_playback_authority(home, plugin, monkeypatch, revoked):
    from bobbi_platform.pan_accounts import PanError

    home.visit()
    assert home.visit() == (0, 0., 1)
    params = dict(parse_qsl(urlsplit(plugin.rows[0][0]).query))
    assert params['action'] == 'emby_play' and params['resume_mode'] == 'resume'
    if revoked:
        with closing(Registry(plugin.path)) as store:
            store.remove('a' * 32)

    def deny(session, path, **_):
        home.calls.append(path)
        raise PanError('PAN_SERVER_UNAUTHORIZED')

    monkeypatch.setattr(server_http.Session, 'request', deny)
    monkeypatch.setattr('bobbi_platform.owned_playback.reserve_playback', lambda *args, **kwargs: nullcontext())
    with pytest.raises(LibraryError, match='SOURCE_NOT_FOUND') if revoked else nullcontext():
        plugin.module.execute(19, params)
    assert home.calls == ([] if revoked else ['/System/Info/Public'])
    assert len(plugin.resolved) == 1 and plugin.resolved[0][:2] == (19, False)


def test_multiple_stalled_accounts_leave_time_for_last_source(home, plugin):
    for user in 'bcde':
        home.save(user)
    home.slow.update('eabc')
    assert home.visit() == (7, 5.1, 1)
    assert plugin.rows[0][1].properties['Bobbi.Emby.SourceId'] == 'd' * 32
    assert home.visit() == (0, 0., 1)
    home.now += emby_home_cache.PARTIAL_TTL
    home.slow.add('d')
    assert home.visit() == (5, 6., 0)


@pytest.mark.parametrize('selected', ['a', 'b'])
def test_focused_recent_refresh_does_not_replace_the_visible_row_with_a_subset(home, plugin, monkeypatch, selected):
    home.save('b')
    # The slow account can own the current item, or the one the next key
    # will land on. Kodi can preserve either by path only if both exist.
    plugin.info_labels.update({'System.CurrentControlID': '9825',
                               'Container(9825).ListItem.Property(Bobbi.Emby.SourceId)': selected * 32})
    monkeypatch.setattr('xbmc.getCondVisibility', lambda condition: condition == 'Window.IsActive(home)', raising=False)
    monkeypatch.setattr('xbmc.getSkinDir', lambda: 'skin.bobbi.cinema', raising=False)
    first = Event()
    request = server_http.Session.request

    def read(session, path, **kwargs):
        if session.secret.endswith('b') and path == '/System/Info/Public':
            assert first.wait(2)
            Event().wait(.10)  # Outside the cold-list coalescing window.
        result = request(session, path, **kwargs)
        if session.secret.endswith('a') and path.endswith('/Items'):
            first.set()
        return result

    monkeypatch.setattr(server_http.Session, 'request', read)
    assert home.visit('recent')[::2] == (6, 2)
    assert [item.properties['Bobbi.Emby.SourceId'] for _, item, _ in plugin.rows] == ['b' * 32, 'a' * 32]
    assert home.visit('recent') == (0, 0., 2)
    assert not plugin.calls and plugin.props['Bobbi.Rail.Revision.emby_recent'] == '1'


@pytest.mark.parametrize('fast, change', [
    ('b', 'idle'), ('a', 'idle'), ('a', 'focused'), ('a', 'focus_arrives'),
    ('a', 'profile'), ('a', 'revision'), ('a', 'runtime'), ('a', 'account'),
])
def test_recent_ends_before_late_identity_and_reloads_only_unfocused_home(home, plugin, monkeypatch, fast, change):
    home.save('b')  # b is the active account, a is last.
    owner, release = current_thread(), Event()
    api = plugin.module.xbmcplugin
    request, end, add = server_http.Session.request, api.endOfDirectory, api.addDirectoryItems
    prop = 'Bobbi.Rail.Revision.emby_recent'
    checks = []

    def read(session, path, **kwargs):
        if session.secret[-1] != fast and path == '/System/Info/Public':
            assert release.wait(3), 'a slow server blocked the directory'
        return request(session, path, **kwargs)

    def batch(handle, rows, size):
        assert current_thread() is owner and not plugin.ended and not plugin.rows
        return add(handle, rows, size)

    def finish(handle, **kw):
        assert current_thread() is owner
        end(handle, **kw)
        if release.is_set():
            return
        assert kw['succeeded'] and len(plugin.rows) == 1
        target, card, folder = plugin.rows[0]
        params = dict(parse_qsl(urlsplit(target).query))
        assert not folder and card.properties['IsPlayable'] == 'true'
        assert params['action'] == 'emby_play' and params['source'] == fast * 32
        if change == 'profile':
            monkeypatch.setattr(plugin.module.xbmcvfs, 'translatePath', lambda _: str(plugin.path.parent / 'new'))
        elif change == 'revision':
            plugin.props[prop] = '3'
        elif change == 'runtime':
            (plugin.path.parent / 'runtime.json').unlink()
        elif change == 'account':
            home.save('a')
        release.set()

    def visible(condition):
        with closing(emby_home_cache.InstanceLock(plugin.path.parent / 'emby_recent.lock')) as lock:
            lock.acquire()
        assert all(guard in condition for guard in ('Window.IsActive(home)', '!System.HasVisibleModalDialog',
            '!Player.HasMedia', '!Control.HasFocus(9825)', '!Container(9825).IsUpdating',
            '!Skin.HasSetting(BobbiHideRail_emby_recent)'))
        checks.append(condition)
        return change != 'focused' and (change != 'focus_arrives' or len(checks) == 1)

    monkeypatch.setattr(server_http.Session, 'request', read)
    monkeypatch.setattr(api, 'endOfDirectory', finish)
    monkeypatch.setattr(api, 'addDirectoryItems', batch)
    monkeypatch.setattr('xbmc.getCondVisibility', visible, raising=False)
    monkeypatch.setattr('xbmc.getSkinDir', lambda: 'skin.bobbi.cinema', raising=False)
    home.visit('recent')
    assert not any(t.name == 'BobbiRecent' for t in active_threads())
    assert not plugin.calls and len(plugin.rows) == 1
    assert plugin.props[prop] == {'idle': '2', 'revision': '3'}.get(change, '1')
    cache = plugin.path.parent / 'emby_recent.cache'
    if change in ('profile', 'account', 'revision', 'runtime'):
        assert not cache.exists() and not (plugin.path.parent / 'new' / cache.name).exists()
        return
    assert checks and len(home.calls) == 6
    assert home.visit('recent') == (0, 0., 2)
    assert [card.properties['Bobbi.Emby.SourceId'] for _, card, _ in plugin.rows] == ['b' * 32, 'a' * 32]
    assert home.visit('recent') == (0, 0., 2) and plugin.props[prop] == ('2' if change == 'idle' else '1')
    home.now += emby_home_cache.TTL
    assert home.visit('recent')[0] == 6


@pytest.mark.parametrize('owner', ['back', 'profile', 'revision'])
def test_recent_lost_owner_interrupts_pending_requests_and_joins(home, plugin, monkeypatch, owner):
    home.save('b')
    entered, stopped, pause = set(), set(), Event()
    api = plugin.module.xbmcplugin

    def waiting(session, path, **kwargs):
        user = session.secret[-1]
        entered.add(user)
        if len(entered) == 2:
            home.now += .1  # Advance the simulated 50 ms handle probe.
            if owner == 'profile':
                monkeypatch.setattr(plugin.module.xbmcvfs, 'translatePath', lambda _: str(plugin.path.parent / 'new'))
            elif owner == 'revision':
                plugin.props['Bobbi.Rail.Revision.emby_recent'] = '2'
        for _ in range(300):
            if session.cancelled():
                stopped.add(user)
                raise TimeoutError
            pause.wait(.01)
        raise AssertionError('origin was never cancelled')

    def probe(handle, rows, size):
        assert not rows and not plugin.ended
        return not (owner == 'back' and len(entered) == 2)

    monkeypatch.setattr(server_http.Session, 'request', waiting)
    monkeypatch.setattr(api, 'addDirectoryItems', probe)
    home.visit('recent')
    assert entered == stopped == set('ab') and not any(t.name == 'BobbiRecent' for t in active_threads())
    assert not plugin.ended[0][1]['succeeded'] and not (plugin.path.parent / 'emby_recent.cache').exists()


@pytest.mark.parametrize('early', ['empty', 'malformed', 'failed'])
def test_recent_waits_for_a_usable_first_card(home, plugin, monkeypatch, early):
    home.save('b')
    request, replied = server_http.Session.request, Event()

    def read(session, path, **kwargs):
        data = request(session, path, **kwargs)
        if path == '/Users/b/Items':
            replied.set()
            if early == 'failed':
                raise TimeoutError
            if early == 'empty':
                return dict(Items=[], TotalRecordCount=0)
            data['Items'][0].pop('Name')
        elif path == '/Users/a/Items':
            assert replied.wait(3)
            Event().wait(.08)  # More than the coalescing window.
        return data

    monkeypatch.setattr(server_http.Session, 'request', read)
    assert home.visit('recent') == (6, .6, 1)
    assert plugin.rows[0][1].properties['Bobbi.Emby.SourceId'] == 'a' * 32
    assert home.visit('recent') == (0, 0., 1)
    home.now += emby_home_cache.PARTIAL_TTL
    assert home.visit('recent')[0] == (0 if early == 'empty' else 6)


@pytest.mark.parametrize('change', ['removed', 'account', 'revision', 'no_runtime_revision'])
def test_set_content_may_revoke_rows_before_submission(home, plugin, monkeypatch, change):
    home.save('b')
    assert home.visit() == (6, .6, 2)
    if change == 'no_runtime_revision':
        (plugin.path.parent / 'runtime.json').unlink()

    def revoke(*_):
        if change == 'removed':
            with closing(Registry(plugin.path)) as store:
                store.remove('a' * 32)
        elif change == 'account':
            home.save('a')
        else:
            plugin.props['Bobbi.Rail.Revision.emby_resume'] = '2'

    monkeypatch.setattr(plugin.module.xbmcplugin, 'setContent', revoke)
    home.visit()
    if change != 'no_runtime_revision':
        assert not home.calls
    if change == 'removed':
        assert [row[1].properties['Bobbi.Emby.SourceId'] for row in plugin.rows] == ['b' * 32]
        assert plugin.ended[0][1]['succeeded']
    else:
        assert not plugin.rows and not plugin.ended[0][1]['succeeded']


@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('section,change', [
    ('recent', 'revision'), ('recent', 'profile'), ('recent', 'remove'), ('recent', 'recreate'),
    ('resume', 'inactive'),
])
def test_revoke_while_kodi_copies_the_batch(home, plugin, monkeypatch, warm, section, change):
    if change == 'inactive':
        home.save('b')  # Removing a must be detected even though b stays selected.
    count = 2 if change == 'inactive' else 1
    cache = plugin.path.parent / ('emby_' + section + '.cache')
    if warm:
        assert home.visit(section)[2] == count
    previous = cache.read_bytes() if warm else None
    api = plugin.module.xbmcplugin
    add = api.addDirectoryItems

    def post(handle, rows, size):
        assert not plugin.rows and not plugin.ended  # No handle probes after the batch.
        result = add(handle, rows, size)
        if rows:
            if change == 'revision':
                plugin.props['Bobbi.Rail.Revision.emby_recent'] = '2'
            elif change == 'profile':
                monkeypatch.setattr(plugin.module.xbmcvfs, 'translatePath', lambda _: str(plugin.path.parent / 'other'))
            else:
                with closing(Registry(plugin.path)) as store:
                    store.remove('a' * 32)
                if change == 'recreate':
                    home.save('a')
        return result

    monkeypatch.setattr(api, 'addDirectoryItems', post)
    calls, _, posted = home.visit(section)
    assert posted == count and calls == (0 if warm else 3 * count)
    assert plugin.ended == [((17,), dict(succeeded=False, cacheToDisc=False))]
    assert (cache.read_bytes() if cache.exists() else None) == previous


def test_stale_widget_request_with_no_runtime_does_not_start_read(home, plugin):
    (plugin.path.parent / 'runtime.json').unlink()
    plugin.props['Bobbi.Rail.Revision.emby_resume'] = '2'
    emby_dynamic.execute_home_rail(17, dict(section='resume', rail='emby_resume', revision='1'))
    assert not home.calls and not plugin.rows
    assert plugin.ended == [((17,), dict(succeeded=False, cacheToDisc=False))]


@pytest.mark.parametrize('delay', [0., .1])
def test_nested_same_revision_refresh_wins_even_on_same_timestamp(home, plugin, monkeypatch, delay):
    home.delay = delay
    params = dict(section='resume', rail='emby_resume', revision='1')
    plugin.props['Bobbi.Rail.Revision.emby_resume'] = '1'
    end = plugin.module.xbmcplugin.endOfDirectory

    def finish(handle, **kw):
        end(handle, **kw)
        if handle == 17:
            home.title = 'Newer'
            emby_dynamic.execute_home_rail(18, params)

    with monkeypatch.context() as patch:
        patch.setattr(plugin.module.xbmcplugin, 'endOfDirectory', finish)
        emby_dynamic.execute_home_rail(17, params)
    assert [row[1].label for row in plugin.rows] == ['Movie', 'Newer']
    assert [args for args, _ in plugin.ended] == [(17,), (18,)]
    assert home.visit() == (0, 0., 1)
    assert plugin.rows[0][1].label == 'Newer'


def test_cache_contention_is_nonblocking_and_per_rail(home):
    with closing(emby_home_cache.InstanceLock(home.file.with_suffix('.lock'))) as lock:
        lock.acquire()
        assert home.visit() == (3, .3, 1)
        assert not home.file.exists()
        assert home.visit('recent') == (3, .3, 1)
        assert home.visit('recent') == (0, 0., 1)
    assert home.visit() == (3, .3, 1)
    assert home.visit() == (0, 0., 1)


def test_no_cache_lock_or_late_handle_probes_during_kodi_calls(home, plugin, monkeypatch):
    add = plugin.module.xbmcplugin.addDirectoryItems
    end = plugin.module.xbmcplugin.endOfDirectory
    events = []

    def check(event):
        with closing(emby_home_cache.InstanceLock(home.file.with_suffix('.lock'))) as lock:
            lock.acquire()
        events.append(event)

    def post(handle, rows, count):
        check('post' if rows else 'probe')
        return add(handle, rows, count)

    def finish(*args, **kwargs):
        check('end')
        home.now += emby_home_cache.TTL
        return end(*args, **kwargs)

    home.on_page = lambda: check('page')
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', post)
    monkeypatch.setattr(plugin.module.xbmcplugin, 'setContent', lambda *_: check('content'))
    monkeypatch.setattr(plugin.module.xbmcplugin, 'endOfDirectory', finish)
    home.visit()
    assert events[-3:] == ['content', 'post', 'end']
    # Publication delays cannot prolong a snapshot's lifetime.
    assert home.visit()[0] == 3


@pytest.mark.parametrize('section', ['resume', 'recent'])
def test_registry_error_during_identity_uses_short_partial_ttl(home, monkeypatch, section):
    home.save('b')
    snapshot = Registry.source_snapshot
    failed = False

    def transient(store, source_id):
        nonlocal failed
        # Another server can finish identity at the same time.
        if not failed and source_id == 'a' * 32 and ('a', '/Users/a') in home.calls:
            failed = True
            raise LibraryError('STORAGE_UNAVAILABLE')
        return snapshot(store, source_id)

    monkeypatch.setattr(Registry, 'source_snapshot', transient)
    assert home.visit(section) == (5, .5, 1)
    assert failed and home.visit(section) == (0, 0., 1)
    home.now += emby_home_cache.PARTIAL_TTL + .01
    assert home.visit(section) == (6, .6, 2)


@pytest.mark.parametrize('point', ['source_entry', 'setContent'])
def test_emby_keeps_the_registry_profile_through_submission(home, plugin, monkeypatch, point):
    from bobbi_platform import runtime
    module = plugin.module
    monkeypatch.setattr(runtime, 'bind_call', lambda *a: lambda *k: {})

    def switch(*args):
        monkeypatch.setattr(module.xbmcvfs, 'translatePath', lambda _: str(plugin.path.parent / 'B'))

    def request(session, path, **kwargs):
        home.calls.append(path)
        if path == '/System/Info/Public':
            return {'Id': 'server'}
        if path == '/Users/a':
            return {'Id': 'a'}
        assert path == '/Users/a/Views'
        return dict(Items=[dict(Id='aView', IsFolder=True, Type='CollectionFolder', Name='A only')],
                    TotalRecordCount=1)

    monkeypatch.setattr(server_http.Session, 'request', request)
    if point == 'source_entry':
        monkeypatch.setattr(module, '_media_cards', switch)
    else:
        monkeypatch.setattr(module.xbmcplugin, 'setContent', switch)
    module.execute(17, dict(action='browse', source='a' * 32))
    if point == 'source_entry':
        assert not home.calls
    else:
        assert '/Users/a/Views' in home.calls
    assert not plugin.rows
    assert len(plugin.ended) == 1 and not plugin.ended[0][1]['succeeded']


def test_empty_rail_is_short_lived_and_never_masks_failure_or_revision(home, plugin, monkeypatch):
    request = server_http.Session.request
    status = ['failed']

    def empty(session, path, **kwargs):
        result = request(session, path, **kwargs)
        if '/Items' in path:
            if status[0] == 'failed':
                raise OSError('transient')
            if status[0] == 'empty':
                return {'Items': [], 'TotalRecordCount': 0}
        return result

    monkeypatch.setattr(server_http.Session, 'request', empty)
    assert home.visit() == (3, .3, 0)
    assert not home.file.exists()
    status[0] = 'empty'
    assert home.visit() == (3, .3, 0)
    assert home.visit() == (0, 0., 0)
    plugin.props['Bobbi.Rail.Revision.emby_resume'] = '2'
    assert home.visit() == (3, .3, 0)
    status[0] = 'populated'
    home.now += 5.01
    assert home.visit() == (3, .3, 1)


def test_emby_rail_never_materializes_unrelated_catalog_items(home, plugin, monkeypatch):
    from bobbi_platform.libraries import import_catalog
    document = dict(schema='bobbi-library-v1', name='Other', items=[
        dict(id=str(i), title=f'Film {i}', url=f'https://example.test/{i}.mkv') for i in range(2000)])
    with closing(Registry(plugin.path)) as store:
        store.save(import_catalog(json.dumps(document)))
    read = Registry._read
    decoded = []
    def counted(raw):
        source = read(raw)
        if source.kind == 'catalog':
            decoded.append(len(source.items))
        return source
    monkeypatch.setattr(Registry, '_read', staticmethod(counted))
    assert home.visit() == (3, .3, 1)
    assert home.visit() == (0, 0., 1)
    assert decoded == []
