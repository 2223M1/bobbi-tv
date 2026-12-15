"""Only a newly delivered foreground result can move focus past Kodi's parent."""
import sys
from types import SimpleNamespace

import pytest
from lib.utils.kodi.directory_focus import finish_results


@pytest.mark.parametrize('state,guard,command', [
    ('', 'ready', 'SetFocus(50,1,absolute)'),
    ('', 'from_retry', 'SetFocus(50,1,absolute)'),
    ('', 'retry_no_parent', 'SetFocus(50,0,absolute)'),
    ('online', 'ready', 'SetFocus(9080)'),
    ('empty', 'ready', 'SetFocus(9080)'),
    ('unindexed', 'ready', 'SetFocus(9080)'),
    ('error', 'ready', 'SetFocus(9080)'),
    ('unavailable', 'ready', 'SetFocus(9080)'),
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
            return guard not in ('focused_result', 'retry_no_parent')
        if expr.startswith('Control.HasFocus(9080)'):
            assert 'Integer.IsGreater(Container(50).NumItems,0)' in expr
            return guard == 'retry_no_parent'
        assert '[Control.HasFocus(50) | Control.HasFocus(9080)]' in expr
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


@pytest.mark.parametrize('skin,prompted,inline', [
    ('skin.bobbi.cinema', False, True),
    ('skin.bobbi.cinema', True, False),
    ('skin.estuary', False, False),
])
def test_failed_search_retries_in_place_only_with_a_repeatable_query(monkeypatch, skin, prompted, inline):
    from unittest.mock import Mock
    from urllib.parse import parse_qs, urlsplit
    from lib.clients.tmdb import anime_fast_catalog as catalog
    listing = Mock()
    finish = Mock()
    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 17)
    monkeypatch.setattr(catalog, 'xbmcplugin', listing)
    monkeypatch.setattr(catalog, 'xbmcgui', Mock())
    monkeypatch.setattr(catalog, 'kodilog', Mock())
    monkeypatch.setattr(catalog, 'xbmc', SimpleNamespace(getSkinDir=lambda: skin, LOGWARNING=2))
    monkeypatch.setattr('lib.utils.kodi.directory_focus.finish_results', finish)
    assert catalog._render_directory(None, None, 'Search', 'videos', next_action='am6b_streaming_search',
                                     page=3, next_params={'section':'multi', 'query':'Twin & Twin'},
                                     prompted=prompted)
    if inline:
        listing.addDirectoryItems.assert_not_called()
        finish.assert_called_once_with(17, empty_state='unavailable')
    else:
        finish.assert_called_once_with(17)
        url, _, folder = listing.addDirectoryItems.call_args.args[1][0]
        assert folder
        assert parse_qs(urlsplit(url).query) == dict(action=['am6b_streaming_search'], section=['multi'],
                                                    query=['Twin & Twin'], page=['3'])
