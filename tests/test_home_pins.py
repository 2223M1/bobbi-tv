"""Profile-owned row editing, optional provider creation and old Home migrations."""
from itertools import product
from types import SimpleNamespace
from urllib.parse import parse_qs
import xml.etree.ElementTree as ET

import pytest

from test_home_slot_rails_and_capsules import ROOT, generator, _eval_var
from bobbi_platform import home_pins, home_preferences as prefs
from bobbi_platform.libraries import Registry, Source


def editor(settings, selections, chosen=None, *, current=lambda: True, writes=None):
    selections = iter(selections)
    def write(name, value=None):
        if writes is not None:
            writes.append((name, value))
        if value:
            settings[name] = value
        else:
            settings.pop(name, None)
    dialog = SimpleNamespace(select=lambda *_a, **_kw: next(selections))
    return prefs.manage_home_rails(dialog, lambda k: bool(settings.get(k)), lambda k: settings.get(k, ''),
                                   write, write, write, current, choose_pin=lambda: chosen)


@pytest.mark.parametrize('compact,first,second', tuple(product((False, True), repeat=3)))
def test_only_bound_rows_have_controls_and_native_providers(compact, first, second):
    config = dict(BobbiCompactHome=compact, BobbiPinned1=first, BobbiPinned2=second)
    home = generator.expanded_home(ROOT, (ROOT / generator.OUTPUT).read_bytes(), selected=config)
    ids = {int(c.get('id')) for c in home.iter('control') if c.get('id')}
    assert 9815 not in ids
    feeds = home.findall(".//control[@id='9000']//content")
    expected = [9810, 9825, 9830, 9840, 9850, 9860, 9820]
    expected.extend(cid for cid, enabled in ((9816, first), (9817, second)) if enabled)
    assert [feed.text for feed in feeds] == [f'$VAR[BobbiRailFeed_{cid}]' for cid in expected]
    for cid, feed in zip(expected, feeds):
        order = f'$VAR[BobbiPinOrder_{cid}]' if cid in (9816, 9817) else 'playlist'
        assert feed.attrib == dict(target='videos', limit='20', browse='never', sortby=order)
    for cid, bound in ((9816, first), (9817, second)):
        assert (cid in ids) is bound and (cid + 100 in ids) is bound
    for cid, pitch, scale in ((9810, 300 if compact else 360, 84), (9830, 180 if compact else 224, 80)):
        listing = home.find(f".//control[@id='{cid}']")
        assert listing.findtext('preloaditems') == '2'
        assert listing.find('content').get('limit') == '20'
        for layout in ('itemlayout', 'focusedlayout'):
            row = listing.find(layout)
            assert int(row.get('width')) == pitch
            assert bool(row.findall(f"control/animation[@center='0,0'][@end='{scale}']")) is compact


@pytest.mark.parametrize('slot,cid', [(1, 9816), (2, 9817)])
def test_only_an_active_home_browse_pin_retains_player_refresh(slot, cid):
    tree = ET.parse(ROOT / generator.OUTPUT)
    pin = f'BobbiPinned{slot}'
    for kind in ('library', 'drives', 'wall', 'collection', 'server', ''):
        for bound, hidden, starting in product((False, True), repeat=3):
            state = dict(strings={pin + 'Kind': kind}, starting=starting,
                         bools={pin: bound, f'BobbiHideRail_pinned_{slot}': hidden})
            feed = _eval_var(tree, f'BobbiRailFeed_{cid}', {}, state)
            order = _eval_var(tree, f'BobbiPinOrder_{cid}', {}, state)
            if bound and not hidden and not starting and kind == 'library':
                assert feed == ('plugin://plugin.video.bobbi.library/?action=home_browse'
                                f'&source=$INFO[Skin.String({pin}Query)]')
                assert order == ''
            else:
                assert order == 'playlist'


@pytest.mark.parametrize('local,server', tuple(product((False, True), repeat=2)))
def test_legacy_visibility_and_server_only_slot_survive_save(local, server):
    saved = {'BobbiRailSlot1': 'continue_watching', 'BobbiRailSlot2': 'popular_tv',
             'BobbiRailSlot3': 'emby_resume', 'BobbiHideRail_continue_watching': not local,
             'BobbiHideRail_emby_resume': not server}
    tree = ET.parse(ROOT / generator.OUTPUT)
    expressions = {e.get('name'): e.text for e in tree.findall('expression')}
    for _ in range(2):
        state = dict(counts={9810: 4, 9830: 2, 9816: 99}, bools=saved, strings=saved)
        url = _eval_var(tree, 'BobbiRailFeed_9810', expressions, state)
        order, hidden = prefs.read_home_rail_prefs(saved.get, saved.get)
        assert ('continue_watching' in hidden) is (not local and not server)
        assert bool(url) == (local or server)
        assert ('&local_resume=0' in url) is (server and not local)
        assert ('&server_resume=0' in url) is (local and not server)
        assert _eval_var(tree, 'HomeContentFocus', expressions, state) == ('9810' if local else '9830')
        assert order[0] == ('popular_tv' if server and not local else 'continue_watching')
        assert editor(saved, [len(order), len(order) + 2])  # Change density only.


def test_pin_and_density_wait_for_explicit_save_then_allow_replacement_and_removal():
    settings = {}
    first = prefs.HOME_RAIL_KEYS.index('pinned_1')
    count = len(prefs.HOME_RAIL_KEYS)
    pin = home_pins.Pin('wall', '', '影视海报库 · 最近添加')
    assert not editor(settings, [first, count, -1], pin)
    assert not settings
    assert editor(settings, [first, count, count + 2], pin)
    assert settings == {'BobbiPinned1': True, 'BobbiPinned1Kind': 'wall', 'BobbiPinned1Title': pin.title,
                        'BobbiCompactHome': True}
    next_pin = home_pins.Pin('library', 'a' * 32, '客厅')
    assert editor(settings, [first, 3, count + 2], next_pin)
    assert settings['BobbiPinned1Query'] == 'a' * 32
    assert editor(settings, [first, 4, count, count + 2])
    assert not settings


def test_profile_revocation_interrupts_pin_writes_before_the_row_becomes_visible():
    writes = []
    settings = {}
    first = prefs.HOME_RAIL_KEYS.index('pinned_1')
    assert not editor(settings, [first, len(prefs.HOME_RAIL_KEYS) + 2], home_pins.Pin('library', 'a'*32, 'USB'),
                      current=lambda: len(writes) < 2, writes=writes)
    assert writes == [('BobbiPinned1', None), ('BobbiPinned1Kind', 'library')]
    assert not settings.get('BobbiPinned1')


def test_editing_preserves_cursor_after_moving_a_bound_row_directly_to_top():
    settings = {'BobbiPinned1': True, 'BobbiPinned1Kind': 'wall', 'BobbiPinned1Title': '收藏'}
    seen = []
    def select(title, rows, **kwargs):
        if title == '收藏':
            return rows.index('移到首位')
        seen.append(kwargs['preselect'])
        if len(seen) == 1:
            return next(i for i, label in enumerate(rows) if '收藏' in label)
        assert rows[0].startswith('1. 收藏')
        return rows.index('完成并保存')
    assert prefs.manage_home_rails(SimpleNamespace(select=select), lambda key: bool(settings.get(key)),
                                   lambda key: settings.get(key, ''), settings.__setitem__, settings.__setitem__,
                                   lambda key: settings.pop(key, None), choose_pin=lambda: None)
    assert seen == [0, 0] and settings['BobbiRailSlot1'] == 'pinned_1'


def test_pure_density_edit_writes_a_single_setting_and_stale_pin_cannot_replace_another_editor():
    settings, writes = {}, []
    count = len(prefs.HOME_RAIL_KEYS)
    assert editor(settings, [count, count + 2], writes=writes)
    assert writes == [('BobbiCompactHome', True)]
    def choices():
        yield prefs.HOME_RAIL_KEYS.index('pinned_1')
        settings.update(BobbiPinned1=True, BobbiPinned1Title='保留新选择', BobbiPinned1Kind='wall')
        yield count + 2
    assert not editor(settings, choices(), home_pins.Pin('drives', '', '我的网盘'), writes=writes)
    assert writes == [('BobbiCompactHome', True)] and settings['BobbiPinned1Kind'] == 'wall'


@pytest.mark.parametrize('slot', (True, '1', 0, 2, 5, -1, 'plugin://evil/'))
def test_pin_slot_requires_a_bounded_integer_matching_the_declared_key(slot):
    spec = generator.load_spec(ROOT / generator.SPEC)
    pin = next(row for row in spec['rails'] if row['key'] == 'pinned_1')
    pin['params']['slot'] = slot
    with pytest.raises(ValueError):
        generator.validate(spec)


def choose(path, choices, text=(), active=lambda: True):
    choices, text = iter(choices), iter(text)
    dialog = SimpleNamespace(select=lambda *_: next(choices), input=lambda *a, **kw: next(text), ok=lambda *_: None)
    return home_pins.choose_pin(dialog, SimpleNamespace(root=lambda: path), active)


def test_typed_collection_and_shortcuts_need_no_registry(tmp_path):
    assert choose(tmp_path, [2]).kind == 'drives'
    assert choose(tmp_path, [3]).kind == 'wall'
    assert choose(tmp_path, [4], ['1&action=play']) is None
    pin = choose(tmp_path, [4], ['42', 'x),RunScript(bad)[COLOR red]'])
    assert pin == ('collection', '42', '电影合集 42')
    assert not list(tmp_path.iterdir())


def test_local_and_server_pins_keep_only_validated_opaque_ids(tmp_path, monkeypatch):
    from bobbi_platform import emby_dynamic
    registry = Registry(tmp_path / 'libraries.sqlite3')
    server = Source('a'*32, '客厅', 'media_server', 'https://home.example.test', password='private-session',
                    metadata={'schema': 1, 'provider': 'emby', 'server_id': 's1', 'user_id': 'u1'})
    try:
        registry.save(server, activate_emby=registry.emby_binding()[1])
        registry.save(Source('b'*32, 'USB', 'vfs', '/var/media/secret-name/'))
        called = []
        def libraries(store, source, *, current):
            assert store.read_only and source == server and current()
            called.append(True)
            return [('library_a', '精选')]
        monkeypatch.setattr(emby_dynamic, 'libraries', libraries, raising=False)
        assert choose(tmp_path, [1, 0]) == ('library', 'b'*32, 'USB')
        pin = choose(tmp_path, [0, 0, 1])
        assert parse_qs(pin.query) == dict(provider=['emby'], source=[server.id], section=['collections'])
        assert not called
        pin = choose(tmp_path, [0, 0, 2, 0])
        assert parse_qs(pin.query) == dict(provider=['emby'], source=[server.id], section=['library'], library=['library_a'])
        assert pin.title == '客厅 · 精选' and called == [True]
        assert 'private-session' not in str(pin) and 'home.example' not in str(pin)
        monkeypatch.setattr(emby_dynamic, 'libraries', lambda *_a, **_kw: [('a&action=play', 'name')])
        assert choose(tmp_path, [0, 0, 2]) is None
    finally:
        registry.close()


@pytest.mark.parametrize('kind,action', [('drives', 'home_drives'), ('library', 'home_browse'),
    ('wall', 'personal_catalog'), ('collection', 'handle_collection_details'), ('server', 'emby_rail')])
def test_generated_routes_are_closed_and_hidden_or_unbound_pins_never_fetch(kind, action):
    tree = ET.parse(ROOT / generator.OUTPUT)
    state = dict(strings={'BobbiPinned1Kind': kind}, bools={})
    feed = lambda: _eval_var(tree, 'BobbiRailFeed_9816', {}, state)
    assert not feed()
    state['bools']['BobbiPinned1'] = True
    assert feed().startswith('plugin://plugin.video.bobbi') and '?action=' + action in feed()
    if kind == 'wall':
        assert '&wall=1&mode=rail&' in feed()
    state['bools']['BobbiHideRail_pinned_1'] = True
    assert not feed()
    state['bools'].clear()
    state['bools']['BobbiPinned1'] = True
    state['strings']['BobbiPinned1Kind'] = 'plugin://evil/'
    assert not feed()


def test_first_home_waits_for_the_local_reader_with_a_bounded_fallback():
    tree = ET.parse(ROOT / generator.OUTPUT)
    feeds = [v.get('name') for v in tree.findall('variable') if v.get('name').startswith('BobbiRailFeed_')]
    assert len(feeds) == 9
    for name in feeds:
        assert not _eval_var(tree, name, {}, dict(starting=True))
    assert _eval_var(tree, 'BobbiRailFeed_9830', {}, dict(starting=False))
    timers = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/Timers.xml')
    timer = next(t for t in timers.iter('timer') if t.findtext('name') == 'bobbi_shelf_start')
    assert 'Skin.TimerElapsedSecs(bobbi_shelf_start),3' in timer.findtext('stop')
    assert timer.findtext('onstop') == 'SetProperty(Bobbi.Home.Ready,true,home)'


def test_cold_provider_release_keeps_local_handles_and_skips_hidden_recommendations():
    tree = ET.parse(ROOT / generator.OUTPUT)
    def feeds(local, **values):
        state = dict(local_only=local, bools=dict(BobbiPinned1=True, BobbiHideRail_popular_movies=True, **values),
                     strings={'BobbiPinned1Kind': 'wall'})
        return {cid: _eval_var(tree, f'BobbiRailFeed_{cid}', {}, state)
                for cid in (9810, 9825, 9820, 9816, 9830, 9840, 9850, 9860)}
    first, full = feeds(True), feeds(False)
    assert {cid for cid, url in first.items() if url} == {9810, 9825, 9820, 9816}
    assert {cid for cid, url in full.items() if url and not first[cid]} == {9830, 9850, 9860}
    assert all(url == full[cid] for cid, url in first.items() if url)
    assert 'server_resume=0' in feeds(True, BobbiHideRail_emby_resume=True)[9810]
    timers = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/Timers.xml')
    timer = next(t for t in timers.iter('timer') if t.findtext('name') == 'bobbi_public_start')
    stop = timer.findtext('stop')
    assert 'System.IdleTime(' in stop and '!System.HasVisibleModalDialog' in stop
    assert 'Skin.TimerElapsedSecs(bobbi_public_start),6' in stop
    assert 'Window.IsActive(home)' in timer.find('onstop').get('condition')
    assert timer.findtext('onstop') == 'SetProperty(Bobbi.Home.Ready,true,home)'
