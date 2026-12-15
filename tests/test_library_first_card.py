"""The grid's initial D-pad position belongs to one foreground listing."""
from types import SimpleNamespace

import pytest

from test_library_plugin import plugin


@pytest.fixture
def grid(plugin, monkeypatch):
    addon = plugin.module
    state = SimpleNamespace(plugin=plugin, addon=addon, properties={}, current={}, commands=[],
                            skin='skin.bobbi.cinema', publish_after=1, turns=0,
                            parent=True, panel=True, query=False, modal=False, updating=False, count=2)

    def write(handle, name, value):
        assert handle == 17
        state.properties[name] = value

    def builtin(command, wait=False):
        if command == 'noop':
            assert wait
            state.turns += 1
            if state.turns == state.publish_after:
                state.current = state.properties.copy()
            return
        state.commands.append(command)

    def visible(expr):
        if expr == 'ListItem.IsParentFolder':
            return state.parent
        if expr == 'Control.HasFocus(9241)':
            return state.query
        assert 'Window.IsActive(videos)' in expr and 'Control.HasFocus(50)' in expr
        assert '!System.HasModalDialog' in expr and '!Container.IsUpdating' in expr
        assert 'Control.HasFocus(9241) + !String.IsEmpty(Container.Property(Bobbi.SearchTerm))' in expr
        assert 'Integer.IsGreater(Container(50).NumItems,0)' in expr
        assert 'String.IsEqual(Container.Property(Bobbi.MediaCards),true)' in expr
        ticket = state.current.get('Bobbi.FirstCard', '')
        return ((state.panel or (state.query and state.current.get('Bobbi.SearchTerm')))
                and not state.modal and not state.updating and state.count > 0
                and state.current.get('Bobbi.MediaCards') == 'true'
                and f'String.IsEqual(Container.Property(Bobbi.FirstCard),{ticket})' in expr)

    def label(key):
        assert key == 'Container.Property(Bobbi.FirstCard)'
        return state.current.get('Bobbi.FirstCard', '')

    monkeypatch.setattr(addon.xbmcplugin, 'setProperty', write, raising=False)
    monkeypatch.setattr(addon.xbmc, 'getSkinDir', lambda: state.skin, raising=False)
    monkeypatch.setattr(addon.xbmc, 'getInfoLabel', label)
    monkeypatch.setattr(addon.xbmc, 'getCondVisibility', visible, raising=False)
    monkeypatch.setattr(addon.xbmc, 'executebuiltin', builtin)
    return state


@pytest.mark.parametrize('turn', [1, 2])
def test_only_after_kodi_publishes_the_matching_directory(grid, turn):
    grid.publish_after = turn
    grid.addon._dispatch(17, {'action': 'browse', 'source': grid.plugin.source.id})
    assert grid.properties['Bobbi.MediaCards'] == 'true'
    assert grid.commands == ['SetFocus(50,1,absolute)']
    assert grid.turns == turn
    assert len(grid.plugin.ended) == 1


@pytest.mark.parametrize('field,value', [('parent', False), ('panel', False), ('modal', True),
                                         ('updating', True), ('count', 0), ('publish_after', 999)])
def test_leave_existing_focus_and_inactive_views_alone(grid, field, value):
    setattr(grid, field, value)
    grid.addon._dispatch(17, {'action': 'root', 'kind': 'media_server'})
    assert grid.properties['Bobbi.MediaCards'] == 'true'
    assert not grid.commands and grid.turns <= 2


def test_stale_results_for_the_same_url_cannot_move_focus(grid):
    params = {'action': 'browse', 'source': grid.plugin.source.id}
    grid.addon._dispatch(17, params)
    first = grid.current['Bobbi.FirstCard']
    grid.addon._dispatch(17, params)
    assert first != grid.properties['Bobbi.FirstCard']
    assert grid.commands == ['SetFocus(50,1,absolute)']


@pytest.mark.parametrize('parent,command', [(True, 'SetFocus(50,1,absolute)'), (False, 'SetFocus(50)')])
def test_submitting_a_new_term_leaves_query_field_for_first_result(grid, monkeypatch, parent, command):
    grid.panel, grid.query, grid.parent = False, True, parent
    def publish(handle, params):
        grid.properties.update({'Bobbi.MediaCards': 'true', 'Bobbi.SearchTerm': params['q']})
    monkeypatch.setattr(grid.addon, 'execute', publish)
    grid.addon._dispatch(17, {'action': 't4_search', 'site': 'all', 'q': '夜航'})
    assert grid.commands == [command]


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
    assert not grid.properties and not grid.commands and grid.turns == 0


@pytest.mark.parametrize('params', [{}, {'action': 'root'}, {'kind': 'media_server'},
                                    {'action': 'root', 'kind': 'media_server'}])
def test_both_library_indexes_have_real_initial_focus(grid, params):
    grid.addon._dispatch(17, params)
    assert grid.properties['Bobbi.MediaCards'] == 'true'
    assert grid.commands == ['SetFocus(50,1,absolute)']
    assert grid.plugin.rows[0][1].properties['Bobbi.Library.Manage'] == 'true'


def test_widget_is_not_a_foreground_directory(grid):
    grid.addon._dispatch(17, {'action': 'home_browse', 'source': grid.plugin.source.id})
    assert not grid.properties and not grid.commands


def test_does_not_move_focus_for_other_skins_or_exit(grid):
    grid.skin = 'skin.estuary'
    grid.addon._dispatch(17, {'action': 'root', 'kind': 'media_server'})
    assert 'Bobbi.FirstCard' not in grid.properties
    grid.skin = 'skin.bobbi.cinema'
    grid.plugin.aborted = True
    grid.addon._dispatch(17, {'action': 'root', 'kind': 'media_server'})
    assert grid.turns == 0 and not grid.commands


def test_window_closing_after_delivery_does_not_end_directory_twice(grid, monkeypatch):
    def closed(*args):
        raise RuntimeError('Window has closed')

    monkeypatch.setattr(grid.addon.xbmc, 'getInfoLabel', closed)
    grid.addon._dispatch(17, {'action': 'browse', 'source': grid.plugin.source.id})
    assert len(grid.plugin.ended) == 1 and not grid.commands
