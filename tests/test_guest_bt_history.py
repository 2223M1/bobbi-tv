"""Guest BT history through the actual writer, 9810 provider and replay handoff."""
from contextlib import closing
import importlib.util
import json
import re
import sys
from types import SimpleNamespace as NS
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

import pytest

from bobbi_platform.account_manager import AccountManager, AccountError
from bobbi_platform import playback_client
from test_accounts import credential
from test_standard_history_profile import case
from test_playback_client_torrent_tool import surface, product, entry, argv, ROOT, HASH, RID, config

RESOLVE = entry.Resolver.resolve


def plugin(name, monkeypatch):
    path = ROOT/'addons/plugin.video.bobbi'/('lib/'+name.replace('.', '/')+'.py')
    spec = importlib.util.spec_from_file_location('lib.'+name, path)
    value = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, value)
    spec.loader.exec_module(value)
    return value


@pytest.fixture
def shelf(surface, case, monkeypatch):
    from lib.cinema.focus_anchor import HomeRailLifecycle
    s = NS(root=case.root/'A', state=surface.product.state, rows=[], ends=[], notices=[], selected=0,
           actor=surface.product.actor, files=[dict(id=1, path='Alpha.mkv', length=1000000),
                                             dict(id=2, path='Beta.mkv', length=1800000)])
    xbmc, gui, kodi = (sys.modules[key] for key in ('xbmc','xbmcgui','xbmcplugin'))
    monkeypatch.setattr(gui, 'getCurrentWindowId', lambda: 10000, raising=False)
    monkeypatch.setattr(gui, 'Dialog', lambda: NS(select=lambda *_a, **_kw: s.selected), raising=False)
    monkeypatch.setattr(kodi, 'addDirectoryItems', lambda h, rows, n: not rows and not n, raising=False)
    for key in ('setContent','setPluginCategory'):
        monkeypatch.setattr(kodi, key, lambda *_: None, raising=False)
    monkeypatch.setattr(kodi, 'endOfDirectory', lambda _h, **kw: s.ends.append(kw), raising=False)
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema', raising=False)
    def item(label):
        result = gui.ListItem(label=label)
        result.addContextMenuItems = lambda items: setattr(result, 'menu', items)
        return result
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', NS(
        ADDON_PATH='', get_addon_handle=lambda: 7, make_list_item=item, translation=str, notification=s.notices.append,
        build_url=lambda name, **kw: json.dumps(dict(action=name, **kw)), add_directory_items_batch=s.rows.extend,
        end_of_directory=lambda **kw: s.ends.append(kw), apply_section_view=lambda *_a, **_kw: None,
        ADDON_VERSION='', CHANGELOG_PATH='', dialog_text=None, kodilog=None))
    monkeypatch.setitem(sys.modules, 'lib.clients.cinema_ui', NS(is_ui_action=lambda: False))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata', NS(apply=lambda *_: None))
    def resolve(data, *, playback_client):
        root, _, query = argv(request_id=data['request_id'])
        return dict(data, url=root+query)
    monkeypatch.setitem(sys.modules, 'lib.clients.stremio.playback', NS(resolve_stremio_playback_url=resolve))
    plugin('navigation', monkeypatch)
    s.view = plugin('utils.views.continue_watching', monkeypatch)
    def start(profile):
        if hasattr(s, 'home'):
            s.home.close()
        case.activate(profile)
        s.root = case.root/profile
        s.manager = AccountManager(s.root/'115-os_linux.json')
        s.actor.session.accounts = s.actor.host.accounts = s.manager
        s.actor.host.root, s.actor.host.pans = s.root, None
        s.home = HomeRailLifecycle(s.actor.host, s.state.home)
        s.home.tick()
    def save(seconds, **changes):
        file = s.files[0]
        data = dict(title='Feature', ids={'tmdb_id': 77}, mode='movie', type='Torrent', _account=s.manager.snapshot(),
            current_time=seconds, total_time=1440.021, progress=seconds*100/1440.021, completed=False,
            selection_policy='exact', resolved_backend='local_torrserver', request_id=RID,
            url='http://127.0.0.1/old', file_evidence='USER_CONFIRMED_FILE',
            info_hash=HASH, file_id=file['id'], torrent_path=file['path'], _torrent=dict(info_hash=HASH, file=file))
        data.update(changes)
        writer = case.writer()
        writer.home_history_changed = getattr(s, 'history_changed', None)
        writer.save(data)
        writer.close()
        assert not writer.failed
    def render(**params):
        s.rows.clear()
        s.ends.clear()
        s.view.show_continue_watching(params or dict(rail='continue_watching'))
        assert s.ends == [{'cache': False}]
        return s.rows
    def host_call(action, body, **kw):
        if action == 'status': return {'playback_adapter': 'standard'}
        if action == 'account_status': return s.manager.snapshot()
        return surface.call(action, body, **kw)
    monkeypatch.setattr(playback_client, 'capture', lambda: NS(host_call=host_call))
    # Exercise the real resolver and file-choice dialog. Only transport is simulated.
    backend = NS(config=config(), close=lambda: None, ready=lambda *_: None, add=lambda *_: None,
                 preload=lambda *_: None, opening_readable=lambda *_: True,
                 status=lambda *_: dict(file_stats=s.files, preloaded_bytes=100, preload_size=100),
                 stream_url=lambda digest, f: config()['endpoint']+'/stream/'+f['path']+'?link='+digest+'&index='+str(f['id'])+'&play')
    monkeypatch.setattr(entry, 'Backend', lambda *_: backend)
    monkeypatch.setattr(entry.Resolver, 'resolve', RESOLVE)
    s.start, s.save, s.render, s.opened = start, save, render, surface.opened
    start('A')
    yield s
    s.home.close()


@pytest.mark.parametrize('servers', [False, True])
def test_guest_9810_restarts_reselects_and_uses_the_latest_exact_position(shelf, servers, monkeypatch):
    s = shelf
    if servers:
        from bobbi_platform import emby_dynamic
        from bobbi_platform.libraries import Registry, Source
        monkeypatch.setattr(emby_dynamic, 'online_client', lambda *_: pytest.fail('No network for Home'))
        with closing(Registry(s.root / 'libraries.sqlite3')) as store:
            for key, provider in zip('abc', ('emby', 'jellyfin', 'plex')):
                server = Source(key*32, provider, 'media_server', 'https://fixture.invalid',
                    password='test', metadata=dict(schema=2 if provider=='plex' else 1, provider=provider,
                                                  server_id='srv-'+key, user_id='usr-'+key))
                store.save(server, activate_server=store.server_binding(provider)[1])
    s.save(83.479)
    (url, item, folder), = s.render()
    assert not folder and item.getProperty('Bobbi.Resume.State') == 'ready'
    assert 'Bobbi.Rail.Scope.bt.local)' in item.getProperty('node.visible')
    assert item.getProperty('PercentPlayed') == '6'
    key = json.loads(url)
    assert key['action'] == 'bobbi_resume_card' and 'data' not in key
    assert s.view.has_continue_watching_items()
    assert s.render(resume_preview='true')[0][0] == url
    for seconds, index in ((83.479, 0), (94, 0), (120, 1)):
        s.start('A')
        s.save(seconds)
        assert s.render()[0][0] == url
        s.selected = index
        s.view.open_resume_card(key)
        _, ok, played = s.opened[-1]
        assert ok and s.files[index]['path'] in played.path
        if index == 0:
            assert float(played.getProperty('StartPercent')) == pytest.approx(100*seconds/1440.021)
        else:
            assert not played.getProperty('StartPercent') and played.getProperty('StartOffset') == '0'
    assert len(s.opened) == 3
    assert len({item.getProperty('bobbi.standard.request') for _, _, item in s.opened}) == 3


def _stopped(s, seconds=108, **changes):
    fields = dict(url=config()['endpoint'] + '/stream/Alpha.mkv?link=' + HASH + '&index=1&play',
                  terminal_reason='STOP', lifecycle_evidence='standard-kodi-observation')
    s.save(seconds, **dict(fields, **changes))


@pytest.fixture
def direct(shelf, monkeypatch):
    s = shelf
    _stopped(s)
    (url, item, folder), = s.render()
    key = json.loads(url)['card']
    marker = item.getProperty('Bobbi.Resume.HomeBT')
    assert not folder and re.fullmatch('[a-f0-9]{64}', marker) and key == 'resume:' + marker
    s.command = dict(action='bobbi_resume_card', home_bt=marker)
    s.labels = {'Property(Bobbi.CardKey)': key, 'Property(Bobbi.Resume.HomeBT)': marker,
                'Property(Bobbi.Resume.State)': 'ready',
                'FilenameAndPath': 'plugin://plugin.video.bobbi/?action=bobbi_resume_card&' +
                                   urlencode(dict(card=key, id=77, mode='movies'))}
    s.focused = True
    xbmc = sys.modules['xbmc']
    default = xbmc.getCondVisibility
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda expr:
                        s.focused if 'Control.HasFocus(9810)' in expr else default(expr))
    monkeypatch.setattr(xbmc, 'getInfoLabel', lambda key: s.labels[key.split('ListItem.')[1]], raising=False)
    monkeypatch.setattr(s.view, 'get_addon_handle', lambda: -1)
    monkeypatch.setattr(sys.modules['lib.clients.cinema_ui'], 'is_ui_action', lambda: True)
    return s


def test_home_bt_uses_one_direct_handoff_with_the_current_verified_url(direct):
    s = direct
    _stopped(s, 145)
    s.view.open_resume_card(s.command)
    (url, item), = s.state.opened
    row = s.actor.session.current
    assert not s.opened and row['torrent_origin'] == config()['endpoint'] + '/stream/Alpha.mkv?link=' + HASH + '&index=1&play'
    assert url == row['data']['url'] and url != row['torrent_origin']
    assert re.fullmatch(r'http://127\.0\.0\.1:[0-9]+/stream/Alpha\.mkv\?link=' + HASH + '&index=1&play', url)
    saved = []
    s.actor.session.history = saved.append
    assert s.actor.session.observe(row['request_id'], url, 151, 1440.021)
    s.actor.session.retire('STOP')
    assert saved[-1]['url'] == row['torrent_origin'] and saved[-1]['current_time'] == 151
    assert item.path == url and item.getProperty('bobbi.standard.request') != RID
    assert float(item.getProperty('StartPercent')) == pytest.approx(14500 / 1440.021)
    assert not item.subs


@pytest.mark.parametrize('change', ['stale', 'focus', 'path', 'other_card', 'extra', 'malformed', 'owner', 'handle', 'changed'])
def test_home_bt_never_selects_another_item_when_the_pressed_card_is_stale(direct, monkeypatch, change):
    s = direct
    if change == 'stale':
        s.labels['Property(Bobbi.CardKey)'] = 'resume:' + '1'*64
    elif change == 'focus':
        s.focused = False
    elif change == 'path':
        s.labels['FilenameAndPath'] = 'plugin://unrelated/?action=bobbi_resume_card&card=other'
    elif change == 'other_card':
        s.labels['FilenameAndPath'] = s.labels['FilenameAndPath'].replace(s.command['home_bt'], '1' * 64)
    elif change == 'extra':
        s.command['start_over'] = 'true'
    elif change == 'malformed':
        s.command['home_bt'] = 'x' * 64
    elif change == 'owner':
        s.manager.install(credential(), s.manager.snapshot())
    elif change == 'handle':
        monkeypatch.setattr(s.view, 'get_addon_handle', lambda: 8)
    else:
        read = s.view._history_snapshot
        def move(db):
            result = read(db)
            s.labels['Property(Bobbi.Resume.HomeBT)'] = 'f' * 64
            return result
        monkeypatch.setattr(s.view, '_history_snapshot', move)
    s.view.open_resume_card(s.command)
    assert not s.state.opened and not s.opened


def test_another_torrent_sharing_the_native_filename_cancels_a_published_override(direct):
    s = direct
    other = 'e' * 40
    _stopped(s, title='Other', ids={'tmdb_id': 88}, info_hash=other,
             _torrent=dict(info_hash=other, file=s.files[0]),
             url=config()['endpoint'] + '/stream/Alpha.mkv?link=' + other + '&index=1&play')
    s.view.open_resume_card(s.command)
    assert not s.state.opened and not s.opened
    rows = s.render()
    assert len(rows) == 2 and all(not item.getProperty('Bobbi.Resume.HomeBT') for _, item, _ in rows)
    assert all(json.loads(url)['action'] == 'bobbi_resume_card' for url, _, _ in rows)


@pytest.mark.parametrize('change', [dict(terminal_reason='ERROR'), dict(lifecycle_evidence=''), dict(request_id=10**31),
    dict(_manual_subtitles=True), dict(subtitles_path=['/manual.srt']), dict(selection_policy='unknown'),
    dict(url='http://127.0.0.1:18090/stream/Alpha.mkv?link=' + HASH + '&index=2&play'),
    dict(url='http://example.invalid:18090/stream/Alpha.mkv?link=' + HASH + '&index=1&play'),
    dict(url='http://user@127.0.0.1:18090/stream/Alpha.mkv?link=' + HASH + '&index=1&play')])
def test_other_or_legacy_records_keep_the_original_activation_even_with_forged_metadata(shelf, monkeypatch, change):
    s = shelf
    _stopped(s, **change)
    def forged(item, *_):
        item.setProperty('Bobbi.Resume.HomeBT', 'abc&action=play_url')
    monkeypatch.setattr(sys.modules['lib.clients.tmdb.frontend_metadata'], 'apply', forged)
    (url, item, folder), = s.render()
    assert not folder and json.loads(url)['action'] == 'bobbi_resume_card'
    assert not item.getProperty('Bobbi.Resume.HomeBT')


def test_server_rows_cannot_supply_the_home_bt_marker(shelf):
    item = sys.modules['xbmcgui'].ListItem()
    item.setProperty('Bobbi.Resume.HomeBT', 'f' * 64)
    target = 'plugin://unrelated/?action=play'
    remote = NS(remote=True, payload=lambda: (target, item, False))
    listing = NS(local=False, page=lambda *_: [(remote, None)], delivery=NS(cancelled=lambda: False),
                 stopped=lambda: False, publish=shelf.rows.extend)
    shelf.view._render_listing(dict(rail='continue_watching'), listing)
    assert shelf.rows == [(target, item, False)] and not item.getProperty('Bobbi.Resume.HomeBT')


def test_home_9810_and_hero_have_a_single_escaped_bt_click_path():
    skin = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/Includes_Home.xml')
    action, = skin.findall(".//include[@name='HomeRailWide']/definition//control[@type='list']/onclick")
    assert action.text == ('RunPlugin($ESCINFO[ListItem.Property(Bobbi.Resume.HomeBT),'
                           'plugin://plugin.video.bobbi/?action=bobbi_resume_card&home_bt=])')
    condition = action.get('condition')
    for guard in ('Control.HasFocus(9810)', 'Control.HasFocus($PARAM[id])', '!Container(9810).IsUpdating',
                  '!Player.HasMedia', 'Bobbi.Resume.State),ready', '!String.IsEmpty(',
                  'plugin://plugin.video.bobbi/?action=bobbi_resume_card&card='):
        assert guard in condition
    assert [a.text for a in skin.findall(".//control[@id='9681']/onclick")] == [
        'SetFocus($VAR[HomeContentFocus])', 'Action(Select)']


def test_guest_card_actions_reread_history_and_do_not_expose_a_prior_request(shelf, monkeypatch):
    s = shelf
    s.save(94)
    (url, item, _), = s.render()
    commands = dict(item.menu)
    restart, switch = (json.loads(commands[k][len('RunPlugin('):-1]) for k in ('从头播放', '选择其他片源'))
    assert all(cmd.get('card') == json.loads(url)['card'] and 'data' not in cmd for cmd in (restart, switch))
    searches = []
    monkeypatch.setitem(sys.modules, 'lib.search', NS(run_search_entry=searches.append))
    s.view.open_resume_card(restart)
    assert s.opened[-1][2].getProperty('StartOffset') == '0'
    s.view.open_resume_card(switch)
    assert searches[0]['_bobbi_start_over'] and '_bobbi_resume_percent' not in searches[0]
    s.manager.install(credential(), s.manager.snapshot())
    for params in (restart, switch):
        s.view.open_resume_card(params)
    assert len(s.opened) == len(searches) == 1


def test_first_guest_stop_and_removal_update_9810_without_a_player_refresh(shelf, monkeypatch):
    from threading import Event
    from lib.services import widget_refresh
    s = shelf
    root = s.root
    monitor = NS(abortRequested=lambda: False)
    xbmc = sys.modules['xbmc']
    monkeypatch.setattr(widget_refresh, 'xbmc', xbmc)
    monkeypatch.setattr(widget_refresh, '_on_home', lambda: False)
    monkeypatch.setattr(sys.modules['lib.utils.kodi.utils'], 'get_property', lambda _: '', raising=False)
    service = widget_refresh.WidgetRefreshService(
        host=NS(plugin_root=root, check_profile=lambda: s.root == root), window=s.state.home,
        monitor=monitor, player=NS(isPlayingVideo=lambda: False), interval=60, seed_initial=True)
    s.history_changed = service.history_changed
    ready = Event()
    wait = service._wait
    def sleeping(*args, **kw):
        ready.set()
        return wait(*args, **kw)
    monkeypatch.setattr(service, '_wait', sleeping)
    def notification(command):
        assert command == 'NotifyAll(bobbi.history,BobbiHistoryChanged)'
        service.history_changed.set()
    monkeypatch.setattr(xbmc, 'executebuiltin', notification, raising=False)
    prop = 'Bobbi.Rail.Revision.continue_watching'
    prior = int(s.state.props.get(prop) or 0)
    service.start()
    try:
        assert ready.wait(2)
        ready.clear()
        s.save(120, terminal_reason='STOP')
        assert ready.wait(2)
        service.tick()
        assert s.state.props[prop] == str(prior + 1)
        (url, item, _), = s.render(rail='continue_watching', revision=s.state.props[prop])
        assert item.getProperty('PercentPlayed') == '8'
        assert 'Bobbi.Rail.Scope.bt.local)' in item.getProperty('node.visible')
        command = dict(item.menu)['从继续观看中移除']
        ready.clear()
        s.view.remove_continue_watching_item(json.loads(command[len('RunPlugin('):-1]))
        assert ready.wait(2)
        service.tick()
        assert s.state.props[prop] == str(prior + 2)
        assert s.render()[0][1].getProperty('Bobbi.Resume.State') == 'empty'
        s.view.open_resume_card(json.loads(url))
        assert not s.opened
    finally:
        service.close()


def test_login_during_metadata_render_vetoes_the_old_listing(shelf, monkeypatch):
    s = shelf
    s.save(120)
    metadata = sys.modules['lib.clients.tmdb.frontend_metadata']
    monkeypatch.setattr(metadata, 'apply', lambda *_: s.manager.install(credential(), s.manager.snapshot()))
    s.view.show_continue_watching({'rail':'continue_watching'})
    assert not s.rows and s.ends == [dict(succeeded=False, cacheToDisc=False)]


def test_guest_scope_is_never_a_115_grant_and_cannot_cross_login_or_profile(shelf, case):
    s = shelf
    s.save(94)
    guest = s.manager.snapshot()
    (url, item, _), = s.render()
    assert item.getProperty('Bobbi.Resume.State') == 'ready'
    assert 'Bobbi.Rail.Scope.115' not in item.getProperty('node.visible')
    assert not s.state.props.get('Bobbi.Rail.Scope.115') and not s.state.props.get('Bobbi.Rail.Scope.115.personal')
    with pytest.raises(AccountError):
        s.manager.credentials(guest)
    account = s.manager.install(credential(), guest)
    assert not s.view.has_continue_watching_items()
    monkey_catalog = NS(scope_key=lambda _a: 'fixture')
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, 'lib.utils.views.personal_catalog', monkey_catalog)
        s.home.tick()
        s.save(200)
        assert float(s.render()[0][1].getProperty('PercentPlayed')) == 14
        assert len(case.rows('A')) == 2
    s.manager.logout(account)
    s.home.tick()
    assert not s.view.has_continue_watching_items()
    s.view.open_resume_card(json.loads(url))
    assert not s.opened
    s.save(120)
    s.start('A')
    new = s.render()[0][0]
    assert new != url and s.manager.snapshot()['epoch'] == 2
    s.start('B')
    s.save(94)
    assert s.render()[0][0] != url
    s.view.open_resume_card(json.loads(url))
    assert not s.opened and len(case.rows('A')) == 3 and len(case.rows('B')) == 1


def test_guest_removal_requires_visible_current_snapshot(shelf, case, monkeypatch):
    s = shelf
    calls = []
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', calls.append, raising=False)
    s.save(94)
    def removal():
        menu = s.render()[0][1].menu
        cmd = next(cmd for label, cmd in menu if label == '从继续观看中移除')
        return json.loads(cmd[len('RunPlugin('):-1])
    old = removal()
    s.save(100)
    s.view.remove_continue_watching_item(old)
    assert len(case.rows('A')) == 1 and not calls
    current = removal()
    card = json.loads(s.render()[0][0])
    s.view.remove_continue_watching_item(current)
    assert calls == ['NotifyAll(bobbi.history,BobbiHistoryChanged)']
    assert not case.rows('A') and not s.view.has_continue_watching_items()
    s.view.open_resume_card(card)
    assert not s.opened


def test_guest_removal_preserves_inactive_115_and_previous_guest_records(shelf, case, monkeypatch):
    from bobbi_platform.catalog_routes import scope_key
    monkeypatch.setitem(sys.modules, 'lib.utils.views.personal_catalog', NS(scope_key=scope_key))
    def menu():
        return dict(shelf.render()[0][1].menu)
    def remove(commands):
        command = commands['从继续观看中移除']
        shelf.view.remove_continue_watching_item(json.loads(command[len('RunPlugin('):-1]))
    shelf.save(94)
    guest = menu()
    assert '清空继续观看' not in guest
    account = shelf.manager.install(credential(), shelf.manager.snapshot())
    shelf.home.tick()
    shelf.save(200)
    assert '清空继续观看' in menu()
    remove(guest)
    assert len(case.rows('A')) == 2
    shelf.manager.logout(account)
    shelf.home.tick()
    shelf.save(120)
    remove(menu())
    assert sorted(row['current_time'] for row in case.rows('A').values()) == [94, 200]


def test_damaged_bound_row_never_becomes_public(shelf, case):
    from lib.cinema.history_visibility import visible_history
    shelf.save(94)
    (key, record), = case.rows('A').items()
    record.pop('_account')
    assert not list(visible_history([(key, record)]))


def test_stale_guest_removal_cannot_delete_an_identical_snapshot_in_another_profile(shelf, case):
    shelf.save(94)
    command = dict(shelf.render()[0][1].menu)['从继续观看中移除']
    snapshot = case.rows('A')
    shelf.start('B')
    database = sys.modules['lib.db.pickle_db'].PickleDatabase(profile_root=case.root/'B')
    assert database.set_key('jt:lfh', snapshot)
    shelf.view.remove_continue_watching_item(json.loads(command[len('RunPlugin('):-1]))
    assert case.rows('A') == case.rows('B') == snapshot


def test_guest_natural_end_hides_the_finished_card_without_deleting_history(shelf, case):
    shelf.save(83.479)
    card = json.loads(shelf.render()[0][0])
    shelf.save(1440.021, completed=True, terminal_reason='NATURAL_EOF')
    assert shelf.render()[0][1].getProperty('Bobbi.Resume.State') == 'empty'
    shelf.view.open_resume_card(card)
    assert not shelf.opened and len(case.rows('A')) == 1


@pytest.mark.parametrize('mutation', [dict(_bt_history_key='x'*64), dict(file_id=True), dict(_torrent={}),
    dict(prepared_resource_id='cloud'), dict(resolved_backend='direct'), dict(_account={'authenticated': False})])
def test_unverified_guest_rows_are_hidden(shelf, case, mutation):
    from lib.cinema.history_visibility import visible_history
    shelf.save(94)
    (key, record), = case.rows('A').items()
    assert not list(visible_history([(key, dict(record, **mutation))]))
