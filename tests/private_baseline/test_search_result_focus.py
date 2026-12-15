"""Only a newly delivered foreground result can move focus past Kodi's parent."""
import sys
from types import SimpleNamespace

import pytest
from lib.cinema.search_groups import finish_results


@pytest.mark.parametrize('state,guard,command', [
    ('', 'ready', 'SetFocus(50,1,absolute)'),
    ('online', 'ready', 'SetFocus(9080)'),
    ('empty', 'ready', 'SetFocus(9080)'),
    ('unindexed', 'ready', 'SetFocus(9080)'),
    ('error', 'ready', 'SetFocus(9080)'),
    ('empty', 'hidden', None), ('', 'focused_result', None),
    ('', 'other_skin', None), ('', 'updating', None), ('online', 'dialog', None),
    ('', 'stale', None), ('error', 'stale', None), ('', 'abort', None),
])
def test_first_search_focus_is_scoped_to_the_directory(monkeypatch, state, guard, command):
    delivered, current, calls, turns = {}, {}, [], []

    def visible(expr):
        if expr == 'Control.IsVisible(9080)':
            return guard != 'hidden'
        if expr.startswith('ListItem.IsParentFolder'):
            assert 'Integer.IsGreater(Container(50).NumItems,0)' in expr
            return guard != 'focused_result'
        assert 'Window.IsActive(videos)' in expr and 'Control.HasFocus(50)' in expr
        assert '!System.HasModalDialog' in expr and '!Container.IsUpdating' in expr
        assert 'String.IsEqual(Container.Property(Bobbi.FirstCard),' + current['Bobbi.FirstCard'] + ')' in expr
        return guard not in ('updating', 'dialog')

    def builtin(action, wait=False):
        if action != 'noop':
            calls.append(action)
            return
        assert wait is True
        turns.append(1)
        current.update(delivered)
        if guard == 'stale':
            current['Bobbi.FirstCard'] = 'another-directory'

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: 'skin.other' if guard == 'other_skin' else 'skin.bobbi.cinema',
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: guard == 'abort'),
        executebuiltin=builtin, getCondVisibility=visible,
        getInfoLabel=lambda _: current.get('Bobbi.FirstCard', '')))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setProperty=lambda h, k, v: delivered.__setitem__(k, v),
        endOfDirectory=lambda h, **kw: calls.append((h, kw))))
    finish_results(17, empty_state=state)
    assert delivered.get('Bobbi.Search.State', '') == state
    assert ('Bobbi.FirstCard' in delivered) == (guard != 'other_skin')
    assert calls == [(17, {'cacheToDisc': False})] + ([command] if command else [])
    assert len(turns) <= 2
