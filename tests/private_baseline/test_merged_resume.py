"""Actual router, history, HomeCache, Registry and directory fence with local Kodi/HTTP adapters."""
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
import sys
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from bobbi_core.file_ref import from_selected
from bobbi_core.server_ref import file_id
from bobbi_core.ui_properties import RailProperties as Rail
from bobbi_platform import emby_dynamic, runtime
from bobbi_platform.libraries import Registry, Source
from bobbi_platform.server_accounts import Accounts
from lib import router
from lib.cinema.focus_anchor import opaque
from lib.db.file_history import KEY
from lib.db.pickle_db import PickleDatabase
from lib.utils.views import continue_watching as ui


REV = Rail.revision_key('continue_watching')
SERVER = Rail.revision_key('emby_resume')
BASE = 1800000000


def values(url):
    return dict(parse_qsl(urlsplit(url).query))


def ordinary(name='Local', tmdb=41, at=BASE, episode=0, percent=30):
    data = dict(title=name, mode='tv' if episode else 'movie', ids={'tmdb_id': tmdb}, progress=percent,
                completed=False, timestamp=datetime.fromtimestamp(at).strftime('%a, %d %b %Y %H:%M:%S'))
    if episode:
        data['tv_data'] = {'season': 1, 'episode': episode}
    return data


def remote(name, tmdb=None, at=BASE + 100, episode=0, percent=42, entry='i1', cut='version1'):
    row = dict(Id=entry, Type='Episode' if episode else 'Movie', Name=name,
               RunTimeTicks=100 * 10_000_000, MediaSources=[dict(Id=cut, Path='smb://private/file.mkv')],
               UserData=dict(PlaybackPositionTicks=percent * 10_000_000, Played=False,
                             LastPlayedDate=datetime.fromtimestamp(at, timezone.utc).isoformat()))
    if episode:
        row.update(ParentIndexNumber=1, IndexNumber=episode, SeriesName='Series')
    if tmdb:
        row['SeriesProviderIds' if episode else 'ProviderIds'] = {'Tmdb': str(tmdb), 'OtherID': 'do-not-save'}
    return row


class Card:
    def __init__(self, label='', **_):
        self.label, self.props, self.menu, self.art = label, {}, [], {}
    def setProperty(self, k, v): self.props[k] = v
    def getProperty(self, k): return self.props.get(k, '')
    def setInfo(self, _, info): self.info = info
    def setContentLookup(self, _): pass
    def setArt(self, values): self.art.update(values)
    def setLabel2(self, text): self.label2 = text
    def addContextMenuItems(self, entries): self.menu.extend(entries)


@pytest.fixture
def scene(tmp_path, monkeypatch):
    import xbmc, xbmcgui, xbmcvfs, xbmcplugin
    from lib.clients.tmdb import frontend_metadata
    from lib.services import widget_refresh
    monkeypatch.setattr(widget_refresh, 'xbmc', xbmc)
    st = SimpleNamespace(root=tmp_path, props={REV: '7', SERVER: '3'}, hidden=set(), requests=[], sources={},
                         pages={}, rows=[], commands=[], done=[], submitted=0, submitted_hook=lambda: True,
                         before_item=lambda: None, fetch_hook=lambda _: None, next_probe=True, aborted=False,
                         window=10000, folder='', views=[], links={}, reads=[], now=100., history=PickleDatabase(tmp_path))
    (tmp_path / 'runtime.json').write_text(json.dumps(dict(port=12345, token='f'*64)))
    st.home = SimpleNamespace(getProperty=lambda k: st.props.get(k, ''), setProperty=st.props.__setitem__)
    monkeypatch.setattr(xbmcvfs.translatePath, 'side_effect', lambda _: str(st.root))
    monkeypatch.setattr(xbmcgui, 'Window', lambda _: st.home)
    monkeypatch.setattr(xbmcgui, 'ListItem', Card)
    monkeypatch.setattr(xbmcgui, 'getCurrentWindowId', lambda: st.window, raising=False)
    monkeypatch.setattr(xbmc, 'getInfoLabel', lambda key: st.folder if key == 'Container.FolderPath' else '')
    st.modal, st.scrolling, st.updating = 9999, False, False
    monkeypatch.setattr(xbmcgui, 'getCurrentWindowDialogId', lambda: st.modal, raising=False)
    def visible(key):
        if key.startswith('Window.IsActive(videos)'):
            return st.window == 10025 and not st.scrolling and not st.updating
        return any(condition in st.hidden for condition in key.split(' | '))
    monkeypatch.setattr(xbmc, 'getCondVisibility', visible)
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: st.aborted))
    monkeypatch.setattr(xbmc, 'executebuiltin', st.commands.append)
    monkeypatch.setattr(xbmcplugin, 'endOfDirectory', lambda h, **kw: st.done.append(kw))
    monkeypatch.setattr(xbmcplugin, 'addDirectoryItems', lambda h, rows, n: st.next_probe if not rows else pytest.fail('extra submission'))
    monkeypatch.setattr(ui, 'setContent', lambda *_: None)
    monkeypatch.setattr(ui, 'setPluginCategory', lambda *_: None)
    monkeypatch.setattr(ui, 'translation', str)
    monkeypatch.setattr(ui, 'make_list_item', Card)
    monkeypatch.setattr(ui, 'end_of_directory', lambda **kw: st.done.append(kw))
    monkeypatch.setattr(ui, 'apply_section_view', lambda *_a, **_kw: st.views.append(st.window))
    monkeypatch.setattr(frontend_metadata, 'apply', lambda *_a, **_kw: st.before_item())
    monkeypatch.setattr(emby_dynamic, 'time', SimpleNamespace(monotonic=lambda: st.now))

    def post(rows):
        st.submitted += 1
        st.rows.extend(rows)
        return st.submitted_hook()
    monkeypatch.setattr(ui, 'add_directory_items_batch', post)

    def call(op, body, **kwargs):
        assert op == 'catalog_history_links' and kwargs['timeout'] <= .2
        assert kwargs['path'] == st.root / 'runtime.json' and kwargs['expected_token'] == 'f'*64
        st.reads.append(body['history_ids'])
        return dict(items=[st.links[i] for i in body['history_ids'] if i in st.links])
    st.real_call = runtime.call
    monkeypatch.setattr(runtime, 'call', call)

    def add(provider='emby', key='a', name='Server', items=None):
        source = Source(key*32, name, 'media_server', 'https://fixture.example.test', password='secret-' + key,
                        metadata=dict(schema=2 if provider == 'plex' else 1, provider=provider,
                                      server_id='srv-' + key, user_id='usr-' + key))
        with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
            store.save(source, activate_server=store.server_binding(provider)[1])
            st.sources[key] = store.source_snapshot(source.id)
        st.pages[key] = items if items is not None else [remote(name, 42)]
        return source

    def client(saved, **_):
        key = saved['user_id'][-1]
        def fetch(query, page, size, **opts):
            assert query == 'view:resume' and page == 1 and opts['display']
            st.requests.append(key)
            st.fetch_hook(key)
            items = st.pages[key]
            if isinstance(items, Exception):
                raise items
            return deepcopy(items[:size]), len(items)
        return SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext()),
                               _identity=lambda **_: None, page_rows=fetch)
    monkeypatch.setattr(emby_dynamic, 'online_client', client)

    def execute(params, handle):
        monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', str(handle), '?' + urlencode(params)])
        router.addon_router(prepare_catalog=lambda: pytest.fail('unrelated initialization'))

    def show(mode='rail', **params):
        st.rows.clear()
        st.done.clear()
        st.submitted = 0
        if mode == 'rail':
            params.setdefault('revision', st.props[REV])
            params['rail'] = 'continue_watching'
        elif mode == 'preview':
            params.update(resume_preview='true', revision=st.props[REV])
        execute(dict(action='continue_watching_menu', **params), 17)
        assert len(st.done) == 1 and st.submitted <= 1
        return [card.label for _, card, _ in st.rows]

    def fill(command=None):
        if command is None:
            command = next(c for c in reversed(st.commands) if c.startswith('RunPlugin'))
        params = values(command[len('RunPlugin('):-1])
        assert set(params) == {'action', 'ticket'} and params['action'] == 'bobbi_refresh_resume'
        before = len(st.done), st.submitted
        execute(params, -1)
        assert (len(st.done), st.submitted) == before

    st.show, st.fill, st.add, st.execute = show, fill, add, execute
    assert st.history.set_key('jt:lfh', {'local': ordinary()})
    return st


def test_cold_home_does_no_network_and_hot_home_combines_three_servers_and_original_actions(scene):
    st = scene
    st.add(items=[remote('Emby', 42, BASE + 200)])
    st.add('jellyfin', 'b', items=[remote('Jellyfin', 43, BASE + 150)])
    st.add('plex', 'c', items=[remote('Plex', 44, BASE - 100)])
    assert st.show() == ['Local'] and not st.requests
    assert st.done == [dict(cache=False)] and not st.views
    assert st.show() == ['Local'] and len(st.commands) == 1
    st.fill()
    assert st.requests == ['a', 'b', 'c']
    assert st.props[REV] == '8' and st.props[SERVER] == '3'
    assert st.show() == ['Emby', 'Jellyfin', 'Local', 'Plex']
    assert st.submitted == 1 and len(st.commands) == 1
    first, second, local, last = st.rows
    for row, key in ((first, 'a'), (second, 'b'), (last, 'c')):
        url, card, folder = row
        params = values(url)
        assert not folder and urlsplit(url).netloc == 'plugin.video.bobbi.library'
        assert params['source'] == key*32 and params['revision'] == st.sources[key][1]
        assert params['resume_mode'] == 'resume' and params['action'] == 'emby_play'
        assert len(params['resume_cut']) == 64 and 'version1' not in url
        assert card.props['PercentPlayed'] == '42' and card.props['Bobbi.Resume.State'] == 'ready'
        assert 'secret-' not in url and 'position' not in url
    assert values(local[0])['action'] == 'play_media' and local[1].props['PercentPlayed'] == '30'
    raw = (st.root / 'emby_resume.cache').read_bytes()
    assert b'LastPlayedDate' in raw and b'ProviderIds' in raw
    assert b'secret-' not in raw and b'private' not in raw and b'do-not-save' not in raw
    assert st.show('preview') == ['Emby'] and not st.views
    st.fill(st.commands[0])
    assert len(st.requests) == 3 and st.props[REV] == '8'


def test_duplicate_winner_never_borrows_progress_and_episode_ids_are_distinct(scene):
    st = scene
    records = {'old': ordinary('Old duplicate', 91, BASE - 1, 1, 71),
               'new': ordinary('Local newer', 91, BASE + 2, 2, 11),
               'movie': ordinary('Same name', 91, BASE - 4)}
    assert st.history.set_key('jt:lfh', records)
    episode_id = remote('Same name', None, BASE + 8, 1, entry='withoutSeriesId')
    episode_id['ProviderIds'] = {'Tmdb': '91'}
    st.add(items=[remote('Remote newer', 91, BASE + 1, 1, 59, 'E1'),
                  remote('Remote older', 91, BASE, 2, 87, 'E2'), episode_id,
                  remote('Same name', None, BASE - 2, entry='withoutEvidence')])
    st.show()
    st.fill()
    assert st.show() == ['Same name', 'Local newer', 'Remote newer', 'Same name', 'Same name']
    assert [row[1].props['PercentPlayed'] for row in st.rows] == ['42', '11', '59', '42', '30']
    assert values(st.rows[2][0])['id'] == 'E1' and values(st.rows[1][0])['action'] == 'play_media'
    assert st.history.get_key('jt:lfh') == records


@pytest.mark.parametrize('kind', ['local', 'server'])
def test_hidden_branch_never_touches_its_store_and_old_urls_cannot_reenable_it(scene, monkeypatch, kind):
    st = scene
    st.add()
    if kind == 'local':
        monkeypatch.setattr(ui, 'PickleDatabase', lambda: pytest.fail('hidden local history read'))
        st.show(local_resume='0')
        st.fill()
        assert st.show(local_resume='0') == ['Server']
        st.hidden.add('Skin.HasSetting(BobbiHideRail_continue_watching)')
        assert st.show() == ['Server']
    else:
        monkeypatch.setattr(emby_dynamic, 'ResumePage', lambda *_: pytest.fail('hidden server opened'))
        assert st.show(server_resume='0') == ['Local']
        st.hidden.add('Skin.HasSetting(BobbiHideRail_emby_resume)')
        assert st.show() == ['Local'] and not st.requests and not st.commands


@pytest.mark.parametrize('change', ['exit', 'abort', 'server_revision', 'row_revision', 'hidden', 'profile', 'account', 'runtime'])
def test_late_fill_cannot_publish_after_owner_or_authority_changes(scene, change):
    st = scene
    st.add()
    original = st.root
    def revoke(key):
        if change == 'exit':
            st.window = 10025
        elif change == 'abort':
            st.aborted = True
        elif change == 'server_revision':
            st.props[SERVER] = '99'
        elif change == 'row_revision':
            st.props[REV] = '99'
        elif change == 'hidden':
            st.hidden.add('Skin.HasSetting(BobbiHideRail_emby_resume)')
        elif change == 'profile':
            st.root = original / 'other'
        elif change == 'account':
            with closing(Registry(original / 'libraries.sqlite3')) as store:
                store.remove(key*32)
        elif change == 'runtime':
            (original / 'runtime.json').write_text(json.dumps(dict(port=12345, token='d'*64)))
    st.fetch_hook = revoke
    assert st.show() == ['Local']
    st.fill()
    assert not (original / 'emby_resume.cache').exists()
    assert st.props[REV] == ('99' if change == 'row_revision' else '7')
    assert len(st.commands) == 1


def test_failed_origin_does_not_remove_local_or_another_server_and_partial_ttl_is_short(scene):
    st = scene
    st.add(items=OSError('offline'))
    st.add('jellyfin', 'b', items=[remote('Other', 83)])
    assert st.show() == ['Local']
    st.fill()
    assert st.show() == ['Other', 'Local']
    st.now += 5.1
    assert st.show() == ['Local']
    st.pages['a'] = [remote('Restored', 77, BASE + 101)]
    st.fill()
    assert st.show() == ['Restored', 'Other', 'Local']
    st.now += 24
    assert st.show() == ['Restored', 'Other', 'Local']
    st.now += 1.1
    assert st.show() == ['Local']
    assert len(st.requests) == 4


def test_real_pagination_merges_before_slicing_and_retains_only_explicit_filters(scene):
    st = scene
    assert st.history.set_key('jt:lfh', {str(i): ordinary('Local %s' % i, 1+i, BASE-i) for i in range(21)})
    st.add(items=[remote('Winning cut', 6), remote('New work', 100, BASE-5, entry='other')])
    st.show()
    st.fill()
    first = st.show('directory')
    assert first[0] == 'Winning cut' and 'Local 5' not in first and 'New work' in first
    assert len(first) == 11 and values(st.rows[-1][0])['page'] == '2'
    assert len(st.show('directory', page=2)) == 11
    assert st.show('directory', page=3) == ['Local 19', 'Local 20']
    assert st.show('directory', server_resume='0')[0] == 'Local 0'
    assert values(st.rows[-1][0])['server_resume'] == '0'
    assert len(st.requests) == 1


@pytest.mark.parametrize('change', ['back', 'account', 'profile', 'row_revision', 'rejected'])
def test_last_boundary_rechecks_during_local_render_and_never_replays(scene, change, monkeypatch):
    import xbmc
    st = scene
    st.add()
    st.show()
    st.fill()
    reasons = []
    monkeypatch.setattr(xbmc, 'log', lambda line, level: reasons.append(line) if 'RESUME_DIRECTORY_' in line else None)
    def revoke():
        if change == 'back':
            st.next_probe = False
        elif change == 'account':
            with closing(Registry(st.root / 'libraries.sqlite3')) as store:
                store.remove('a'*32)
        elif change == 'profile':
            st.root = st.root / 'switched'
        elif change == 'row_revision':
            st.props[REV] = '8-new'
        else:
            st.submitted_hook = lambda: False
    st.before_item = revoke
    st.show()
    assert st.submitted == (1 if change == 'rejected' else 0)
    assert st.done == [dict(succeeded=False, cacheToDisc=False)] and len(st.commands) == 1
    expected = dict(back='REJECTED', account='SERVER', profile='PROFILE', row_revision='REVISION', rejected='REJECTED')
    assert reasons == ['[bobbi] RESUME_DIRECTORY_' + expected[change]]


def file_record(st, account, item, *, at=BASE + 30, title='Private.mkv', server=''):
    ref = from_selected(account, dict(file_id=item, name=title, size=100, directory=False, server_id=server),
                        'private-parent')
    record = dict(version=1, id=ref['id'], file_ref=ref, position=73., duration=100., completion_reason='STOP',
                  updated_at=at, generation=1, sequence=2, session_id='f'*32)
    st.props[Rail.account_key(account['provider'])] = opaque(account['account_id'])
    assert st.history.set_key(KEY, {ref['id']: record})
    return record


@pytest.mark.parametrize('provider', ['emby', 'jellyfin', 'plex'])
def test_exact_file_and_single_server_cut_merge_without_tmdb_but_never_across_accounts_or_cuts(scene, provider):
    st = scene
    source = st.add(provider, items=[remote('Winning remote', entry='same', cut='v1'),
                                     remote('Another cut', entry='same', cut='v2')])
    st.add(provider, 'b', items=[remote('Different account', entry='same', cut='v1')])
    account = Accounts._scope(*st.sources['a'])
    file_record(st, account, file_id('same', 'media' if provider == 'plex' else 'v1', 'v1'),
                server=source.metadata['server_id'])
    assert st.show() == ['Private.mkv', 'Local']
    st.fill()
    assert st.show() == ['Different account', 'Winning remote', 'Another cut', 'Local']
    assert all(row[1].props['PercentPlayed'] == '42' for row in st.rows[:3])
    assert st.show(server_resume='0') == ['Local']


@pytest.mark.parametrize('state,expected', [('confirmed', 1), ('auto_matched', 1), ('proposed', 2)])
def test_catalog_file_evidence_requires_a_trusted_match_and_the_winner_keeps_its_playback_route(scene, state, expected):
    st = scene
    account = dict(provider='quark', account_id='quark:' + 'b'*64, epoch=7, authenticated=True)
    record = file_record(st, account, 'opaque')
    st.links[record['id']] = dict(entity_id=record['id'], expected=account, parent_entity_id='a'*64,
                                  media_kind='movie', metadata_key='tmdb:movie:41', review_state=state)
    assert len(st.show()) == expected
    url, item, folder = st.rows[0]
    assert not folder and values(url) == dict(action='pan_history_play', history_id=record['id'])
    assert item.props['PercentPlayed'] == '73' and 'Bobbi.Catalog.Variants' in item.props
    assert 'private-parent' not in url and 'Private.mkv' not in url
    assert st.reads == [[record['id']]]


def test_owner_revoked_during_file_description_cannot_publish_private_artwork(scene, monkeypatch):
    st = scene
    account = dict(provider='quark', account_id='quark:' + 'b'*64, epoch=7, authenticated=True)
    file_record(st, account, 'opaque')
    def change(*_a, **_kw):
        st.props[Rail.account_key('quark')] = ''
        return {'items': []}
    monkeypatch.setattr(runtime, 'call', change)
    assert st.show() == [] and st.done == [dict(succeeded=False, cacheToDisc=False)]


def test_real_bound_host_protocol_can_join_an_indexed_file_to_its_work(scene, monkeypatch):
    st = scene
    monkeypatch.setattr(runtime, 'call', st.real_call)
    account = dict(provider='quark', account_id='quark:' + 'b'*64, epoch=7, authenticated=True)
    record = file_record(st, account, 'opaque')
    def dispatch(action, body):
        st.reads.append((action, body))
        return dict(items=[dict(entity_id=record['id'], expected=account, parent_entity_id='a'*64,
                                media_kind='movie', metadata_key='tmdb:movie:41', review_state='confirmed')])
    with closing(runtime.Runtime(dispatch, st.root / 'runtime.json')) as server:
        server.start()
        assert st.show() == ['Private.mkv']
        assert st.reads == [('catalog_history_links', {'history_ids': [record['id']]})]
        assert 'Bobbi.Catalog.Variants' in st.rows[0][1].props


def test_concurrent_refresh_during_fill_does_not_replace_the_cache_ticket_or_enqueue_another_request(scene):
    st = scene
    st.add()
    def repeat(_):
        assert st.show() == ['Local'] and len(st.commands) == 1
        st.fill(st.commands[0])  # Already running: this replay has no admission.
    st.fetch_hook = repeat
    st.show()
    st.fill()
    assert st.requests == ['a'] and st.show() == ['Server', 'Local'] and len(st.commands) == 1


def test_one_corrupt_server_cannot_poison_healthy_cached_rows(scene):
    st = scene
    st.add(items=[remote('https://unsafe.example/token=foo', 56)])
    st.add('jellyfin', 'b', items=[remote('Available', 34)])
    st.show()
    st.fill()
    assert st.show() == ['Available', 'Local']
    assert b'unsafe.example' not in (st.root/'emby_resume.cache').read_bytes()


def test_only_the_winning_preview_row_creates_a_kodi_server_card(scene, monkeypatch):
    st = scene
    st.add(items=[remote('Choice ' + str(i), i + 100, BASE + i, entry='i' + str(i)) for i in range(20)])
    rendered = []
    original = emby_dynamic._home_card
    def one(row, *args, **kwargs):
        rendered.append(row['Id'])
        return original(row, *args, **kwargs)
    monkeypatch.setattr(emby_dynamic, '_home_card', one)
    st.show('preview')
    st.fill()
    assert not rendered
    assert st.show('preview') == ['Choice 19'] and rendered == ['i19']
    assert st.rows[0][1].props['node.visible'] == 'String.IsEqual(Window(Home).Property(Bobbi.Rail.Revision.emby_resume),3)'


def test_remote_change_invalidates_only_the_old_snapshot_before_the_next_warm(scene):
    st = scene
    st.add()
    st.show()
    st.fill()
    assert st.show() == ['Server', 'Local']
    st.props[SERVER] = '4'
    st.props[REV] = '9'
    st.pages['a'] = [remote('Updated', 42)]
    assert st.show() == ['Local'] and st.requests == ['a']
    st.fill()
    assert st.show() == ['Updated', 'Local'] and st.requests == ['a', 'a']
    assert st.props[SERVER] == '4' and st.props[REV] == '10'


def test_direction_keys_during_background_fetch_retain_the_new_selection(scene):
    st = scene
    st.add()
    st.props['BobbiRail'] = '9810'
    st.fetch_hook = lambda _: st.props.update(BobbiRail='9840')
    st.show()
    st.fill()
    assert st.props['BobbiRail'] == '9840' and st.props[REV] == '8'
    assert not any('SetFocus' in cmd or 'Refresh' in cmd for cmd in st.commands)
    assert st.show() == ['Server', 'Local']


def test_stale_or_forged_warm_call_cannot_start_http(scene):
    st = scene
    st.add()
    fake = 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_refresh_resume&ticket='+'c'*32+')'
    st.fill(fake)
    st.show()
    st.fill(fake)
    st.window = 10025
    st.fill()
    assert st.requests == [] and st.props[REV] == '7'
    st.window = 10000
    st.show()
    assert len(st.commands) == 2
    st.fill()
    assert st.show() == ['Server', 'Local']


def test_registration_between_the_first_lookup_and_the_startup_marker_cannot_lose_the_wakeup(scene):
    st = scene
    st.add()
    (st.root / 'runtime.json').unlink()
    def publish(key, value):
        if key == Rail.RESUME_BOOT and value:
            (st.root / 'runtime.json').write_text(json.dumps(dict(port=12345, token='a'*64)))
        st.props[key] = value
    st.home.setProperty = publish
    assert st.show() == ['Local'] and len(st.commands) == 1
    assert not st.props[Rail.RESUME_BOOT]
    st.fill()
    assert st.show() == ['Server', 'Local'] and len(st.commands) == 1


def test_reused_profile_waits_for_host_registration_once_then_rereads_the_current_scope(scene):
    from lib.cinema.focus_anchor import HomeRailLifecycle
    st = scene
    st.add()
    (st.root / 'runtime.json').unlink()
    assert st.show() == ['Local'] and not st.commands
    (st.root / 'runtime.json').write_text(json.dumps(dict(port=12345, token='b'*64)))
    owner = SimpleNamespace(root=st.root, accounts=SimpleNamespace(subscribe=lambda _: lambda: None))
    with closing(HomeRailLifecycle(owner, st.home)):
        assert st.props[REV] == '8' and not st.props[Rail.RESUME_BOOT]
    with closing(HomeRailLifecycle(owner, st.home)):
        assert st.props[REV] == '8'
    st.show()
    st.fill()
    assert st.show() == ['Server', 'Local']


@pytest.mark.parametrize('empty', [True, False])
def test_empty_or_failed_server_keeps_local_without_revision_feedback(scene, empty):
    st = scene
    st.add(items=[] if empty else OSError('offline'))
    assert st.show() == ['Local']
    st.fill()
    assert st.props[REV] == '7' and st.props[SERVER] == '3'
    assert len(st.commands) == 1 and st.show() == ['Local']
    assert len(st.commands) == 1
    st.props[REV] = '8'  # Explicit retry can bypass a failed request's brief cooldown.
    assert st.show() == ['Local'] and len(st.commands) == (1 if empty else 2)


def test_no_server_or_no_host_performs_no_foreground_network_and_old_revision_is_rejected(scene):
    st = scene
    assert st.show() == ['Local'] and not st.commands
    assert st.show(revision='6') == [] and st.done == [dict(succeeded=False, cacheToDisc=False)]
    st.add()
    (st.root/'runtime.json').unlink()
    assert st.show() == ['Local'] and not st.commands and st.props[Rail.RESUME_BOOT]
    assert not st.requests and ui.has_continue_watching_items()


@pytest.mark.parametrize('prior', ['', '4'])
def test_reentering_cinema_publishes_accounts_before_the_first_two_home_requests(scene, monkeypatch, prior):
    import xbmcplugin
    from contextlib import ExitStack
    from lib import portable_runtime
    from lib.services.widget_refresh import WidgetRefreshService
    from bobbi_platform.account_manager import AccountManager
    from bobbi_platform.pan_accounts import PanAccounts
    from bobbi_platform.pan_115_accounts import Accounts as UnifiedAccounts

    st = scene
    recent = Rail.revision_key('emby_recent')
    st.props[REV] = st.props[recent] = prior
    st.add(items=[])
    legacy, servers = AccountManager(st.root/'legacy.json'), Accounts(st.root)
    unified = UnifiedAccounts(PanAccounts(st.root/'pans.json', {}), legacy, servers)
    assert unified.snapshot('emby')['authenticated']
    host = SimpleNamespace(root=st.root, plugin_root=st.root, accounts=legacy, report=pytest.fail,
                           pans=SimpleNamespace(accounts=unified), check_profile=lambda: True)
    launched, recent_rows = {}, []
    def startup(service):
        # Run the real release point before the owner's next periodic tick.
        service._prime_shelves()
        launched.update(st.props)
    monkeypatch.setattr(WidgetRefreshService, 'start', startup)
    def fetch(query, *args, **kwargs):
        assert query == 'view:recent'
        return [remote('New arrival', 42)], 1
    monkeypatch.setattr(emby_dynamic, 'online_client', lambda *_: SimpleNamespace(
        session=SimpleNamespace(budget=lambda _: nullcontext()), _identity=lambda **_: None, page_rows=fetch))
    monkeypatch.setattr(xbmcplugin, 'addDirectoryItems', lambda h, rows, n: recent_rows.extend(rows) or True)
    monitor = SimpleNamespace(abortRequested=lambda: False)
    with ExitStack() as visit:
        owner = portable_runtime._open_home(host, visit, monitor, SimpleNamespace(isPlayingVideo=lambda: False))
        assert owner and launched[Rail.READY] == 'local'
        read = ui._history_snapshot
        def tick_during_load(database):
            history = read(database)
            owner.tick()
            return history
        monkeypatch.setattr(ui, '_history_snapshot', tick_during_load)
        st.show(revision=launched[REV])
        query = urlencode(dict(action='emby_rail', section='recent', rail='emby_recent', revision=launched[recent]))
        monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '18', '?' + query])
        router.addon_router()
        assert [entry.get('succeeded', True) for entry in st.done] == [True, True]
        assert st.submitted == 1 and len(recent_rows) == 1
        assert launched[Rail.scope_key('emby')] and launched[Rail.account_key('emby')]
        assert launched[REV] == st.props[REV] == launched[recent] == st.props[recent] == str(int(prior or 0) + 1)
        # A real account change during this same visit still revokes immediately.
        with closing(Registry(servers.path)) as store:
            store.remove('a' * 32)
        servers.snapshot('emby')
        assert not st.props[Rail.scope_key('emby')] and not st.props[Rail.account_key('emby')]
        owner.tick()
        assert st.props[REV] == st.props[recent] == str(int(prior or 0) + 2)
    assert not st.props[Rail.READY] and not st.props[Rail.PUBLIC_VISIT]


@pytest.mark.parametrize('phase', ['read', 'submit'])
@pytest.mark.parametrize('cache', ['cold', 'hot'])
@pytest.mark.parametrize('hold', ['loading', 'handoff'])
def test_first_home_load_after_eof_settles_before_its_history_refresh(scene, monkeypatch, phase, cache, hold):
    import xbmc
    from lib.services.widget_refresh import WidgetRefreshService
    st = scene
    st.props[REV] = ''
    st.add(items=[])
    previous = ordinary(percent=100 * 120 / 1440)
    assert st.history.set_key('jt:lfh', {'local': previous})
    session = SimpleNamespace(handoff_pending=False)
    host = SimpleNamespace(plugin_root=st.root, playback=SimpleNamespace(session=session))
    refresh = WidgetRefreshService(host=host, window=st.home, seed_initial=True)
    refresh.refresh_dependencies()
    refresh.tick()
    assert st.show() == ['Local'] and not st.props[REV]
    if cache == 'hot':
        st.fill()
    st.commands.clear()
    st.requests.clear()

    # Local sampling pauses during playback. Home's first URL has revision=,
    # while its next sample observes the just-written terminal record.
    final = dict(previous, completed=True, terminal_reason='NATURAL_EOF', progress=100)
    assert st.history.set_key('jt:lfh', {'local': final})
    refresh.refresh_dependencies()
    visible = xbmc.getCondVisibility
    busy = 'Window.IsActive(home) + Container(9810).IsUpdating'
    session.handoff_pending = hold == 'handoff'
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda key: (hold == 'loading' and key == busy) or visible(key))
    if phase == 'read':
        read = ui._history_snapshot
        def sample(database):
            result = read(database)
            refresh.tick()
            return result
        monkeypatch.setattr(ui, '_history_snapshot', sample)
    else:
        st.submitted_hook = refresh.tick

    st.show(revision='')
    assert st.done == [dict(cache=False)] and st.submitted == 1
    assert st.rows[0][1].props['Bobbi.Resume.State'] == 'empty'
    assert not st.props[REV] and not st.views and not st.requests
    session.handoff_pending = False
    monkeypatch.setattr(xbmc, 'getCondVisibility', visible)
    refresh.tick()
    refresh.tick()
    assert st.props[REV] == '1'
    st.show()
    assert st.done == [dict(cache=False)] and st.rows[0][1].props['Bobbi.Resume.State'] == 'empty'
    assert st.history.get_key('jt:lfh') == {'local': final}


@pytest.mark.parametrize('event', ['read_failure', 'cancelled', 'profile', 'server', 'hidden'])
@pytest.mark.parametrize('handoff', [False, True])
def test_loading_home_with_pending_history_still_reports_failures_and_revocations(scene, monkeypatch, event, handoff):
    from lib.services.widget_refresh import WidgetRefreshService
    st = scene
    st.add(items=[])
    if not handoff:
        st.hidden.add('Window.IsActive(home) + Container(9810).IsUpdating')
    root = st.root
    host = SimpleNamespace(check_profile=lambda: st.root == root,
                           playback=SimpleNamespace(session=SimpleNamespace(handoff_pending=handoff)))
    refresh = WidgetRefreshService(host=host, window=st.home)
    refresh._offer({'continue_watching': 'changed'})
    def change(database):
        if event == 'server':
            refresh._offer({'emby_resume': 'revoked'})
        refresh.tick()
        if event == 'read_failure':
            raise OSError('unavailable')
        if event == 'cancelled':
            st.next_probe = False
        if event == 'profile':
            st.root = root / 'other'
        if event == 'hidden':
            st.hidden.add('Skin.HasSetting(BobbiHideRail_continue_watching)')
        return {}, []
    monkeypatch.setattr(ui, '_history_snapshot', change)
    st.show()
    if event == 'read_failure':
        assert st.done == [dict(cache=False)] and st.submitted == 1
        assert st.rows[0][1].props['Bobbi.Resume.State'] == 'error'
        assert st.rows[0][1].props['Bobbi.Resume.Action'] == 'retry'
    else:
        assert st.done == [dict(succeeded=False, cacheToDisc=False)]
        assert not st.submitted and not st.commands and not st.requests


@pytest.mark.parametrize('change', ['stop', 'server', 'relogin', 'back'])
def test_stop_does_not_eject_the_foreground_continue_directory(scene, change, monkeypatch):
    from lib.services import widget_refresh
    st = scene
    st.window, st.modal = 10025, 10138
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu'
    account = dict(provider='115', account_id='115:' + 'a' * 64, epoch=1, authenticated=True)
    row = file_record(st, account, 'file_1')
    refresh = widget_refresh.WidgetRefreshService(window=st.home)
    now = [10.]
    monkeypatch.setattr(widget_refresh, 'monotonic', lambda: now[0])
    before = st.props[REV]
    refresh._offer({'continue_watching': 'progress'})
    refresh.tick()

    def stopped():
        assert st.history.set_key(KEY, {row['id']: dict(row, position=76., sequence=3)})
        refresh._offer({'continue_watching': 'latest'})
        if change == 'server':
            refresh._offer({'emby_resume': 'revoked'})
        elif change == 'relogin':
            # Same account hash after logging back in. Its old request still expires.
            st.props[REV] = str(int(before) + 1)
        elif change == 'back':
            st.window = 10000
        now[0] += refresh.interval
        refresh.tick()
        return True

    st.submitted_hook = stopped
    st.show('directory')
    if change != 'stop':
        assert st.done == [dict(succeeded=False, cacheToDisc=False)]
        return
    assert st.done == [dict(cache=False)] and st.submitted == 1
    assert any(values(url).get('history_id') == row['id'] for url, *_ in st.rows)
    assert st.props[REV] == before
    st.window, st.folder = 10000, ''
    refresh.tick()
    assert st.props[REV] == str(int(before) + 1) and refresh.pending is None


@pytest.mark.parametrize('arrival', ['same_page', 'new_page', 'exit', 'back_after_arrival'])
def test_local_history_directory_still_belongs_to_its_original_visit(scene, arrival):
    st = scene
    st.window = 10025
    parent = 'plugin://plugin.video.bobbi/?action=personal_catalog'
    st.folder = parent
    target = 'plugin://plugin.video.bobbi/?action=continue_watching_menu&page=1'
    def navigate():
        st.folder = target
        if arrival == 'new_page':
            st.folder = target.replace('page=1', 'page=2')
        elif arrival == 'exit':
            st.window = 10000
        elif arrival == 'back_after_arrival':
            st.submitted_hook = lambda: setattr(st, 'folder', parent)
    st.before_item = navigate
    st.show('directory')
    if arrival == 'same_page':
        assert st.done == [dict(cache=False)] and st.views == [10025]
    else:
        assert st.submitted == (1 if arrival == 'back_after_arrival' else 0)
        assert st.done == [dict(succeeded=False, cacheToDisc=False)]
        assert not st.commands and not st.views and not st.requests


@pytest.mark.parametrize('server', [False, True])
def test_replacement_during_history_read_cannot_become_the_new_owner(scene, monkeypatch, server):
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=personal_catalog'
    if server:
        st.add()
    read = ui._history_snapshot
    def switch(*args):
        st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu&page=3'
        return read(*args)
    monkeypatch.setattr(ui, '_history_snapshot', switch)
    st.show('directory')
    assert not st.submitted and not st.commands and not st.views
    assert st.done == [dict(succeeded=False, cacheToDisc=False)]


def test_observed_replacement_stays_invalid_if_the_original_window_returns(scene, monkeypatch):
    import xbmc
    from lib.cinema.resume_timeline import ResumeListing
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu'
    def forbidden(*args, **kwargs):
        pytest.fail('the old visit must never publish')
    def broken_log(*args):
        raise RuntimeError('logging unavailable during shutdown')
    monkeypatch.setattr(xbmc, 'log', broken_log)
    with closing(ResumeListing({}, 17, forbidden, forbidden)) as listing:
        assert listing.current()
        st.window = 10000
        assert not listing.current()
        st.window = 10025
        assert not listing.current() and not listing.publish([])
    assert st.done == [dict(succeeded=False, cacheToDisc=False)]


def test_first_page_keeps_local_selection_until_the_next_visit(scene):
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu&page=1'
    st.add()
    assert st.show('directory') == ['Local']
    original = list(st.rows)
    st.fill()
    assert st.rows == original and len(st.commands) == 1
    assert st.props[REV] == '8' and st.props[SERVER] == '3'
    assert st.show('directory') == ['Server', 'Local']
    assert st.requests == ['a']


@pytest.mark.parametrize('arrival', ['same_page', 'different_page', 'back_after_arrival'])
def test_getdirectory_handoff_accepts_only_the_requested_page_and_never_the_previous_folder(scene, arrival):
    st = scene
    st.window = 10025
    parent = 'plugin://plugin.video.bobbi/?action=personal_catalog'
    st.folder = parent
    st.add()
    st.show('directory', page=2)
    st.folder = ('plugin://plugin.video.bobbi/?action=continue_watching_menu&page='
                 + ('3' if arrival == 'different_page' else '2'))
    if arrival == 'back_after_arrival':
        st.fetch_hook = lambda _: setattr(st, 'folder', parent)
    st.fill()
    assert st.requests == ([] if arrival == 'different_page' else ['a'])
    assert len(st.commands) == 1
    assert st.props[REV] == ('8' if arrival == 'same_page' else '7')
    assert (st.root / 'emby_resume.cache').exists() is (arrival == 'same_page')


def test_duplicate_titles_and_untrustworthy_episode_ids_keep_distinct_records(scene):
    st = scene
    a = remote('Same', 91, episode=1)
    a['SeriesProviderIds']['tmdb'] = '92'
    b = remote('Same', 91, episode=1, entry='i2')
    c = remote('Same', 91, episode=1, entry='i3')
    c.pop('ParentIndexNumber')
    st.add(items=[a, b, c])
    st.show()
    st.fill()
    assert st.show() == ['Same', 'Same', 'Same', 'Local']
    assert [values(row[0])['id'] for row in st.rows[:3]] == ['i1', 'i2', 'i3']


def test_first_empty_server_snapshot_opens_the_library_without_waiting_or_readding(scene):
    st = scene
    st.history.set_key('jt:lfh', {})
    st.add(items=[])
    st.show()
    url, card, folder = st.rows[0]
    assert folder and url == 'plugin://plugin.video.bobbi.library/'
    assert card.props['Bobbi.Resume.Action'] == 'library'
    st.fill()
    assert st.props[REV] == '7' and st.requests == ['a']
    st.show()
    assert st.rows[0][1].props['Bobbi.Resume.Action'] == 'library'
    assert len(st.commands) == 1


@pytest.mark.parametrize('warm', [True, False])
def test_cold_directory_offers_server_progress_before_or_after_the_worker(scene, monkeypatch, warm):
    import xbmcplugin
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu'
    st.history.set_key('jt:lfh', {})
    st.add()
    assert len(st.show('directory')) == 1 and not st.requests
    url, item, folder = st.rows[0]
    assert folder and item.props['IsPlayable'] == 'false' and item.label
    assert values(url) == dict(action='emby_rail', section='resume', rail='emby_resume', revision='3')
    if warm:
        st.fill()
    rows = []
    monkeypatch.setattr(xbmcplugin, 'addDirectoryItems', lambda handle, batch, count: rows.extend(batch) or True)
    st.execute(values(url), 18)
    assert [card.label for _, card, _ in rows] == ['Server']
    assert st.done[-1] == dict(succeeded=True, cacheToDisc=False)
    st.folder = url
    st.fill()  # A queued or replayed worker cannot take over the new page.
    assert st.requests == ['a'] and len(st.commands) == 1


def test_cold_server_does_not_hide_a_local_read_error(scene, monkeypatch):
    import xbmc, xbmcplugin
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu'
    st.add()
    props = {}
    def broken(_):
        raise OSError('unavailable')
    monkeypatch.setattr(ui, '_history_snapshot', broken)
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(xbmcplugin, 'setProperty', lambda _, k, v: props.update({k: v}))
    assert st.show('directory') == [] and not st.requests
    assert props['Bobbi.Search.State'] == 'history_error'
    st.fill()
    assert st.show('directory') == ['Server'] and len(st.commands) == 1


def test_empty_fill_returns_to_normal_empty_state_on_next_visit(scene):
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu'
    st.history.set_key('jt:lfh', {})
    st.add(items=[])
    assert len(st.show('directory')) == 1
    assert values(st.rows[0][0])['action'] == 'emby_rail'
    st.fill()
    assert st.props[REV] == '7' and 'Container.Refresh' not in st.commands
    assert st.show('directory') == []
    assert len(st.commands) == 1 and st.requests == ['a']


@pytest.mark.parametrize('blocker,value', [
    ('modal', 10100), ('modal', 12000), ('scrolling', True), ('updating', True),
])
def test_new_cards_do_not_reload_behind_a_modal_or_move_a_browsing_list(scene, blocker, value):
    st = scene
    st.window = 10025
    st.folder = 'plugin://plugin.video.bobbi/?action=continue_watching_menu&visit=' + 'b' * 32
    st.history.set_key('jt:lfh', {})
    st.add()
    assert len(st.show('directory', visit='b' * 32)) == 1
    setattr(st, blocker, value)
    st.fill()
    assert len(st.requests) == 1 and 'Container.Refresh' not in st.commands
    assert st.props[REV] == '8'


@pytest.mark.parametrize('branch', ['continue_watching','emby_resume'])
def test_visibility_revoked_during_render_rejects_entire_foreground_delivery(scene, branch):
    st = scene
    st.add()
    st.show()
    st.fill()
    st.before_item = lambda: st.hidden.add(f'Skin.HasSetting(BobbiHideRail_{branch})')
    st.show()
    assert st.submitted == 0
    assert st.done == [dict(succeeded=False, cacheToDisc=False)] and len(st.commands) == 1
