"""One-way foreground directory delivery. The plugin must exit even if the GUI is blocked."""
from types import SimpleNamespace

import pytest

from test_library_plugin import plugin


@pytest.fixture
def grid(plugin, monkeypatch):
    addon = plugin.module
    state = SimpleNamespace(plugin=plugin, addon=addon, properties={}, skin='skin.bobbi.cinema')

    def write(handle, name, value):
        assert handle == 17
        state.properties[name] = value

    def gui(*args, **kwargs):
        pytest.fail('A directory plugin cannot poll or wait for the GUI')

    monkeypatch.setattr(addon.xbmcplugin, 'setProperty', write, raising=False)
    monkeypatch.setattr(addon.xbmc, 'getSkinDir', lambda: state.skin, raising=False)
    def locale(key):
        assert key == 'System.Language' and not plugin.ended
        return 'zh_CN'

    monkeypatch.setattr(addon.xbmc, 'getInfoLabel', locale)
    for name in ('getCondVisibility', 'executebuiltin'):
        monkeypatch.setattr(addon.xbmc, name, gui, raising=False)
    return state


@pytest.mark.parametrize('params', [{}, {'action': 'root'}, {'kind': 'media_server'},
                                    {'action': 'root', 'kind': 'media_server'}])
def test_both_library_indexes_publish_once_without_a_gui_round_trip(grid, params):
    grid.addon._dispatch(17, params)
    assert grid.properties['Bobbi.MediaCards'] == 'true'
    assert grid.properties['Bobbi.FirstCard']
    assert grid.plugin.rows[0][1].properties['Bobbi.Library.Manage'] == 'true'
    assert grid.plugin.ended == [((17,), {'succeeded': True, 'cacheToDisc': False})]


@pytest.mark.parametrize('action', ['browse', 'native_files', 'pan_folder', 't4_search', 'emby_page', 'emby_search', 'catalog_search'])
def test_deliveries_even_for_the_same_url_have_separate_tickets(grid, monkeypatch, action):
    delivered = []
    def publish(handle, params):
        delivered.append(grid.properties['Bobbi.FirstCard'])
    monkeypatch.setattr(grid.addon, 'execute', publish)
    for _ in range(6):
        grid.addon._dispatch(17, {'action': action, 'source': grid.plugin.source.id})
    assert len(set(delivered)) == 6


@pytest.mark.parametrize('handle,params', [
    (-1, {'action': 't4_search'}), (17, {'action': 't4_cat', 'pick': 'all'}),
    (17, {'action': 'home_browse'}), (17, {'action': 't4_play'}), (17, {'action': 'play'}),
    (17, {'action': 'manage'}),
])
def test_non_card_dispatch_does_not_ask_for_focus(grid, monkeypatch, handle, params):
    received = []
    monkeypatch.setattr(grid.addon, 'execute', lambda h, p: received.append((h, p)))
    grid.addon._dispatch(handle, params)
    assert received == [(handle, params)]
    assert not grid.properties


def test_widget_is_not_a_foreground_directory(grid):
    grid.addon._dispatch(17, {'action': 'home_browse', 'source': grid.plugin.source.id})
    assert not grid.properties


def test_does_not_move_focus_for_other_skins(grid):
    grid.skin = 'skin.estuary'
    grid.addon._dispatch(17, {'action': 'root', 'kind': 'media_server'})
    assert 'Bobbi.FirstCard' not in grid.properties


def test_explicit_card_reentry_does_not_reuse_a_cancelled_folder_or_leak_to_children(grid, monkeypatch):
    grid.addon._dispatch(17, {})
    rows = grid.plugin.rows
    url, card, folder = rows[1]
    assert folder and card.properties['Bobbi.Library.Open'] == url
    assert rows[2][1].properties['Bobbi.Library.Open'] == rows[2][0]
    assert all('Bobbi.Library.Open' not in row.properties for _, row, _ in rows[:1] + rows[3:])
    target = dict(action='browse', source=grid.plugin.source.id)
    assert grid.addon.route(**target) == url
    received = []
    monkeypatch.setattr(grid.addon, 'execute', lambda h, p: received.append((h, p)))
    for _ in range(3):
        grid.addon._dispatch(17, dict(target, visit=grid.properties['Bobbi.FirstCard']))
    assert received == [(17, target)] * 3


@pytest.mark.parametrize('params', [dict(action='native_files'), dict(action='pan_folder', entry='e' * 32)])
def test_personal_drives_consume_only_the_skin_visit_ticket(grid, monkeypatch, params):
    received = []
    monkeypatch.setattr(grid.addon, 'execute', lambda h, p: received.append((h, p)))
    grid.addon._dispatch(17, dict(params, visit='a' * 32))
    assert received == [(17, params)]
    assert grid.properties['Bobbi.FirstCard']
    with pytest.raises(grid.addon.LibraryError):
        grid.addon._dispatch(17, dict(params, visit='a' * 32, relative='ignored'))


@pytest.mark.parametrize('fields', [{'visit': 'bad'}, {'visit': 'x'*32},
                                     {'visit': 'a'*32, 'relative': 'subfolder'}])
def test_visit_is_only_valid_for_an_explicit_source_card(grid, fields):
    with pytest.raises(grid.addon.LibraryError, match='INVALID_VALUE'):
        grid.addon._dispatch(17, dict(action='browse', source=grid.plugin.source.id, **fields))
    assert not grid.plugin.calls and not grid.properties


@pytest.mark.parametrize('step', ['before', 'probe_rejected', 'building', 'rejected'])
def test_back_abandons_obsolete_list_without_another_publication(grid, monkeypatch, step):
    addon, state = grid.addon, grid.plugin
    state.files = [f'{i}.mkv' for i in range(200)]
    state.aborted = step == 'before'
    created = []
    row = addon.xbmcgui.ListItem

    def create(**kwargs):
        assert kwargs['offscreen']
        created.append(kwargs)
        if step == 'building':
            state.aborted = True
        return row(**kwargs)

    monkeypatch.setattr(addon.xbmcgui, 'ListItem', create)
    if step in ('probe_rejected', 'rejected'):
        # A closed directory can reject the empty cancellation probe, or
        # accept probes but close just as the final populated batch arrives.
        monkeypatch.setattr(addon.xbmcplugin, 'addDirectoryItems',
                            lambda h, rows, count: not rows and step == 'rejected')
    addon._dispatch(17, {'action': 'browse', 'source': state.source.id})
    assert len(created) == {'before': 0, 'probe_rejected': 0, 'building': 1, 'rejected': addon.PAGE_SIZE + 1}[step]
    assert not state.rows
    assert state.ended == [((17,), {'succeeded': False, 'cacheToDisc': False})]
    if step == 'before':
        assert not state.calls and not grid.properties
